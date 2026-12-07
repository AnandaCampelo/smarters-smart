"""Concilia o caso de uma unidade de componente para cada peça processada."""
from __future__ import annotations

from dataclasses import dataclass
from math import isclose


class ConsumoError(RuntimeError):
    """O consumo precisa ser conferido antes de fechar a produção."""


@dataclass(frozen=True)
class PropostaConsumo:
    mo_id: int
    wo_id: int
    movimento_id: int
    linha_id: int
    produto_id: int
    local_id: int
    empresa_id: int
    unidade_id: int
    componente: str
    aprovadas: int
    refugos: int

    @property
    def total(self) -> int:
        return self.aprovadas + self.refugos

    @property
    def resumo(self) -> str:
        return (f"MO {self.mo_id} · WO {self.wo_id} · {self.componente}: "
                f"{self.aprovadas} registradas, {self.total} previstas · {self.refugos} refugos.")


class ConfirmacaoConsumoPendente(ConsumoError):
    def __init__(self, proposta: PropostaConsumo):
        super().__init__(proposta.resumo)
        self.proposta = proposta


def igual(a, b) -> bool:
    return isclose(a, b, rel_tol=0, abs_tol=1e-6)


def preparar_consumo(mo, wo, *, chamar, ler, id_relacional, nome_relacional, extrair_codigo):
    """Consulta a composição sem alterá-la. Retorna só uma proposta verificável."""
    mo_id = mo["id"]
    movimentos_ids = mo["move_raw_ids"]
    if not movimentos_ids:
        return None
    movimentos = chamar("stock.move", "read", ids=movimentos_ids, fields=[
        "product_id", "product_uom", "product_uom_qty", "should_consume_qty", "quantity", "state",
        "has_tracking", "picked", "raw_material_production_id", "move_line_ids", "location_id", "company_id",
    ])
    if {mov["id"] for mov in movimentos} != set(movimentos_ids):
        raise ConsumoError(f"MO {mo_id}: não foi possível conferir todos os componentes no Odoo.")

    abertos = [mov for mov in movimentos if mov["state"] not in ("done", "cancel")]
    divergentes = [mov for mov in abertos if not igual(mov["quantity"], mov["should_consume_qty"])]
    if not divergentes:
        return None

    def manual():
        raise ConsumoError(f"MO {mo_id}: consumo divergente. Confira os componentes no Odoo; "
                           "a confirmação pelo painel exige um único componente, sem rastreio, por peça.")

    if len(movimentos) != 1 or len(divergentes) != 1 or mo["state"] != "to_close":
        manual()

    mov, = divergentes
    componente = nome_relacional(mov["product_id"])
    aprovadas, refugos = wo["aprovadas"], wo["refugos"]
    bruto = aprovadas + refugos
    unidade = id_relacional(mov["product_uom"])
    produto = id_relacional(mov["product_id"])
    origem = id_relacional(mov["location_id"])
    empresa = id_relacional(mov["company_id"])
    if (
        not all((unidade, produto, origem, empresa)) or not componente
        or empresa != id_relacional(mo["company_id"])
        or unidade != id_relacional(mo["product_uom_id"])
        or id_relacional(mov["raw_material_production_id"]) != mo_id
        or wo["prod_cod"] != extrair_codigo(nome_relacional(mo["product_id"]))
        or not wo["mp_cod"] or wo["mp_cod"] != extrair_codigo(componente)
        or mov["state"] not in ("assigned", "partially_available")
        or not mov["picked"] or mov["has_tracking"] != "none"
        or not igual(mo["qty_produced"], 0) or not igual(mo["qty_producing"], bruto)
        or not igual(mov["should_consume_qty"], bruto) or not igual(mov["product_uom_qty"], bruto)
        or not igual(mov["quantity"], aprovadas) or len(mov["move_line_ids"]) != 1
    ):
        manual()

    linha_id, = mov["move_line_ids"]
    linha = ler("stock.move.line", linha_id, [
        "move_id", "product_uom_id", "quantity", "picked", "location_id",
        "lot_id", "package_id", "result_package_id", "owner_id",
    ])
    if (
        id_relacional(linha["move_id"]) != mov["id"]
        or id_relacional(linha["location_id"]) != origem
        or id_relacional(linha["product_uom_id"]) != unidade
        or not linha["picked"] or not igual(linha["quantity"], aprovadas)
        or any(linha[campo] for campo in ("lot_id", "package_id", "result_package_id", "owner_id"))
    ):
        manual()
    sucatas = chamar("stock.scrap", "search_read", domain=[
        ["production_id", "=", mo_id], ["product_id", "=", id_relacional(mo["product_id"])],
    ], fields=["id"], limit=1)
    if sucatas:
        raise ConsumoError(f"Já existe uma sucata #{sucatas[0]['id']} nesta MO aberta; confira no Odoo.")
    return PropostaConsumo(mo_id, wo["wo_id"], mov["id"], linha_id, produto, origem, empresa,
                           unidade, componente, aprovadas, refugos)


def aplicar_consumo(proposta: PropostaConsumo, *, chamar, ler, id_relacional) -> None:
    """Aplica a confirmação revalidada no ciclo atual, antes de fechar a MO."""
    cadastro = ler("product.product", proposta.produto_id, ["uom_id", "is_storable"])
    local = ler("stock.location", proposta.local_id, ["usage"])
    if (local["usage"] != "internal" or not cadastro["is_storable"]
            or id_relacional(cadastro["uom_id"]) != proposta.unidade_id):
        raise ConsumoError("Não foi possível validar a unidade e o estoque da origem.")
    quants = chamar("stock.quant", "search_read", domain=[
        ["product_id", "=", proposta.produto_id], ["location_id", "=", proposta.local_id],
        ["company_id", "=", proposta.empresa_id], ["lot_id", "=", False],
        ["package_id", "=", False], ["owner_id", "=", False],
    ], fields=["quantity", "reserved_quantity"])
    livre = sum(quant["quantity"] - quant["reserved_quantity"] for quant in quants)
    if livre + 1e-6 < proposta.refugos:
        raise ConsumoError(f"Estoque livre na origem: {livre:g}; são necessárias mais {proposta.refugos} unidades.")
    if not chamar("stock.move.line", "write", ids=[proposta.linha_id], vals={"quantity": proposta.total}):
        raise ConsumoError("O Odoo não aceitou o ajuste da linha de consumo.")
    atual = ler("stock.move", proposta.movimento_id, ["quantity", "picked"])
    if not igual(atual["quantity"], proposta.total) or not atual["picked"]:
        raise ConsumoError("O Odoo não confirmou a quantidade ajustada. Confira o movimento antes de fechar.")
