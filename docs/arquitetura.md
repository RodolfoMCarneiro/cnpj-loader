# Arquitetura

Descrição técnica do `cnpj-loader`: o que ele faz, como e por quê. Para instalar, executar e implantar, veja o [README](../README.md). O código cita as seções deste documento pelo número ("seção 5", "seção 7" etc.).

## 1. Objetivo e escopo

Carregar mensalmente, em modo **full**, os arquivos de **Estabelecimentos** dos dados abertos do CNPJ (Receita Federal) em uma collection do MongoDB, trocando a collection lida pelos consumidores só depois de validar a carga.

- O MongoDB pode ser gerenciado (ex.: MongoDB Atlas) ou próprio; o job só precisa de uma URI de conexão.
- A implementação de referência roda em **AWS Batch (EC2)**, com o Terraform de `infra/aws`. O código não depende de AWS e pode rodar em qualquer plataforma que execute um container (seção 12).

Fora de escopo: Empresas, Sócios, Simples e tabelas de domínio (CNAE, municípios, países, motivos etc.); sharding; Atlas Search; change streams.

## 2. Decisões de desenho

| Tema | Decisão | Motivo |
|---|---|---|
| Linguagem | Python 3.12 | Biblioteca padrão cobre CSV, zip, gzip e multiprocessamento |
| Execução (referência) | AWS Batch, compute environment gerenciado EC2 **On-Demand**, `minvCpus=0` | Disco local, sem interrupção da carga, custo zero fora da carga |
| Infraestrutura compartilhada | VPC (subnets privadas com NAT de IP fixo), buckets, chaves KMS e segredo **já existem**: o Terraform só os referencia | O Terraform não altera recursos compartilhados da conta |
| Paralelismo | **Um job único** com pool de processos (um worker por zip) | Dispensa orquestrador e funciona igual em qualquer nuvem |
| Troca mensal | Collections versionadas + **view** `estabelecimentos` | Sem erro para leitores e rollback instantâneo |
| Acionamento da troca | **Automático**, último passo do próprio job, condicionado à validação | Sem orquestrador nem aprovação manual |
| Segredos | Injetados como variável de ambiente pela plataforma | Código sem SDK de nuvem para segredos |
| Storage raw | Qualquer URL suportada pelo `fsspec` (`s3://`, `abfs://`, `file://`...) | Única dependência de nuvem, isolada em `storage.py` |
| `_id` | CNPJ completo (14 caracteres, **string**) | Idempotência e um índice a menos |
| Sharding | Não usar | O volume (dezenas de milhões de documentos) cabe em replica set |
| Documento | Estrutura **aninhada** (seção 3, "Documento resultante") | Agrupa situação, endereço e contato |
| Datas | String `AAAA-MM-DD`, sem horário | A origem só tem data; evita deslocamento de fuso ao ler `Date` em horário local |
| Índices | `cnpj_basico`, `cnae_principal`, `endereco.uf` | Consultas mais comuns; cada índice a mais custa tempo de carga e disco |
| Retenção | `RETENTION=1`: a collection anterior é dropada no início da carga seguinte | Um mês de rollback; duas cópias em disco o tempo todo (ativa + anterior; durante a carga, ativa + nova) |

Um job único com paralelismo interno foi preferido a um array job (um job filho por zip): com uma instância maior a carga cabe em um job, e não é preciso um orquestrador para encadear download → carga → troca. Se a carga ficar lenta demais, o array job continua possível sem mudar os módulos.

Recomendações de dimensionamento do MongoDB:

- Use um tier com CPU dedicada (no Atlas, M30 ou superior; M10/M20 são burstable) e meça no primeiro run.
- O disco precisa comportar duas cópias da collection mais os índices (seção 14).
- Se for usar Atlas Search, confirme o suporte sobre view na versão do cluster; a alternativa está no fim da seção 8.

## 3. Fonte de dados

- Publicação mensal, **sem data fixa** (costuma sair na primeira quinzena do mês).
- O endereço de download já mudou no passado. O downloader é isolado (`source.py`) e o endereço é configurável (`SOURCE_BASE_URL`).

### Origem

- Página pública (Nextcloud do SERPRO): `https://arquivos.receitafederal.gov.br/index.php/s/YggdBLfdninEJX9`. A página é montada por JavaScript: o HTML não traz a lista de arquivos, e o job **não faz scraping** dela.
- Listagem e download pelo **WebDAV público** do compartilhamento, sem autenticação:
  `SOURCE_BASE_URL = https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9`
- **Listar:** `PROPFIND <SOURCE_BASE_URL>/` com o cabeçalho `Depth: 1`. Resposta `207 Multi-Status` em XML (namespace `DAV:`). Cada `d:response` traz `d:href`, `d:getlastmodified`, `d:resourcetype` (`d:collection` para pastas) e, para arquivos, `d:getcontentlength`.
- **Raiz:** uma pasta por competência no formato `AAAA-MM/` (de `2023-05/` em diante). A raiz também tem outros itens (ex.: `cnpj.tar.gz`, dezenas de GB). **Só pastas `AAAA-MM` são consideradas**; a competência mais recente é a maior delas.
- **Pasta da competência:** `PROPFIND <SOURCE_BASE_URL>/AAAA-MM/` (`Depth: 1`). Contém Empresas, Estabelecimentos, Socios, Simples e tabelas de domínio; só `Estabelecimentos<n>.zip` é usado.
- **Download:** `GET <SOURCE_BASE_URL>/AAAA-MM/<arquivo>`. A resposta traz `Content-Length` e `ETag`. Requisições com `Range` são atendidas (`206` com `Content-Range`), embora o servidor não envie `Accept-Ranges`.
- Exemplos de listagem: `tests/fixtures/listagem_origem.xml` (raiz) e `tests/fixtures/listagem_origem_2026-11.xml` (pasta de uma competência).
- Zip de amostra: `tests/fixtures/Estabelecimentos_amostra.zip`, com 254 linhas no formato original e dados identificáveis **anonimizados** (CNPJ, nome fantasia, endereço, CEP, telefones e e-mail fictícios; os CNPJs têm dígitos verificadores propositalmente inválidos). Mantém matriz e filial, situações 01/02/03/04/08, 8 estabelecimentos no exterior, CNAE secundário múltiplo, uma situação especial, CNPJs com zeros à esquerda, acentuação latin-1 e espaços nas pontas. Datas `0`/`00000000`, bytes NUL, CNPJ alfanumérico e linhas rejeitadas são testados com linhas sintéticas.
- Observado nos arquivos da origem: todos os campos entre aspas, fim de linha LF, sem cabeçalho, acentuação latin-1, e-mails majoritariamente em maiúsculas, espaços nas pontas de alguns campos.

### Formato

Layout conforme o dicionário de dados oficial ([cnpj-metadados.pdf](https://www.gov.br/receitafederal/dados/cnpj-metadados.pdf)): ordem e significado dos 30 campos, separador `;` e CNAE secundário separado por vírgula. O dicionário **não** especifica encoding, aspas, cabeçalho, formato de data nem CNPJ alfanumérico; esses pontos foram verificados nos próprios arquivos. O dicionário lista os códigos de situação cadastral com e sem zero à esquerda (`01`, `2`, `3`, `4`, `08`); o campo é string e é gravado como vier no arquivo.

- Vários zips por competência (por exemplo, `Estabelecimentos0.zip` a `Estabelecimentos9.zip`, ~5,5 GB no total, o maior com ~2,3 GB). **A quantidade é descoberta pela listagem, não fixada no código.**
- Um CSV por zip (ex.: `K3241.K03200Y1.D61114.ESTABELE`), separador `;`, aspas `"`, **sem cabeçalho**, encoding **latin-1**.
- Ordem de grandeza: 60–70 milhões de linhas por competência.

### Layout (30 colunas, na ordem)

| # | Campo | Tratamento |
|---|---|---|
| 1 | cnpj_basico | string (8) |
| 2 | cnpj_ordem | string (4) |
| 3 | cnpj_dv | string (2) |
| 4 | identificador_matriz_filial | int (1 matriz, 2 filial) |
| 5 | nome_fantasia | string |
| 6 | situacao_cadastral | string (código) |
| 7 | data_situacao_cadastral | string `AAAA-MM-DD` |
| 8 | motivo_situacao_cadastral | string (código) |
| 9 | nome_cidade_exterior | string |
| 10 | pais | string (código) |
| 11 | data_inicio_atividade | string `AAAA-MM-DD` |
| 12 | cnae_fiscal_principal | string |
| 13 | cnae_fiscal_secundaria | array de string (split por `,`) |
| 14 | tipo_logradouro | string |
| 15 | logradouro | string |
| 16 | numero | string |
| 17 | complemento | string |
| 18 | bairro | string |
| 19 | cep | string |
| 20 | uf | string |
| 21 | municipio | string (código) |
| 22 | ddd_1 | string |
| 23 | telefone_1 | string |
| 24 | ddd_2 | string |
| 25 | telefone_2 | string |
| 26 | ddd_fax | string |
| 27 | fax | string |
| 28 | correio_eletronico | string (minúsculas) |
| 29 | situacao_especial | string |
| 30 | data_situacao_especial | string `AAAA-MM-DD` |

Regras de transformação:

- **CNPJ sempre string.** Nunca é convertido para inteiro (zeros à esquerda e CNPJ alfanumérico).
- Datas `AAAAMMDD` → string `AAAA-MM-DD` (sem horário nem fuso). Valores `0`, `00000000`, vazios ou data inválida (ex.: `20230231`) → campo ausente.
- Strings: `strip()`. Campo vazio (ou só com espaços) → **não é gravado** (reduz o tamanho do documento).
- Bytes NUL (`\x00`), que aparecem ocasionalmente nos arquivos, são removidos.
- Linha com número de colunas diferente de 30 → rejeitada (log + contador); não derruba a carga.
- Linha com 30 colunas, mas com `identificador_matriz_filial` que não seja inteiro (vazio ou não numérico) ou com `cnpj_basico`, `cnpj_ordem` ou `cnpj_dv` (após `strip()`) diferente de 8, 4 e 2 caracteres, respectivamente → também rejeitada (`para_documento` devolve `None`). O CNPJ **não** é validado como numérico: letras são aceitas (CNPJ alfanumérico).

### Documento resultante

Estrutura aninhada. Exemplo com todos os campos preenchidos (valores fictícios):

```json
{
  "_id": "12ABC34501DE35",
  "cnpj_basico": "12ABC345",
  "matriz_filial": 1,
  "nome_fantasia": "EXEMPLO",
  "situacao": { "codigo": "02", "data": "2015-03-10", "motivo": "00" },
  "situacao_especial": { "descricao": "RECUPERACAO JUDICIAL", "data": "2020-01-15" },
  "data_inicio_atividade": "2015-03-10",
  "cnae_principal": "6201501",
  "cnaes_secundarios": ["6202300", "6311900"],
  "endereco": {
    "tipo_logradouro": "RUA", "logradouro": "EXEMPLO", "numero": "100",
    "complemento": "SALA 1", "bairro": "CENTRO", "cep": "01001000",
    "uf": "SP", "municipio": "7107",
    "cidade_exterior": "MIAMI", "pais": "249"
  },
  "contato": {
    "ddd_1": "11", "telefone_1": "30000000", "ddd_2": "11", "telefone_2": "30000001",
    "ddd_fax": "11", "fax": "30000002", "email": "contato@exemplo.com.br"
  }
}
```

Mapeamento (número da coluna do layout → campo do documento):

| Colunas | Campo |
|---|---|
| 1 + 2 + 3 | `_id` (concatenação, 14 caracteres, string) |
| 1 | `cnpj_basico` |
| 4 | `matriz_filial` (int) |
| 5 | `nome_fantasia` |
| 6, 7, 8 | `situacao.codigo`, `situacao.data`, `situacao.motivo` |
| 9, 10 | `endereco.cidade_exterior`, `endereco.pais` |
| 11 | `data_inicio_atividade` |
| 12 | `cnae_principal` |
| 13 | `cnaes_secundarios` (lista) |
| 14–21 | `endereco.tipo_logradouro`, `logradouro`, `numero`, `complemento`, `bairro`, `cep`, `uf`, `municipio` |
| 22–27 | `contato.ddd_1`, `telefone_1`, `ddd_2`, `telefone_2`, `ddd_fax`, `fax` |
| 28 | `contato.email` (minúsculas) |
| 29, 30 | `situacao_especial.descricao`, `situacao_especial.data` |

- `cnpj_ordem` e `cnpj_dv` não são gravados separadamente (já estão no `_id`).
- Subdocumento sem nenhum campo preenchido não é gravado (ex.: sem situação especial, não existe `situacao_especial`).
- Valores são gravados como vêm, após `strip()` (ex.: `numero` aparece como `S/N` e como `SN`; não é normalizado). Códigos (CNAE, município, país, motivo) não são traduzidos: as tabelas de domínio estão fora do escopo.

Se a estrutura do documento mudar, o parser (`parser.py`) é o único ponto a alterar.

## 4. Arquitetura

Implementação de referência na AWS:

```
EventBridge Scheduler (diário)
        │ submit job
        ▼
AWS Batch (EC2, subnet privada) ──► S3  (raw: zips por competência)
        │                           S3  (prévia, opcional)
        │ NAT da VPC, IP fixo (liberado na allowlist do MongoDB)
        ▼
MongoDB (gerenciado ou próprio)
   estabelecimentos_AAAAMM   ← carga
   estabelecimentos (view)   ← leitores
   carga_controle            ← estado
```

- Sem conectividade privada com o MongoDB, o tráfego é TLS pela internet, restrito por allowlist de IP (o IP fixo do NAT). Se o MongoDB oferecer endpoint privado na mesma nuvem, ele dispensa a allowlist.
- Usuário de banco dedicado à carga, com permissão apenas no database alvo (seção 8).

## 5. Fluxo do job

Um único comando (`run`), idempotente, que pode ser interrompido e reexecutado em qualquer ponto.

1. **Detectar** a competência mais recente na origem. Se ela não é posterior à última competência `concluida` em `carga_controle`, não há nada a fazer: sair com sucesso. Se, além disso, a última `concluida` terminou (`fim`) há mais de 45 dias, logar `sem_competencia_nova` e sair com código ≠ 0: o alerta de job com falha passa a cobrir também a ausência de dados novos, sem infraestrutura extra. Havendo competência nova, dropar antes as collections versionadas excedentes à retenção, liberando disco para a carga (a ativa nunca é dropada).
2. **Baixar** cada zip para o disco local e copiar para o storage raw (`RAW_STORAGE_URL/AAAA-MM/arquivo.zip`). No disco local, `WORK_DIR/AAAA-MM/arquivo.zip`; esse diretório é o `caminho` passado ao `load`. Pular os que já existem no storage com o mesmo tamanho (se faltarem no disco local, são copiados do storage, não da origem). Download com retry e retomada (`Range`); tamanho conferido com a listagem e zip verificado (CRC) antes de ir para o storage.
3. **Carregar** em `estabelecimentos_AAAAMM` com N workers (um zip por processo). Arquivos já marcados como concluídos no controle são pulados.
4. **Validar** (seção 7).
5. **Indexar** a collection nova.
6. **Trocar** a view automaticamente (só chega aqui se a validação passou).
7. **Registrar** em `carga_controle` a collection ativa e a anterior, e marcar a competência como `concluida`. A collection anterior **não** é dropada neste momento.

### Idempotência

- `_id` = CNPJ. Reprocessar um arquivo parcialmente carregado gera erro de chave duplicada (código 11000), que é **ignorado** (e contado). Qualquer outro erro de escrita falha o arquivo e o job.
- O controle guarda estado por competência e por arquivo:

```json
{
  "_id": "2026-11",
  "status": "carregando",
  "collection": "estabelecimentos_202611",
  "arquivos": {
    "Estabelecimentos0_zip": {
      "arquivo": "Estabelecimentos0.zip", "status": "concluido",
      "lidas": 6712345, "inseridas": 6712343, "duplicadas": 0, "rejeitadas": 2
    }
  },
  "inicio": "...", "fim": null
}
```

Status da competência: `carregando`, `falha_validacao`, `concluida`. Status do arquivo: `carregando`, `concluido`, `falha`. As atualizações por arquivo são feitas por subcampo (`$set` em `arquivos.<chave>`), para que workers em paralelo não sobrescrevam uns aos outros. `inicio` e `fim` são datas BSON em UTC; `fim` é gravado quando a competência fica `concluida` ou `falha_validacao`.

- **Reexecução após `falha_validacao`:** a carga (`loader.cmd_load`) volta o status para `carregando` ao iniciar; os arquivos já concluídos são pulados e a validação roda de novo. Uma competência `concluida` não é alterada pela carga (o `load` dela sai com 0 sem ler nem gravar nada).
- **Chave do arquivo:** o nome do arquivo com `.` substituído por `_` (`Estabelecimentos0.zip` → `Estabelecimentos0_zip`), porque `.` em nome de campo vira caminho aninhado no `$set`. O nome original fica no campo `arquivo` do subdocumento.
- As funções de `control.py` recebem e devolvem sempre o **nome original** do arquivo (`marcar_arquivo(db, competencia, "Estabelecimentos0.zip", ...)`; `arquivos_concluidos` devolve `["Estabelecimentos0.zip", ...]`). `obter` devolve o documento como está gravado.
- **Sem estado ainda:** `obter` de competência inexistente, `collection_ativa` e `collection_anterior` sem o documento `_estado`, e `ultima_concluida` sem nenhuma competência concluída devolvem `None`. `registrar_troca(ativa, None)` é aceito (primeira carga, sem anterior).
- `ultima_concluida` devolve a string `AAAA-MM` da **maior** competência com status `concluida`.

A collection ativa e a anterior ficam em um documento próprio da mesma collection, usado pela troca, pelo rollback e pela limpeza:

```json
{ "_id": "_estado", "ativa": "estabelecimentos_202611", "anterior": "estabelecimentos_202610" }
```

### Prévia (sem MongoDB)

Subcomando `previa [--competencia AAAA-MM]` para conferir, antes de qualquer conexão com o MongoDB, exatamente o que seria inserido. Não lê nem grava no MongoDB e não altera `carga_controle`. O `run` agendado não muda; na AWS, a prévia é um job avulso submetido com o comando `["previa"]`.

1. Competência: a informada ou, sem `--competencia`, a mais recente da origem (`source.competencia_mais_recente`).
2. Download igual ao do `run` (`source.baixar_competencia`): os zips também vão para o storage raw, e o `run` seguinte os aproveita.
3. Cada zip é processado em um processo do pool (no máximo `WORKERS`), com `parser.linhas` + `parser.para_documento`, em streaming. Os arquivos são gerados em `WORK_DIR/previa/AAAA-MM/` e enviados com `storage.enviar` para `PREVIA_STORAGE_URL/AAAA-MM/`:
   - `<zip sem extensão>.jsonl.gz`: um documento por linha, em JSON (UTF-8, sem escapar acentos), idêntico ao que a carga insere, com `_id`;
   - `<zip sem extensão>.rejeitadas.jsonl`: uma linha por linha rejeitada, `{"arquivo", "linha", "colunas", "campos"}` (vazio se não houver);
   - `resumo.json`, gravado no fim pelo processo principal: `competencia`, `gerado_em` (UTC, ISO 8601), `max_rejected_ratio`, e por arquivo e no total `lidas`, `aceitas`, `rejeitadas`, `proporcao_rejeitadas` e `acima_do_limite` (comparação com `MAX_REJECTED_RATIO`, só informativa).
4. Reexecução regera e sobrescreve tudo. Saída 0 se todos os zips foram processados e enviados; 1 em qualquer falha (exceção logada só com tipo e mensagem). Em falha, os demais zips seguem, mas o `resumo.json` **não** é gravado: só vale o `resumo.json` de uma execução que saiu com 0. Rejeitadas acima do limite não mudam o código de saída (geram o aviso `rejeitadas_acima_do_limite`).
5. `previa` exige `RAW_STORAGE_URL` e `PREVIA_STORAGE_URL`, e **não** exige `MONGODB_URI` nem `MONGODB_DB` (nem importa o driver do MongoDB). Os demais comandos exigem `MONGODB_URI` e `MONGODB_DB` e não leem `PREVIA_STORAGE_URL`.

## 6. Carga no MongoDB

- `insert_many(ordered=False)` em lotes de `BATCH_SIZE` documentos (padrão 5.000); progresso gravado no controle a cada lote.
- Cliente com `compressors="zstd"` e `w=1` durante a carga (o job é reprocessável; a validação lê com `readConcern: majority`).
- Collection criada **sem índices secundários**; índices só depois da carga.
- Um `MongoClient` por processo, criado dentro do worker. Os workers usam o contexto `spawn` e um processo novo por arquivo (`max_tasks_per_child=1`): nada é herdado do processo pai.

```python
from pymongo.errors import BulkWriteError

def inserir_lote(col, lote):
    try:
        col.insert_many(lote, ordered=False)
    except BulkWriteError as e:
        outros = [x for x in e.details["writeErrors"] if x["code"] != 11000]
        if outros:
            raise
```

Leitura em streaming, sem descompactar para o disco:

```python
import csv, io, zipfile

def linhas(caminho_zip):
    with zipfile.ZipFile(caminho_zip) as zf:
        with zf.open(zf.namelist()[0]) as bruto:
            texto = io.TextIOWrapper(bruto, encoding="latin-1", newline="")
            limpo = (l.replace("\x00", "") for l in texto)
            yield from csv.reader(limpo, delimiter=";", quotechar='"')
```

Falha em um worker não interrompe os demais: o arquivo é marcado `falha` no controle, os outros seguem e o comando sai com código ≠ 0. A reexecução processa só o que faltou.

### Índices

O CNPJ completo já é indexado por ser o `_id`. Índices secundários:

- `cnpj_basico` (todos os estabelecimentos de uma empresa)
- `cnae_principal`
- `endereco.uf`

Cada índice aumenta o tempo de carga e o disco; novos índices só quando houver consulta real que os use.

## 7. Validação antes da troca

O job **não troca** a view se qualquer verificação falhar:

1. Contagem: `Σ(lidas − rejeitadas − duplicadas) ≤ count ≤ Σ(lidas − rejeitadas)`, somando os contadores dos arquivos no controle. `duplicadas` = erros 11000 da última tentativa de cada arquivo; num arquivo reprocessado, inclui o que a tentativa anterior já gravou, por isso a verificação é uma faixa e não uma igualdade. Todos os arquivos precisam estar `concluido`, e a competência precisa ter ao menos um arquivo.
2. Rejeitadas: `Σ rejeitadas / Σ lidas ≤ MAX_REJECTED_RATIO` (padrão 0,01%).
3. `count` ≥ `MIN_RATIO_PREVIOUS` × `count` da collection ativa (padrão 98%). Sem collection ativa (primeira carga), a verificação passa.
4. Amostra: `VALIDATION_SAMPLE` documentos aleatórios, todos com `_id` string de 14 caracteres e com os campos obrigatórios `_id`, `cnpj_basico` e `matriz_filial` (os que o parser sempre gera para uma linha válida). Collection vazia reprova.

Falha → status `falha_validacao` (exceto se a competência já estiver `concluida`), um log `validacao_reprovada` por verificação reprovada, código de saída ≠ 0 e collection nova preservada para análise.

A validação é uma função de `validate.py` usada por `cmd_validate` e por `cmd_swap --competencia`: a troca normal sempre valida antes, então a regra "só troca se a validação passar" não depende de quem chama.

## 8. Troca (view)

```python
def trocar(db, nova):
    if "estabelecimentos" not in db.list_collection_names():
        db.create_collection("estabelecimentos", viewOn=nova, pipeline=[])
    else:
        db.command("collMod", "estabelecimentos", viewOn=nova, pipeline=[])
```

- Leitores usam sempre `estabelecimentos`. Consultas na view usam os índices da collection de origem.
- A collection anterior **não é dropada na hora**: cursores abertos terminam normalmente.
- A view é somente leitura — a carga escreve sempre na collection versionada.

### Acionamento, rollback e permissões

- A troca é **automática**: último passo do job, sem orquestrador externo. Se a validação falha, o job encerra antes e a view segue apontando para o mês anterior.
- **Troca normal** (`swap --competencia AAAA-MM`): valida (seção 7) → cria os índices → troca a view → `registrar_troca(nova, ativa_de_antes)` → marca a competência `concluida`. Validação reprovada → `falha_validacao`, view intocada, saída ≠ 0. O `run` só encadeia download → load → swap. Reexecutar a troca com a view já na collection nova preserva a anterior registrada.
- **Rollback** é manual, por decisão humana: `swap --to estabelecimentos_AAAAMM`. Não valida; recusa nome fora do padrão `estabelecimentos_AAAAMM` e collection inexistente; atualiza `carga_controle` com `registrar_troca(to, ativa_de_antes)` e não altera o status das competências.
- O nome da collection anterior fica em `carga_controle`, para o rollback não depender de memória de ninguém.
- **Limpeza (retenção):** no início da carga de uma competência nova, são dropadas as `estabelecimentos_AAAAMM` excedentes. Ficam sempre a ativa do controle, a collection para a qual a view aponta de fato (caso divirjam após uma troca interrompida), a collection em carga e as `RETENTION − 1` outras mais recentes.
- **Permissões:** o usuário da carga precisa, no database alvo, de leitura e escrita (`find`, `insert`, `update`, `createCollection`, `createIndex`, `dropCollection`, `listCollections`) e de `collMod` (para alterar a view); os leitores, apenas de `find` na view `estabelecimentos` (não enxergam as collections versionadas).

Alternativa mais simples, caso a view se mostre inviável (ex.: restrição do Atlas Search): `renameCollection` com `dropTarget=True` e retry nos clientes.

## 9. Estrutura do repositório

```
cnpj-loader/
├── src/cnpj_loader/
│   ├── cli.py          # comandos: run, download, load, validate, swap, previa
│   ├── config.py       # leitura de variáveis de ambiente e logs em JSON
│   ├── source.py       # descoberta da competência e download (Receita)
│   ├── storage.py      # fsspec: s3://, abfs://, file://, memory://
│   ├── parser.py       # linha CSV → documento
│   ├── loader.py       # pool de processos + insert_many
│   ├── previa.py       # prévia no storage, sem MongoDB (seção 5)
│   ├── validate.py     # verificações antes da troca (seção 7)
│   ├── swap.py         # índices, view, rollback, retenção (seção 8)
│   └── control.py      # collection carga_controle
├── tests/
│   ├── conftest.py
│   ├── fixtures/       # zip de amostra anonimizado e listagens de exemplo da origem
│   ├── unit/
│   └── integration/    # exigem MongoDB (o do docker compose)
├── infra/aws/          # Terraform da implementação de referência
├── docs/arquitetura.md # este documento
├── docker-compose.yml  # serviços dev e mongo (sem portas no host)
├── Dockerfile.dev      # ambiente de desenvolvimento e testes
├── Dockerfile          # imagem de produção
├── pyproject.toml
└── LICENSE
```

Convenções de interface:

- `cli.py` apenas repassa cada subcomando para uma função `cmd_*(config, args)` do módulo correspondente (`loader.cmd_load`, `validate.cmd_validate`, `swap.cmd_swap`, `source.cmd_download`, `previa.cmd_previa`, e `cmd_run`, que fica no próprio `cli.py`). Cada `cmd_*` devolve o código de saída.
- Argumentos do CLI: `load --competencia AAAA-MM <caminho>` (arquivo zip ou diretório); `validate --competencia AAAA-MM`; `swap --competencia AAAA-MM` (troca normal para `estabelecimentos_AAAAMM`) ou `swap --to COLLECTION` (rollback), exatamente um dos dois; `previa [--competencia AAAA-MM]` (opcional; sem ele, a mais recente da origem); `run` e `download` sem argumentos. `--competencia` é obrigatório onde aparece, exceto em `previa`, e o formato `AAAA-MM` (mês de 01 a 12) é validado pelo CLI.
- `config.carregar(env=None, *, previa=False) -> Config` é o único ponto que lê variáveis de ambiente (usa `os.environ` quando `env` não é informado; os testes passam um dicionário).
- As funções de `control.py` recebem o database como primeiro argumento.
- Os módulos que usam o MongoDB só são importados pelo CLI quando o subcomando que os usa é executado (a `previa` não importa o `pymongo`).

Regra de portabilidade: **nenhum import de SDK de nuvem (`boto3`, `azure-*` etc.) fora de `storage.py`**, e ali só indiretamente, via `fsspec`.

### Configuração (variáveis de ambiente)

| Variável | Obrigatória | Padrão / exemplo | Observação |
|---|---|---|---|
| `MONGODB_URI` | sim, exceto em `previa` | `mongodb+srv://...` | Segredo: injetado pela plataforma (ex.: Secrets Manager); nunca aparece em log |
| `MONGODB_DB` | sim, exceto em `previa` | `receita` | Database alvo |
| `RAW_STORAGE_URL` | sim | `s3://bucket/raw` | `abfs://container/raw`, `file:///data/raw` etc. |
| `PREVIA_STORAGE_URL` | só em `previa` | `s3://outro-bucket/caminho` | Destino da prévia (seção 5); de preferência fora do bucket raw |
| `SOURCE_BASE_URL` | não | `https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9` | WebDAV público (seção 3) |
| `WORK_DIR` | não | `/data` | Disco local |
| `WORKERS` | não | `8` | Processos em paralelo (um zip por processo) |
| `BATCH_SIZE` | não | `5000` | Documentos por `insert_many` |
| `MIN_RATIO_PREVIOUS` | não | `0.98` | Seção 7, verificação 3 |
| `MAX_REJECTED_RATIO` | não | `0.0001` | Seção 7, verificação 2 (0,01%) |
| `VALIDATION_SAMPLE` | não | `100` | Seção 7, verificação 4 (N documentos) |
| `RETENTION` | não | `1` | Collections versionadas mantidas além da ativa e da em carga (seção 8, "Limpeza") |

Validação: variável vazia (ou só com espaços) conta como ausente; valores passam por `strip()`. Inteiros (`WORKERS`, `BATCH_SIZE`, `VALIDATION_SAMPLE`, `RETENTION`) só com dígitos e ≥ 1; proporções em [0, 1], com ponto decimal; `MONGODB_URI` deve começar com `mongodb://` ou `mongodb+srv://`; `RAW_STORAGE_URL` e `PREVIA_STORAGE_URL` devem ter protocolo (`://`); `SOURCE_BASE_URL` deve começar com `http://` ou `https://`. Variável obrigatória ausente ou valor inválido → mensagem clara em stderr que cita o nome da variável (e nunca o valor de `MONGODB_URI`) e saída 2.

### Dockerfile

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml .
COPY src/ src/
RUN pip install . && rm -rf build src && mkdir /data && chown 1000:1000 /data
USER 1000
ENTRYPOINT ["python", "-m", "cnpj_loader.cli"]
CMD ["run"]
```

O contexto de build é uma lista de permissão (`.dockerignore`): só `pyproject.toml` e `src/` entram na imagem; testes, fixtures, docs, infraestrutura e arquivos de credenciais ficam de fora.

Dependências: `pymongo[zstd]`, `fsspec`, `s3fs`, `httpx`, `tenacity`; `adlfs` como extra opcional (`azure`) para `abfs://`.

## 10. Infraestrutura AWS (implementação de referência)

O Terraform de `infra/aws` cria:

- **ECR**: repositório da imagem, com tags imutáveis, scan no push e retenção das 10 imagens mais recentes.
- **Batch**
  - Compute environment gerenciado, EC2 **On-Demand**, `minvCpus=0`, `maxvCpus` de 8 a 16.
  - Instâncias `c6i.2xlarge`, `c6a.2xlarge` ou `c5.2xlarge` (8 vCPU / 16 GB), AMI ECS Amazon Linux 2023.
  - Launch template com EBS gp3 criptografado de ~100 GB montado em `/data` (dono UID 1000, o usuário da imagem) e IMDSv2 obrigatório.
  - Fila e job definition: 8 vCPU, 14 GB, `retryStrategy.attempts=3`, timeout de 6 h, `secrets` apontando para o Secrets Manager e as variáveis de ambiente da seção 9.
- **IAM**
  - Instance role: padrão ECS.
  - Execution role: leitura do segredo e pull no ECR; `kms:Decrypt` na chave KMS do segredo; escrita de logs.
  - Job role: leitura/escrita apenas no prefixo `raw/` do bucket raw e escrita (sem leitura nem listagem) apenas no prefixo da prévia do bucket da prévia; `kms:Decrypt` e `kms:GenerateDataKey` na chave KMS de cada bucket.
  - Role do agendador: apenas `batch:SubmitJob` na fila e na job definition.
- **Rede**: apenas o **security group** do Batch, na VPC informada: sem regra de entrada; saída só em 443 (origem da Receita e APIs AWS) e 27017 (MongoDB).
- **EventBridge Scheduler**: disparo diário do job (desligado por padrão).
- **Observabilidade**: log group no CloudWatch (logs JSON do job), tópico SNS de alertas com assinaturas por e-mail e regra do EventBridge para job `FAILED` → SNS. O alerta de 45 dias sem competência nova é o mesmo alerta de job `FAILED` (seção 5, passo 1).

Precisam existir antes (o Terraform só os referencia e não altera a configuração deles):

- **VPC e subnets privadas**, com saída para a internet por um NAT de **IP fixo**; esse IP é liberado na allowlist do MongoDB. Sem VPC endpoint de S3, o tráfego para o S3 também sai pelo NAT.
- **Bucket raw**, com criptografia padrão SSE-KMS. Expiração de `raw/` (ex.: 90 dias), criptografia e bloqueio de acesso público ficam com quem administra o bucket.
- **Bucket da prévia**, diferente do raw, recebido por variável com o prefixo. A job definition recebe `PREVIA_STORAGE_URL=s3://<bucket>/<prefixo>`.
- **Chaves KMS**: uma para o bucket raw e outra, diferente, para o segredo; a do bucket da prévia é opcional (só se ele usar SSE-KMS com chave do cliente). A criptografia padrão dos buckets é SSE-KMS, então o código não envia cabeçalho de criptografia. As key policies precisam permitir o uso por IAM na conta.
- **Secrets Manager**: segredo cujo valor é a `MONGODB_URI` (texto puro), referenciado por ARN.

## 11. Testes

- **Ambiente local só em Docker**: testes, lint, CLI e Terraform rodam em containers (`docker compose run --rm dev ...`). Nada do projeto é instalado no sistema operacional; os únicos requisitos são Docker e git. Os comandos estão no README.
- **Unitários**: parser (datas inválidas, campos vazios, NUL, linhas com colunas a menos ou a mais, CNPJ com zeros à esquerda e alfanumérico, acentuação latin-1, leitura em streaming), configuração, logs, CLI, origem (servidor WebDAV simulado: listagem, retry, retomada por `Range`, tamanho divergente, zip corrompido), storage (`file://` e `memory://`) e prévia.
- **Integração**: MongoDB em container (serviço `mongo` do compose, sem portas no host); controle; carga de zips pequenos (inclusive interrompida e reexecutada); validação; troca, rollback e retenção; `run` ponta a ponta com origem simulada, inclusive interrompido em cada passo; varredura dos logs para garantir que a URI do MongoDB não aparece.
- **Carga real em homologação** (recomendado antes de produção): medir tempo, tamanho em disco e throughput no tier escolhido do MongoDB.
- Nenhum teste acessa a internet nem serviços de nuvem: a origem é simulada e o storage usa `file://` ou `memory://`. Cada teste de integração usa um database de nome aleatório, removido ao final.

## 12. Portabilidade

O código não depende da AWS: tudo o que é específico de plataforma chega por variável de ambiente ou pela URL do storage.

| Função | AWS (referência) | Em outra plataforma |
|---|---|---|
| Execução do container | Batch (EC2) | Qualquer executor de jobs em container com disco local de ~100 GB (ex.: Azure Batch, Container Apps Jobs, Cloud Run Jobs, Kubernetes `Job`, uma VM com cron) |
| Registro da imagem | ECR | O registro da plataforma (ACR, Artifact Registry, GHCR...) |
| Segredo `MONGODB_URI` | Secrets Manager | O cofre da plataforma, injetado como variável de ambiente (ex.: Key Vault + identidade gerenciada) |
| Storage raw e prévia | S3 (`s3://`, `s3fs`) | Qualquer backend do `fsspec`: Blob Storage (`abfs://`, extra `azure` com `adlfs`), GCS (`gs://`, com `gcsfs`), disco (`file://`) |
| Rede até o MongoDB | NAT de IP fixo + allowlist | IP fixo de saída na allowlist, ou endpoint privado do MongoDB na mesma região |
| Agendamento | EventBridge Scheduler | O agendador da plataforma (cron) |
| Logs e alertas | CloudWatch + SNS | O coletor de stdout da plataforma; alerta em execução com código ≠ 0 |

Para migrar sem interromper os leitores: publicar a mesma imagem no novo registro, criar a infraestrutura equivalente, trocar `RAW_STORAGE_URL` (e `PREVIA_STORAGE_URL`) para o novo storage, rodar uma competência nas duas plataformas em paralelo contra databases distintos, comparar as contagens e desligar a antiga.

Atenção: executores serverless costumam limitar CPU, memória e disco efêmero por réplica. Se 8 workers não couberem, reduza `WORKERS` (carga mais lenta) ou use um executor com VM dedicada.

## 13. Comportamento detalhado

Códigos de saída do CLI:

| Código | Quando |
|---|---|
| `0` | Sucesso, ou nada a fazer (competência já concluída) |
| `1` | Falha: carga com arquivo em falha, validação reprovada, rollback recusado, exceção no `run`/`previa`, nenhuma competência nova há mais de 45 dias (`sem_competencia_nova`) |
| `2` | Erro de configuração (variável ausente ou inválida) ou argumentos inválidos no CLI |

O `download` deixa a exceção propagar (traceback no stderr, saída 1).

Logs: JSON, uma linha por evento, em stdout, com `horario` (UTC), `nivel`, `logger`, `evento` e campos de contexto (`competencia`, `arquivo`, contadores). Exceções aparecem só como `excecao` (tipo) e `erro` (mensagem); credenciais de URIs `mongodb://`/`mongodb+srv://` que porventura cheguem a uma mensagem são mascaradas. Linhas rejeitadas são logadas com o número da linha e a quantidade de colunas, sem o conteúdo.

Principais eventos:

| Módulo | Eventos |
|---|---|
| `cli` (`run`) | `nada_a_fazer`, `sem_competencia_nova`, `falha_carga`, `falha_run`, `run_concluido` |
| `source` | `competencia_detectada`, `zips_listados`, `download_inicio`, `download_concluido`, `download_pulado`, `origem_retry` |
| `loader` | `inicio_arquivo`, `fim_arquivo`, `linha_rejeitada`, `falha_arquivo`, `arquivo_pulado`, `nenhum_zip`, `fim_carga`, `competencia_concluida` |
| `validate` | `validacao_aprovada`, `validacao_reprovada` (com `verificacao` e `detalhe`), `competencia_nao_iniciada` |
| `swap` | `troca_concluida`, `rollback_concluido`, `rollback_recusado`, `collection_removida` |
| `previa` | `inicio_arquivo`, `fim_arquivo`, `falha_arquivo`, `falha_previa`, `nenhum_zip`, `rejeitadas_acima_do_limite`, `previa_concluida` |

Outros detalhes:

- Origem: retry (8 tentativas, espera exponencial de 2 s a 60 s) em erro de transporte, HTTP 5xx e 429, inclusive no `PROPFIND`; outros erros HTTP falham na hora. Mudança no formato da listagem gera erro explícito ("layout da origem mudou"), não lista vazia. Servidor que ignora `Range` faz o download recomeçar do zero.
- Zip corrompido é apagado do disco local e o comando falha; a reexecução baixa de novo.
- O `load` de um diretório processa os `*.zip` do nível superior, em ordem alfabética. Zip com mais de um membro é erro.
- `RETENTION` conta collections versionadas, não meses: com `RETENTION=1`, depois da troca ficam a ativa e a anterior até a carga da competência seguinte.
- Competência da origem anterior ou igual à última concluída é tratada como "nada a fazer": o job nunca volta a view para dados antigos por conta própria.

## 14. Riscos

| Risco | Mitigação |
|---|---|
| Receita muda URL ou layout | Downloader isolado e configurável; erro explícito de layout; validação de 30 colunas; alerta de 45 dias |
| Arquivo incompleto ou corrompido na origem | Verificação de tamanho e CRC; validação contra o mês anterior bloqueia a troca |
| Falha da instância ou do job | Retry + idempotência por `_id` e por arquivo |
| Disco do MongoDB insuficiente para duas cópias | Dimensionar antes; auto-scaling de storage, se disponível |
| Carga degrada leitores no cluster | Rodar fora do horário de pico; tier com CPU dedicada |
| IP de saída muda | IP fixo do NAT, administrado fora deste Terraform |
