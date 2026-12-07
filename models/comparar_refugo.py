"""Compara janelas de previsão de refugo e avalia um candidato para o painel."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.metrics import average_precision_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder

from . import train_models as tm


CONFIGURACOES = {
    "30s_10s": tm.Config(janela=30, intervalo_maximo=10),
    "45s_25s": tm.Config(janela=45, intervalo_maximo=25),
}
CHAVE = ["wo_id", "timestamp"]
METADADOS = ["mo_id", "maquina_cod", "alvo", "evento_em"]


def cobertura_por_wo(dados, pecas, ordens, bases):
    leituras = {
        cod: pd.DatetimeIndex(grupo["timestamp"])
        for cod, grupo in dados.groupby("maquina_cod", sort=False)
    }
    descartes = pecas.loc[pd.to_numeric(pecas["status"], errors="coerce").eq(0), "wo_id"].value_counts()
    totais = {}
    for nome, base in bases.items():
        totais[nome] = base.groupby("wo_id").size() if not base.empty else pd.Series(dtype=int)

    saida = []
    for wo in ordens.sort_values("start_time").itertuples():
        if pd.isna(wo.start_time) or pd.isna(wo.end_time) or wo.end_time <= wo.start_time:
            continue
        tempos = leituras.get(wo.maquina_cod, pd.DatetimeIndex([]))
        n = tempos.searchsorted(wo.end_time, side="right") - tempos.searchsorted(wo.start_time, side="left")
        saida.append({
            "wo": wo.wo_id, "mo": wo.mo_id, "máquina": wo.maquina_cod,
            "início": wo.start_time, "fim": wo.end_time,
            "leituras": n, "refugos": int(descartes.get(wo.wo_id, 0)),
            **{f"janelas_{nome}": int(v.get(wo.wo_id, 0)) for nome, v in totais.items()},
        })
    return pd.DataFrame(saida)


def corte_automatico(faixas):
    """Separa um bloco posterior, sem usar os rótulos para escolher o corte."""
    blocos = []
    for inicio, fim in faixas.sort_values("inicio")[["inicio", "fim"]].itertuples(index=False, name=None):
        if blocos and inicio <= blocos[-1][1]:
            anterior = blocos[-1]
            blocos[-1] = (anterior[0], max(anterior[1], fim), anterior[2] + 1)
        else:
            blocos.append((inicio, fim, 1))
    if len(blocos) < 2:
        raise ValueError(
            "Menos de dois blocos cronológicos de MOs com janelas em comum. "
            "Gere outro lote separado ou indique --corte-teste."
        )
    acumulado = np.cumsum([n for _, _, n in blocos])
    i = min(range(len(blocos) - 1), key=lambda k: abs(acumulado[k] / acumulado[-1] - .8))
    return blocos[i][1] + (blocos[i + 1][0] - blocos[i][1]) / 2


def dividir_mos(faixas, corte):
    desenvolvimento = set(faixas.index[faixas["fim"].lt(corte)])
    teste = set(faixas.index[faixas["inicio"].ge(corte)])
    return desenvolvimento, teste


def encaixar_janelas(bases):
    a, b = (base.set_index(CHAVE, verify_integrity=True) for base in bases.values())
    chaves = a.index.intersection(b.index).sort_values()
    iguais = a.loc[chaves, METADADOS].equals(b.loc[chaves, METADADOS])
    if not iguais:
        raise ValueError("Os rótulos das configurações divergiram nos mesmos instantes.")
    return a.loc[chaves, METADADOS].reset_index()


def treinar(base):
    colunas_num = [campo for campo in tm.VARIAVEIS if base[campo].notna().any()]
    if not colunas_num:
        raise ValueError("Não há sensores disponíveis para treinar.")
    colunas = ["maquina_cod", *colunas_num]
    prep = ColumnTransformer([
        ("sinais", SimpleImputer(strategy="median"), colunas_num),
        ("máquina", OneHotEncoder(handle_unknown="ignore"), ["maquina_cod"]),
    ])
    modelo = make_pipeline(prep, RandomForestClassifier(
        n_estimators=120, min_samples_leaf=5, random_state=42, class_weight="balanced_subsample",
    ))
    return modelo.fit(base[colunas], base["alvo"]), colunas


def referencia_por_maquina(treino, avaliacao):
    """Taxa de janelas positivas por máquina, estimada só no treino."""
    taxas = treino.groupby("maquina_cod")["alvo"].mean()
    return avaliacao["maquina_cod"].map(taxas).fillna(treino["alvo"].mean()).to_numpy()


def metricas(base, scores, limiar):
    alerta = scores >= limiar
    y = base["alvo"].eq(1).to_numpy()
    vp, fp, fn = (int(n.sum()) for n in (alerta & y, alerta & ~y, ~alerta & y))
    antecipados = base.loc[alerta & y, ["wo_id", "evento_em", "timestamp"]]
    primeiros = antecipados.groupby(["wo_id", "evento_em"])["timestamp"].min().reset_index()
    antecipacao = (primeiros["evento_em"] - primeiros["timestamp"]).dt.total_seconds()
    return {
        "precisão": vp / (vp + fp) if vp + fp else 0.0,
        "recall": vp / (vp + fn) if vp + fn else 0.0,
        "VP": vp, "FP": fp, "FN": fn,
        "falsas por WO": fp / base["wo_id"].nunique(),
        "eventos antecipados": len(primeiros),
        "antecedência mediana (s)": float(antecipacao.median()) if not primeiros.empty else None,
    }


def ajustar_limiar(base, scores, orcamento):
    """O maior F1 admissível é estimado só na validação, com opção sem alerta."""
    limiar = float(np.nextafter(np.max(scores), np.inf))
    melhor = (-1.0, -1.0)
    y = base["alvo"].eq(1).to_numpy()
    n_wo = base["wo_id"].nunique()
    for candidato in np.r_[np.unique(scores), limiar]:
        previsto = scores >= candidato
        vp = int((previsto & y).sum())
        fp = int((previsto & ~y).sum())
        if fp / n_wo <= orcamento:
            f1 = 2 * vp / (vp + fp + int(y.sum()))
            comparacao = (f1, float(candidato))
            if comparacao > melhor:
                melhor = comparacao
    return melhor[1]


def verificar_classes(nome, conjunto):
    if conjunto.empty or conjunto["alvo"].nunique() != 2:
        raise ValueError(
            f"{nome}: faltam janelas com e sem refugo. "
            "Não use este período para avaliar o modelo; colete mais MOs com telemetria."
        )


def ler_janelas(base_indexada, selecao):
    return base_indexada.loc[pd.MultiIndex.from_frame(selecao[CHAVE])]


def prever_conhecidas(base_indexada, selecao, modelo, colunas, maquinas):
    x = ler_janelas(base_indexada, selecao)
    mascara = x["maquina_cod"].isin(maquinas) & x[colunas[1:]].notna().any(axis=1)
    scores = np.full(len(x), np.nan)
    if mascara.any():
        scores[mascara.to_numpy()] = modelo.predict_proba(x.loc[mascara, colunas])[:, 1]
    return scores


def prever_por_mo(desenvolvimento, comum, base_indexada):
    """Cada MO de validação recebe previsões de um modelo treinado nas demais MOs."""
    scores = np.full(len(comum), np.nan)
    for mo_id, grupo in comum.groupby("mo_id", sort=False):
        treino = desenvolvimento[desenvolvimento["mo_id"].ne(mo_id)]
        if treino["alvo"].nunique() < 2:
            continue
        modelo, colunas = treinar(treino)
        scores[grupo.index] = prever_conhecidas(
            base_indexada, grupo, modelo, colunas, set(treino["maquina_cod"]),
        )
    return scores


def avaliar(bases, ordens, args, saida):
    if any(base.empty for base in bases.values()):
        raise ValueError("Pelo menos uma configuração não produziu janelas elegíveis.")
    comum = encaixar_janelas(bases)
    validos = ordens["start_time"].notna() & ordens["end_time"].gt(ordens["start_time"])
    faixas = ordens.loc[validos].groupby("mo_id").agg(
        inicio=("start_time", "min"), fim=("end_time", "max")
    )
    faixas = faixas.loc[~faixas.index.isin(ordens.loc[~validos, "mo_id"])]
    excluidas = comum.loc[~comum["mo_id"].isin(faixas.index), "mo_id"].nunique()
    if excluidas:
        print(f"MOs com janelas em comum excluídas por horários incompletos: {excluidas}.")
    comum = comum[comum["mo_id"].isin(faixas.index)]
    corte = (
        pd.Timestamp(args.corte_teste) if args.corte_teste
        else corte_automatico(faixas.loc[faixas.index.isin(comum["mo_id"])])
    )
    if pd.isna(corte) or corte.tzinfo is not None:
        raise ValueError("Informe um corte válido no horário do banco, sem fuso no argumento.")
    print(f"Teste cronológico: MOs iniciadas a partir de {corte} (hora do banco).")
    ids_dev, ids_teste = dividir_mos(faixas, corte)
    val = comum[comum["mo_id"].isin(ids_dev)].reset_index(drop=True)
    teste = comum[comum["mo_id"].isin(ids_teste)].reset_index(drop=True)
    verificar_classes("Validação em janelas comuns", val)
    verificar_classes("Teste em janelas comuns", teste)

    candidatos = {}
    previsoes_val = {}
    for nome, base in bases.items():
        por_chave = base.set_index(CHAVE, verify_integrity=True)
        desenvolvimento = base[base["mo_id"].isin(ids_dev)]
        verificar_classes(f"Treino {nome}", desenvolvimento)
        print(f"Treino {nome}: {desenvolvimento['mo_id'].nunique()} MOs | "
              f"janelas por classe: {desenvolvimento['alvo'].value_counts().sort_index().to_dict()}")
        previsoes_val[nome] = prever_por_mo(desenvolvimento, val, por_chave)
        candidatos[nome] = desenvolvimento, por_chave

    comparaveis = np.logical_and.reduce([np.isfinite(s) for s in previsoes_val.values()])
    print(f"Validação por MO: {int(comparaveis.sum())}/{len(val)} janelas com previsão nas duas configurações.")
    val = val.loc[comparaveis]
    verificar_classes("Validação por MO", val)
    linhas = []
    for nome, predicoes in previsoes_val.items():
        scores = predicoes[comparaveis]
        limiar = ajustar_limiar(val, scores, args.max_falsos_por_wo)
        linhas.append({"fase": "validação por MO", "configuração": nome,
                       "AP": average_precision_score(val["alvo"], scores),
                       "limiar": limiar, **metricas(val, scores, limiar)})

    # Depois da seleção, refaz o ajuste com TODAS as MOs de desenvolvimento.
    # O limiar permanece o da validação por MO e o teste é consultado uma vez.
    melhor = max(linhas, key=lambda item: (item["eventos antecipados"] > 0, item["AP"], -item["FP"]))
    nome, limiar = melhor["configuração"], melhor["limiar"]
    desenvolvimento, por_chave = candidatos[nome]
    modelo, colunas = treinar(desenvolvimento)
    maquinas = set(desenvolvimento["maquina_cod"])
    scores = prever_conhecidas(por_chave, teste, modelo, colunas, maquinas)
    disponiveis = np.isfinite(scores)
    print(f"Teste do candidato {nome}: {int(disponiveis.sum())}/{len(teste)} janelas com previsão.")
    teste, scores = teste.loc[disponiveis], scores[disponiveis]
    verificar_classes("Teste com máquinas e sensores conhecidos", teste)
    ap = average_precision_score(teste["alvo"], scores)
    ap_ref = average_precision_score(teste["alvo"], referencia_por_maquina(desenvolvimento, teste))
    resultado = metricas(teste, scores, limiar)
    linhas.append({"fase": "teste", "configuração": nome, "AP": ap, "limiar": limiar, **resultado})
    pd.DataFrame(linhas).to_csv(saida / "metricas_refugo.csv", index=False, encoding="utf-8-sig")
    print(pd.DataFrame(linhas).round(4).to_string(index=False))
    print(f"AP no teste: modelo={ap:.3f} | referência por máquina={ap_ref:.3f}")
    antecipaveis = teste.loc[teste["alvo"].eq(1), ["wo_id", "evento_em"]].drop_duplicates().shape[0]
    print(f"Eventos distintos com janela positiva no teste: {antecipaveis}.")

    if (melhor["eventos antecipados"] == 0 or ap <= ap_ref or resultado["eventos antecipados"] == 0
        or resultado["precisão"] < args.precisao_minima
        or resultado["falsas por WO"] > args.max_falsos_por_wo):
        print("Candidato reprovado: os modelos do painel foram preservados.")
        return 1

    artefato = {
        "formato": 1, "alvo": "refugo", "definicao": tm.ALVOS["refugo"],
        "config": asdict(CONFIGURACOES[nome]), "modelo": modelo, "colunas": colunas,
        "limiar": limiar, "maquinas": sorted(maquinas), "validacao": "cronologica",
        "corte_teste": corte.isoformat(), "ajuste_limiar": "MO fora do treino",
    }
    arquivo = "modelo_refugo_temporal.joblib"
    tm.salvar_modelo(artefato, saida / arquivo)
    print(f"Candidato salvo fora do painel: {saida / arquivo}")
    if args.publicar:
        destino = tm.pasta_modelos() / arquivo
        if destino.is_file():
            shutil.copy2(destino, saida / f"anterior_{arquivo}")
            print(f"Backup do modelo anterior: {saida / ('anterior_' + arquivo)}")
        tm.salvar_modelo(artefato, destino)
        print(f"Modelo de refugo atualizado: {destino}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diagnostico", action="store_true", help="Só gera relatório de cobertura por WO.")
    parser.add_argument("--corte-teste", help="Início do teste final (AAAA-MM-DD HH:MM:SS).")
    parser.add_argument("--max-falsos-por-wo", type=float, default=2.0)
    parser.add_argument("--precisao-minima", type=float, default=.30)
    parser.add_argument("--publicar", action="store_true", help="Substitui só o modelo de refugo aprovado.")
    args = parser.parse_args()
    if args.publicar and not args.corte_teste:
        parser.error("para publicar, indique --corte-teste no início de um lote novo de teste")
    if not 0 <= args.precisao_minima <= 1 or not np.isfinite(args.max_falsos_por_wo) or args.max_falsos_por_wo < 0:
        parser.error("precisão mínima deve estar entre 0 e 1 e o limite de falsas deve ser finito e não negativo")
    if args.diagnostico and args.publicar:
        parser.error("diagnóstico e publicação são ações separadas")

    telemetria, pecas, ordens = tm.carregar_historico()
    dados = tm.preparar_telemetria(telemetria)
    ordens["maquina_cod"] = ordens["maquina_cod"].astype("string").str.strip().replace("", pd.NA)
    for campo in ("start_time", "end_time"):
        ordens[campo] = pd.to_datetime(ordens[campo], errors="coerce")
    bases = {
        nome: tm.base_refugo(tm.calcular_janelas(dados, cfg), pecas, ordens, cfg)[0]
        for nome, cfg in CONFIGURACOES.items()
    }
    saida = tm.RAIZ / "comparacao_refugo" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    saida.mkdir(parents=True)
    cobertura = cobertura_por_wo(dados, pecas, ordens, bases)
    cobertura.to_csv(saida / "cobertura_por_wo.csv", index=False, encoding="utf-8-sig")
    print(cobertura.to_string(index=False))
    print(f"Relatório: {saida / 'cobertura_por_wo.csv'}")
    return 0 if args.diagnostico else avaliar(bases, ordens, args, saida)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, ValueError, OSError, RuntimeError) as erro:
        sys.exit(f"Comparação interrompida: {erro}")
