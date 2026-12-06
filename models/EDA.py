import os
import mysql.connector
import pandas as pd
from dotenv import load_dotenv

load_dotenv()

conn = mysql.connector.connect(
    host=os.getenv("host", os.getenv("DB_HOST")),
    user=os.getenv("user", os.getenv("DB_USER")),
    password=os.getenv("password", os.getenv("DB_PASSWORD")),
    database=os.getenv("database", os.getenv("DB_NAME")),
)

df_proc = pd.read_sql("SELECT * FROM process_data ORDER BY timestamp, id", conn)
df_part = pd.read_sql("SELECT * FROM part ORDER BY timestamp", conn)
df_wo = pd.read_sql("SELECT id AS wo_id, mo_id, maquina_cod, prod_cod, quant, wo_status FROM wo", conn)
conn.close()

print("Total process_data:", len(df_proc))
print("Alarmes:\n", df_proc["cod_alarme"].value_counts(dropna=False))
print("\nPeças (0=refugo, 1=aprovada):\n", df_part["status"].value_counts(dropna=False))

# Médias das variáveis numéricas por cod_alarme e máquina
num_cols = [c for c in df_proc.columns if c not in ("id", "timestamp", "maquina_cod", "cod_alarme")]
print("\nMédia por máquina e cod_alarme:")
print(df_proc.groupby(["maquina_cod", "cod_alarme"])[num_cols].mean().round(2).T)

# Linhas exatas onde ocorreu alarme != 0
alarmes = df_proc[df_proc["cod_alarme"] != 0]
if not alarmes.empty:
    print("\nRegistros com alarme != 0:")
    print(alarmes[["id", "timestamp", "maquina_cod", "cod_alarme"] + num_cols])

# Resumo de refugos por máquina via WO
df_part_wo = df_part.merge(df_wo, on="wo_id", how="left")
print("\nResumo de peças por máquina e status:")
print(df_part_wo.groupby(["maquina_cod", "status"]).size())