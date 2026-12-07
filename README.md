# Smarters Smart — Gestão e monitoramento da produção

Aplicação desktop em Python que integra o **Odoo**, o **MySQL** e a **Fábrica Simulada v2**. O painel despacha ordens de trabalho, acompanha a produção, confirma o consumo de componentes quando necessário e sincroniza o fechamento e a baixa de refugo com o Odoo. Também permite rastrear eventos e alarmes por máquina e ordem.

**MO** é a ordem de produção no Odoo. **WO** é a ordem de trabalho, ou seja, uma operação do roteiro de uma MO. Em comandos como `--mo 48`, use o **ID interno numérico** da coluna **Produção (MO)**, não o número da WO nem a referência do tipo `WH/MO/00047`.

## 1. Documentação do software

### Componentes

| Arquivo | Responsabilidade |
| --- | --- |
| `main.py` | Abre a interface, busca ordens no Odoo, despacha WOs, sincroniza estados e quantidades e coordena o fechamento. |
| `consumo_odoo.py` | Confere a divergência de consumo, verifica o saldo do componente e aplica o ajuste após a confirmação do operador. |
| `monitoramento.py` | Consulta a telemetria, os eventos e o refugo observado no MySQL. |
| `diagnostico_mysql.py` | Confere o esquema e os dados do simulador em modo de leitura. É chamado por `main.py`. |
| `validar_mo_smarters.py` | Verifica, sem alterar dados, o fechamento de uma MO de **uma única operação** nos dois sistemas. Coloque-o ao lado de `main.py`. |
| `models/train_models.py` | Opcional. Diagnostica os dados históricos, treina os modelos temporais e oferece a função usada na aba Previsões. |
| `models/comparar_refugo.py` | Opcional. Compara candidatos a modelo de refugo com separação por MO e por período. |

### Abas e comandos do painel

| Área | O que mostra ou faz |
| --- | --- |
| **Ordens de produção** | Identificadores da MO e da WO, máquina, produto, quantidade despachada, status, peças aprovadas e refugos observados. Selecione uma linha para ver a pendência ou erro daquela WO. |
| **Máquinas** | Estado observado na última leitura, horário do MySQL, WO ativa e refugos observados durante a operação. Leituras antigas aparecem como **Sem leitura recente**. |
| **Eventos** | Consulta o histórico do simulador. Escolha **Máquina** e **Período** e clique em **Aplicar filtros**. Exibe até 300 eventos recentes, com horário, tipo, descrição e, quando identificado, vínculo com a WO e a MO. |
| **Previsões** | Exibe risco futuro quando há modelo compatível e telemetria suficiente. A previsão de refugo é experimental e fica desativada por padrão. |
| **Buscar ordens no Odoo** | Busca as MOs confirmadas com componentes disponíveis. Despacha para o MySQL as WOs que estão prontas e cujas operações anteriores já terminaram. O botão busca as ordens elegíveis, independentemente da linha selecionada. |
| **Atualizar agora** | Recarrega a lista de ordens do MySQL. A sincronização periódica roda em segundo plano. |
| **Confirmar consumo…** | Permite informar o consumo real quando há uma proposta de conciliação para a WO selecionada. |

Os eventos são associados à WO pela **máquina e pelo intervalo de execução**, no horário do MySQL. Se duas WOs puderem corresponder ao mesmo evento, o painel sinaliza a associação como ambígua. No filtro personalizado, use `AAAA-MM-DD` ou `AAAA-MM-DD HH:MM[:SS]`. Uma data sem hora no campo final inclui o dia inteiro; quando há hora, o limite final é exclusivo.

### Fluxo de produção e fechamento

1. O painel consulta a MO no Odoo e insere no MySQL as WOs liberadas. Em um roteiro com dependências, só libera a próxima operação após verificar as anteriores no Odoo. A quantidade da próxima WO é limitada pelas peças aprovadas das etapas que a abastecem.
2. A fábrica simulada registra o andamento e a classificação das peças no MySQL. O painel sincroniza o início e, durante a produção, a quantidade aprovada com a WO no Odoo.
3. Quando a fábrica solicita a finalização, o painel confere as contagens e conclui a WO no Odoo. Uma WO intermediária pode ser finalizada enquanto a MO permanece aberta para as demais operações.
4. Na última operação, o painel fecha a MO, confere a produção bruta e registra ou reaproveita a baixa de sucata vinculada à WO. A última WO só é marcada como finalizada no MySQL depois das verificações do fechamento e do refugo.

| `wo.wo_status` | Estado exibido | Tratamento |
| ---: | --- | --- |
| `0` | Aguardando | WO despachada, aguardando início na fábrica. |
| `1` | Início solicitado | O painel inicia a WO no Odoo. Após confirmação, registra `2` no MySQL. |
| `2` | Em produção | O painel acompanha a produção e sincroniza as peças aprovadas com o Odoo. |
| `3` | Finalização solicitada | O painel tenta fechar o fluxo. Conforme a pendência, a interface pode mostrar **Confirmar consumo**, **Consumo confirmado** ou o erro no detalhe da linha. |
| `4` | Finalizada | Sincronização daquela WO concluída. |

`part.status = 1` indica peça aprovada e `part.status = 0` indica refugo. Na validação de uma MO de uma operação, a WO informa o total de aprovadas, a MO informa o total bruto processado, e a sucata registra as unidades refugadas.

### Confirmação de consumo

Se a WO mostrar **Confirmar consumo**, selecione a linha e clique em **Confirmar consumo…**. Confira o componente e digite a quantidade **realmente consumida**, incluindo o material utilizado nas peças refugadas. Por exemplo, 98 peças aprovadas e 2 refugadas correspondem a 100 unidades do componente **se** cada uma das 100 peças tiver consumido uma unidade.

O ajuste pelo painel cobre uma MO com uma única operação, um componente sem rastreio, mesma unidade de medida e consumo de uma unidade de componente por peça, com o lote planejado todo processado. O painel verifica a proposta e o saldo antes de ajustar o Odoo. Se os dados mudarem ou a divergência não se enquadrar, consulte a mensagem da linha e confira os movimentos da MO no Odoo. Contagens acima da quantidade despachada bloqueiam o fechamento até que a divergência seja apurada.

## 2. Instalação

### Pré-requisitos

- **Python 3.10 ou superior**, com Tkinter disponível e terminal na pasta `smarters-smart`.
- **Fábrica Simulada v2** instalada conforme o guia da disciplina, com o banco **MySQL** e os cadastros de fábrica, área e máquinas já preparados.
- **Odoo do grupo** com acesso à API JSON-2, chave válida, produtos, listas de materiais e centros de trabalho configurados. O código do centro de trabalho no Odoo deve corresponder a um `maquina.cod` do MySQL.
- O usuário MySQL deve conseguir consultar as tabelas, inserir em `mo` e `wo` e atualizar `wo.wo_status`. A chave do Odoo deve permitir consultar a manufatura e o estoque, iniciar e finalizar WOs, fechar MOs, ajustar consumo e criar e validar sucata.

### Bibliotecas

| Biblioteca | Necessária para | Finalidade |
| --- | --- | --- |
| `requests` | Painel e validação | Chamadas HTTP à API do Odoo. |
| `mysql-connector-python` | Painel, diagnósticos e treino | Conexão com o MySQL. |
| `python-dotenv` | Configuração | Leitura do arquivo `.env`. |
| `tkinter` / `ttk` | Painel desktop | Interface gráfica. Faz parte da distribuição do Python com suporte a Tcl/Tk; não se instala via `pip`. |
| `numpy`, `pandas`, `scikit-learn`, `joblib` | Previsões e treino, opcionais | Transformar telemetria, treinar ou executar modelos e gravar artefatos. |

No **Windows PowerShell**, crie o ambiente virtual e instale as bibliotecas do projeto:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m tkinter
```

`python -m tkinter` deve abrir uma janela de teste; feche-a antes de abrir o painel. Em Linux ou macOS, use `python3 -m venv .venv` e `source .venv/bin/activate`, depois execute os dois últimos comandos. Se o Tkinter estiver ausente, habilite o suporte a Tcl/Tk na instalação do Python. Se o PowerShell não permitir a ativação, execute o interpretador do ambiente virtual diretamente:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

Caso o pacote de atualização não inclua o `requirements.txt`, mantenha o da raiz do projeto. O conteúdo necessário para a operação básica é:

```text
requests>=2.31,<3
mysql-connector-python>=8.3,<10
python-dotenv>=1.0,<2
```

Para habilitar os módulos de previsão e treino, mantenha `models/train_models.py` na pasta do projeto e instale, no mesmo ambiente virtual:

```powershell
python -m pip install numpy pandas scikit-learn joblib
```

### Configuração

Crie o arquivo **`.env` na mesma pasta de `main.py`**. Substitua os valores de exemplo pelos dados do grupo. Mantenha esse arquivo fora do repositório e do pacote de entrega.

```dotenv
FILIAL=smart
API_KEY=chave_da_api_do_grupo
DB_HOST=host_do_mysql
DB_USER=usuario_do_mysql
DB_PASSWORD=senha_do_mysql
DB_NAME=banco_da_fabrica
POLL_SECONDS=5
```

| Variável | Comportamento |
| --- | --- |
| `FILIAL` | O padrão é `smart`. É usada para montar os valores padrão de `ODOO_URL` e `ODOO_DB`. |
| `ODOO_URL` | Defina se a URL base do grupo não seguir `https://edu-smarters-{FILIAL}.odoo.com`. Use a URL sem `/json/2`. |
| `ODOO_DB` | Defina se o banco do Odoo não seguir `edu-smarters-{FILIAL}`. É diferente do `DB_NAME` do MySQL. |
| `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | Configuração do MySQL. Se o `.env` antigo usar `host`, `user`, `password`, `database`, mantenha apenas um formato para evitar conflito. |
| `POLL_SECONDS` | Intervalo entre ciclos, em segundos: padrão `5`, mínimo `2`. |
| `SMARTERS_VALIDADE_LEITURA_SEGUNDOS` | Idade máxima de uma leitura recente na aba Máquinas. Padrão: `30`. |
| `SMARTERS_MODELOS_DIR` | Pasta opcional dos modelos temporais. Padrão: `models/`. Caminhos relativos partem da raiz do projeto. |
| `SMARTERS_REFUGO_EXPERIMENTAL` | Padrão `0`. Use `1` somente para exibir a previsão experimental quando o artefato estiver disponível. |

## 3. Execução e verificação

Execute os comandos na raiz do projeto, com o ambiente virtual aberto.

### Diagnosticar o banco antes de abrir o painel

```powershell
python main.py --diagnostico-mysql
```

A saída mostra o DDL real (`SHOW CREATE TABLE`), os resultados das verificações de colunas e relacionamentos e a cobertura dos dados do simulador. Esse modo só consulta o MySQL e não exige chave do Odoo.

### Rodar um lote

1. Confirme uma MO no Odoo com componentes disponíveis. Para um primeiro ensaio, use uma MO de roda ou truck com uma única operação.
2. Inicie o painel com `python main.py`. Clique em **Buscar ordens no Odoo** para despachar. Deixe a Fábrica Simulada v2 em execução e acompanhe a WO no painel.
3. Confira a atualização das contagens e, se houver um evento no período, verifique a aba **Eventos**. Se houver solicitação, confirme o consumo no painel.
4. Aguarde o fechamento da MO e a baixa de refugo, quando houver. Mantenha uma única instância do painel por fábrica/Odoo para evitar tentativas concorrentes de sincronização.

### Validar o fechamento de uma ordem

```powershell
python validar_mo_smarters.py --mo 48
```

Troque `48` pelo ID interno da MO que quer validar. A consulta **não altera dados** e é destinada a uma MO com uma única WO. **Fechamento conferido** significa que MO e WO estão nos estados esperados, as contagens conferem e há uma única baixa validada se a produção registrou refugo, ou nenhuma se não houve refugo. Para ensaios com várias operações, confira as dependências e os estados de cada WO no painel e no Odoo.

Para consultar horários, quantidade de peças, telemetria e eventos da máquina no intervalo de uma MO, use:

```powershell
python main.py --diagnostico-mysql --mo 48
```

### Usar os modelos temporais (opcional)

A aba **Previsões** procura `modelo_alarme_temporal.joblib` e, se habilitado, `modelo_refugo_temporal.joblib` em `models/` ou em `SMARTERS_MODELOS_DIR`. O monitoramento das ordens, os eventos e o refugo **observado** funcionam sem esses artefatos. Os escores de previsão são informativos e não comandam a fábrica nem alteram o estoque.

Se precisar treinar, primeiro diagnostique a cobertura dos dados. Para avaliar novos modelos sem sobrescrever os ativos, salve-os em uma pasta de candidatos:

```powershell
python -m models.train_models --diagnostico
python -m models.train_models --saida models/candidatos
```

O treino lê o histórico do MySQL e grava os artefatos localmente. Pode não salvar um modelo quando não há dados suficientes para treinamento e validação. Para comparar candidatos a refugo sem publicar artefatos, se `models/comparar_refugo.py` estiver instalado, use `python -m models.comparar_refugo`. Mantenha o refugo preditivo em modo experimental enquanto o teste não superar a referência por máquina.

## 4. Modelagem das tabelas

**Tabelas adicionais ao guia da Fábrica Simulada v2: nenhuma.** O software não cria tabelas nem executa migrações. Usa as tabelas de produção do Projeto 1 e as três tabelas de eventos e telemetria previstas para o Projeto 2: `log`, `log_type` e `process_data`. A confirmação de consumo usa os movimentos de estoque já existentes no Odoo e não requer tabela nova no MySQL.

| Tabela | Chave e campos usados | Vínculos e função |
| --- | --- | --- |
| `fabrica` | `cod` (PK), `nome` | Cadastro das fábricas. |
| `area` | `cod` (PK), `nome`, `fabrica_cod` | `fabrica_cod` → `fabrica.cod`. |
| `maquina` | `cod` (PK), `nome`, `area_cod` | `area_cod` → `area.cod`. `cod` corresponde ao código do centro de trabalho no Odoo. |
| `mo` | `id` (PK), `prod_cod`, `mp_cod`, `quant`, `due_date`, `status` | Ordem de produção. `id` é o ID interno da MO do Odoo. |
| `wo` | `id` (PK), `mo_id`, `maquina_cod`, `prod_cod`, `mp_cod`, `quant`, `wo_status`, `start_time`, `end_time` | `mo_id` → `mo.id`; `maquina_cod` → `maquina.cod`. `id` é o ID interno da WO do Odoo. |
| `part` | `barcode` (PK), `wo_id`, `timestamp`, `status` | `wo_id` → `wo.id`. Peças registradas pela fábrica, com horário e classificação. |
| `log_type` | `id` (PK), `type` | Catálogo de tipos de evento. |
| `log` | `id` (PK), `timestamp`, `descricao`, `maquina_cod`, `log_type_id` | `maquina_cod` → `maquina.cod`; `log_type_id` → `log_type.id`. Histórico de eventos por máquina. |
| `process_data` | `id` (PK), `timestamp`, `maquina_cod`, `cod_alarme` e leituras de sensores | `maquina_cod` → `maquina.cod`. Telemetria, incluindo temperatura, torque e corrente nos grupos `x`, `y`, `z` e `sp`, além de `pressao` e `vibr`. |

Os oito vínculos da tabela acima são conferidos pelo diagnóstico. Para tipos SQL, índices e regras de nulabilidade, use o DDL emitido por `python main.py --diagnostico-mysql`. As tabelas opcionais de manutenção e documentação do diagrama da disciplina não são necessárias para este software.

### Dados no Odoo

A integração usa a API JSON-2. `mrp.production` fornece as MOs; `mrp.workorder` fornece as operações, dependências e quantidades; `mrp.workcenter` fornece os códigos das máquinas. `stock.move`, `stock.move.line` e `stock.quant` sustentam as verificações de consumo e saldo. `stock.scrap` registra a baixa de refugo, com vínculo à MO, à WO e ao produto acabado. O painel usa esses modelos existentes no Odoo.

## 5. Diagnóstico rápido

| Sintoma | O que conferir |
| --- | --- |
| O painel não abre ou informa `ModuleNotFoundError` | Use o Python do ambiente virtual, confira a instalação das bibliotecas e execute `python -m tkinter`. |
| Não conecta ao MySQL | Confira o `.env`, o endereço do servidor, a rede e as permissões. Rode o diagnóstico para localizar colunas ou vínculos ausentes. |
| A MO não aparece no painel | Confira se está confirmada no Odoo, se há componentes disponíveis e se a WO está pronta com um centro de trabalho mapeado. Clique em **Buscar ordens no Odoo**. |
| A MO está **A fechar** ou o teste não passa | Selecione a WO e leia o detalhe. Verifique se falta confirmar o consumo, se as contagens excedem o despachado ou se o Odoo retornou uma exigência para o fechamento. Depois repita o verificador. |
| Máquina sem leitura recente ou Eventos vazio | Confira se a fábrica simulada está registrando dados no mesmo banco e se a máquina e o período dos filtros estão corretos. Uma execução normal pode não gerar eventos. |
| Previsão indisponível | Confira as dependências opcionais, a pasta e o formato do artefato e a existência de telemetria recente. |

**Referências do esquema:** guia de instalação da Fábrica Simulada v2 e diagrama *Modelagem ER das tabelas de integração com a fábrica* (Smart Operations — Descrição do Projeto Final, p. 23).