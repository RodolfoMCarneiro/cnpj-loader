# cnpj-loader

Job em Python que baixa os arquivos de **Estabelecimentos** dos dados abertos do CNPJ (Receita Federal) e os carrega, todo mês e em modo full, em um **MongoDB**. Os leitores consultam sempre a view `estabelecimentos`, que só passa a apontar para os dados novos depois que a carga é validada.

Inclui o Terraform de uma implementação de referência na AWS (AWS Batch + S3 + Secrets Manager), mas o código não depende de nuvem: é um container configurado por variáveis de ambiente.

Detalhes técnicos (formato da origem, regras de transformação, validação, troca, decisões de desenho) estão em [`docs/arquitetura.md`](docs/arquitetura.md).

## Sumário

- [O que faz e o que não faz](#o-que-faz-e-o-que-não-faz)
- [Como funciona](#como-funciona)
- [O que é gravado no MongoDB](#o-que-é-gravado-no-mongodb)
- [Pré-requisitos](#pré-requisitos)
- [Uso local](#uso-local)
- [Subcomandos](#subcomandos)
- [Códigos de saída e logs](#códigos-de-saída-e-logs)
- [Variáveis de ambiente](#variáveis-de-ambiente)
- [Prévia (sem MongoDB)](#prévia-sem-mongodb)
- [Permissões no MongoDB](#permissões-no-mongodb)
- [Deploy na AWS](#deploy-na-aws)
- [Operação](#operação)
- [Desenvolvimento e testes](#desenvolvimento-e-testes)
- [Licença](#licença)

## O que faz e o que não faz

Faz:

- Descobre sozinho a competência (mês) mais recente publicada pela Receita e baixa **todos** os `Estabelecimentos<n>.zip` dela.
- Carrega os estabelecimentos em uma collection versionada por competência (`estabelecimentos_AAAAMM`), em **modo full** (a cada mês, uma collection nova e completa).
- **Valida** a carga antes de expô-la (contagem, proporção de linhas rejeitadas, comparação com o mês anterior e amostra de documentos).
- Só depois da validação, cria os índices e **troca a view** `estabelecimentos` para a collection nova. Se a validação falhar, a view continua no mês anterior.
- Mantém a collection anterior para **rollback** instantâneo (`swap --to`).
- É **idempotente**: pode ser interrompido e reexecutado em qualquer ponto sem duplicar dados.
- Gera, opcionalmente, uma **prévia** em arquivos (JSON Lines) com exatamente o que seria inserido, sem tocar no MongoDB.

Não faz:

- Não carrega Empresas, Sócios, Simples nem as tabelas de domínio (CNAE, municípios, países, motivos): os códigos ficam como vêm da origem.
- Não faz carga incremental: cada competência é carregada inteira.
- Não usa sharding, Atlas Search nem change streams.
- Não cria a rede, os buckets, as chaves KMS nem o segredo na AWS: o Terraform usa recursos que já existem (ver [Deploy na AWS](#deploy-na-aws)).

### Fonte dos dados

Os arquivos vêm do compartilhamento público da Receita Federal (`https://arquivos.receitafederal.gov.br/index.php/s/YggdBLfdninEJX9`), lido pelo **WebDAV público** desse compartilhamento, sem autenticação:

```
https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9
```

A raiz tem uma pasta por competência (`AAAA-MM/`). Cada competência tem vários zips de Estabelecimentos (cerca de 5,5 GB no total e 60–70 milhões de linhas), cada um com um CSV latin-1, separado por `;`, sem cabeçalho, com 30 colunas. A publicação é mensal e **sem data fixa**, por isso o job é agendado diariamente e só trabalha quando aparece competência nova. O endereço pode ser trocado pela variável `SOURCE_BASE_URL`.

## Como funciona

O subcomando `run` executa o fluxo completo:

```
detectar → baixar → carregar → validar → indexar → trocar a view → registrar
```

1. **Detectar**: lista a origem e pega a maior pasta `AAAA-MM`. Se ela já foi carregada, sai com sucesso sem fazer nada.
2. **Baixar**: baixa cada zip para o disco local (`WORK_DIR`), com retry e retomada, confere tamanho e integridade e copia para o storage raw (`RAW_STORAGE_URL`). Zips já presentes no storage com o mesmo tamanho não são baixados de novo.
3. **Carregar**: um processo por zip (até `WORKERS` em paralelo) lê o CSV em streaming e insere em `estabelecimentos_AAAAMM` em lotes. O progresso de cada arquivo fica em `carga_controle`; arquivos já concluídos são pulados numa reexecução.
4. **Validar**: quatro verificações (ver [Operação](#falha-de-validação)). Se alguma falhar, o job para aqui e a view não muda.
5. **Indexar**: cria os índices `cnpj_basico`, `cnae_principal` e `endereco.uf` na collection nova.
6. **Trocar**: aponta a view `estabelecimentos` para a collection nova.
7. **Registrar**: grava em `carga_controle` a collection ativa e a anterior e marca a competência como `concluida`.

Arquitetura completa e regras de cada passo: [`docs/arquitetura.md`](docs/arquitetura.md), seções 4 a 8.

## O que é gravado no MongoDB

No database configurado (`MONGODB_DB`):

| Nome | Tipo | Conteúdo |
|---|---|---|
| `estabelecimentos_AAAAMM` | collection | Os estabelecimentos de uma competência (ex.: `estabelecimentos_202611`). Uma por competência carregada. |
| `estabelecimentos` | view | Aponta para a collection da competência ativa. **É o que os consumidores devem ler.** Usa os índices da collection de origem. |
| `carga_controle` | collection | Estado do job: um documento por competência (status e contadores por arquivo) e o documento `_estado` com a collection ativa e a anterior. |

Exemplo de documento (valores fictícios):

```json
{
  "_id": "12ABC34501DE35",
  "cnpj_basico": "12ABC345",
  "matriz_filial": 1,
  "nome_fantasia": "EXEMPLO",
  "situacao": { "codigo": "02", "data": "2015-03-10", "motivo": "00" },
  "data_inicio_atividade": "2015-03-10",
  "cnae_principal": "6201501",
  "cnaes_secundarios": ["6202300", "6311900"],
  "endereco": {
    "tipo_logradouro": "RUA", "logradouro": "EXEMPLO", "numero": "100",
    "bairro": "CENTRO", "cep": "01001000", "uf": "SP", "municipio": "7107"
  },
  "contato": { "ddd_1": "11", "telefone_1": "30000000", "email": "contato@exemplo.com.br" }
}
```

- `_id` é o CNPJ completo (14 caracteres). **CNPJ é sempre string**: preserva zeros à esquerda e aceita o CNPJ alfanumérico.
- Datas são strings `AAAA-MM-DD`; datas zeradas ou inválidas na origem ficam ausentes.
- Campos vazios não são gravados; subdocumentos vazios também não (ex.: sem situação especial, não existe `situacao_especial`).
- E-mail em minúsculas; demais textos como vêm, sem espaços nas pontas.
- Linhas malformadas (colunas ≠ 30, CNPJ com tamanho errado, matriz/filial não numérico) são rejeitadas, contadas e logadas, sem derrubar a carga.

Layout completo, mapeamento coluna → campo e documento com todos os campos: [`docs/arquitetura.md`](docs/arquitetura.md), seção 3.

## Pré-requisitos

Para rodar localmente:

- **Docker** (com Docker Compose v2) e **git**. Nada do projeto é instalado no sistema operacional: build, testes, lint, CLI e Terraform rodam em containers.
- Para uma carga real: acesso à internet (origem da Receita) e cerca de 15 GB livres no volume de dados (zips da competência + cópia no storage raw, se for em disco local).

Para carregar dados de verdade:

- Um **MongoDB** acessível pelo job: gerenciado (ex.: MongoDB Atlas) ou próprio, com um usuário de carga (ver [Permissões no MongoDB](#permissões-no-mongodb)). Para o volume completo, use um tier com CPU dedicada (no Atlas, M30 ou superior) e disco para **duas cópias** da collection mais os índices.

Para o deploy na AWS:

- Uma conta AWS com credenciais que possam criar os recursos do Terraform (IAM, Batch, ECR, EventBridge, CloudWatch, SNS).
- Recursos que **já precisam existir**: VPC com subnets privadas saindo por NAT de IP fixo, bucket raw, bucket da prévia, chaves KMS e o segredo com a URI do MongoDB no Secrets Manager (detalhes em [Recursos que precisam existir](#recursos-que-precisam-existir)).

## Uso local

Todos os comandos abaixo são executados na raiz do repositório.

### 1. Clonar e construir

```bash
git clone https://github.com/RodolfoMCarneiro/cnpj-loader.git
cd cnpj-loader

docker compose build dev        # ambiente de desenvolvimento e testes
docker build -t cnpj-loader .   # imagem de produção
```

O `docker-compose.yml` define dois serviços: `dev` (Python 3.12 com as dependências; o código é montado como volume) e `mongo` (MongoDB 8, **sem portas publicadas no host**, acessível só pela rede do compose como `mongodb://mongo:27017`).

### 2. Rodar os testes

```bash
docker compose run --rm dev pytest -m "not integration"   # unitários
docker compose run --rm dev pytest -m integration         # integração (sobe o mongo do compose)
docker compose run --rm dev ruff check .
docker compose run --rm dev ruff format --check .
```

Nenhum teste acessa a internet ou serviços de nuvem. Mais detalhes em [Desenvolvimento e testes](#desenvolvimento-e-testes).

### 3. Ver a ajuda do CLI

```bash
docker run --rm cnpj-loader --help                 # imagem de produção
docker compose run --rm dev python -m cnpj_loader.cli --help
docker run --rm cnpj-loader swap --help            # ajuda de um subcomando
```

### 4. Experimentar sem internet, com a amostra

O repositório traz um zip de amostra (`tests/fixtures/Estabelecimentos_amostra.zip`, 254 linhas anonimizadas no formato da Receita). Com ele dá para exercitar `load`, `validate`, `swap` e o rollback contra o MongoDB do compose, sem acessar a origem:

```bash
# Variáveis para o serviço dev (o mongo do compose não tem senha).
DEMO="-e MONGODB_URI=mongodb://mongo:27017 -e MONGODB_DB=demo -e RAW_STORAGE_URL=file:///tmp/raw -e WORKERS=2"

# Carga da amostra como se fosse a competência 2026-11
docker compose run --rm $DEMO dev python -m cnpj_loader.cli load --competencia 2026-11 tests/fixtures/Estabelecimentos_amostra.zip
docker compose run --rm $DEMO dev python -m cnpj_loader.cli validate --competencia 2026-11
docker compose run --rm $DEMO dev python -m cnpj_loader.cli swap --competencia 2026-11

# Consultar pela view
docker compose exec mongo mongosh demo --quiet --eval 'db.estabelecimentos.countDocuments()'
docker compose exec mongo mongosh demo --quiet --eval 'printjson(db.estabelecimentos.findOne())'
docker compose exec mongo mongosh demo --quiet --eval 'printjson(db.carga_controle.find().toArray())'

# Uma segunda "competência", troca e rollback
docker compose run --rm $DEMO dev python -m cnpj_loader.cli load --competencia 2026-12 tests/fixtures/Estabelecimentos_amostra.zip
docker compose run --rm $DEMO dev python -m cnpj_loader.cli swap --competencia 2026-12
docker compose run --rm $DEMO dev python -m cnpj_loader.cli swap --to estabelecimentos_202611
docker compose exec mongo mongosh demo --quiet --eval 'printjson(db.getCollectionInfos({name: "estabelecimentos"})[0].options)'

# Encerrar e apagar os dados da demonstração
docker compose down -v
```

### 5. Executar contra a origem real

Exige internet e um MongoDB acessível a partir da sua máquina (no Atlas, libere o seu IP na allowlist). Use a imagem de produção, um volume para os dados e storage em disco (`file://`). As variáveis são passadas pelo nome (`-e NOME`), com o valor vindo do shell, para a URI não ficar gravada em arquivo:

```bash
read -rs MONGODB_URI && export MONGODB_URI      # cole a URI (não aparece na tela nem no histórico)
export MONGODB_DB=receita
export RAW_STORAGE_URL=file:///data/raw          # zips copiados para o próprio volume
export PREVIA_STORAGE_URL=file:///data/saida-previa   # só para a prévia (fora de WORK_DIR/previa)

docker volume create cnpj-dados

# Fluxo completo (detectar, baixar ~5,5 GB, carregar, validar, indexar, trocar)
docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL -e WORKERS=4 \
  -v cnpj-dados:/data cnpj-loader run
echo $?   # 0 = sucesso ou nada a fazer
```

`WORK_DIR` é `/data` por padrão; a imagem roda como UID 1000, dono de `/data`, e um volume nomeado novo herda essa permissão. Ajuste `WORKERS` à CPU e à memória disponíveis (cada worker processa um zip). Os demais subcomandos seguem o mesmo padrão; veja os exemplos a seguir.

## Subcomandos

Forma geral: `python -m cnpj_loader.cli <subcomando> [opções]` (na imagem de produção, o `ENTRYPOINT` já é o CLI e o comando padrão é `run`). Nos exemplos, `docker run ... cnpj-loader` é a imagem de produção com as variáveis e o volume do item anterior.

| Subcomando | O que faz | Variáveis exigidas |
|---|---|---|
| `run` | Fluxo completo (seção [Como funciona](#como-funciona)). É o que o agendamento executa. | `MONGODB_URI`, `MONGODB_DB`, `RAW_STORAGE_URL` |
| `download` | Baixa os zips da competência mais recente para `WORK_DIR/AAAA-MM/` e os copia para o storage raw. Não acessa o MongoDB, mas exige as mesmas variáveis. | idem |
| `load --competencia AAAA-MM <caminho>` | Carrega um zip, ou todos os `*.zip` de um diretório, em `estabelecimentos_AAAAMM`. Pula arquivos já concluídos. | idem |
| `validate --competencia AAAA-MM` | Roda as verificações da collection da competência. Reprovada: status `falha_validacao` e saída 1. | idem |
| `swap --competencia AAAA-MM` | Troca normal: valida, cria os índices, troca a view e marca a competência `concluida`. | idem |
| `swap --to estabelecimentos_AAAAMM` | Rollback: aponta a view para uma collection existente, **sem validar**. | idem |
| `previa [--competencia AAAA-MM]` | Baixa a competência e grava no storage os documentos que seriam inseridos, sem MongoDB. | `RAW_STORAGE_URL`, `PREVIA_STORAGE_URL` |

Exemplos:

```bash
docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL -v cnpj-dados:/data cnpj-loader run

docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL -v cnpj-dados:/data cnpj-loader download
# zips em /data/2026-11/ (WORK_DIR/AAAA-MM) e cópia em /data/raw/2026-11/

docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL -v cnpj-dados:/data cnpj-loader \
  load --competencia 2026-11 /data/2026-11

docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL cnpj-loader validate --competencia 2026-11

docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL cnpj-loader swap --competencia 2026-11

# Rollback para a collection anterior (o nome está em carga_controle, documento _estado, campo "anterior")
docker run --rm -e MONGODB_URI -e MONGODB_DB -e RAW_STORAGE_URL cnpj-loader swap --to estabelecimentos_202610

docker run --rm -e RAW_STORAGE_URL -e PREVIA_STORAGE_URL -v cnpj-dados:/data cnpj-loader previa --competencia 2026-11
```

`download` + `load` + `swap --competencia` equivalem ao `run` feito em partes, útil para depurar um passo isolado. O formato de `--competencia` (`AAAA-MM`, mês de 01 a 12) é validado pelo CLI.

## Códigos de saída e logs

| Código | Significado |
|---|---|
| `0` | Sucesso, ou nada a fazer (competência mais recente já carregada). |
| `1` | Falha: erro na carga de algum arquivo, validação reprovada, rollback recusado, erro inesperado, ou **nenhuma competência nova concluída há mais de 45 dias** (evento `sem_competencia_nova`, que serve de alerta de origem parada). |
| `2` | Erro de configuração (variável ausente ou inválida; a mensagem cita o nome da variável) ou argumentos inválidos. |

No `download`, uma falha levanta exceção (traceback no stderr) e a saída é 1.

Os logs são **JSON, uma linha por evento, no stdout**, com `horario` (UTC), `nivel`, `logger`, `evento` e o contexto (`competencia`, `arquivo`, contadores). Exceções aparecem só com tipo (`excecao`) e mensagem (`erro`); a URI do MongoDB nunca é logada. Exemplo real da demonstração acima:

```json
{"horario": "2026-12-03T12:55:26.510+00:00", "nivel": "INFO", "logger": "cnpj_loader.loader", "evento": "inicio_arquivo", "competencia": "2026-11", "arquivo": "Estabelecimentos_amostra.zip"}
{"horario": "2026-12-03T12:55:26.551+00:00", "nivel": "INFO", "logger": "cnpj_loader.loader", "evento": "fim_arquivo", "competencia": "2026-11", "arquivo": "Estabelecimentos_amostra.zip", "lidas": 254, "inseridas": 254, "duplicadas": 0, "rejeitadas": 0}
{"horario": "2026-12-03T12:55:27.768+00:00", "nivel": "INFO", "logger": "cnpj_loader.loader", "evento": "fim_carga", "competencia": "2026-11", "arquivos": 1, "pendentes": 1, "falhas": 0}
{"horario": "2026-12-03T12:55:33.416+00:00", "nivel": "INFO", "logger": "cnpj_loader.validate", "evento": "validacao_aprovada", "competencia": "2026-11"}
{"horario": "2026-12-03T12:55:33.516+00:00", "nivel": "INFO", "logger": "cnpj_loader.swap", "evento": "troca_concluida", "competencia": "2026-11"}
```

Eventos mais úteis para monitorar: `run_concluido`, `nada_a_fazer`, `validacao_reprovada` (com `verificacao` e `detalhe`), `falha_arquivo`, `falha_carga`, `falha_run`, `sem_competencia_nova`, `linha_rejeitada`, `origem_retry`. Lista completa por módulo: [`docs/arquitetura.md`](docs/arquitetura.md), seção 13.

## Variáveis de ambiente

Toda a configuração vem de variáveis de ambiente. Variável vazia conta como ausente; valor inválido encerra com saída 2 e uma mensagem que cita a variável.

| Variável | Obrigatória | Padrão / exemplo | Descrição |
|---|---|---|---|
| `MONGODB_URI` | sim, exceto em `previa` | `mongodb+srv://usuario:senha@cluster.exemplo.net/` | URI de conexão (deve começar com `mongodb://` ou `mongodb+srv://`). **Segredo**: injete pela plataforma (ex.: Secrets Manager); nunca grave em arquivo. Nunca aparece em log nem em mensagem de erro. |
| `MONGODB_DB` | sim, exceto em `previa` | `receita` | Database onde ficam as collections, a view e o controle. |
| `RAW_STORAGE_URL` | sim (todos os comandos) | `s3://bucket/raw`, `file:///data/raw` | Onde os zips baixados são guardados (`<url>/AAAA-MM/<zip>`). Qualquer URL do `fsspec`: `s3://`, `file://`, `abfs://` (com o extra `azure`). |
| `PREVIA_STORAGE_URL` | só em `previa` | `s3://bucket-da-previa/cnpj-loader/previa`, `file:///data/saida-previa` | Onde a prévia é gravada (`<url>/AAAA-MM/`). Os outros comandos não leem esta variável. Com `file://`, não pode ser `WORK_DIR/previa`, onde a prévia é gerada antes do envio. |
| `SOURCE_BASE_URL` | não | `https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9` | WebDAV público da Receita. Troque se o endereço mudar (deve começar com `http://` ou `https://`). |
| `WORK_DIR` | não | `/data` | Disco local: zips em `WORK_DIR/AAAA-MM/`, arquivos da prévia em `WORK_DIR/previa/AAAA-MM/`. |
| `WORKERS` | não | `8` | Processos em paralelo (um zip por processo), na carga e na prévia. Inteiro ≥ 1. |
| `BATCH_SIZE` | não | `5000` | Documentos por `insert_many`. Inteiro ≥ 1. |
| `MIN_RATIO_PREVIOUS` | não | `0.98` | Validação: a collection nova precisa ter ao menos esta fração do total da collection ativa. Entre 0 e 1. |
| `MAX_REJECTED_RATIO` | não | `0.0001` | Validação: proporção máxima de linhas rejeitadas (0,01%). Entre 0 e 1. Na prévia, só informativa. |
| `VALIDATION_SAMPLE` | não | `100` | Validação: quantos documentos aleatórios conferir. Inteiro ≥ 1. |
| `RETENTION` | não | `1` | Quantas collections versionadas manter além da ativa e da em carga. Com `1`, fica a anterior (para rollback) até a carga da competência seguinte. Inteiro ≥ 1. |

Proporções usam ponto como separador decimal (`0.98`).

## Prévia (sem MongoDB)

`previa [--competencia AAAA-MM]` mostra **exatamente** o que a carga inseriria, sem conectar no MongoDB nem alterar `carga_controle`. Útil para conferir uma competência nova ou o efeito de uma mudança no parser antes de carregar.

O que faz:

1. Usa a competência informada ou, sem `--competencia`, a mais recente da origem.
2. Baixa os zips como o `run` (inclusive para o storage raw, então o `run` seguinte os aproveita).
3. Processa cada zip (um por processo, até `WORKERS`) e envia para `PREVIA_STORAGE_URL/AAAA-MM/`:
   - `<zip sem extensão>.jsonl.gz`: um documento por linha, em JSON UTF-8, idêntico ao que seria inserido (com `_id`);
   - `<zip sem extensão>.rejeitadas.jsonl`: uma linha por linha rejeitada, com `arquivo`, `linha` (número do registro no CSV), `colunas` e `campos` (vazio se não houver rejeitadas);
   - `resumo.json`, gravado por último.

Exemplo de `resumo.json`:

```json
{
  "competencia": "2026-11",
  "gerado_em": "2026-12-03T09:15:42+00:00",
  "max_rejected_ratio": 0.0001,
  "arquivos": {
    "Estabelecimentos0.zip": {
      "lidas": 6712345, "aceitas": 6712343, "rejeitadas": 2,
      "proporcao_rejeitadas": 2.98e-07, "acima_do_limite": false
    }
  },
  "total": {
    "lidas": 6712345, "aceitas": 6712343, "rejeitadas": 2,
    "proporcao_rejeitadas": 2.98e-07, "acima_do_limite": false
  }
}
```

Saída `0` se todos os zips foram processados e enviados; `1` em qualquer falha. Rejeitadas acima de `MAX_REJECTED_RATIO` não mudam o código de saída (geram o aviso `rejeitadas_acima_do_limite`). Reexecutar sobrescreve os arquivos.

> **Só vale o `resumo.json` de uma execução que terminou com saída 0.** Se algum zip falha, os demais seguem e são enviados, mas o `resumo.json` não é regravado. Como o job não tem permissão para apagar nada no destino da prévia, arquivos de uma execução com falha podem ficar ao lado de um `resumo.json` antigo. Confira o `gerado_em` e o código de saída da execução, e considere só os arquivos listados em `resumo.json` (`arquivos`).

Localmente (exige internet; os arquivos ficam no volume):

```bash
docker run --rm -e RAW_STORAGE_URL=file:///data/raw -e PREVIA_STORAGE_URL=file:///data/saida-previa \
  -v cnpj-dados:/data cnpj-loader previa --competencia 2026-11
```

Com `file://`, o destino precisa ficar fora de `WORK_DIR/previa` (aqui, `/data/previa`): é lá que a prévia é gerada antes do envio, e enviar um arquivo para ele mesmo falha.

Como ler (no Git Bash do Windows, rode antes `export MSYS_NO_PATHCONV=1`, senão os caminhos `/data/...` são convertidos):

```bash
# Primeiros documentos de um arquivo (no volume local)
docker run --rm -v cnpj-dados:/data alpine sh -c 'zcat /data/saida-previa/2026-11/Estabelecimentos0.jsonl.gz | head -n 3'
docker run --rm -v cnpj-dados:/data alpine cat /data/saida-previa/2026-11/resumo.json

# Direto do S3, sem baixar o arquivo inteiro (função aws definida em "Deploy na AWS")
aws s3 cp s3://bucket-da-previa/cnpj-loader/previa/2026-11/Estabelecimentos0.jsonl.gz - | gunzip | head -n 3
```

Para consultas maiores, sugestões:

- **DuckDB**: `SELECT endereco.uf, count(*) FROM read_json_auto('/data/saida-previa/2026-11/*.jsonl.gz') GROUP BY 1;` (também lê `s3://` com a extensão `httpfs`). Use o padrão `*.jsonl.gz` para não misturar o `resumo.json` e as rejeitadas.
- **Athena**: tabela externa com o SerDe JSON (`org.openx.data.jsonserde.JsonSerDe`) sobre `s3://<bucket>/<prefixo>/AAAA-MM/`. Como a pasta também tem `resumo.json` e `*.rejeitadas.jsonl`, filtre por `"$path" LIKE '%.jsonl.gz'` (ou copie os `.jsonl.gz` para outro prefixo).

Na AWS, a prévia roda como job avulso (ver [Disparo manual](#7-disparo-manual)). A job role só **escreve** no prefixo da prévia; para ler os arquivos, use credenciais suas com leitura no bucket.

## Permissões no MongoDB

Use dois usuários, ambos restritos ao database alvo (nos exemplos, `receita`).

**Usuário de carga** (o da `MONGODB_URI` do job): precisa ler e escrever no database (`find`, `insert`, `update`, `createCollection`, `createIndex`, `dropCollection`, `listCollections`) e de `collMod` para alterar a view. O papel embutido `readWrite` cobre tudo menos o `collMod`, então crie um papel com os dois. Em um MongoDB próprio, com `mongosh`:

```javascript
use admin
db.createRole({
  role: "cnpjCarga",
  privileges: [{ resource: { db: "receita", collection: "" }, actions: ["collMod"] }],
  roles: [{ role: "readWrite", db: "receita" }]
})
db.createUser({ user: "cnpj_carga", pwd: passwordPrompt(), roles: [{ role: "cnpjCarga", db: "admin" }] })
```

**Usuários de leitura** (os consumidores): só `find` na view `estabelecimentos`. Eles não precisam (nem devem) enxergar as collections versionadas:

```javascript
use admin
db.createRole({
  role: "cnpjLeitura",
  privileges: [{ resource: { db: "receita", collection: "estabelecimentos" }, actions: ["find"] }],
  roles: []
})
db.createUser({ user: "cnpj_leitura", pwd: passwordPrompt(), roles: [{ role: "cnpjLeitura", db: "admin" }] })
```

No **MongoDB Atlas**, crie os mesmos papéis em *Database Access → Custom Roles* (carga: `readWrite@receita` + ação `collMod` no database `receita`; leitura: ação `find` na collection `receita.estabelecimentos`) e associe-os aos usuários. Libere na *Network Access* (IP Access List) apenas o IP de saída do job (na AWS, o IP fixo do NAT).

## Deploy na AWS

O Terraform em `infra/aws` monta a implementação de referência: o job roda em **AWS Batch** (EC2 On-Demand, escala a zero fora da carga), disparado diariamente pelo **EventBridge Scheduler**, com os zips no **S3**, a URI do MongoDB no **Secrets Manager** e alertas por **SNS**.

### Recursos que o Terraform cria

| Recurso | Detalhes |
|---|---|
| Repositório **ECR** | Nome = `prefixo`. Tags imutáveis, scan no push, mantém as 10 imagens mais recentes. |
| **Launch template** | Volume EBS gp3 criptografado (padrão 100 GB) montado em `/data` (dono UID 1000); IMDSv2 obrigatório. |
| **Compute environment** Batch | EC2 On-Demand, `minvCpus=0`, `maxvCpus` 16, instâncias `c6i/c6a/c5.2xlarge` (8 vCPU / 16 GB), AMI ECS Amazon Linux 2023, nas subnets privadas informadas. |
| **Fila** e **job definition** | Nome = `prefixo`. 8 vCPU, 14 GB, 3 tentativas, timeout de 6 h, comando padrão `["run"]`, `MONGODB_URI` vinda do segredo e as demais variáveis de ambiente (inclusive `RAW_STORAGE_URL` e `PREVIA_STORAGE_URL`). |
| **IAM** | Instance role (padrão ECS); execution role (lê o segredo, `kms:Decrypt` na chave do segredo, pull no ECR, escreve logs); job role (lê e escreve só em `raw/` do bucket raw, só escreve no prefixo da prévia, `kms:Decrypt`/`GenerateDataKey` nas chaves dos buckets); role do agendador (só `batch:SubmitJob`). |
| **Security group** do Batch | Na VPC informada. Sem entrada; saída só em 443 (Receita e APIs AWS) e 27017 (MongoDB). |
| **EventBridge Scheduler** | Disparo diário (padrão 06:00, `America/Sao_Paulo`). **Desligado por padrão.** |
| **CloudWatch Logs** | Log group `/aws/batch/<prefixo>`, retenção de 90 dias. |
| **SNS** + regra do **EventBridge** | Tópico `<prefixo>-alertas`, assinaturas por e-mail e regra que publica quando um job da fila termina em `FAILED`. |

Saídas (`terraform output`): `ecr_repository_url`, `raw_storage_url`, `previa_storage_url`, `job_queue_arn`, `job_definition_arn`, `sns_alertas_arn`, `security_group_batch_id`, `bucket_raw`.

### Recursos que precisam existir

O Terraform **não cria nem altera** estes recursos; só os referencia:

| Recurso | Requisitos |
|---|---|
| **VPC e subnets privadas** | As subnets precisam sair para a internet por um **NAT com IP fixo** (Elastic IP). Esse IP deve estar na **allowlist do MongoDB**. A saída é usada para a Receita, o MongoDB e as APIs AWS (ECR, S3, CloudWatch, Secrets Manager, ECS). |
| **Bucket raw** | Recebe os zips em `raw/AAAA-MM/`. Com criptografia padrão **SSE-KMS** usando a chave de `kms_bucket_raw_arn`. Recomendado: bloqueio de acesso público e expiração de `raw/` (ex.: 90 dias). |
| **Bucket da prévia** | Diferente do raw. Recebe a prévia em `<prefixo_previa>/AAAA-MM/`. SSE-S3 ou SSE-KMS (se for KMS com chave do cliente, informe `kms_bucket_previa_arn`). |
| **Chaves KMS** | Uma para o bucket raw e outra, **diferente**, para o segredo; opcionalmente uma para o bucket da prévia. As **key policies precisam permitir o uso por IAM na conta** (a declaração padrão "Enable IAM User Permissions" basta); as permissões das roles são dadas por IAM. |
| **Segredo no Secrets Manager** | Valor = a `MONGODB_URI` em **texto puro** (não JSON), do usuário de carga. Criptografado com a chave de `kms_segredo_arn`. Informe o ARN completo. |

### 1. Preparar o acesso à AWS pelo container

O host só precisa de Docker: o Terraform e a AWS CLI rodam em containers. As credenciais são passadas por variável de ambiente (prefira credenciais temporárias, ex.: de SSO), sem gravar arquivo:

```bash
export AWS_ACCESS_KEY_ID=...  AWS_SECRET_ACCESS_KEY=...  AWS_SESSION_TOKEN=...
export AWS_DEFAULT_REGION=sa-east-1
export MSYS_NO_PATHCONV=1   # só no Git Bash do Windows: evita a conversão de caminhos

RAIZ="$(pwd -W 2>/dev/null || pwd)"   # raiz do repositório (pwd -W só existe no Git Bash)
tf()  { docker run --rm -it -v "$RAIZ/infra/aws:/work" -w /work \
          -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION \
          hashicorp/terraform:1.13.5 "$@"; }
aws() { docker run --rm -i \
          -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION \
          amazon/aws-cli:2.22.0 "$@"; }
```

A versão do Terraform é fixa (`required_version = "= 1.13.5"`); use a mesma imagem. A da AWS CLI pode ser qualquer 2.x fixada.

### 2. Preencher o `terraform.tfvars`

```bash
cp infra/aws/terraform.tfvars.example infra/aws/terraform.tfvars   # não versionado (.gitignore)
```

Não coloque segredos no `terraform.tfvars`: a URI fica no Secrets Manager e só o ARN vai para o Terraform.

| Variável | Obrigatória | Padrão | Descrição |
|---|---|---|---|
| `regiao` | sim | | Região AWS (ex.: `sa-east-1`). |
| `prefixo` | não | `cnpj-loader` | Prefixo dos nomes (ECR, fila, job definition, roles, log group, SNS). 3 a 24 caracteres. |
| `tags` | não | `{}` | Tags extras em todos os recursos. |
| `vpc_id` | sim | | VPC existente onde o security group é criado. |
| `subnets_privadas_ids` | sim | | Subnets privadas existentes da VPC, todas saindo pelo NAT de IP fixo. |
| `mongodb_uri_secret_arn` | sim | | ARN completo do segredo com a `MONGODB_URI`. |
| `kms_segredo_arn` | sim | | ARN da chave KMS do segredo (`arn:aws:kms:<região>:<conta>:key/<id>`; alias não é aceito). |
| `kms_bucket_raw_arn` | sim | | ARN da chave KMS do bucket raw; diferente da do segredo. |
| `kms_bucket_previa_arn` | não | `null` | ARN da chave KMS do bucket da prévia, se ele usar SSE-KMS com chave do cliente. |
| `bucket_raw` | sim | | Nome do bucket raw existente. O job usa o prefixo `raw/` (`RAW_STORAGE_URL=s3://<bucket_raw>/raw`). |
| `bucket_previa` | sim | | Nome do bucket da prévia, diferente do raw. |
| `prefixo_previa` | sim | | Prefixo dentro do bucket da prévia, sem barra nas pontas (`PREVIA_STORAGE_URL=s3://<bucket_previa>/<prefixo_previa>`). |
| `imagem_tag` | sim | | Tag da imagem no ECR usada pela job definition (ex.: `0.1.0`). |
| `tipos_instancia` | não | `["c6i.2xlarge", "c6a.2xlarge", "c5.2xlarge"]` | Tipos de instância permitidos. |
| `max_vcpus` | não | `16` | `maxvCpus` do compute environment (8 a 16). |
| `tamanho_volume_dados_gb` | não | `100` | Tamanho do EBS em `/data`. |
| `job_vcpus` | não | `8` | vCPUs do job. |
| `job_memoria_mib` | não | `14336` | Memória do job, em MiB. |
| `job_tentativas` | não | `3` | Tentativas do Batch (`retryStrategy.attempts`). |
| `job_timeout_segundos` | não | `21600` | Timeout de cada tentativa (6 h). |
| `mongodb_db` | não | `receita` | `MONGODB_DB`. |
| `source_base_url` | não | WebDAV da Receita | `SOURCE_BASE_URL`. |
| `workers` | não | `8` | `WORKERS`. |
| `batch_size` | não | `5000` | `BATCH_SIZE`. |
| `min_ratio_previous` | não | `0.98` | `MIN_RATIO_PREVIOUS`. |
| `retention` | não | `1` | `RETENTION`. |
| `agendamento_expressao` | não | `cron(0 6 * * ? *)` | Expressão do EventBridge Scheduler. |
| `agendamento_fuso` | não | `America/Sao_Paulo` | Fuso da expressão. |
| `agendamento_habilitado` | não | `false` | Liga o disparo diário. |
| `dias_retencao_logs` | não | `90` | Retenção do log group. |
| `emails_alerta` | não | `[]` | E-mails inscritos no tópico de alertas. |

`MAX_REJECTED_RATIO` e `VALIDATION_SAMPLE` não estão na job definition (valem os padrões); para mudá-los numa execução, use `--container-overrides` (ver [Falha de validação](#falha-de-validação)).

### 3. State do Terraform

Não há backend configurado: o `terraform init` cria um **state local** (`infra/aws/terraform.tfstate`, ignorado pelo git). Serve para testar, mas o state fica só na sua máquina e não tem trava contra execuções simultâneas. Para uso real, **configure um backend remoto** antes do primeiro `apply`, por exemplo S3 com trava nativa, em um arquivo `infra/aws/backend.tf`:

```hcl
terraform {
  backend "s3" {
    bucket       = "meu-bucket-de-state"
    key          = "cnpj-loader/terraform.tfstate"
    region       = "sa-east-1"
    encrypt      = true
    use_lockfile = true
  }
}
```

### 4. Criar a infraestrutura

```bash
tf init
tf fmt -check -recursive
tf validate
tf plan -out=plano.tfplan
tf apply plano.tfplan
tf output
```

O `apply` cria a job definition apontando para `<ecr_repository_url>:<imagem_tag>`, mas a imagem ainda não existe: publique-a (passo seguinte) antes de disparar o primeiro job. O agendamento começa desligado.

### 5. Publicar a imagem no ECR

O repositório tem **tags imutáveis**: cada build publicado precisa de uma tag nova, e a mesma tag vai em `imagem_tag`.

```bash
ECR="$(tf output -raw ecr_repository_url | tr -d '\r')"   # <conta>.dkr.ecr.<região>.amazonaws.com/cnpj-loader
TAG=0.1.0                                                  # igual a imagem_tag do terraform.tfvars

docker build --platform linux/amd64 -t "$ECR:$TAG" .   # as instâncias do Batch são x86_64
aws ecr get-login-password | docker login --username AWS --password-stdin "${ECR%%/*}"
docker push "$ECR:$TAG"
```

O `--platform linux/amd64` é necessário em máquinas ARM (ex.: Mac com Apple Silicon); sem ele, a imagem sai para ARM e não roda nas instâncias x86_64 do Batch.

Para uma versão nova: gere outra tag (ex.: `0.1.1` ou o hash do commit), faça build e push, altere `imagem_tag` e rode `tf plan`/`tf apply` (cria uma revisão nova da job definition; o agendamento usa sempre a mais recente).

### 6. Confirmar os alertas

Para cada e-mail de `emails_alerta`, a AWS envia uma mensagem *AWS Notification - Subscription Confirmation*. **Clique no link de confirmação**; sem isso o e-mail não recebe alertas. Confira com:

```bash
aws sns list-subscriptions-by-topic --topic-arn "$(tf output -raw sns_alertas_arn | tr -d '\r')"
```

O alerta dispara quando um job da fila termina em `FAILED`, o que só acontece depois de esgotadas as tentativas (`job_tentativas`).

### 7. Disparo manual

Nomes padrão (com `prefixo = "cnpj-loader"`): fila `cnpj-loader` e job definition `cnpj-loader`.

```bash
# Fluxo completo
aws batch submit-job --job-name cnpj-loader-run --job-queue cnpj-loader --job-definition cnpj-loader

# Prévia da competência mais recente, ou de uma competência específica
aws batch submit-job --job-name cnpj-loader-previa --job-queue cnpj-loader --job-definition cnpj-loader \
  --container-overrides '{"command": ["previa"]}'
aws batch submit-job --job-name cnpj-loader-previa --job-queue cnpj-loader --job-definition cnpj-loader \
  --container-overrides '{"command": ["previa", "--competencia", "2026-11"]}'

# Rollback (sem novas tentativas)
aws batch submit-job --job-name cnpj-loader-rollback --job-queue cnpj-loader --job-definition cnpj-loader \
  --retry-strategy attempts=1 \
  --container-overrides '{"command": ["swap", "--to", "estabelecimentos_202610"]}'

# Acompanhar
aws batch describe-jobs --jobs <jobId>
docker run --rm -it -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_DEFAULT_REGION \
  amazon/aws-cli:2.22.0 logs tail /aws/batch/cnpj-loader --follow
```

O compute environment parte de zero instâncias: o job fica em `RUNNABLE` alguns minutos enquanto a instância sobe.

### 8. Agendamento diário

Depois de validar a primeira carga, ligue o agendamento:

```hcl
# terraform.tfvars
agendamento_habilitado = true
```

```bash
tf plan -out=plano.tfplan && tf apply plano.tfplan
```

O job roda todo dia no horário de `agendamento_expressao`. Sem competência nova, ele sai com 0 em poucos segundos (`nada_a_fazer`); quando a Receita publica, carrega, valida e troca a view sozinho.

## Operação

### Reexecução e idempotência

Qualquer comando pode ser interrompido e reexecutado. O `_id` é o CNPJ: reinserir o que já foi gravado gera erro de chave duplicada, que é ignorado e contado; arquivos já concluídos são pulados; zips já no storage não são baixados de novo. Na AWS, o próprio Batch tenta de novo até `job_tentativas` vezes. Numa falha, corrija a causa e rode o `run` de novo (ou espere o próximo disparo diário).

### Rollback

1. Veja a collection anterior em `carga_controle`: `db.carga_controle.findOne({_id: "_estado"})` (campos `ativa` e `anterior`).
2. Rode `swap --to <anterior>` (localmente ou como job avulso, ver [Disparo manual](#7-disparo-manual)). A view troca na hora; o rollback não valida e recusa collection inexistente.
3. O rollback vale até a próxima competência nova: o `run` não volta para a competência descartada (para ele, ela já foi concluída). Para desfazer o rollback, `swap --to` de volta para a collection mais nova.

Só é possível voltar para collections que ainda existem: com `RETENTION=1`, a anterior é dropada quando começa a carga da competência seguinte.

### Retenção

As collections versionadas excedentes são dropadas **no início** da carga de uma competência nova, nunca na hora da troca (cursores abertos terminam normalmente). Ficam sempre a ativa, a collection para a qual a view aponta, a collection em carga e as `RETENTION − 1` outras mais recentes. Com `RETENTION=1`, o MongoDB guarda duas cópias o tempo todo (ativa + anterior; durante a carga, ativa + nova): dimensione o disco para isso. Os zips no bucket raw não são apagados pelo job; use uma regra de expiração no bucket.

### Alerta de 45 dias

Se não há competência nova e a última concluída terminou há mais de 45 dias, o `run` loga `sem_competencia_nova` e sai com 1. Na AWS, isso vira job `FAILED` e o alerta por e-mail, sem infraestrutura extra. O alerta se repete a cada disparo diário até uma competência nova ser carregada. Verifique se a Receita publicou (e se o endereço de `SOURCE_BASE_URL` mudou: nesse caso o log traz um erro "layout da origem mudou" ou falhas HTTP).

### Falha de validação

Quando a validação reprova, a competência fica `falha_validacao`, a view **continua no mês anterior**, a collection nova é preservada para análise e o job sai com 1 (alerta por e-mail depois das tentativas).

1. Nos logs, procure `validacao_reprovada`: `verificacao` diz qual falhou e `detalhe` traz os números.

   | `verificacao` | Regra |
   |---|---|
   | `arquivos` | Todos os arquivos da competência precisam estar `concluido`. |
   | `contagem` | Documentos na collection entre `Σ(lidas − rejeitadas − duplicadas)` e `Σ(lidas − rejeitadas)`. |
   | `rejeitadas` | `Σ rejeitadas / Σ lidas ≤ MAX_REJECTED_RATIO`. |
   | `comparacao` | Total ≥ `MIN_RATIO_PREVIOUS` × total da collection ativa. |
   | `amostra` | `VALIDATION_SAMPLE` documentos aleatórios com `_id` de 14 caracteres, `cnpj_basico` e `matriz_filial`. |

2. Investigue a collection `estabelecimentos_AAAAMM` e o documento da competência em `carga_controle` (contadores por arquivo). Os logs `linha_rejeitada` dão o número das linhas rejeitadas; a [prévia](#prévia-sem-mongodb) grava o conteúdo delas.
3. Decida:
   - **Origem incompleta ou corrompida** (comum logo após a publicação): espere a Receita corrigir. Se os zips mudaram, apague a collection nova e o documento da competência em `carga_controle` (nunca a collection ativa) e rode o `run` de novo; os zips com tamanho diferente são baixados outra vez.
   - **Variação legítima** (ex.: queda maior que 2% no total ou mais rejeitadas que o limite): rode a troca com o limite ajustado só nessa execução:

     ```bash
     aws batch submit-job --job-name cnpj-loader-swap --job-queue cnpj-loader --job-definition cnpj-loader \
       --retry-strategy attempts=1 \
       --container-overrides '{"command": ["swap", "--competencia", "2026-11"], "environment": [{"name": "MIN_RATIO_PREVIOUS", "value": "0.95"}]}'
     ```

     A troca normal valida de novo com o limite informado e, se passar, indexa, troca a view e marca a competência `concluida`.

Reexecutar o `run` depois de uma falha de validação não recarrega o que já foi carregado: os arquivos concluídos são pulados e só a validação roda de novo.

### Prova manual em uma EC2 (PoC)

Para provar a carga à mão, a partir de CSVs já descompactados em um bucket, há um script único e independente do pacote, [`scripts/poc_carga.py`](scripts/poc_carga.py), com um comando por etapa (verificar, carregar, validar, publicar). O passo a passo, com carga de teste e carga completa, está em [docs/poc-ec2.md](docs/poc-ec2.md).

## Desenvolvimento e testes

### Comandos

```bash
docker compose build dev                                   # após mudar dependências (pyproject.toml)
docker compose run --rm dev ruff check .                   # lint
docker compose run --rm dev ruff format --check .          # formatação (ruff format . para aplicar)
docker compose run --rm dev pytest -m "not integration"    # unitários
docker compose run --rm dev pytest -m integration          # integração
docker compose run --rm dev python -m cnpj_loader.cli --help
docker compose down -v                                     # encerrar e limpar (inclusive o mongo)

# Terraform (formatação e validação, sem credenciais)
tf fmt -check -recursive
tf init -backend=false && tf validate
```

- O serviço `dev` monta o repositório em `/app` e recebe `MONGODB_URI_TEST=mongodb://mongo:27017`.
- Os testes de integração usam o `mongo` do compose, que **não publica portas no host**: vários clones rodam a suíte ao mesmo tempo sem conflito, cada um com o seu Mongo. Cada teste usa um database com nome aleatório, removido ao final.
- Nenhum teste acessa a internet nem serviços de nuvem: a origem WebDAV é simulada por um servidor HTTP local e o storage usa `file://` ou `memory://`.

### Dados de teste

- `tests/fixtures/Estabelecimentos_amostra.zip`: 254 linhas no formato original (latin-1, `;`, todos os campos entre aspas, LF, sem cabeçalho, 30 colunas) com os dados identificáveis **anonimizados**: CNPJ, nome fantasia, logradouro, número, complemento, bairro, CEP, telefones, fax e e-mail são fictícios (CNPJs com dígitos verificadores propositalmente inválidos, e-mails em `example.com`). Mantém os casos que os testes cobrem: matriz e filial, situações 01/02/03/04/08, 8 estabelecimentos no exterior, uma situação especial, CNAE secundário múltiplo, CNPJs com zeros à esquerda, acentuação latin-1, espaços nas pontas, e-mails em maiúsculas, `numero` como `S/N` e `SN`, DDD e telefone zerados, sem linhas rejeitadas.
- Datas `0`/`00000000`/inválidas, bytes NUL, CNPJ alfanumérico e linhas rejeitadas são testados com linhas sintéticas montadas nos próprios testes.
- `tests/fixtures/listagem_origem*.xml`: exemplos de respostas `PROPFIND` do WebDAV da Receita (raiz e pasta de uma competência).

### Estrutura do repositório

```
src/cnpj_loader/
  cli.py        # subcomandos; cmd_run (fluxo completo)
  config.py     # variáveis de ambiente e logs JSON (único módulo que lê o ambiente)
  source.py     # origem WebDAV: competência mais recente, listagem e download
  storage.py    # storage via fsspec (único ponto com dependência de nuvem)
  parser.py     # leitura do zip em streaming e linha → documento
  loader.py     # pool de processos e insert_many
  validate.py   # verificações antes da troca
  swap.py       # índices, view, rollback e retenção
  control.py    # collection carga_controle
  previa.py     # prévia em arquivos, sem MongoDB
tests/
  fixtures/     # zip de amostra e listagens de exemplo
  unit/         # sem MongoDB
  integration/  # com o MongoDB do compose
infra/aws/      # Terraform da implementação de referência
docs/arquitetura.md
docs/poc-ec2.md   # roteiro da PoC de carga manual em EC2
scripts/
  poc_carga.py  # PoC: script único de carga manual (CSV já descompactado)
Dockerfile      # imagem de produção (só pyproject.toml e src/)
Dockerfile.dev  # imagem de desenvolvimento e testes
docker-compose.yml
```

### Convenções

- **CNPJ é sempre string.** Nunca converter para inteiro (zeros à esquerda e CNPJ alfanumérico).
- **Nenhum SDK de nuvem no código** (`boto3`, `azure-*` etc.), exceto indiretamente via `fsspec` dentro de `storage.py`.
- **Configuração só em `config.py`**, lida de variáveis de ambiente; nenhum outro módulo lê `os.environ`.
- **Segredos só por variável de ambiente**; nunca logar a `MONGODB_URI` nem gravá-la em arquivo.
- **Idempotência**: todo comando pode ser interrompido e reexecutado; erro de chave duplicada (11000) é ignorado na carga e qualquer outro erro de escrita falha o job.
- **A view só é trocada se a validação passar**; a collection ativa nunca é dropada.
- **Um `MongoClient` por processo**, criado dentro do worker (processos `spawn`).
- **Leitura em streaming**: nunca carregar um CSV inteiro em memória.
- Python 3.12, type hints nas funções públicas, `ruff` para lint e formatação; logs JSON em stdout; identificadores em português, como no domínio.

## Licença

[MIT](LICENSE).
