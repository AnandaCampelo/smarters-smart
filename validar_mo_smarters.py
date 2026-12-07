"""Conferência somente leitura do fechamento de uma MO com uma única WO."""
from __future__ import annotations

import argparse
import sys
from math import isclose

from main import IntegrationError, MySQLError, call_json2, id_relacional, ler_registro, ler_roteiro, ler_snapshot


def igual(valor, esperado):
    return isclose(valor, esperado, abs_tol=1e-6, rel_tol=0)


def verificar(mo_id: int) -> int:
    mo = ler_registro("mrp.production", mo_id, ["name", "state", "workorder_ids", "product_id", "qty_produced"])
    if len(mo["workorder_ids"]) != 1:
        raise IntegrationError("Este teste vale para ordens com uma única operação, como roda ou truck.")
    wo_id, = mo["workorder_ids"]
    locais = [wo for wo in ler_snapshot() if wo["mo_id"] == mo_id]
    if len(locais) != 1 or locais[0]["wo_id"] != wo_id:
        raise IntegrationError(f"O MySQL não retornou uma única WO correspondente à WO {wo_id} do Odoo.")
    local = locais[0]
    remoto = ler_roteiro([wo_id])[wo_id]
    aprovadas = local["aprovadas"]
    refugos = local["refugos"]
    total = aprovadas + refugos
    produto = id_relacional(mo["product_id"])
    if produto is None:
        raise IntegrationError("Não foi possível identificar o produto acabado da MO.")
    sucatas = call_json2("stock.scrap", "search_read", domain=[
        ["production_id", "=", mo_id], ["product_id", "=", produto],
    ], fields=["id", "workorder_id", "scrap_qty", "state"])

    print(f"MO {mo_id} ({mo['name']}) · WO {wo_id}")
    print(f"MySQL: {aprovadas} aprovadas + {refugos} refugadas = {total} processadas / {local['quant']} despachadas.")
    print(f"Odoo: MO {mo['state']}, produção bruta {mo['qty_produced']:g}; "
          f"WO {remoto['state']}, aprovadas {remoto['qty_produced']:g}.")
    if sucatas:
        for item in sucatas:
            vinculo = id_relacional(item["workorder_id"])
            print(f"Sucata #{item['id']}: {item['scrap_qty']:g} · {item['state']} · "
                  f"{'WO ' + str(vinculo) if vinculo is not None else 'sem WO vinculada'}.")
    else:
        print("Nenhuma sucata encontrada para o produto acabado desta MO.")

    pendencias = []
    if not 0 <= aprovadas or not 0 <= refugos or not 0 < total <= local["quant"]:
        pendencias.append("as contagens ficam fora da quantidade despachada")
    if local["wo_status"] != 4:
        pendencias.append(f"a WO não está finalizada no MySQL (status {local['wo_status']})")
    if remoto["state"] != "done" or not igual(remoto["qty_produced"], aprovadas):
        pendencias.append("o fim da WO ou a quantidade aprovada ainda não confere no Odoo")
    if mo["state"] != "done" or not igual(mo["qty_produced"], total):
        pendencias.append("o fechamento da MO ou a produção bruta ainda não confere no Odoo")
    if refugos > 0:
        if (len(sucatas) != 1 or sucatas[0]["state"] != "done"
                or id_relacional(sucatas[0]["workorder_id"]) != wo_id
                or not igual(sucatas[0]["scrap_qty"], refugos)):
            pendencias.append(f"falta comprovar uma única baixa validada de {refugos} unidades vinculada à WO")
    elif sucatas:
        pendencias.append("há registros de sucata do produto embora o MySQL não indique refugo")

    if pendencias:
        print("Fechamento não validado:")
        for motivo in pendencias:
            print(f"- {motivo}.")
        return 1
    print("Fechamento conferido: estados, quantidades e registros de refugo consistentes.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mo", required=True, type=int, help="ID interno da ordem de produção.")
    args = parser.parse_args(argv)
    if args.mo <= 0:
        parser.error("--mo deve ser um ID positivo.")
    try:
        return verificar(args.mo)
    except (IntegrationError, MySQLError) as exc:
        print(f"MO {args.mo}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
