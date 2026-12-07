"""Painel de integração de produção Odoo ↔ MySQL.

Dependências: requests, mysql-connector-python, python-dotenv.
Configure as variáveis no arquivo .env (veja a mensagem inicial da aplicação).
Execute uma instância do painel por fábrica/Odoo. Use uma ordem nova na
homologação; refugos antigos sem WO precisam de conciliação no Odoo.
A WO informa as aprovadas; a MO registra o total bruto e a baixa de refugo
deixa apenas as aprovadas no estoque.
"""
from __future__ import annotations

import os
import queue
import re
import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk
from typing import Any

import mysql.connector
import requests
from dotenv import load_dotenv
from mysql.connector import Error as MySQLError

load_dotenv()

FILIAL = os.getenv("FILIAL", "smart")
ODOO_URL = os.getenv("ODOO_URL", f"https://edu-smarters-{FILIAL}.odoo.com").rstrip("/")
ODOO_DB = os.getenv("ODOO_DB", f"edu-smarters-{FILIAL}")
API_KEY = os.getenv("API_KEY", "")
DB_CONFIG = {
    "host": os.getenv("host", os.getenv("DB_HOST", "")),
    "user": os.getenv("user", os.getenv("DB_USER", "")),
    "password": os.getenv("password", os.getenv("DB_PASSWORD", "")),
    "database": os.getenv("database", os.getenv("DB_NAME", "")),
    "connection_timeout": 10,
}
POLL_SECONDS = max(2, int(os.getenv("POLL_SECONDS", "5")))
HTTP_TIMEOUT = 30
MO_ATIVAS = ("confirmed", "progress", "to_close")
WO_TERMINAIS = {"done", "cancel"}
CAMPOS_MO = [
    "state", "workorder_ids", "qty_producing", "qty_produced", "product_qty",
    "product_id", "product_uom_id", "company_id", "location_dest_id",
]
CAMPOS_WO = [
    "state", "workcenter_id", "qty_production", "qty_produced",
    "blocked_by_workorder_ids",
]


class IntegrationError(RuntimeError):
    """Erro amigável de configuração ou integração."""


def validate_config(*, require_odoo: bool = False, require_mysql: bool = False) -> None:
    missing = []
    if require_odoo and not API_KEY:
        missing.append("API_KEY")
    if require_mysql:
        for key, value in DB_CONFIG.items():
            if key in {"connection_timeout"}:
                continue
            if not value:
                missing.append({"host": "host ou DB_HOST", "user": "user ou DB_USER",
                                "password": "password ou DB_PASSWORD",
                                "database": "database ou DB_NAME"}[key])
    if missing:
        raise IntegrationError("Configure no arquivo .env: " + ", ".join(missing))


def call_json2(model: str, method: str, ids: list[int] | None = None,
               context: dict[str, Any] | None = None, **kwargs: Any) -> Any:
    validate_config(require_odoo=True)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"bearer {API_KEY}",
        "User-Agent": "smart-operations-insper/1.0",
    }
    if ODOO_DB:
        headers["X-Odoo-Database"] = ODOO_DB
    body: dict[str, Any] = {}
    if ids is not None:
        body["ids"] = ids
    if context is not None:
        body["context"] = context
    body.update(kwargs)
    try:
        response = requests.post(
            f"{ODOO_URL}/json/2/{model}/{method}",
            headers=headers, json=body, timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        detail = str(exc)
        if exc.response is not None:
            try:
                erro = exc.response.json()
                if isinstance(erro, dict):
                    detail = erro.get("message") or detail
            except ValueError:
                pass
            detail = f"HTTP {exc.response.status_code}: {detail}"
        raise IntegrationError(f"Falha na API do Odoo ({model}.{method}): {detail}") from exc


def get_db_connection():
    validate_config(require_mysql=True)
    try:
        return mysql.connector.connect(**DB_CONFIG)
    except MySQLError as exc:
        raise IntegrationError(f"Não foi possível conectar ao MySQL: {exc}") from exc


def extrair_codigo(nome: str | None) -> str | None:
    if not nome:
        return None
    match = re.search(r"\[(.*?)\]", nome)
    return (match.group(1) if match else nome)[:10]


def obter_mapa_maquinas() -> dict[int, str]:
    rows = call_json2("mrp.workcenter", "search_read", domain=[], fields=["id", "code"])
    return {row["id"]: row["code"] for row in rows if row.get("code")}


def buscar_mos_confirmadas(limite: int = 100) -> list[dict[str, Any]]:
    mapa_maquinas = obter_mapa_maquinas()
    mos = call_json2(
        "mrp.production", "search_read",
        domain=[["state", "=", "confirmed"],
                ["components_availability_state", "=", "available"]],
        fields=["id", "name", "product_id", "product_qty", "date_start",
                "move_raw_ids", "workorder_ids"], limit=limite,
    )
    resultado = []
    for mo in mos:
        prod_cod = extrair_codigo(nome_relacional(mo.get("product_id"))) or "DESC"
        quant = int(mo.get("product_qty") or 0)
        raw_ids = mo.get("move_raw_ids") or []
        mp_cod = None
        if raw_ids:
            moves = call_json2("stock.move", "search_read",
                               domain=[["id", "in", raw_ids]], fields=["id", "product_id"])
            if moves and moves[0].get("product_id"):
                mp_cod = extrair_codigo(nome_relacional(moves[0]["product_id"]))
        start = mo.get("date_start") or ""
        resultado.append({
            "mo_id": mo["id"], "name": mo.get("name", ""),
            "prod_cod": prod_cod, "mp_cod": mp_cod, "quant": quant,
            "due_date": start.split(" ")[0] if start else None,
            "status": 0,
            "wos": wos_para_despacho(ler_roteiro(mo["workorder_ids"]), mapa_maquinas, quant),
        })
    return resultado


def nome_relacional(valor: Any) -> str | None:
    if isinstance(valor, (list, tuple)) and len(valor) > 1:
        return valor[1]
    if isinstance(valor, dict):
        return valor.get("display_name")
    return None


def id_relacional(valor: Any) -> int | None:
    if isinstance(valor, (list, tuple)):
        valor = valor[0] if valor else None
    elif isinstance(valor, dict):
        valor = valor.get("id")
    return valor if type(valor) is int and valor > 0 else None


def ler_registro(modelo: str, id_registro: int, campos: list[str]) -> dict[str, Any]:
    registros = call_json2(modelo, "read", ids=[id_registro], fields=campos)
    if not registros or registros[0].get("id") != id_registro:
        raise IntegrationError(f"{modelo} #{id_registro} não encontrado no Odoo.")
    return registros[0]


def ler_roteiro(ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    wos = call_json2("mrp.workorder", "read", ids=ids, fields=CAMPOS_WO)
    roteiro = {wo["id"]: wo for wo in wos}
    if set(roteiro) != set(ids):
        raise IntegrationError("Odoo não retornou todas as WOs da MO. Verifique o acesso ao roteiro.")
    return roteiro


def dependencias_concluidas(wo: dict[str, Any], roteiro: dict[int, dict[str, Any]]) -> bool:
    return all(
        roteiro.get(wo_id, {}).get("state") == "done"
        for wo_id in wo["blocked_by_workorder_ids"]
    )


def wos_para_despacho(roteiro, mapa_maquinas, quant_mo):
    prontas = []
    for wo_id, wo in roteiro.items():
        if wo["state"] != "ready" or not dependencias_concluidas(wo, roteiro):
            continue
        maquina_cod = mapa_maquinas.get(id_relacional(wo["workcenter_id"]))
        if not maquina_cod:
            raise IntegrationError(f"WO {wo_id}: centro de trabalho sem código de máquina no Odoo.")
        quant = int(wo["qty_production"] or quant_mo)
        # Uma etapa recebe no máximo as peças aprovadas nas etapas que a abastecem.
        for anterior in wo["blocked_by_workorder_ids"]:
            if roteiro[anterior]["state"] == "done":
                quant = min(quant, int(roteiro[anterior]["qty_produced"]))
        if quant > 0:
            prontas.append({"wo_id": wo_id, "maquina_cod": maquina_cod, "quant": quant})
    return prontas


def despachar_mo_para_mysql(mo: dict[str, Any]) -> None:
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT IGNORE INTO mo (id, prod_cod, mp_cod, quant, due_date, status) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (mo["mo_id"], mo["prod_cod"], mo["mp_cod"], mo["quant"], mo["due_date"], mo["status"]),
        )
        for wo in mo["wos"]:
            cur.execute(
                "INSERT IGNORE INTO wo (id, mo_id, maquina_cod, quant, prod_cod, mp_cod, wo_status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (wo["wo_id"], mo["mo_id"], wo["maquina_cod"], wo["quant"],
                 mo["prod_cod"], mo["mp_cod"], 0),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def buscar_mos_despachadas() -> dict[int, dict[str, Any]]:
    with get_db_connection() as conn, conn.cursor(dictionary=True) as cur:
        cur.execute("SELECT id AS mo_id, prod_cod, mp_cod, quant, due_date, status FROM mo")
        return {mo["mo_id"]: mo for mo in cur.fetchall()}


def despachar_wos_liberadas() -> list[str]:
    locais = buscar_mos_despachadas()
    if not locais:
        return []
    ids = list(locais)
    mapa_maquinas = None
    erros = []
    for indice in range(0, len(ids), 100):
        mos = call_json2(
            "mrp.production", "search_read",
            domain=[["id", "in", ids[indice:indice + 100]], ["state", "in", list(MO_ATIVAS)]],
            fields=["id", "workorder_ids"],
        )
        for mo in mos:
            mo_id = mo["id"]
            try:
                roteiro = ler_roteiro(mo["workorder_ids"])
                if not any(wo["state"] == "ready" for wo in roteiro.values()):
                    continue
                if mapa_maquinas is None:
                    mapa_maquinas = obter_mapa_maquinas()
                local = locais[mo_id]
                prontas = wos_para_despacho(roteiro, mapa_maquinas, local["quant"])
                if prontas:
                    despachar_mo_para_mysql({**local, "wos": prontas})
            except Exception as exc:
                erros.append(f"Falha no despacho da MO {mo_id}: {exc}")
    return erros


def registrar_refugo_odoo(mo: dict[str, Any], wo_id: int, quantidade: int) -> None:
    """Só valida o refugo após a entrada da produção bruta no estoque."""
    if quantidade <= 0:
        return

    produto = id_relacional(mo["product_id"])
    uom = id_relacional(mo["product_uom_id"])
    empresa = id_relacional(mo["company_id"])
    origem = id_relacional(mo["location_dest_id"])
    if not all((produto, uom, empresa, origem)):
        raise IntegrationError(f"MO {mo['id']}: faltam dados de estoque para registrar o refugo.")

    dominio = [
        ["production_id", "=", mo["id"]], ["workorder_id", "=", wo_id],
        ["product_id", "=", produto],
    ]
    refugos = call_json2(
        "stock.scrap", "search_read", domain=dominio,
        fields=["id", "state", "scrap_qty"], limit=2,
    )
    if len(refugos) > 1:
        raise IntegrationError(f"WO {wo_id}: há múltiplos refugos no Odoo. Concilie antes de continuar.")
    if refugos:
        refugo = refugos[0]
        if refugo["scrap_qty"] != quantidade:
            raise IntegrationError(f"WO {wo_id}: o refugo existente tem quantidade diferente da fábrica.")
        if refugo["state"] == "done":
            return
        if refugo["state"] != "draft":
            raise IntegrationError(f"WO {wo_id}: o refugo existente não está em estado válido para baixa.")
        scrap_id = refugo["id"]
    else:
        resultado = call_json2(
            "stock.scrap", "create",
            vals_list=[{
                "production_id": mo["id"], "workorder_id": wo_id,
                "product_id": produto, "product_uom_id": uom,
                "company_id": empresa, "location_id": origem,
                "scrap_qty": float(quantidade),
            }],
        )
        scrap_id = id_relacional(resultado)
        if scrap_id is None:
            raise IntegrationError(f"WO {wo_id}: Odoo não confirmou o ID do refugo.")

    acao = call_json2("stock.scrap", "action_validate", ids=[scrap_id])
    if ler_registro("stock.scrap", scrap_id, ["state"])["state"] != "done":
        assistente = acao.get("res_model") if isinstance(acao, dict) else None
        raise IntegrationError(
            f"Refugo #{scrap_id} exige confirmação no Odoo"
            + (f" ({assistente})." if assistente else ".")
        )


def ler_snapshot() -> list[dict[str, Any]]:
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("""SELECT w.id AS wo_id, w.mo_id, w.maquina_cod, w.quant, w.prod_cod,
                              w.mp_cod, w.wo_status, m.status AS mo_status
                       FROM wo w LEFT JOIN mo m ON m.id = w.mo_id ORDER BY w.id DESC""")
        ordens = cur.fetchall()
        for wo in ordens:
            cur.execute("SELECT status, COUNT(*) AS qtd FROM part WHERE wo_id = %s GROUP BY status",
                        (wo["wo_id"],))
            counts = {row["status"]: row["qtd"] for row in cur.fetchall()}
            wo["aprovadas"] = counts.get(1, 0)
            wo["refugos"] = counts.get(0, 0)
        return ordens
    finally:
        conn.close()


def atualizar_wo_status(wo_id: int, anterior: int, atual: int) -> None:
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE wo SET wo_status = %s WHERE id = %s AND wo_status = %s",
            (atual, wo_id, anterior),
        )
        conn.commit()


def enviar_quantidade_wo(wo: dict[str, Any], remota: dict[str, Any]) -> bool:
    quantidade = wo["aprovadas"]
    if remota["qty_produced"] == quantidade:
        return False
    wo_id = wo["wo_id"]
    call_json2("mrp.workorder", "write", ids=[wo_id], vals={"qty_produced": quantidade})
    if ler_registro("mrp.workorder", wo_id, ["qty_produced"])["qty_produced"] != quantidade:
        raise IntegrationError(f"WO {wo_id}: Odoo não confirmou a quantidade aprovada.")
    return True


def finalizar_mo(mo, roteiro, ordens_locais):
    """Concilia a produção bruta da MO com as baixas por refugo."""
    mo_id = mo["id"]
    concluidas = {wo_id: wo for wo_id, wo in roteiro.items() if wo["state"] == "done"}
    faltam = concluidas.keys() - ordens_locais.keys()
    if faltam:
        raise IntegrationError(f"MO {mo_id}: faltam os registros de produção das WOs {sorted(faltam)}.")
    for wo_id, remota in concluidas.items():
        local = ordens_locais[wo_id]
        if local["wo_status"] not in (3, 4) or local["aprovadas"] != remota["qty_produced"]:
            raise IntegrationError(f"MO {mo_id}: a quantidade da WO {wo_id} ainda não foi conciliada.")
    predecessoras = {p for wo in concluidas.values() for p in wo["blocked_by_workorder_ids"]}
    etapas_finais = concluidas.keys() - predecessoras
    if len(etapas_finais) != 1:
        raise IntegrationError(f"MO {mo_id}: é necessário um único ponto de saída de peças para fechar.")
    aprovadas = ordens_locais[next(iter(etapas_finais))]["aprovadas"]
    refugos = {wo_id: ordens_locais[wo_id]["refugos"] for wo_id in concluidas}
    bruto = aprovadas + sum(refugos.values())
    if not 0 < bruto <= mo["product_qty"]:
        raise IntegrationError(f"MO {mo_id}: a produção reconciliada ({bruto}) está fora do planejado.")
    if any(refugos.values()):
        # Versões antigas podiam criar refugo vinculado só à MO. Não somar uma segunda baixa.
        legado = call_json2(
            "stock.scrap", "search_read",
            domain=[
                ["production_id", "=", mo_id], ["workorder_id", "=", False],
                ["product_id", "=", id_relacional(mo["product_id"])],
            ],
            fields=["id"], limit=1,
        )
        if legado:
            raise IntegrationError(
                f"MO {mo_id}: concilie o refugo #{legado[0]['id']} existente sem WO antes de continuar."
            )

    if mo["state"] != "done":
        # Entra o total fabricado; o refugo é baixado uma única vez, depois da entrada.
        if mo["qty_producing"] != bruto:
            call_json2("mrp.production", "write", ids=[mo_id], vals={"qty_producing": bruto})
            if ler_registro("mrp.production", mo_id, ["qty_producing"])["qty_producing"] != bruto:
                raise IntegrationError(f"MO {mo_id}: Odoo não confirmou a quantidade a produzir.")
        acao = call_json2(
            "mrp.production", "button_mark_done", ids=[mo_id], context={"skip_backorder": True}
        )
        mo = ler_registro("mrp.production", mo_id, CAMPOS_MO)
        if mo["state"] != "done":
            assistente = acao.get("res_model") if isinstance(acao, dict) else None
            raise IntegrationError(
                f"MO {mo_id}: fechamento não confirmado no Odoo"
                + (f"; resolva o assistente {assistente}." if assistente else ".")
            )
    if mo["qty_produced"] != bruto:
        raise IntegrationError(f"MO {mo_id}: produção bruta no Odoo difere de {bruto}; concilie antes da baixa.")
    for wo_id, quantidade in refugos.items():
        registrar_refugo_odoo(mo, wo_id, quantidade)
    return aprovadas


def processar_status(wo: dict[str, Any], ordens_locais: dict[int, dict[str, Any]]) -> str | None:
    """Espelha as quantidades e só confirma transições observadas no Odoo."""
    status = wo["wo_status"]
    if status not in (1, 2, 3):
        return None

    wo_id, mo_id = wo["wo_id"], wo["mo_id"]
    mo = ler_registro("mrp.production", mo_id, CAMPOS_MO)
    roteiro = ler_roteiro(mo["workorder_ids"])
    if wo_id not in roteiro or mo["state"] not in (*MO_ATIVAS, "done"):
        raise IntegrationError(f"WO {wo_id}: não pertence a uma MO ativa ou em reconciliação.")
    remota = roteiro[wo_id]
    if status == 1:
        if mo["state"] == "done" or not dependencias_concluidas(remota, roteiro):
            raise IntegrationError(f"WO {wo_id}: início bloqueado pelo roteiro da MO {mo_id}.")
        if remota["state"] != "progress":
            if remota["state"] != "ready":
                raise IntegrationError(f"WO {wo_id}: aguarde a conclusão das etapas anteriores no Odoo.")
            call_json2("mrp.workorder", "button_start", ids=[wo_id])
            if ler_registro("mrp.workorder", wo_id, ["state"])["state"] != "progress":
                raise IntegrationError(f"WO {wo_id}: início não confirmado pelo Odoo.")
        atualizar_wo_status(wo_id, 1, 2)
        return f"WO {wo_id} iniciada no Odoo."

    if wo["aprovadas"] < 0 or wo["refugos"] < 0 or wo["aprovadas"] + wo["refugos"] > wo["quant"]:
        raise IntegrationError(f"WO {wo_id}: as contagens de peças estão fora da quantidade despachada.")
    if status == 2:
        if remota["state"] != "progress" or not dependencias_concluidas(remota, roteiro):
            raise IntegrationError(f"WO {wo_id}: está em produção na fábrica, mas o roteiro no Odoo não permite avançar.")
        if enviar_quantidade_wo(wo, remota):
            return f"WO {wo_id}: {wo['aprovadas']} aprovadas sincronizadas em andamento."
        return None

    if any(etapa["state"] == "cancel" for etapa in roteiro.values()):
        raise IntegrationError(f"MO {mo_id}: roteiro com etapa cancelada; revise o encerramento no Odoo.")
    if remota["state"] != "done":
        if (mo["state"] == "done" or remota["state"] != "progress"
                or not dependencias_concluidas(remota, roteiro)):
            raise IntegrationError(f"WO {wo_id}: o Odoo não confirma que a operação pode ser finalizada.")
        total = wo["aprovadas"] + wo["refugos"]
        if total <= 0:
            raise IntegrationError(f"WO {wo_id}: aguardando o registro das peças da fábrica.")
        if wo["aprovadas"] == 0:
            # button_finish pode assumir a quantidade planejada se qty_produced for zero.
            raise IntegrationError(f"WO {wo_id}: nenhuma peça aprovada; concilie a perda total no Odoo.")
        # A quantidade em processamento orienta os componentes consumidos nesta etapa.
        call_json2("mrp.workorder", "write", ids=[wo_id], vals={"qty_producing": total})
        enviar_quantidade_wo(wo, remota)
        call_json2("mrp.workorder", "button_finish", ids=[wo_id])
        roteiro = ler_roteiro(mo["workorder_ids"])
        remota = roteiro[wo_id]
        if remota["state"] != "done":
            raise IntegrationError(f"WO {wo_id}: finalização não confirmada pelo Odoo.")
    if remota["qty_produced"] != wo["aprovadas"]:
        raise IntegrationError(f"WO {wo_id}: a quantidade encerrada no Odoo difere da fábrica.")

    if any(etapa["state"] not in WO_TERMINAIS for etapa in roteiro.values()):
        atualizar_wo_status(wo_id, 3, 4)
        return f"WO {wo_id} finalizada; MO {mo_id} segue aberta para as próximas etapas."

    # Finalizar a WO pode mudar a quantidade da MO via o campo inverso.
    mo = ler_registro("mrp.production", mo_id, CAMPOS_MO)
    if set(mo["workorder_ids"]) != set(roteiro) or any(
        etapa["state"] != "done" for etapa in roteiro.values()
    ):
        raise IntegrationError(f"MO {mo_id}: roteiro mudou durante o fechamento; sincronize novamente.")
    aprovadas = finalizar_mo(mo, roteiro, ordens_locais)
    atualizar_wo_status(wo_id, 3, 4)
    return f"MO {mo_id} concluída no Odoo: {aprovadas} aprovadas, refugos conciliados."


class ProductionApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Gestão de Produção · Smarters")
        self.geometry("1120x680")
        self.minsize(850, 500)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self.sync_lock = threading.Lock()
        self.busy = False
        self.last_snapshot: list[dict[str, Any]] = []
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._drain_events)
        self.after(500, self._start_monitor)

    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Header.TLabel", font=("TkDefaultFont", 16, "bold"))
        style.configure("Sub.TLabel", foreground="#52606d")
        style.configure("Treeview", rowheight=27)
        root = ttk.Frame(self, padding=16)
        root.pack(fill="both", expand=True)
        top = ttk.Frame(root)
        top.pack(fill="x", pady=(0, 12))
        titles = ttk.Frame(top)
        titles.pack(side="left", fill="x", expand=True)
        ttk.Label(titles, text="Painel de Produção", style="Header.TLabel").pack(anchor="w")
        ttk.Label(titles, text=f"Odoo ↔ MySQL  ·  Atualização a cada {POLL_SECONDS}s",
                  style="Sub.TLabel").pack(anchor="w", pady=(3, 0))
        self.sync_button = ttk.Button(top, text="Buscar ordens no Odoo", command=self._sync_orders)
        self.sync_button.pack(side="right", padx=(8, 0))
        ttk.Button(top, text="Atualizar agora", command=self._request_refresh).pack(side="right")

        columns = ("wo", "mo", "machine", "product", "qty", "status", "approved", "scrap")
        self.tree = ttk.Treeview(root, columns=columns, show="headings", selectmode="browse")
        headings = {"wo": "Ordem (WO)", "mo": "Produção (MO)", "machine": "Máquina",
                    "product": "Produto", "qty": "Quantidade", "status": "Status",
                    "approved": "Aprovadas", "scrap": "Refugos"}
        widths = {"wo": 120, "mo": 125, "machine": 120, "product": 120,
                  "qty": 100, "status": 190, "approved": 100, "scrap": 90}
        for col in columns:
            self.tree.heading(col, text=headings[col])
            self.tree.column(col, width=widths[col], anchor="center")
        scroll = ttk.Scrollbar(root, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.tag_configure("error", foreground="#b42318")
        footer = ttk.Frame(self)
        footer.pack(fill="x", side="bottom")
        self.status_var = tk.StringVar(value="Conectando às fontes de dados…")
        ttk.Label(footer, textvariable=self.status_var, padding=(16, 8)).pack(side="left")
        self.clock_var = tk.StringVar(value="")
        ttk.Label(footer, textvariable=self.clock_var, padding=(16, 8)).pack(side="right")

    def _run_worker(self, label: str, func) -> None:
        if self.busy:
            return
        self.busy = True
        self.status_var.set(label)
        def run():
            try:
                value = func()
                self.events.put(("success", (label, value)))
            except Exception as exc:
                self.events.put(("error", (label, str(exc))))
        threading.Thread(target=run, daemon=True).start()

    def _start_monitor(self) -> None:
        def monitor() -> None:
            while not self.stop_event.is_set():
                try:
                    with self.sync_lock:
                        rows = ler_snapshot()
                        messages = []
                        por_mo = {}
                        for wo in rows:
                            por_mo.setdefault(wo["mo_id"], {})[wo["wo_id"]] = wo
                        for wo in rows:
                            try:
                                message = processar_status(wo, por_mo[wo["mo_id"]])
                                if message:
                                    messages.append(message)
                            except Exception as exc:
                                messages.append(f"Falha na WO {wo['wo_id']}: {exc}")
                        try:
                            messages.extend(despachar_wos_liberadas())
                        except Exception as exc:
                            messages.append(f"Falha ao consultar as próximas WOs: {exc}")
                        rows = ler_snapshot()
                    self.events.put(("snapshot", (rows, messages)))
                except Exception as exc:
                    self.events.put(("monitor_error", str(exc)))
                self.stop_event.wait(POLL_SECONDS)
        threading.Thread(target=monitor, daemon=True).start()

    def _sync_orders(self) -> None:
        def sync():
            with self.sync_lock:
                mos = buscar_mos_confirmadas()
                for mo in mos:
                    despachar_mo_para_mysql(mo)
            return len(mos)
        self._run_worker("Buscando e sincronizando ordens…", sync)

    def _request_refresh(self) -> None:
        self._run_worker("Atualizando painel…", ler_snapshot)

    def _drain_events(self) -> None:
        try:
            while True:
                event, data = self.events.get_nowait()
                if event == "snapshot":
                    rows, messages = data
                    self._render(rows)
                    if messages:
                        self.status_var.set(" · ".join(messages[-2:]))
                    else:
                        self.status_var.set(f"Monitoramento ativo · {len(rows)} ordens · ciclo de {POLL_SECONDS}s")
                    self.clock_var.set(f"Atualizado {datetime.now().strftime('%H:%M:%S')}")
                elif event == "success":
                    label, value = data
                    self.busy = False
                    if isinstance(value, list):
                        self._render(value)
                        self.status_var.set(f"Painel atualizado · {len(value)} ordens")
                    else:
                        self.status_var.set(f"{value} ordens consultadas e sincronizadas no MySQL.")
                    self.clock_var.set(f"Atualizado {datetime.now().strftime('%H:%M:%S')}")
                elif event == "monitor_error":
                    self.status_var.set(f"Monitoramento: {data}")
                elif event == "error":
                    label, detail = data
                    self.busy = False
                    self.status_var.set(f"{label}: {detail}")
        except queue.Empty:
            pass
        self.after(150, self._drain_events)

    def _render(self, rows: list[dict[str, Any]]) -> None:
        self.last_snapshot = rows
        selected = self.tree.selection()
        for item in self.tree.get_children():
            self.tree.delete(item)
        descriptions = {0: "Aguardando", 1: "Início solicitado", 2: "Em produção",
                        3: "Finalização solicitada", 4: "Finalizada"}
        for wo in rows:
            self.tree.insert("", "end", iid=str(wo["wo_id"]), values=(
                wo["wo_id"], wo["mo_id"], wo.get("maquina_cod") or "—",
                wo.get("prod_cod") or "—", wo.get("quant") or 0,
                descriptions.get(wo.get("wo_status"), str(wo.get("wo_status"))),
                wo.get("aprovadas", 0), wo.get("refugos", 0),
            ))
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])

    def _on_close(self) -> None:
        self.stop_event.set()
        self.destroy()


def main() -> None:
    app = ProductionApp()
    app.mainloop()


if __name__ == "__main__":
    main()