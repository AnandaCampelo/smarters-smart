"""Painel de integração de produção Odoo ↔ MySQL.

Dependências: requests, mysql-connector-python, python-dotenv.
Configure as variáveis no arquivo .env (veja a mensagem inicial da aplicação).
"""
from __future__ import annotations

import os
import queue
import re
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk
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
        detail = getattr(getattr(exc, "response", None), "text", "")
        raise IntegrationError(f"Falha na API do Odoo ({model}.{method}): {detail or exc}") from exc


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
        prod_cod = extrair_codigo(mo["product_id"][1]) if mo.get("product_id") else "DESC"
        quant = int(mo.get("product_qty") or 0)
        raw_ids = mo.get("move_raw_ids") or []
        mp_cod = None
        if raw_ids:
            moves = call_json2("stock.move", "search_read",
                               domain=[["id", "in", raw_ids]], fields=["id", "product_id"])
            if moves and moves[0].get("product_id"):
                mp_cod = extrair_codigo(moves[0]["product_id"][1])
        wos = []
        if mo.get("workorder_ids"):
            records = call_json2(
                "mrp.workorder", "search_read",
                domain=[["id", "in", mo["workorder_ids"]]],
                fields=["id", "name", "workcenter_id", "state", "qty_production"],
            )
            for wo in records:
                wc = wo.get("workcenter_id")
                wos.append({
                    "wo_id": wo["id"], "name": wo.get("name", ""),
                    "state": wo.get("state", ""),
                    "maquina_cod": mapa_maquinas.get(wc[0]) if wc else None,
                    "quant": int(wo.get("qty_production") or quant),
                    "prod_cod": prod_cod, "mp_cod": mp_cod,
                })
        start = mo.get("date_start") or ""
        resultado.append({
            "mo_id": mo["id"], "name": mo.get("name", ""),
            "prod_cod": prod_cod, "mp_cod": mp_cod, "quant": quant,
            "due_date": start.split(" ")[0] if start else None,
            "status": 0, "wos": wos,
        })
    return resultado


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
            if not wo["maquina_cod"]:
                continue
                
            # Adicionado: Ignora WOs que ainda não estão prontas para iniciar (ex: Teste à espera da Montagem)
            if wo.get("state") != "ready":
                continue
                
            cur.execute(
                "INSERT IGNORE INTO wo (id, mo_id, maquina_cod, quant, prod_cod, mp_cod, wo_status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (wo["wo_id"], mo["mo_id"], wo["maquina_cod"], wo["quant"],
                 wo["prod_cod"], mo["mp_cod"], 0),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def registrar_refugo_odoo(mo_id: int, qtd_refugo: int) -> None:
    if qtd_refugo <= 0:
        return
        
    # Adicionado: product_uom_id no fields da pesquisa
    mo = call_json2("mrp.production", "search_read",
                    domain=[["id", "=", mo_id]], fields=["product_id", "product_uom_id"])
    if not mo:
        raise IntegrationError(f"MO {mo_id} não encontrada no Odoo para registrar refugo.")
        
    product = mo[0].get("product_id")
    uom = mo[0].get("product_uom_id") # Captura da unidade de medida
    
    if not product:
        raise IntegrationError(f"MO {mo_id} não possui produto associado.")
    if not uom:
        raise IntegrationError(f"MO {mo_id} não possui unidade de medida associada.")
        
    # Adicionado: product_uom_id nos argumentos de criação
    result = call_json2(
        "stock.scrap",
        "create",
        vals_list=[{
            "production_id": mo_id,
            "product_id": product[0],
            "product_uom_id": uom[0],
            "scrap_qty": float(qtd_refugo),
        }],
    )
    
    scrap_id = result[0] if isinstance(result, list) else result
    call_json2("stock.scrap", "action_validate", ids=[scrap_id])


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


def atualizar_wo_status(wo_id: int, status: int) -> None:
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE wo SET wo_status = %s WHERE id = %s", (status, wo_id))
        conn.commit()
    finally:
        conn.close()


def processar_status(wo: dict[str, Any]) -> str | None:
    """Propaga os estados 1/3 do chão de fábrica para o Odoo, com retry no próximo ciclo."""
    status = wo["wo_status"]
    if status == 1:
        call_json2("mrp.workorder", "button_start", ids=[wo["wo_id"]])
        atualizar_wo_status(wo["wo_id"], 2)
        return f"WO {wo['wo_id']} iniciada no Odoo."
    
    if status == 3:
        # 1. Registra a sucata
        if wo["refugos"]:
            registrar_refugo_odoo(wo["mo_id"], wo["refugos"])
            
        # 2. Informa à máquina a quantidade exata de peças boas produzidas
        call_json2("mrp.workorder", "write", ids=[wo["wo_id"]], vals={"qty_producing": wo["aprovadas"]})
        
        # 3. Finaliza a etapa na máquina
        call_json2("mrp.workorder", "button_finish", ids=[wo["wo_id"]])
        
        # 4. Verifica se a MO inteira pode ser fechada
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM wo WHERE mo_id = %s AND id <> %s AND wo_status <> 4",
                        (wo["mo_id"], wo["wo_id"]))
            outras_pendentes = cur.fetchone()[0]
        finally:
            conn.close()
            
        if not outras_pendentes:
            # 5. Finaliza a MO pulando a janela de Backorder (skip_backorder = True)
            call_json2(
                "mrp.production", 
                "button_mark_done", 
                ids=[wo["mo_id"]], 
                context={"skip_backorder": True}
            )
            
        atualizar_wo_status(wo["wo_id"], 4)
        return f"WO {wo['wo_id']} finalizada; qualidade sincronizada."
        
    return None


class ProductionApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Gestão de Produção · Smarters")
        self.geometry("1120x680")
        self.minsize(850, 500)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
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
                    rows = ler_snapshot()
                    messages = []
                    for wo in rows:
                        try:
                            message = processar_status(wo)
                            if message:
                                messages.append(message)
                        except Exception as exc:
                            messages.append(f"Falha na WO {wo['wo_id']}: {exc}")
                    # Reconsulta para mostrar os status já propagados neste ciclo.
                    rows = ler_snapshot()
                    self.events.put(("snapshot", (rows, messages)))
                except Exception as exc:
                    self.events.put(("error", ("Monitoramento", str(exc))))
                self.stop_event.wait(POLL_SECONDS)
        threading.Thread(target=monitor, daemon=True).start()

    def _sync_orders(self) -> None:
        def sync():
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
