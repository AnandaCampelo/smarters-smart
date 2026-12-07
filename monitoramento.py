"""Leituras operacionais da fábrica, independentes do Odoo e dos modelos."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta


LIMITE_EVENTOS = 300


@dataclass(frozen=True)
class FiltroEventos:
    maquina: str | None = None
    horas: int = 24
    inicio: datetime | None = None
    fim: datetime | None = None

    @classmethod
    def personalizado(cls, maquina, inicio, fim):
        try:
            de = datetime.fromisoformat(inicio.strip())
            ate = datetime.fromisoformat(fim.strip())
            if len(fim.strip()) == 10 and date.fromisoformat(fim.strip()) == ate.date():
                ate = datetime.combine(ate.date() + timedelta(days=1), time.min)
            if any(t.tzinfo is not None or t.year < 1000 for t in (de, ate)):
                raise ValueError
        except (ValueError, OverflowError) as exc:
            raise ValueError("Use AAAA-MM-DD ou AAAA-MM-DD HH:MM[:SS], no horário do banco.") from exc
        if de >= ate:
            raise ValueError("O início precisa ser anterior ao fim do período.")
        return cls(maquina=maquina, inicio=de, fim=ate)

    def intervalo(self, agora):
        return (self.inicio, self.fim) if self.inicio is not None else (
            agora - timedelta(hours=self.horas), agora,
        )


def ler_hora_mysql(cur):
    cur.execute("SELECT NOW(6) AS agora")
    return cur.fetchone()["agora"]


def ler_maquinas_e_wos(cur, agora):
    """Último registro por máquina e contagem por WO, inclusive sem telemetria."""
    cur.execute("""
        SELECT m.cod AS maquina_cod, p.`timestamp` AS leitura, p.cod_alarme
        FROM maquina AS m
        LEFT JOIN process_data AS p ON p.id = (
            SELECT h.id FROM process_data AS h
            WHERE h.maquina_cod = m.cod AND h.`timestamp` <= %s
            ORDER BY h.`timestamp` DESC, h.id DESC LIMIT 1
        )
        ORDER BY m.cod
    """, (agora,))
    maquinas = cur.fetchall()
    cur.execute("""
        SELECT w.id AS wo_id, w.mo_id, w.maquina_cod,
               COUNT(p.wo_id) AS pecas,
               COUNT(CASE WHEN p.status = 0 THEN 1 END) AS refugos,
               COUNT(CASE WHEN p.status IN (0, 1) THEN 1 END) AS classificadas
        FROM wo AS w
        LEFT JOIN part AS p ON p.wo_id = w.id
        WHERE w.wo_status = 2
        GROUP BY w.id, w.mo_id, w.maquina_cod
        ORDER BY w.maquina_cod, w.id
    """)
    return maquinas, cur.fetchall()


def estado_observado(maquina, agora, validade):
    leitura = maquina["leitura"]
    if leitura is None or not 0 <= (agora - leitura).total_seconds() <= validade:
        return "Sem leitura recente", "sem_leitura"
    codigo = maquina["cod_alarme"]
    if codigo is None:
        return "Estado desconhecido", "sem_leitura"
    if codigo != 0:
        return f"Em alarme ({codigo})", "alarme"
    return "Normal", ""


def refugo_observado(wo):
    if not wo["pecas"]:
        return "Sem peças registradas"
    if not wo["classificadas"]:
        return "Sem peças classificadas"
    contagem = str(wo["refugos"])
    return contagem if wo["classificadas"] == wo["pecas"] else f"{contagem} (parcial)"


def ler_eventos(cur, agora, filtro):
    """Histórico gravado pelo simulador, com associação conservadora à WO.

    Um intervalo encerrado inclui início e fim. Se duas ordens se tocam
    no horário registrado, a associação é ambígua. Sem fim registrado,
    só uma WO em produção (2) pode ser candidata.
    """
    inicio, fim = filtro.intervalo(agora)
    clausula_maquina, params = "", [inicio, fim, agora]
    if filtro.maquina is not None:
        clausula_maquina = "AND l.maquina_cod = %s"
        params.append(filtro.maquina)
    params.append(LIMITE_EVENTOS + 1)
    cur.execute(f"""
        SELECT e.id, e.`timestamp`, e.maquina_cod, e.descricao, e.log_type_id,
               t.`type` AS tipo,
               CASE WHEN COUNT(w.id) = 1 THEN MAX(w.id) END AS wo_id,
               CASE WHEN COUNT(w.id) = 1 THEN MAX(w.mo_id) END AS mo_id,
               COUNT(w.id) AS candidatas
        FROM (
            SELECT l.id, l.`timestamp`, l.maquina_cod, l.descricao, l.log_type_id
            FROM `log` AS l
            WHERE l.`timestamp` >= %s AND l.`timestamp` < %s AND l.`timestamp` <= %s
            {clausula_maquina}
            ORDER BY l.`timestamp` DESC, l.id DESC LIMIT %s
        ) AS e
        LEFT JOIN log_type AS t ON t.id = e.log_type_id
        LEFT JOIN wo AS w ON w.maquina_cod = e.maquina_cod
            AND w.start_time >= '1000-01-01' AND w.start_time <= e.`timestamp`
            AND ((w.end_time >= w.start_time AND e.`timestamp` <= w.end_time)
                 OR (w.wo_status = 2 AND (w.end_time IS NULL OR w.end_time < '1000-01-01')))
        GROUP BY e.id, e.`timestamp`, e.maquina_cod, e.descricao, e.log_type_id, t.`type`
        ORDER BY e.`timestamp` DESC, e.id DESC
    """, tuple(params))
    linhas = cur.fetchall()
    return linhas[:LIMITE_EVENTOS], len(linhas) > LIMITE_EVENTOS
