"""Diagnóstico somente leitura do esquema e dos dados do simulador."""

from monitoramento import ler_hora_mysql


COLUNAS = {
    "fabrica": "cod nome",
    "area": "cod nome fabrica_cod",
    "maquina": "cod nome area_cod",
    "mo": "id prod_cod mp_cod quant due_date status",
    "wo": "id mo_id maquina_cod prod_cod mp_cod quant wo_status start_time end_time",
    "part": "barcode wo_id timestamp status",
    "log": "id timestamp descricao maquina_cod log_type_id",
    "log_type": "id type",
    "process_data": (
        "id timestamp maquina_cod cod_alarme x_temp x_torque x_corrente y_temp "
        "y_torque y_corrente z_temp z_torque z_corrente sp_temp sp_torque sp_corrente pressao vibr"
    ),
}
RELACOES = (
    ("area", "fabrica_cod", "fabrica", "cod"),
    ("maquina", "area_cod", "area", "cod"),
    ("wo", "mo_id", "mo", "id"),
    ("wo", "maquina_cod", "maquina", "cod"),
    ("part", "wo_id", "wo", "id"),
    ("process_data", "maquina_cod", "maquina", "cod"),
    ("log", "maquina_cod", "maquina", "cod"),
    ("log", "log_type_id", "log_type", "id"),
)
TEMPOS = {"process_data": "timestamp", "log": "timestamp", "wo": "start_time", "part": "timestamp"}


def resumo(cur, tabela, coluna, onde="", params=(), extras=""):
    # Os nomes das tabelas, colunas e expressões vêm das chamadas fixas deste módulo.
    cur.execute(f"""
        SELECT COUNT(*) AS qtd, MIN(`{coluna}`) AS primeiro, MAX(`{coluna}`) AS ultimo {extras}
        FROM `{tabela}` {onde}
    """, params)
    return cur.fetchone()


def imprimir_resumo(nome, linha, extra=""):
    print(f"  {nome}: {linha['qtd']} · de {linha['primeiro'] or '—'} a {linha['ultimo'] or '—'}{extra}")


def diagnosticar_mo(cur, agora, mo_id):
    cur.execute("SELECT id FROM mo WHERE id = %s", (mo_id,))
    if not cur.fetchone():
        print(f"MO {mo_id} ainda não encontrada no MySQL.")
        return False
    cur.execute("""
        SELECT id, maquina_cod, wo_status, start_time, end_time FROM wo
        WHERE mo_id = %s ORDER BY start_time, id
    """, (mo_id,))
    wos = cur.fetchall()
    if not wos:
        print(f"MO {mo_id} existe, mas ainda não tem WOs no MySQL.")
        return False
    for wo in wos:
        inicio, fim = wo["start_time"], wo["end_time"]
        print(f"\nMO {mo_id} | WO {wo['id']} | {wo['maquina_cod']} | status {wo['wo_status']}")
        print(f"  WO: início {inicio or '—'} | fim {fim or '—'}")
        pecas = resumo(
            cur, "part", "timestamp", "WHERE wo_id = %s", (wo["id"],),
            ", COUNT(CASE WHEN status = 1 THEN 1 END) AS aprovadas"
            ", COUNT(CASE WHEN status = 0 THEN 1 END) AS refugos",
        )
        outros = pecas["qtd"] - pecas["aprovadas"] - pecas["refugos"]
        imprimir_resumo("part vinculadas à WO", pecas, f" · {pecas['aprovadas']} aprovadas, {pecas['refugos']} refugos, {outros} outros")
        if not fim and wo["wo_status"] == 2:
            fim = agora
        if not (inicio and fim and inicio <= fim and inicio <= agora and wo["maquina_cod"]):
            print("  Sem intervalo válido para comparar telemetria e eventos.")
            continue
        fim = min(fim, agora)
        onde = "WHERE maquina_cod = %s AND `timestamp` >= %s AND `timestamp` <= %s"
        params = (wo["maquina_cod"], inicio, fim)
        telemetria = resumo(
            cur, "process_data", "timestamp", onde, params,
            ", COUNT(CASE WHEN cod_alarme <> 0 THEN 1 END) AS em_alarme",
        )
        imprimir_resumo("process_data na máquina e intervalo", telemetria,
                         f" · {telemetria['em_alarme']} leituras com alarme")
        imprimir_resumo("log na máquina e intervalo", resumo(cur, "log", "timestamp", onde, params))
        if (pecas["primeiro"] and pecas["primeiro"] < inicio) or (pecas["ultimo"] and pecas["ultimo"] > fim):
            print("  Atenção: há registro de peça fora do intervalo observado da WO.")
    print("\nContagens de log e telemetria acima são por máquina e intervalo; não comprovam vínculo com a WO.")
    return True


def executar_diagnostico(conectar, mo_id=None):
    with conectar() as conn, conn.cursor(dictionary=True) as cur:
        agora = ler_hora_mysql(cur)
        cur.execute("SELECT DATABASE() AS nome")
        print(f"Banco: {cur.fetchone()['nome']} | horário do MySQL: {agora}")
        incluidas = {}
        for tabela, esperadas in COLUNAS.items():
            try:
                cur.execute(f"SHOW CREATE TABLE `{tabela}`")
            except Exception as exc:
                if getattr(exc, "errno", None) != 1146:
                    raise
                print(f"\nTabela ausente: {tabela}")
                continue
            ddl = cur.fetchone()
            print(f"\n{ddl.get('Create Table') or ddl.get('Create View')};")
            cur.execute("""
                SELECT COLUMN_NAME AS coluna FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
            """, (tabela,))
            colunas = {linha["coluna"] for linha in cur.fetchall()}
            faltantes = set(esperadas.split()) - colunas
            incluidas[tabela] = colunas
            if faltantes:
                print(f"  Colunas ausentes: {', '.join(sorted(faltantes))}")

        cur.execute("""
            SELECT TABLE_NAME AS tabela, COLUMN_NAME AS coluna,
                   REFERENCED_TABLE_NAME AS destino, REFERENCED_COLUMN_NAME AS chave
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_SCHEMA = DATABASE()
        """)
        chaves = {(r["tabela"], r["coluna"], r["destino"], r["chave"]) for r in cur.fetchall()}
        print("\nRelacionamentos esperados:")
        for tabela, coluna, destino, chave in RELACOES:
            estado = "OK" if (tabela, coluna, destino, chave) in chaves else "FK não encontrada"
            print(f"  {tabela}.{coluna} -> {destino}.{chave}: {estado}")

        print("\nCobertura dos registros do simulador (histórico acumulado):")
        for tabela, coluna in TEMPOS.items():
            if coluna in incluidas.get(tabela, ()):
                imprimir_resumo(tabela, resumo(cur, tabela, coluna))
            else:
                print(f"  {tabela}: não conferida (tabela ou coluna ausente)")
        esquema_ok = all(set(c.split()) <= incluidas.get(t, set()) for t, c in COLUNAS.items())
        esquema_ok = esquema_ok and all(chave in chaves for chave in RELACOES)
        print(f"\nEsquema: {'OK' if esquema_ok else 'requer conferência'}")
        if mo_id is not None:
            consulta = {
                "mo": {"id"}, "wo": {"id", "mo_id", "maquina_cod", "wo_status", "start_time", "end_time"},
                "part": {"wo_id", "status", "timestamp"}, "log": {"maquina_cod", "timestamp"},
                "process_data": {"maquina_cod", "timestamp", "cod_alarme"},
            }
            if not all(colunas <= incluidas.get(tabela, set()) for tabela, colunas in consulta.items()):
                print(f"MO {mo_id}: a comparação requer as tabelas e colunas indicadas acima.")
                return 1
            if not diagnosticar_mo(cur, agora, mo_id):
                return 1
    return 0 if esquema_ok else 1
