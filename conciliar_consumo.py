"""Concilia o consumo de uma MO simples do Smarters antes de fechá-la."""
from __future__ import annotations

import argparse
import sys
from math import isclose

from main import (
    CAMPOS_MO, IntegrationError, MySQLError, call_json2, extrair_codigo,
    id_relacional, ler_registro, ler_roteiro, ler_snapshot, nome_relacional,
    processar_status,
)


def igual(a, b):
    return isclose(a, b, rel_tol=0, abs_tol=1e-6)


def conferir_saldo(produto: int, origem: int, empresa: int, unidade: int, diferenca: int) -> None:
    cadastro = ler_registro("product.product", produto, ["uom_id", "is_storable"])
    local = ler_registro("stock.location", origem, ["usage"])
    if (local["usage"] != "internal" or not cadastro["is_storable"]
            or id_relacional(cadastro["uom_id"]) != unidade):
        raise IntegrationError("Não foi possível validar a unidade e o estoque da origem.")
    quants = call_json2("stock.quant", "search_read", domain=[
        ["product_id", "=", produto], ["location_id", "=", origem], ["company_id", "=", empresa],
        ["lot_id", "=", False], ["package_id", "=", False], ["owner_id", "=", False],
    ], fields=["quantity", "reserved_quantity"])
    livre = sum(quant["quantity"] - quant["reserved_quantity"] for quant in quants)
    if livre + 1e-6 < diferenca:
        raise IntegrationError(f"Estoque livre na origem: {livre:g}; são necessárias mais {diferenca} unidades.")
    print(f"Estoque livre na origem: {livre:g}; diferença a registrar: {diferenca}.")


def conciliar(mo_id: int, consumo_real: int | None = None, *, aplicar: bool = False) -> None:
    mo = ler_registro("mrp.production", mo_id, [*CAMPOS_MO, "name", "move_raw_ids"])
    locais = {wo["wo_id"]: wo for wo in ler_snapshot() if wo["mo_id"] == mo_id}
    if len(mo["workorder_ids"]) != 1 or set(mo["workorder_ids"]) != locais.keys():
        raise IntegrationError("Use esta conciliação somente para MOs com uma única WO correspondente no MySQL.")
    wo_id, = mo["workorder_ids"]
    wo = locais[wo_id]
    remota = ler_roteiro([wo_id])[wo_id]
    aprovadas, refugos = wo["aprovadas"], wo["refugos"]
    bruto = aprovadas + refugos
    print(f"MO {mo_id} ({mo['name']}) · WO {wo_id} · Odoo: MO {mo['state']}, WO {remota['state']}")
    print(f"Fábrica: {aprovadas} aprovadas + {refugos} refugos = {bruto} peças processadas.")
    if (
        wo["wo_status"] not in (3, 4) or remota["state"] != "done" or remota["blocked_by_workorder_ids"]
        or aprovadas <= 0 or refugos <= 0 or not igual(remota["qty_produced"], aprovadas)
        or not igual(bruto, mo["product_qty"]) or bruto != wo["quant"]
        or wo["prod_cod"] != extrair_codigo(nome_relacional(mo["product_id"]))
    ):
        raise IntegrationError("As quantidades, o produto ou os estados do MySQL e do Odoo não conferem.")
    if consumo_real is not None and consumo_real != bruto:
        raise IntegrationError("O consumo informado não equivale a uma unidade de componente por peça processada.")

    if len(mo["move_raw_ids"]) != 1:
        raise IntegrationError("Este comando requer um único movimento de componente na MO.")
    mov_id, = mo["move_raw_ids"]
    mov = ler_registro("stock.move", mov_id, [
        "product_id", "product_uom", "product_uom_qty", "quantity", "state", "has_tracking", "picked",
        "raw_material_production_id", "move_line_ids", "location_id", "company_id",
    ])
    componente = nome_relacional(mov["product_id"])
    print(f"Componente {componente} (movimento {mov_id}): {mov['quantity']:g} registradas; "
          f"{mov['product_uom_qty']:g} previstas.")
    unidade = id_relacional(mov["product_uom"])
    if (
        id_relacional(mov["raw_material_production_id"]) != mo_id
        or not wo["mp_cod"] or wo["mp_cod"] != extrair_codigo(componente)
        or not igual(mov["product_uom_qty"], bruto)
        or mov["has_tracking"] != "none"
        or not unidade or unidade != id_relacional(mo["product_uom_id"])
    ):
        raise IntegrationError("Componente, rastreio ou unidade incompatível com consumo de uma unidade por peça.")

    if mo["state"] == "done":
        if mov["state"] != "done" or not igual(mov["quantity"], bruto) or not igual(mo["qty_produced"], bruto):
            raise IntegrationError("A MO já foi fechada com quantidades diferentes. Confira as movimentações no Odoo.")
        if wo["wo_status"] == 4:
            print("A MO e a WO já estão finalizadas.")
            return
        print("A MO já foi fechada com o total bruto; falta confirmar a baixa dos refugos e o estado no MySQL.")
    elif (mo["state"] == "to_close" and wo["wo_status"] == 3
          and igual(mo["qty_producing"], bruto) and igual(mo["qty_produced"], 0)):
        if mov["state"] not in ("assigned", "partially_available") or not mov["picked"]:
            raise IntegrationError("O movimento precisa estar aberto, com o componente separado no Odoo.")
        sucatas = call_json2("stock.scrap", "search_read", domain=[
            ["production_id", "=", mo_id], ["product_id", "=", id_relacional(mo["product_id"])],
        ], fields=["id", "state"], limit=1)
        if sucatas:
            raise IntegrationError(f"Já existe uma sucata #{sucatas[0]['id']} nesta MO aberta; confira no Odoo.")
        if igual(mov["quantity"], bruto):
            print("O componente já está conciliado; falta retomar o fechamento.")
        else:
            if not igual(mov["quantity"], aprovadas) or len(mov["move_line_ids"]) != 1:
                raise IntegrationError("O movimento não corresponde ao caso de uma linha aberta com a quantidade aprovada.")
            linha_id, = mov["move_line_ids"]
            campos = ["move_id", "product_uom_id", "quantity", "picked", "location_id",
                      "lot_id", "package_id", "result_package_id", "owner_id"]
            linha = ler_registro("stock.move.line", linha_id, campos)
            origem = id_relacional(mov["location_id"])
            empresa = id_relacional(mov["company_id"])
            produto = id_relacional(mov["product_id"])
            if (
                not all((origem, empresa, produto))
                or id_relacional(mo["company_id"]) != empresa
                or id_relacional(linha["move_id"]) != mov_id
                or id_relacional(linha["location_id"]) != origem
                or id_relacional(linha["product_uom_id"]) != unidade
                or not linha["picked"] or not igual(linha["quantity"], aprovadas)
                or any(linha[campo] for campo in ("lot_id", "package_id", "result_package_id", "owner_id"))
            ):
                raise IntegrationError("A linha de consumo tem origem, unidade ou rastreio diferentes do movimento.")
            print(f"Ajuste proposto: {aprovadas} → {bruto} no componente; baixa posterior de {refugos} peças.")
            conferir_saldo(produto, origem, empresa, unidade, refugos)
            if aplicar:
                if not call_json2("stock.move.line", "write", ids=[linha_id], vals={"quantity": bruto}):
                    raise IntegrationError("O Odoo não aceitou o ajuste da linha de consumo.")
                atual = ler_registro("stock.move", mov_id, ["quantity", "picked"])
                if not igual(atual["quantity"], bruto) or not atual["picked"]:
                    raise IntegrationError("O Odoo não confirmou a quantidade ajustada. Verifique o movimento.")
                print(f"Odoo confirmou {bruto} unidades no movimento de consumo.")
    else:
        raise IntegrationError("A ordem não está no estado esperado para esta conciliação.")

    if not aplicar:
        print("Consulta somente leitura. Confira o consumo real antes de usar --aplicar.")
        return
    resultado = processar_status(wo, locais)
    if resultado is None:
        raise IntegrationError("Não foi possível confirmar o fim da sincronização.")
    print(resultado)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mo", required=True, type=int, help="ID interno da ordem de produção no Odoo.")
    parser.add_argument("--consumo-real", type=int, help="Quantidade de componente efetivamente utilizada, confirmada pelo operador.")
    parser.add_argument("--aplicar", action="store_true", help="Registra o consumo confirmado e tenta concluir a MO e baixar o refugo.")
    args = parser.parse_args(argv)
    if args.mo <= 0:
        parser.error("--mo exige um ID positivo.")
    if args.aplicar and (args.consumo_real is None or args.consumo_real <= 0):
        parser.error("--aplicar exige --consumo-real com a quantidade confirmada.")
    try:
        conciliar(args.mo, args.consumo_real, aplicar=args.aplicar)
    except (IntegrationError, MySQLError) as exc:
        print(f"MO {args.mo}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
