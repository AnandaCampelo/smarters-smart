import os
import joblib
import mysql.connector
import numpy as np
import pandas as pd
from dotenv import load_dotenv
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import classification_report, confusion_matrix
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.tree import DecisionTreeClassifier, export_text

load_dotenv()

SENSOR_COLS = [
    "x_temp", "x_torque", "x_corrente",
    "y_temp", "y_torque", "y_corrente",
    "z_temp", "z_torque", "z_corrente",
    "sp_temp", "sp_torque", "sp_corrente",
    "pressao", "vibr",
]


def carregar_dados():
    conn = mysql.connector.connect(
        host=os.getenv("host", os.getenv("DB_HOST")),
        user=os.getenv("user", os.getenv("DB_USER")),
        password=os.getenv("password", os.getenv("DB_PASSWORD")),
        database=os.getenv("database", os.getenv("DB_NAME")),
    )
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM process_data ORDER BY timestamp, id")
        df_proc = pd.DataFrame(cur.fetchall())

        cur.execute("SELECT * FROM part ORDER BY timestamp")
        df_part = pd.DataFrame(cur.fetchall())

        cur.execute("SELECT id AS wo_id, mo_id, maquina_cod, prod_cod FROM wo")
        df_wo = pd.DataFrame(cur.fetchall())
    finally:
        conn.close()

    df_proc["timestamp"] = pd.to_datetime(df_proc["timestamp"])
    df_part["timestamp"] = pd.to_datetime(df_part["timestamp"])
    return df_proc, df_part, df_wo


def preparar_features(df: pd.DataFrame) -> pd.DataFrame:
    """Usa todas as 14 variáveis de sensores + one-hot encoding da máquina, sem viés."""
    X = pd.get_dummies(df[SENSOR_COLS + ["maquina_cod"]], columns=["maquina_cod"], dtype=float)
    return X.fillna(0.0)


def avaliar_e_extrair_regras(X: pd.DataFrame, y: pd.Series, nome_alvo: str, caminho_modelo: str):
    print("\n" + "=" * 70)
    print(f"ANÁLISE IMPARCIAL: {nome_alvo}")
    print("=" * 70)
    print("Distribuição das classes:\n", y.value_counts().to_dict())

    if y.nunique() < 2:
        print("Apenas uma classe encontrada. Gere mais dados antes de treinar.")
        return None

    # 1. Árvore de Decisão rasa para extrair regras legíveis (white-box)
    dt = DecisionTreeClassifier(max_depth=4, random_state=42, class_weight="balanced")
    dt.fit(X, y)
    print("\n--- Regras extraídas pela Árvore de Decisão (sem pré-seleção) ---")
    print(export_text(dt, feature_names=list(X.columns), decimals=3))

    # 2. Random Forest para ranking imparcial de importância das variáveis
    rf = RandomForestClassifier(
        n_estimators=200,
        random_state=42,
        class_weight="balanced",
        n_jobs=-1,
    )

    min_class_count = int(y.value_counts().min())
    if min_class_count >= 2:
        n_splits = min(5, min_class_count)
        cv = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=42)
        f1_scores = cross_val_score(rf, X, y, cv=cv, scoring="f1_macro")
        print(f"Validação Cruzada ({n_splits}-fold) F1-Macro: {f1_scores.mean():.3f} ± {f1_scores.std():.3f}")

    rf.fit(X, y)
    y_pred = rf.predict(X)
    print("\nMatriz de Confusão (dados completos):")
    print(confusion_matrix(y, y_pred))
    print("\nRelatório de Classificação:")
    print(classification_report(y, y_pred, zero_division=0))

    importancias = (
        pd.Series(rf.feature_importances_, index=X.columns)
        .sort_values(ascending=False)
    )
    print("--- Ranking Imparcial de Importância das Variáveis (Top 10) ---")
    for feat, imp in importancias.head(10).items():
        print(f"  {feat:<18}: {imp:.4f}")

    artifact = {
        "model": rf,
        "feature_columns": list(X.columns),
        "classes": list(rf.classes_),
    }
    joblib.dump(artifact, caminho_modelo)
    print(f"\nModelo salvo em: {caminho_modelo}")
    return artifact


def parear_pecas_com_processo(df_proc: pd.DataFrame, df_part: pd.DataFrame, df_wo: pd.DataFrame) -> pd.DataFrame:
    """Associa cada peça produzida (part) ao registro de telemetria (process_data) mais próximo no tempo."""
    df_part_full = df_part.merge(df_wo, on="wo_id", how="left")
    # Filtra apenas máquinas que geram telemetria na process_data
    maquinas_telemetria = set(df_proc["maquina_cod"].unique())
    df_part_valid = df_part_full[df_part_full["maquina_cod"].isin(maquinas_telemetria)].copy()

    df_part_valid = df_part_valid.sort_values("timestamp").reset_index(drop=True)
    df_proc_sorted = df_proc.sort_values("timestamp").reset_index(drop=True)

    # Pareamento temporal por máquina (tolerância de até 15 segundos)
    pareado = pd.merge_asof(
        df_part_valid,
        df_proc_sorted,
        on="timestamp",
        by="maquina_cod",
        direction="nearest",
        tolerance=pd.Timedelta("15s"),
    )
    pareado = pareado.dropna(subset=SENSOR_COLS).copy()
    # Alvo: 1 = refugo (status == 0), 0 = peça aprovada (status == 1)
    pareado["is_refugo"] = (pareado["status"] == 0).astype(int)
    return pareado


def main():
    df_proc, df_part, df_wo = carregar_dados()
    print(f"Registros carregados -> process_data: {len(df_proc)} | part: {len(df_part)}")

    # 1. Treinamento e descoberta de regras para ALARMES (cod_alarme != 0 vs 0)
    df_proc["is_alarme"] = (df_proc["cod_alarme"].fillna(0) != 0).astype(int)
    X_alarme = preparar_features(df_proc)
    y_alarme = df_proc["is_alarme"]
    avaliar_e_extrair_regras(X_alarme, y_alarme, "PREVISÃO DE ALARME (0 = Normal, 1 = Alarme)", "modelo_alarme.pkl")

    # 2. Treinamento e descoberta de regras para REFUGOS (pareamento temporal part <-> process_data)
    df_qualidade = parear_pecas_com_processo(df_proc, df_part, df_wo)
    print(f"\nPeças pareadas com telemetria para análise de qualidade: {len(df_qualidade)}")
    if len(df_qualidade) > 0:
        X_refugo = preparar_features(df_qualidade)
        y_refugo = df_qualidade["is_refugo"]
        avaliar_e_extrair_regras(X_refugo, y_refugo, "PREVISÃO DE REFUGO (0 = Aprovada, 1 = Refugo)", "modelo_refugo.pkl")


if __name__ == "__main__":
    main()