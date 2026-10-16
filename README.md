# Smart Operations - Sistema de Execução de Manufatura (MES)

Este repositório contém o software desenvolvido para o Projeto Intermediário da disciplina de Smart Operations. O sistema atua como uma camada MES (Manufacturing Execution System), integrando o ERP Odoo (nível 4) com o chão de fábrica simulado (nível 2/1) através de uma base de dados MySQL.

## 1. Instruções de Instalação e Dependências

O software foi desenvolvido em Python e requer bibliotecas específicas para a comunicação via API JSON-2 com o Odoo e ligação via ODBC com o MySQL.

**Pré-requisitos do Sistema:**
* Python 3.8 ou superior.
* Driver ODBC MySQL 32 bits instalado no sistema operativo.
* LabVIEW Runtime 2018 SP1 (necessário para a execução da fábrica virtual).

**Instalação das Bibliotecas Python:**
Execute o seguinte comando no terminal para instalar as dependências necessárias:

`pip install requests mysql-connector-python python-dotenv`

* **requests**: Utilizada para efetuar as chamadas HTTP (POST) à API externa JSON-2 do Odoo.
* **mysql-connector-python**: Utilizada para estabelecer a ligação e executar comandos SQL na base de dados do chão de fábrica.
* **python-dotenv**: Utilizada para carregar as variáveis de ambiente (credenciais da API e da base de dados) a partir de um ficheiro `.env` seguro, evitando a exposição de passwords no código fonte.

As bibliotecas `os`, `sys`, `json`, `re` e `time` fazem parte da biblioteca padrão do Python e não requerem instalação adicional.

---

## 2. Modelagem da Base de Dados MySQL (Chão de Fábrica)

A base de dados MySQL atua como a interface direta para o simulador da fábrica (SkateFactory SIMU). As tabelas abaixo representam a infraestrutura e o registo de qualidade da produção.

### Tabelas de Infraestrutura e Qualidade

| Tabela | Campo | Tipo | Descrição |
| :--- | :--- | :--- | :--- |
| **fabrica** | `cod` | VARCHAR(10) | Código identificador da fábrica (ex: `smt_001`). |
| | `nome` | VARCHAR(20) | Nome da fábrica (ex: `smarters-XXX`). |
| **area** | `cod` | VARCHAR(10) | Código da área produtiva (ex: `manuf`). |
| | `nome` | VARCHAR(20) | Nome descritivo da área (ex: `manufatura`). |
| | `fabrica_cod` | VARCHAR(10) | Chave estrangeira para a tabela `fabrica`. |
| **maquina** | `cod` | VARCHAR(10) | Código do centro de trabalho (ex: `TR10`, `CU10`, `MT10`, `ET10`). |
| | `nome` | VARCHAR(20) | Nome da máquina (ex: `Torno Centur`, `Estacao Teste`). |
| | `area_cod` | VARCHAR(10) | Chave estrangeira para a tabela `area`. |
| **part** | `barcode` | VARCHAR(20) | Código de barras único da peça produzida. |
| | `timestamp` | DATETIME | Registo temporal de quando a peça foi finalizada. |
| | `status` | INT | Registo de qualidade da peça: `1` (aprovada) ou `0` (reprovada/refugo). |
| | `wo_id` | INT | Chave estrangeira identificando a ordem de trabalho associada. |

---

## 3. Modelagem das Tabelas para Integração com o Odoo

As tabelas **mo** (Manufacturing Order) e **wo** (Work Order) são o núcleo da sincronização bidirecional. O script Python recolhe as ordens no Odoo e insere-as nestas tabelas. O software da fábrica lê estas ordens, processa-as e atualiza os estados.

### Tabelas de Ordens de Produção (Integração)

| Tabela | Campo | Tipo | Descrição |
| :--- | :--- | :--- | :--- |
| **mo** | `id` | INT | ID único da Manufacturing Order proveniente do Odoo. |
| | `prod_cod` | VARCHAR(10) | Código do produto final a ser fabricado. |
| | `mp_cod` | VARCHAR(10) | Código da matéria-prima a ser consumida. |
| | `quant` | INT | Quantidade total solicitada pela ordem de produção. |
| | `due_date` | DATE | Data limite programada para a entrega da produção. |
| | `status` | INT | Estado global da ordem de produção. |
| **wo** | `id` | INT | ID único da Work Order proveniente do Odoo. |
| | `mo_id` | INT | Chave estrangeira associando a WO à sua respetiva MO. |
| | `maquina_cod` | VARCHAR(10) | Código da máquina/workcenter onde a operação será executada. |
| | `quant` | INT | Quantidade de peças estipulada para esta operação específica. |
| | `prod_cod` | VARCHAR(10) | Código do produto final. |
| | `mp_cod` | VARCHAR(10) | Código da matéria-prima correspondente. |
| | `start_time` | DATETIME | Preenchido automaticamente pela fábrica ao iniciar a operação. |
| | `end_time` | DATETIME | Preenchido automaticamente pela fábrica ao concluir a operação. |
| | `wo_status` | TINYINT | Controlador de estado vitalício da integração (ver fluxo abaixo). |

### Fluxo de Estados (wo_status)
O campo `wo_status` gere a automação e comunicação entre o script e a fábrica, seguindo a lógica estabelecida:
* **0**: Work Order mapeada do Odoo e enviada/disponibilizada no MySQL. O simulador aguarda este estado para arrancar.
* **1**: Work Order iniciada ativamente pela fábrica. Gatilho para o script executar `button_start` no Odoo.
* **2**: Work Order assinalada como "Em Andamento" no Odoo.
* **3**: Produção física finalizada pela fábrica. Gatilho para o script executar `button_finish` e `button_mark_done` no Odoo.
* **4**: Produção totalmente concluída e sincronizada no ERP Odoo.