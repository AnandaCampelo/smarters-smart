"""Previsões Smarters: primeiro alarme por máquina e ocorrência de refugo por WO.

Use --diagnostico para conferir o histórico MySQL (somente leitura) ou execute
sem essa opção para treinar e avaliar os modelos. A função prever_risco é o
ponto de integração com o painel. Ela recebe telemetria já disponível e a WO
ativa (para refugo); o módulo não importa nem modifica o painel.

Dependências: mysql-connector-python, python-dotenv, numpy, pandas,
scikit-learn e joblib. Use a mesma versão do scikit-learn no treino e no uso.
"""
from __future__ import annotations

import argparse
import os
import sys
from tempfile import NamedTemporaryFile
from dataclasses import asdict, dataclass
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.metrics import average_precision_score, confusion_matrix, precision_score, recall_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder

RAIZ = Path(__file__).resolve().parents[1]


def pasta_modelos() -> Path:
    configurada = os.getenv("SMARTERS_MODELOS_DIR")
    return (RAIZ / Path(configurada).expanduser()).resolve() if configurada else RAIZ / "models"


SENSORES = (
    "x_temp", "x_torque", "x_corrente", "y_temp", "y_torque", "y_corrente",
    "z_temp", "z_torque", "z_corrente", "sp_temp", "sp_torque", "sp_corrente",
    "pressao", "vibr",
)
VARIAVEIS = tuple(f"{nome}_{resumo}" for nome in SENSORES for resumo in ("atual", "media", "desvio"))
COLUNAS_MODELO = ["maquina_cod", *VARIAVEIS]
ALVOS = {
    "alarme": "Primeira transição de normal para alarme nos próximos segundos.",
    "refugo": "Pelo menos um refugo na WO ativa, nos próximos segundos ou até ela terminar.",
}


@dataclass(frozen=True)
class Config:
    janela: int = 30
    horizonte_alarme: int = 30
    horizonte_refugo: int = 30
    intervalo_maximo: int = 10
    amostras_minimas: int = 3

    def __post_init__(self):
        if min(self.janela, self.horizonte_alarme, self.horizonte_refugo, self.intervalo_maximo) <= 0:
            raise ValueError("As janelas, horizontes e intervalo máximo devem ser positivos.")
        if self.amostras_minimas < 2:
            raise ValueError("São necessárias pelo menos duas amostras na janela.")

    def horizonte(self, alvo: str) -> int:
        return {"alarme": self.horizonte_alarme, "refugo": self.horizonte_refugo}[alvo]


def segundos(n: int) -> pd.Timedelta:
    return pd.Timedelta(seconds=n)


def carregar_historico() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    import mysql.connector
    from dotenv import load_dotenv

    load_dotenv(RAIZ / ".env")
    db = {
        chave: os.getenv(chave) or os.getenv(alternativa)
        for chave, alternativa in (
            ("host", "DB_HOST"), ("user", "DB_USER"),
            ("password", "DB_PASSWORD"), ("database", "DB_NAME"),
        )
    }
    if not all(db.values()):
        raise ValueError("Configure host, user, password e database no .env.")

    def consultar(conn, sql: str) -> pd.DataFrame:
        with conn.cursor() as cur:
            cur.execute(sql)
            return pd.DataFrame(cur.fetchall(), columns=cur.column_names)

    try:
        with mysql.connector.connect(**db, connection_timeout=10) as conn:
            conn.start_transaction(isolation_level="REPEATABLE READ", readonly=True, consistent_snapshot=True)
            telemetria = consultar(
                conn, f"SELECT id, timestamp, maquina_cod, cod_alarme, {', '.join(SENSORES)} FROM process_data",
            )
            pecas = consultar(conn, "SELECT wo_id, timestamp, status FROM part")
            ordens = consultar(conn, "SELECT id AS wo_id, mo_id, maquina_cod, start_time, end_time FROM wo")
    except mysql.connector.Error as exc:
        raise RuntimeError(f"MySQL ({exc.errno}): {exc.msg}") from exc
    return telemetria, pecas, ordens


def preparar_telemetria(bruta: pd.DataFrame) -> pd.DataFrame:
    dados = bruta.copy()
    dados["timestamp"] = pd.to_datetime(dados["timestamp"], errors="coerce")
    dados["maquina_cod"] = dados["maquina_cod"].astype("string").str.strip().replace("", pd.NA)
    dados["cod_alarme"] = pd.to_numeric(dados["cod_alarme"], errors="coerce").replace([np.inf, -np.inf], np.nan)
    for nome in SENSORES:
        dados[nome] = pd.to_numeric(dados[nome], errors="coerce").replace([np.inf, -np.inf], np.nan)
    return (
        dados.dropna(subset=["timestamp", "maquina_cod"])
        .sort_values(["maquina_cod", "timestamp", "id"], kind="stable")
        .drop_duplicates(["maquina_cod", "timestamp"], keep="last")
        .reset_index(drop=True)
    )


def calcular_janelas(dados: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Descritores calculados apenas com leituras de [t - janela, t]."""
    partes = []
    for maquina, medidas in dados.groupby("maquina_cod", sort=False):
        medidas = medidas.set_index("timestamp")
        lacuna = medidas.index.to_series().diff().gt(segundos(cfg.intervalo_maximo))
        blocos = lacuna.cumsum().to_numpy()
        for _, bloco in medidas.groupby(blocos, sort=False):
            sinais = bloco[list(SENSORES)]
            janela = sinais.rolling(segundos(cfg.janela), min_periods=cfg.amostras_minimas, closed="both")
            valores = pd.concat(
                [
                    sinais.add_suffix("_atual"),
                    janela.mean().add_suffix("_media"),
                    janela.std(ddof=0).add_suffix("_desvio"),
                ],
                axis=1,
            )
            valores["maquina_cod"] = maquina
            valores["cod_alarme"] = bloco["cod_alarme"]
            valores["observado_ate"] = bloco.index[-1]
            valores["janela_inicio"] = bloco.index - segundos(cfg.janela)
            quantidade = pd.Series(1, index=bloco.index).rolling(
                segundos(cfg.janela), closed="both"
            ).count()
            valores["suficiente"] = (
                quantidade.ge(cfg.amostras_minimas)
                & sinais.notna().any(axis=1)
                & janela.count().ge(cfg.amostras_minimas).any(axis=1)
                & valores["janela_inicio"].ge(bloco.index[0])
            )
            partes.append(valores.reset_index())

    if partes:
        return pd.concat(partes, ignore_index=True)
    return pd.DataFrame(columns=[
        "timestamp", *COLUNAS_MODELO, "cod_alarme", "observado_ate", "janela_inicio", "suficiente",
    ])


def rotular_eventos(candidatos: pd.DataFrame, eventos: pd.Series) -> pd.DataFrame:
    """Rótulo 1 se o primeiro evento após t ocorre em (t, alvo_ate]."""
    resultado = candidatos.copy()
    tempos = pd.DatetimeIndex(eventos.dropna().sort_values())
    instantes = pd.DatetimeIndex(resultado["timestamp"])
    posicoes = tempos.searchsorted(instantes, side="right")
    # Acrescentar NaT evita indexar fora do vetor se não existir evento futuro.
    valores = np.append(tempos.to_numpy(dtype="datetime64[ns]"), np.datetime64("NaT", "ns"))
    resultado["evento_em"] = valores[posicoes]
    resultado["alvo"] = resultado["evento_em"].le(resultado["alvo_ate"]).astype("int8")
    resultado.loc[resultado["alvo"].eq(0), "evento_em"] = pd.NaT
    return resultado


def base_alarme(
    janelas: pd.DataFrame, cfg: Config, auditoria: list[dict] | None = None,
) -> pd.DataFrame:
    partes = []
    for codigo, maquina in janelas.groupby("maquina_cod", sort=False):
        cod = maquina["cod_alarme"]
        ruptura = (
            cod.isna() | cod.shift().isna()
            | maquina["timestamp"].diff().gt(segundos(cfg.intervalo_maximo))
        )
        detalhe = {
            "Máquina": codigo,
            "Leituras em alarme": int((cod.notna() & cod.ne(0)).sum()),
            "Inícios 0→alarme": 0,
            "Blocos que já começam em alarme": 0,
            "Inícios com janela positiva": 0,
            "Janelas positivas": 0,
        }
        for _, bloco in maquina.groupby(ruptura.cumsum(), sort=False):
            cod = bloco["cod_alarme"]
            normal = cod.eq(0)
            primeiro = cod.iloc[0]
            if pd.notna(primeiro) and primeiro != 0:
                detalhe["Blocos que já começam em alarme"] += 1
            inicio = cod.notna() & ~normal & cod.shift().eq(0)
            detalhe["Inícios 0→alarme"] += int(inicio.sum())
            candidatos = bloco.loc[normal & bloco["suficiente"]].copy()
            if candidatos.empty:
                continue
            candidatos["alvo_ate"] = candidatos["timestamp"] + segundos(cfg.horizonte_alarme)
            rotulados = rotular_eventos(candidatos, bloco.loc[inicio, "timestamp"])
            positivos = rotulados["alvo"].eq(1)
            # Se vimos a transição, o rótulo positivo já está determinado. Só
            # afirmamos um negativo se o período inteiro foi observado.
            confirmado = positivos | rotulados["alvo_ate"].le(bloco["timestamp"].iloc[-1])
            detalhe["Inícios com janela positiva"] += rotulados.loc[positivos, "evento_em"].nunique()
            detalhe["Janelas positivas"] += int(positivos.sum())
            if confirmado.any():
                partes.append(rotulados.loc[confirmado])
        if auditoria is not None:
            auditoria.append(detalhe)
    return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame()


def ids_sobrepostos(ordens: pd.DataFrame) -> set:
    ambiguas = set()
    for _, grupo in ordens.groupby("maquina_cod", sort=False):
        maior_fim = pd.Timestamp.min
        item_que_termina_por_ultimo = None
        for wo in grupo.sort_values("start_time").itertuples():
            fim = wo.end_time if pd.notna(wo.end_time) else pd.Timestamp.max
            if wo.start_time < maior_fim:
                ambiguas.update((item_que_termina_por_ultimo, wo.wo_id))
            if fim > maior_fim:
                maior_fim, item_que_termina_por_ultimo = fim, wo.wo_id
    return ambiguas


def base_refugo(janelas: pd.DataFrame, pecas: pd.DataFrame, ordens: pd.DataFrame, cfg: Config):
    ordens = ordens.copy()
    pecas = pecas.copy()
    for col in ("start_time", "end_time"):
        ordens[col] = pd.to_datetime(ordens[col], errors="coerce")
    ordens["maquina_cod"] = ordens["maquina_cod"].astype("string").str.strip().replace("", pd.NA)
    pecas["timestamp"] = pd.to_datetime(pecas["timestamp"], errors="coerce")
    pecas["status"] = pd.to_numeric(pecas["status"], errors="coerce")
    # Inclui as ordens ainda abertas para detectar sobreposição na mesma máquina.
    intervalos = ordens.dropna(subset=["wo_id", "maquina_cod", "start_time"])
    intervalos = intervalos[intervalos["end_time"].isna() | intervalos["end_time"].gt(intervalos["start_time"])]
    sobrepostas = ids_sobrepostos(intervalos)
    fechadas = intervalos.dropna(subset=["end_time", "mo_id"])
    por_wo = dict(tuple(pecas.groupby("wo_id", sort=False)))
    por_maquina = dict(tuple(janelas.groupby("maquina_cod", sort=False)))
    auditoria = {
        "WOs sem horário inicial válido": int(ordens["start_time"].isna().sum()),
        "WOs sem horário final válido": int(ordens["end_time"].isna().sum()),
        "WOs encerradas com intervalo válido": len(fechadas),
        "WOs encerradas com duração menor ou igual à janela": int(
            (fechadas["end_time"] - fechadas["start_time"]).le(segundos(cfg.janela)).sum()
        ),
        "WOs encerradas com sobreposição": int(fechadas["wo_id"].isin(sobrepostas).sum()),
        "WOs sem registros de peça": 0,
        "WOs com timestamp ou status de peça inconsistente": 0,
        "WOs sem janela elegível de telemetria": 0,
        "Peças com WO ausente ou desconhecida": int((~pecas["wo_id"].isin(ordens["wo_id"])).sum()),
    }
    partes = []
    for wo in fechadas.itertuples():
        if wo.wo_id in sobrepostas:
            continue
        resultados = por_wo.get(wo.wo_id)
        if resultados is None or resultados.empty:
            auditoria["WOs sem registros de peça"] += 1
            continue
        validas = (
            resultados["timestamp"].between(wo.start_time, wo.end_time, inclusive="both")
            & resultados["status"].isin([0, 1])
        )
        if not validas.all():
            auditoria["WOs com timestamp ou status de peça inconsistente"] += 1
            continue
        maquina = por_maquina.get(wo.maquina_cod)
        if maquina is None:
            auditoria["WOs sem janela elegível de telemetria"] += 1
            continue
        candidatos = maquina.loc[
            maquina["janela_inicio"].ge(wo.start_time)
            & maquina["timestamp"].lt(wo.end_time)
            & maquina["suficiente"]
        ].copy()
        candidatos["alvo_ate"] = (
            candidatos["timestamp"] + segundos(cfg.horizonte_refugo)
        ).clip(upper=wo.end_time)
        candidatos = candidatos[candidatos["alvo_ate"].le(candidatos["observado_ate"])]
        if candidatos.empty:
            auditoria["WOs sem janela elegível de telemetria"] += 1
            continue
        candidatos["wo_id"] = wo.wo_id
        candidatos["mo_id"] = wo.mo_id
        partes.append(rotular_eventos(candidatos, resultados.loc[resultados["status"].eq(0), "timestamp"]))
    return (pd.concat(partes, ignore_index=True) if partes else pd.DataFrame()), auditoria


def separar_tempo(base: pd.DataFrame, corte: pd.Timestamp):
    treino = base[base["alvo_ate"].lt(corte)]
    teste = base[base["janela_inicio"].ge(corte)]
    if "mo_id" in base:
        # Nenhuma MO pode contribuir dos dois lados do corte, mesmo com várias WOs.
        faixa = base.groupby("mo_id").agg(inicio=("janela_inicio", "min"), fim=("alvo_ate", "max"))
        atravessam = faixa.index[faixa["inicio"].lt(corte) & faixa["fim"].ge(corte)]
        treino = treino[~treino["mo_id"].isin(atravessam)]
        teste = teste[~teste["mo_id"].isin(atravessam)]
    return treino, teste


def escolher_corte(base: pd.DataFrame, preferido: pd.Timestamp) -> pd.Timestamp:
    """Busca um corte posterior sem compartilhar janelas ou MOs entre os períodos."""
    if base.empty or base["alvo"].nunique() < 2:
        return preferido

    if "mo_id" in base:
        inicio_teste = base.groupby("mo_id")["janela_inicio"].transform("min")
        fim_treino = base.groupby("mo_id")["alvo_ate"].transform("max")
    else:
        inicio_teste, fim_treino = base["janela_inicio"], base["alvo_ate"]
    primeiro_corte = fim_treino.groupby(base["alvo"]).min().max() + pd.Timedelta(microseconds=1)
    ultimo_corte = inicio_teste.groupby(base["alvo"]).max().min()
    return min(max(preferido, primeiro_corte), ultimo_corte) if primeiro_corte <= ultimo_corte else preferido


def salvar_modelo(artefato: dict, caminho: Path) -> None:
    """Troca o modelo somente após gravar o novo arquivo completo."""
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=caminho.parent, suffix=".tmp", delete=False) as tmp:
        temporario = Path(tmp.name)
    try:
        joblib.dump(artefato, temporario)
        temporario.replace(caminho)
    finally:
        temporario.unlink(missing_ok=True)


def treinar_alvo(
    alvo: str, base: pd.DataFrame, corte: pd.Timestamp, cfg: Config, saida: Path,
    permitir_sem_validacao: bool = False,
) -> bool:
    if base.empty:
        print("  Não há janelas elegíveis. Veja a cadência, lacunas e horários das WOs no diagnóstico.")
        return False
    if base["alvo"].nunique() < 2:
        print("  Só existe uma classe nas janelas elegíveis. Colete exemplos normais e com ocorrência.")
        return False

    treino, teste = separar_tempo(base, corte)
    for nome, fatia in (("treino", treino), ("teste", teste)):
        eventos = fatia.loc[fatia["alvo"].eq(1), ["maquina_cod", "evento_em"]].drop_duplicates()
        print(f"  {nome}: {fatia['alvo'].value_counts().sort_index().to_dict()}; {len(eventos)} eventos positivos distintos")
    numericas = [col for col in VARIAVEIS if treino[col].notna().any()]
    maquinas = sorted(treino["maquina_cod"].unique())
    teste = teste[teste["maquina_cod"].isin(maquinas) & teste[numericas].notna().any(axis=1)]
    print(f"  Teste em máquinas com sinais conhecidos no treino: {len(teste)} janelas.")

    validado = treino["alvo"].nunique() == 2 and teste["alvo"].nunique() == 2
    if not validado:
        print("  Não houve positivos e negativos nos dois períodos, com máquinas e sinais compatíveis.")
        if not permitir_sem_validacao:
            print("  Modelo não gerado. Colete mais dados, reveja --corte ou use --permitir-sem-validacao para demonstração.")
            return False
        print("  Treinando modelo PROVISÓRIO com toda a base, sem estimar desempenho fora da amostra.")
        treino = base
        numericas = [col for col in VARIAVEIS if treino[col].notna().any()]
        maquinas = sorted(treino["maquina_cod"].unique())

    colunas = ["maquina_cod", *numericas]
    transformacao = ColumnTransformer([
        ("sinais", SimpleImputer(strategy="median"), numericas),
        ("maquina", OneHotEncoder(handle_unknown="ignore"), ["maquina_cod"]),
    ])
    modelo = make_pipeline(
        transformacao,
        RandomForestClassifier(
            n_estimators=120, min_samples_leaf=5, random_state=42, class_weight="balanced_subsample",
        ),
    )
    modelo.fit(treino[colunas], treino["alvo"])
    limiar = 0.5
    if validado:
        scores = modelo.predict_proba(teste[colunas])[:, 1]
        previsto = scores >= limiar
        y = teste["alvo"]
        print(
            f"  Precisão: {precision_score(y, previsto, zero_division=0):.3f} | "
            f"Recall: {recall_score(y, previsto, zero_division=0):.3f} | "
            f"Precisão média: {average_precision_score(y, scores):.3f} (base: {y.mean():.3f})"
        )
        print("  Matriz [negativo, positivo] por janela:", confusion_matrix(y, previsto, labels=[0, 1]).tolist())
        acertos = teste.loc[previsto & y.eq(1), ["maquina_cod", "evento_em", "timestamp"]]
        if not acertos.empty:
            primeiro = acertos.groupby(["maquina_cod", "evento_em"], as_index=False)["timestamp"].min()
            antecedencia = (primeiro["evento_em"] - primeiro["timestamp"]).dt.total_seconds()
            print(f"  Eventos antecipados: {len(primeiro)}; antecedência mediana: {antecedencia.median():.1f}s")
    artefato = {
        "formato": 1, "alvo": alvo, "definicao": ALVOS[alvo], "config": asdict(cfg),
        "modelo": modelo, "colunas": colunas, "limiar": limiar, "maquinas": maquinas,
        "validacao": "cronologica" if validado else "provisoria",
        "corte_validacao": corte.isoformat() if validado else None,
    }
    arquivo = saida / f"modelo_{alvo}_temporal.joblib"
    salvar_modelo(artefato, arquivo)
    print(f"  Modelo salvo: {arquivo}")
    return True


def prever_risco(artefato: dict, telemetria: pd.DataFrame, maquina: str, agora, wo_ativa=None) -> dict:
    """Inferência para o painel, sem usar coluna de resultado nem leituras futuras.

    'agora' deve usar a mesma referência de horário do MySQL.
    Para refugo informe a WO: wo_id, maquina_cod, start_time e wo_status (2).
    Carregue somente artefatos produzidos e controlados pelo grupo.
    """
    if artefato.get("formato") != 1:
        raise ValueError("Modelo incompatível. Use o artefato gerado por este script.")
    alvo = artefato["alvo"]
    cfg = Config(**artefato["config"])
    agora = pd.Timestamp(agora)
    if pd.isna(agora):
        raise ValueError("O instante da previsão é obrigatório.")

    def indisponivel(motivo):
        return {"alvo": alvo, "estado": motivo, "score": None, "alerta": None}

    if maquina not in artefato["maquinas"]:
        return indisponivel("maquina_sem_modelo")
    if alvo == "refugo":
        if (not wo_ativa or wo_ativa.get("maquina_cod") != maquina
                or wo_ativa.get("wo_status") != 2 or wo_ativa.get("wo_id") is None):
            return indisponivel("sem_wo_ativa")
        inicio = pd.to_datetime(wo_ativa.get("start_time"), errors="coerce")
        if pd.isna(inicio) or inicio > agora:
            return indisponivel("wo_sem_inicio_registrado")
    if telemetria.empty:
        return indisponivel("sem_telemetria_recente")
    dados = preparar_telemetria(telemetria)
    dados = dados[
        dados["maquina_cod"].eq(maquina)
        & dados["timestamp"].between(agora - segundos(cfg.janela + cfg.intervalo_maximo), agora)
    ]
    if dados.empty or agora - dados["timestamp"].iloc[-1] > segundos(cfg.intervalo_maximo):
        return indisponivel("sem_telemetria_recente")
    if alvo == "alarme":
        cod = dados["cod_alarme"].iloc[-1]
        if pd.isna(cod):
            return indisponivel("estado_de_alarme_desconhecido")
        if cod != 0:
            return indisponivel("alarme_ja_ativo")
    if alvo == "refugo":
        dados = dados[dados["timestamp"].ge(inicio)]
    janelas = calcular_janelas(dados, cfg)
    if janelas.empty or not janelas["suficiente"].iloc[-1]:
        return indisponivel("historico_insuficiente")
    linha = janelas.iloc[[-1]]
    colunas = artefato["colunas"]
    if not linha[colunas[1:]].notna().any(axis=None):
        return indisponivel("sem_sinais_do_modelo")
    score = float(artefato["modelo"].predict_proba(linha[colunas])[0, 1])
    referencia = linha["timestamp"].iloc[0]
    return {
        "alvo": alvo, "estado": "previsto", "score": score,
        "alerta": score >= artefato["limiar"], "maquina_cod": maquina,
        "wo_id": wo_ativa["wo_id"] if alvo == "refugo" else None,
        "referencia": referencia.isoformat(),
        "horizonte_ate": (referencia + segundos(cfg.horizonte(alvo))).isoformat(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostico", action="store_true", help="Examina os dados sem salvar modelos.")
    parser.add_argument("--janela", type=int, default=30)
    parser.add_argument("--horizonte-alarme", type=int, default=30)
    parser.add_argument("--horizonte-refugo", type=int, default=30)
    parser.add_argument("--intervalo-maximo", type=int, default=10)
    parser.add_argument("--amostras-minimas", type=int, default=3)
    parser.add_argument("--corte", help="Início do período de teste (padrão: 80%% da faixa de timestamps únicos).")
    parser.add_argument("--saida", type=Path, help="Pasta de saída. Padrão: models/ dentro do projeto.")
    parser.add_argument(
        "--permitir-sem-validacao", action="store_true",
        help="Se o teste cronológico for inviável, grava um modelo provisório quando houver as duas classes.",
    )
    args = parser.parse_args()
    cfg = Config(args.janela, args.horizonte_alarme, args.horizonte_refugo, args.intervalo_maximo, args.amostras_minimas)
    telemetria, pecas, ordens = carregar_historico()
    dados = preparar_telemetria(telemetria)
    saida = args.saida.expanduser().resolve() if args.saida else pasta_modelos()
    print(f"Pasta dos modelos: {saida}")
    print(f"Telemetria válida: {len(dados)}/{len(telemetria)} | peças: {len(pecas)} | WOs: {len(ordens)}")
    if dados.empty:
        print("Sem linhas utilizáveis em process_data. Verifique a coleta e os horários.")
        return 1
    print("Telemetria por estado observado:")
    estados = np.select(
        [dados["cod_alarme"].isna(), dados["cod_alarme"].eq(0)], ["sem código", "normal"], default="alarme",
    )
    print(pd.crosstab(dados["maquina_cod"], estados).to_string())
    cadencia = dados.groupby("maquina_cod")["timestamp"].diff().dt.total_seconds()
    print("Intervalo mediano entre leituras, em segundos:")
    print(cadencia.groupby(dados["maquina_cod"]).median().to_string())
    print("Peças por status:", pecas["status"].value_counts(dropna=False).to_dict())
    janelas = calcular_janelas(dados, cfg)
    bruto_alarme = pd.to_numeric(telemetria["cod_alarme"], errors="coerce")
    auditoria_alarme = []
    alarmes = base_alarme(janelas, cfg, auditoria_alarme)
    print(
        f"\nLinhas brutas com código de alarme diferente de zero: "
        f"{int((bruto_alarme.notna() & bruto_alarme.ne(0)).sum())}"
    )
    print(
        f"Alarmes por máquina após deduplicar máquina/horário; "
        f"intervalo máximo entre leituras: {cfg.intervalo_maximo}s."
    )
    print(pd.DataFrame(auditoria_alarme).to_string(index=False))
    print("Inícios com janela positiva = eventos distintos com histórico elegível antes do alarme.")
    refugos, auditoria = base_refugo(janelas, pecas, ordens, cfg)
    for item, n in auditoria.items():
        print(f"{item}: {n}")
    tempos = dados["timestamp"].drop_duplicates().sort_values()
    corte = pd.Timestamp(args.corte) if args.corte else tempos.iloc[int((len(tempos) - 1) * 0.8)]
    print(f"Corte cronológico inicial: {corte}")
    salvos = 0
    for alvo, base in (("alarme", alarmes), ("refugo", refugos)):
        print(f"\n{alvo.upper()}: {ALVOS[alvo]} Horizonte: {cfg.horizonte(alvo)}s.")
        print("Janelas por classe (0/1):", base["alvo"].value_counts().to_dict() if not base.empty else {})
        corte_alvo = corte if args.corte else escolher_corte(base, corte)
        print(f"Corte cronológico de {alvo}: {corte_alvo}")
        if args.diagnostico:
            if not base.empty:
                treino, teste = separar_tempo(base, corte_alvo)
                print(f"  Treino por classe: {treino['alvo'].value_counts().to_dict()}")
                print(f"  Teste por classe: {teste['alvo'].value_counts().to_dict()}")
        elif treinar_alvo(alvo, base, corte_alvo, cfg, saida, args.permitir_sem_validacao):
            salvos += 1
    if not args.diagnostico and salvos < 2:
        print(f"{salvos}/2 novos modelos salvos. Nos alvos sem treino novo, nenhum artefato foi alterado.")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, ImportError, OSError, RuntimeError) as exc:
        sys.exit(f"Não foi possível executar: {exc}")