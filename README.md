# Gestão de Produção | Odoo e MySQL

Aplicação desktop em Python para consultar ordens de produção no Odoo, gravar as ordens no MySQL e acompanhar, pela interface gráfica, o estado das ordens de trabalho e a contagem de peças aprovadas e refugadas.

## 1. Requisitos

- Python 3.10 ou superior.
- MySQL acessível pela máquina onde a aplicação será executada, com o esquema e as tabelas descritas neste documento.
- Instância Odoo acessível pela rede, com uma chave de API autorizada a consultar e atualizar os modelos utilizados.
- Tkinter, incluído na maioria das instalações de Python. Em algumas distribuições Linux, instale também o pacote do sistema `python3-tk`.

## 2. Instalação

Na pasta onde estão `main.py` e `requirements.txt`, crie um ambiente virtual e instale as dependências:

```bash
python -m venv .venv
```

**Windows:**

```powershell
.venv\Scripts\activate
python -m pip install -r requirements.txt
```

**Linux/macOS:**

```bash
source .venv/bin/activate
python -m pip install -r requirements.txt
```

As bibliotecas externas declaradas em `requirements.txt` são:

| Biblioteca | Uso |
|---|---|
| `requests` | Chamadas HTTP à API JSON-2 do Odoo. |
| `mysql-connector-python` | Conexão e consultas ao MySQL. |
| `python-dotenv` | Carregamento das configurações do arquivo `.env`. |

`tkinter`, `threading`, `queue`, `datetime`, `re` e os demais módulos usados na interface e no processamento fazem parte da biblioteca padrão do Python.

```txt
requests>=2.31,<3
mysql-connector-python>=8.3,<10
python-dotenv>=1.0,<2
```

## 3. Configuração

Crie um arquivo `.env` na pasta de execução. Não compartilhe esse arquivo nem envie a chave de API ou a senha do banco ao repositório.

```dotenv
FILIAL=smart
API_KEY=sua_chave_de_api_odoo
host=seu_host_mysql
user=seu_usuario_mysql
password=sua_senha_mysql
database=nome_do_banco
POLL_SECONDS=5
```

Variáveis opcionais:

| Variável | Padrão | Descrição |
|---|---|---|
| `ODOO_URL` | `https://edu-smarters-{FILIAL}.odoo.com` | URL base do Odoo. Informe-a se o ambiente tiver outro endereço. |
| `ODOO_DB` | `edu-smarters-{FILIAL}` | Nome do banco Odoo enviado no cabeçalho da API. |
| `DB_HOST`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` | — | Alternativas em maiúsculas às variáveis MySQL `host`, `user`, `password`, `database`. Se os dois formatos forem definidos, o formato em minúsculas tem prioridade. |
| `POLL_SECONDS` | `5` | Intervalo de atualização do monitoramento. O programa aplica o mínimo de 2 segundos. |

Execute a aplicação com:

```bash
python main.py
```

## 4. Interface e funcionamento

A janela exibe as ordens de trabalho encontradas no MySQL, com MO, máquina, produto, quantidade, status e contadores de peças aprovadas e refugadas. Os dados são atualizados em segundo plano, sem bloquear a interface.

- **Buscar ordens no Odoo:** consulta MOs confirmadas com disponibilidade de componentes, obtém suas WOs e insere os registros no MySQL. A inserção usa `INSERT IGNORE`, portanto registros existentes não são atualizados por essa ação.
- **Atualizar agora:** solicita uma leitura imediata do MySQL.
- **Monitoramento periódico:** lê `wo` e `part`, atualiza os números mostrados e propaga ao Odoo as transições solicitadas pelo chão de fábrica.

### Estados de WO observados pelo software

| `wo_status` | Significado utilizado na interface | Ação de integração |
|---:|---|---|
| 0 | Aguardando | Nenhuma chamada de mudança de estado ao Odoo. |
| 1 | Início solicitado | Chama `mrp.workorder.button_start`; se a chamada funcionar, grava status 2 no MySQL. |
| 2 | Em produção | Continua exibindo os contadores de qualidade. |
| 3 | Finalização solicitada | Registra refugos, atualiza `qty_producing`, finaliza a WO e, quando não restarem outras WOs pendentes da MO, marca a MO como concluída. Em seguida, grava status 4 no MySQL. |
| 4 | Finalizada | Estado terminal para o monitoramento desta WO. |

A aplicação interpreta `part.status = 1` como peça aprovada e `part.status = 0` como refugo. Outros valores não entram nesses dois contadores.

## 5. Modelagem lógica do MySQL

O modelo abaixo contém somente as colunas utilizadas ou inseridas pelo código. Os vínculos são **lógicos, inferidos das consultas e dos dados gravados**; confirme no banco se existem constraints `PRIMARY KEY` e `FOREIGN KEY` e quais são os tipos reais.

```mermaid
erDiagram
    FABRICA ||--o{ AREA : possui
    AREA ||--o{ MAQUINA : contem
    MAQUINA ||--o{ WO : executa
    MO ||--o{ WO : agrupa
    WO ||--o{ PART : registra

    FABRICA {
        string cod "identificador observado"
        string nome
    }
    AREA {
        string cod "identificador observado"
        string nome
        string fabrica_cod "referencia logica"
    }
    MAQUINA {
        string cod "identificador observado"
        string nome
        string area_cod "referencia logica"
    }
    MO {
        int id "identificador odoo"
        string prod_cod
        string mp_cod
        int quant
        date due_date
        int status
    }
    WO {
        int id "identificador odoo"
        int mo_id "referencia logica"
        string maquina_cod "referencia logica"
        int quant
        string prod_cod
        string mp_cod
        int wo_status
    }
    PART {
        int wo_id "referencia logica"
        int status
    }
```

### Campos observados por tabela

| Tabela | Campos usados | Função no software |
|---|---|---|
| `fabrica` | `cod`, `nome` | Cadastro estático de fábrica. O notebook previa inserir `smt_001` e `smarters-smart`, mas essa rotina estava desativada (`has_run = True`). O `main.py` não cria nem popula esse cadastro. |
| `area` | `cod`, `nome`, `fabrica_cod` | Cadastro estático da área de manufatura; também era inserido pela rotina de setup desativada no notebook. |
| `maquina` | `cod`, `nome`, `area_cod` | Cadastro estático das máquinas `CU10`, `ET10`, `MT10` e `TR10`, conforme a rotina de setup do notebook. O código de integração espera encontrar máquinas correspondentes ao código de centro de trabalho do Odoo. |
| `mo` | `id`, `prod_cod`, `mp_cod`, `quant`, `due_date`, `status` | Cabeçalho da ordem de produção. `id` é o ID da MO no Odoo. |
| `wo` | `id`, `mo_id`, `maquina_cod`, `quant`, `prod_cod`, `mp_cod`, `wo_status` | Ordem de trabalho associada a uma MO e a uma máquina. `id` é o ID da WO no Odoo. |
| `part` | `wo_id`, `status` | Registros de peças associados à WO; o software agrupa por status para obter os totais aprovados e refugados. O notebook e o `main.py` não mostram a definição completa dessa tabela. |

**Observação sobre datas:** o código mapeia o campo Odoo `mrp.production.date_start` para a coluna MySQL `mo.due_date`, usando somente a parte `AAAA-MM-DD`. Confirme com o grupo se essa coluna deve realmente receber a data de início ou se o mapeamento precisa ser corrigido para a data planejada de entrega.

### DDL a confirmar antes da implantação

O código depende das tabelas `fabrica`, `area`, `maquina`, `mo`, `wo` e `part` já existirem. Antes de executar, confirme no DDL do projeto:

1. Tipos, tamanhos e nulabilidade de cada coluna usada.
2. Chaves primárias de `cod`/`id` e as chaves estrangeiras de `fabrica_cod`, `area_cod`, `mo_id`, `maquina_cod` e `wo_id`.
3. Se `part` tem outras colunas obrigatórias ou triggers que precisam ser considerados pelo produtor de dados.
4. A existência dos cadastros de fábrica, área e máquinas. A rotina de setup do notebook não é executada pelo `main.py`.

## 6. Modelagem da integração com o Odoo

O Odoo é acessado por chamadas HTTP ao endpoint JSON-2 no formato `/{model}/{method}`. A autenticação usa `API_KEY` como bearer token; o nome do banco é enviado em `X-Odoo-Database`.

| Modelo Odoo | Campos lidos ou gravados | Uso |
|---|---|---|
| `mrp.workcenter` | Leitura: `id`, `code` | Monta o mapa entre o ID do centro de trabalho no Odoo e o código da máquina no MySQL. |
| `mrp.production` | Leitura: `id`, `name`, `state`, `product_id`, `product_qty`, `date_start`, `move_raw_ids`, `workorder_ids`, `components_availability_state`, `qty_producing`. | Localiza MOs confirmadas e disponíveis; extrai produto, quantidade, data, matérias-primas e WOs. Na finalização grava `qty_producing`; no fim do fluxo chama `button_mark_done`. Para registrar refugo, consulta `product_id`. |
| `mrp.workorder` | Leitura: `id`, `name`, `workcenter_id`, `state`, `qty_production`. | Obtém as WOs da MO e os dados necessários para despachar ao MySQL. Na execução chama `button_start` ou `button_finish`. |
| `stock.move` | Leitura: `id`, `product_id` | Consulta os movimentos de matéria-prima da MO e extrai o código do primeiro produto encontrado. |
| `stock.scrap` | Criação de `production_id`, `product_id`, `scrap_qty`; validação do registro criado. | Registra e valida o refugo no Odoo quando a WO chega ao estado 3 com refugos. |

### Mapeamento de identificadores

- MO: `mrp.production.id` → `mo.id` e `wo.mo_id`.
- WO: `mrp.workorder.id` → `wo.id`.
- Máquina: `mrp.workcenter.code` → `wo.maquina_cod`.
- Produto final e matéria-prima: nomes dos produtos do Odoo são convertidos em códigos pelo texto entre colchetes, quando disponível; o código é limitado a 10 caracteres.
- Quantidade da MO: `mrp.production.product_qty` → `mo.quant`.
- Quantidade da WO: `mrp.workorder.qty_production` → `wo.quant`, com fallback para a quantidade da MO.

O código não mantém uma cópia integral dos registros Odoo no MySQL: ele grava os identificadores e os campos necessários à gestão da produção e consulta o Odoo novamente para executar transições e registrar refugo.

## 7. Permissões e operação

A chave Odoo precisa ter acesso de leitura aos modelos e campos consultados, além das permissões necessárias para executar `button_start`, `button_finish`, `write`, criar/validar `stock.scrap` e `button_mark_done`. O usuário MySQL precisa ler `wo`, `mo` e `part`; inserir em `mo` e `wo`; e atualizar `wo.wo_status`.

As chamadas de finalização alteram dados de produção e estoque no Odoo. Teste primeiro com uma base de homologação e confirme o mapeamento de códigos, permissões, status e regras de refugo com o grupo responsável pelo banco e pela instância Odoo.