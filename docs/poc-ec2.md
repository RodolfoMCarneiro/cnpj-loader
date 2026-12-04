# PoC: carga manual em uma EC2

Roteiro para provar, à mão, que a carga dos Estabelecimentos funciona de ponta a ponta: ler os CSVs **já descompactados**, inserir no MongoDB, validar, criar os índices e a view.

O roteiro usa um único arquivo, [`scripts/poc_carga.py`](../scripts/poc_carga.py). Ele não depende do restante do repositório, mas copia a mesma lógica do job (`parser`, `loader`, `validate`, `swap`, `control`). O que ele deixa no MongoDB é o mesmo que o job deixaria: mesmos documentos, mesmos nomes, mesmos índices, mesma view e mesmo controle.

A ordem é: **preparar → verificar → carga de teste → limpar o teste → carga completa → apagar o que a PoC criou** (o último passo é opcional).

## O que você precisa ter em mãos

| Item | Exemplo usado neste roteiro |
|---|---|
| Prefixo do S3 com os CSVs da competência | `s3://bucket/prefixo/estabelecimento/competencia=202611/` |
| Competência, no formato `AAAA-MM` | `2026-11` |
| String de conexão do MongoDB (usuário e senha) | `mongodb+srv://usuario:senha@cluster.exemplo.net/` |
| Nome do database | `receita` |

Tudo que estiver no prefixo é lido como **um único conjunto** de arquivos de Estabelecimentos. O script ignora subpastas, arquivos vazios (como `_SUCCESS`) e arquivos ocultos. A competência não é deduzida do caminho: é sempre informada em `--competencia`.

Confira também, antes de começar:

- **Rede**: a EC2 alcança o MongoDB. No Atlas, o IP de saída da instância precisa estar na *IP Access List*.
- **S3**: a role da instância tem `s3:ListBucket` e `s3:GetObject` no prefixo.
- **Permissões no MongoDB**: o usuário lê e escreve no database e pode criar e remover collections, criar índices e criar a view (`readWrite`). Para **trocar** uma view que já existe é preciso também `collMod` (ver "Permissões no MongoDB" no [README](../README.md#permissões-no-mongodb)).
- **Disco**: os CSVs descompactados ocupam bem mais que os zips (que somam cerca de 5,5 GB). Veja o tamanho real no passo 2 antes de copiar.

## 1. Preparar a EC2

```bash
python3 --version          # precisa ser 3.9 ou mais novo
python3 -m venv ~/poc-venv
source ~/poc-venv/bin/activate
pip install "pymongo[zstd]"
```

Copie o `scripts/poc_carga.py` para a instância (por `scp`, ou clonando o repositório) e entre na pasta onde ele está.

Defina a conexão **só por variável de ambiente**. Não grave a string de conexão em arquivo e não a passe na linha de comando:

```bash
read -rs MONGODB_URI && export MONGODB_URI    # cole a string de conexão e tecle Enter (não aparece na tela)
export MONGODB_DB=receita
```

O script nunca imprime a `MONGODB_URI`. As variáveis valem só para a sessão atual do terminal: se você abrir outra sessão (ou um `tmux` novo), defina-as de novo.

## 2. Copiar os arquivos para o disco

```bash
aws s3 ls s3://bucket/prefixo/estabelecimento/competencia=202611/ --human-readable --summarize
df -h /dados                                   # o espaço livre precisa ser maior que o "Total Size" acima

mkdir -p /dados/202611
aws s3 cp s3://bucket/prefixo/estabelecimento/competencia=202611/ /dados/202611/ --recursive
ls -lh /dados/202611
```

**Alternativa sem copiar**: o script também lê direto do S3. Instale `pip install s3fs` e use a URL em `--origem` em todos os comandos abaixo (`--origem s3://bucket/prefixo/estabelecimento/competencia=202611/`). A cópia local é o caminho recomendado para a PoC: é mais simples de conferir e uma reexecução não baixa tudo de novo.

## 3. Verificar (não grava nada)

```bash
python3 poc_carga.py verificar --origem /dados/202611
```

O comando testa a conexão com o MongoDB, lista os arquivos e lê as primeiras 1.000 linhas de cada um. Confira na saída:

- `mongodb.versao` e `mongodb.database` preenchidos (a conexão funcionou);
- `arquivos` com todos os arquivos esperados e os tamanhos corretos;
- `rejeitadas` igual a `0` (ou muito perto disso) em cada arquivo;
- `documento_exemplo` com `_id` de 14 caracteres **em texto**, datas no formato `AAAA-MM-DD` e os blocos `situacao`, `endereco` e `contato`.

Se `rejeitadas` for igual a `linhas_lidas`, o arquivo não está no layout da Receita (30 colunas, separador `;`, aspas `"`, sem cabeçalho, latin-1). O comando sai com erro e a carga não deve ser iniciada.

## 4. Carga de teste

A carga de teste roda o ciclo inteiro com poucas linhas e com nomes isolados pelo prefixo `poc_teste_`. Ela **não toca** em `estabelecimentos`, `estabelecimentos_AAAAMM` nem `carga_controle`.

```bash
python3 poc_carga.py carregar --competencia 2026-11 --origem /dados/202611 --teste --limite 100000
python3 poc_carga.py validar  --competencia 2026-11 --teste
python3 poc_carga.py publicar --competencia 2026-11 --teste
python3 poc_carga.py status   --competencia 2026-11 --teste
```

- `carregar` lê as primeiras 100.000 linhas de cada arquivo e insere em `poc_teste_estabelecimentos_202611`. O `--limite` só é aceito junto com `--teste`.
- `validar` roda as cinco verificações (ver a seção [Se algo der errado](#se-algo-der-errado)) e termina com o evento `validacao_aprovada`.
- `publicar` valida de novo, cria os três índices, cria a view `poc_teste_estabelecimentos` e marca a competência como `concluida`.
- `status` mostra para onde a view aponta, a contagem, os índices e o controle por arquivo.

Cada linha da saída é um evento em JSON. Os que interessam: `inicio_arquivo`, `fim_arquivo` (com `lidas`, `inseridas`, `duplicadas`, `rejeitadas`), `fim_carga` (com `falhas`), `validacao_aprovada` e `troca_concluida`. Para conferir se o comando terminou bem, rode `echo $?` logo depois: `0` é sucesso.

### Conferir os dados no MongoDB

Com o `mongosh` (ou o Compass), no database da PoC:

```javascript
db.poc_teste_estabelecimentos.countDocuments()                      // total pela view
db.poc_teste_estabelecimentos.findOne()                             // estrutura do documento
db.poc_teste_estabelecimentos.findOne({ _id: "<um CNPJ de 14 caracteres>" })
db.poc_teste_estabelecimentos.find({ "endereco.uf": "SP" }).limit(3)
db.poc_teste_estabelecimentos_202611.getIndexes()                   // _id, cnpj_basico, cnae_principal, endereco.uf
db.getCollectionInfos({ name: "poc_teste_estabelecimentos" })       // type "view", viewOn poc_teste_estabelecimentos_202611
db.poc_teste_carga_controle.find()                                  // status por arquivo e documento _estado
```

O que observar: `_id` e `cnpj_basico` são texto (zeros à esquerda preservados), `matriz_filial` é número, as datas são texto `AAAA-MM-DD`, `cnaes_secundarios` é uma lista e campos vazios não existem no documento.

### Demonstrar a reexecução (opcional)

Rode o `carregar --teste` de novo, com os mesmos parâmetros. Como a competência de teste já está `concluida`, o script registra `competencia_concluida` e não lê nem grava nada.

## 5. Limpar o teste

```bash
python3 poc_carga.py limpar-teste
python3 poc_carga.py status --teste        # "collections": [] e "controle": []
```

O comando remove apenas o que começa com `poc_teste_`. Nada com os nomes oficiais é apagado.

## 6. Carga completa

A carga completa leva de dezenas de minutos a algumas horas (são dezenas de milhões de linhas). Rode dentro de um `tmux` (ou com `nohup`), para que ela não morra se a conexão SSH cair, e guarde a saída em arquivo:

```bash
tmux new -s carga
source ~/poc-venv/bin/activate
read -rs MONGODB_URI && export MONGODB_URI
export MONGODB_DB=receita

python3 poc_carga.py carregar --competencia 2026-11 --origem /dados/202611 --workers 4 2>&1 | tee carga-2026-11.log
echo "saida: ${PIPESTATUS[0]}"
```

- `--workers` é a quantidade de arquivos carregados ao mesmo tempo (um processo por arquivo). Use no máximo o número de vCPUs da instância.
- Para sair do `tmux` sem interromper: `Ctrl+B` e depois `D`. Para voltar: `tmux attach -t carga`.

Enquanto a carga roda, acompanhe de outro terminal (com as variáveis definidas):

```bash
python3 poc_carga.py status --competencia 2026-11
```

Em `controle[0].arquivos`, cada arquivo aparece como `carregando` (com os contadores subindo a cada lote), `concluido` ou `falha`. A carga terminou bem quando o último evento é `fim_carga` com `"falhas": 0` e a saída é `0`.

Depois, valide e publique:

```bash
python3 poc_carga.py validar  --competencia 2026-11
python3 poc_carga.py publicar --competencia 2026-11
python3 poc_carga.py status   --competencia 2026-11
```

A criação dos índices no `publicar` leva alguns minutos com a collection cheia; o evento `criando_indice` mostra em qual ele está. No fim, o `status` deve mostrar:

- `view.aponta_para`: `estabelecimentos_202611`;
- `estado.ativa`: `estabelecimentos_202611`;
- `collections[0].indices`: `_id_`, `cnae_principal_1`, `cnpj_basico_1`, `endereco.uf_1`;
- `controle[0].status`: `concluida`, com todos os arquivos `concluido`.

Repita no `mongosh` as consultas do passo 4, agora com os nomes oficiais (`estabelecimentos`, `estabelecimentos_202611`, `carga_controle`). Confira também que a soma de `lidas` menos `rejeitadas` do controle bate com `db.estabelecimentos.countDocuments()`.

## 7. Apagar o que a PoC criou

Use quando a prova terminou e o database deve voltar ao estado em que estava, ou quando quiser recarregar a competência do zero. A limpeza é feita pelo próprio script, em dois passos.

**Primeiro, simule.** Sem `--confirmar`, o comando só mostra o que seria apagado e não altera nada:

```bash
python3 poc_carga.py remover --competencia 2026-11
```

Cada evento `simulacao` traz a ação e o alvo. Para uma competência publicada pela PoC em um database que só tem ela, a lista é:

| `acao` | `alvo` | O que significa |
|---|---|---|
| `view_removida` | `estabelecimentos` | A view aponta para esta competência e não há outra para a qual voltar. |
| `collection_removida` | `estabelecimentos_202611` | Os dados da competência. |
| `controle_removido` | `2026-11` | O registro da competência em `carga_controle`. |

**Depois, confirme.** Esta etapa **não tem como ser desfeita**; para ter os dados de volta é preciso rodar a carga de novo:

```bash
python3 poc_carga.py remover --competencia 2026-11 --confirmar
python3 poc_carga.py status
```

Se nada mais restar em `carga_controle`, a própria collection de controle também é removida, e o `status` final mostra `"collections": []`, `"controle": []` e `view.aponta_para` igual a `null`.

Regras que o comando segue:

- Ele só apaga os objetos **daquela competência**. Outras collections `estabelecimentos_AAAAMM` e os registros de outras competências ficam intactos.
- A view nunca fica apontando para uma collection que não existe. Se a competência removida é a ativa e existe uma anterior, a view **volta para a anterior** (ação `view_volta_para`) em vez de ser apagada. Se a competência não é a ativa, a view não é tocada.
- Ele vale também para uma carga que ainda não foi publicada (por exemplo, uma carga interrompida ou reprovada na validação).
- Rodar de novo depois de remover não dá erro: o evento é `nada_a_remover`.

Os objetos da carga de teste (`poc_teste_*`) são removidos pelo `limpar-teste` do passo 5, não por este comando.

Para conferir no `mongosh` que não sobrou nada:

```javascript
db.getCollectionNames()      // não deve listar estabelecimentos, estabelecimentos_202611 nem carga_controle
```

Por fim, libere o disco da EC2 e encerre a sessão:

```bash
rm -rf /dados/202611
unset MONGODB_URI MONGODB_DB
```

## Se algo der errado

**Todo comando pode ser interrompido e executado de novo.** Não apague nada antes de reexecutar.

| Situação | O que fazer |
|---|---|
| A carga caiu no meio (SSH, instância, rede) | Rode o mesmo `carregar` de novo. Arquivos `concluido` são pulados (`arquivo_pulado`). O arquivo interrompido é relido do começo e o que já tinha entrado é contado em `duplicadas`, sem duplicar documentos. |
| `falha_arquivo` no log | A linha traz o código e a mensagem do erro do MongoDB (permissão, espaço, rede). Corrija a causa e rode o `carregar` de novo. |
| `linha_rejeitada` | Linha fora do layout (número de colunas diferente de 30, CNPJ com tamanho errado ou matriz/filial não numérico). O evento traz o número da linha e a quantidade de colunas. Poucas ocorrências são esperadas e não derrubam a carga. |
| `erro_configuracao` (saída 2) | `MONGODB_URI` ou `MONGODB_DB` não estão definidas nesta sessão do terminal. |

Quando a validação reprova, o evento `validacao_reprovada` diz qual verificação falhou. A view **não** é criada nem trocada, a collection carregada é preservada e a competência fica como `falha_validacao`:

| Verificação | O que significa | O que fazer |
|---|---|---|
| `arquivos` | Algum arquivo não está `concluido`, ou não houve carga. | Rodar o `carregar` de novo. |
| `contagem` | O total da collection não bate com o que foi lido. | Conferir se alguém alterou a collection; em último caso, apagar a competência com o `remover` (passo 7) e recarregar. |
| `rejeitadas` | Mais de 0,01% das linhas foi rejeitada. | Olhar os eventos `linha_rejeitada`; costuma indicar arquivo errado ou corrompido na origem. |
| `comparacao` | A nova carga tem menos de 98% dos documentos da collection ativa. | Conferir se faltam arquivos no prefixo. |
| `amostra` | Documentos sorteados sem `_id` de 14 caracteres ou sem campos obrigatórios. | Não publicar; reportar. |

Os limites vêm das variáveis `MAX_REJECTED_RATIO` (padrão `0.0001`), `MIN_RATIO_PREVIOUS` (`0.98`) e `VALIDATION_SAMPLE` (`100`), as mesmas do job. `BATCH_SIZE` (`5000`) controla o tamanho de cada `insert_many`.

### Voltar a view para a collection anterior

A PoC nunca apaga collections `estabelecimentos_AAAAMM`. Se uma segunda competência for publicada e for preciso voltar, o nome da anterior está no `status` (`estado.anterior`). No `mongosh`:

```javascript
db.runCommand({ collMod: "estabelecimentos", viewOn: "estabelecimentos_202610", pipeline: [] })
db.carga_controle.updateOne(
  { _id: "_estado" },
  { $set: { ativa: "estabelecimentos_202610", anterior: "estabelecimentos_202611" } }
)
```

No job oficial isso é o comando `swap --to estabelecimentos_202610`.

## O que a PoC faz diferente do job

| Ponto | Job (`cnpj_loader`) | PoC (`poc_carga.py`) |
|---|---|---|
| Origem | Baixa os zips da Receita e lê de dentro do zip | Lê CSVs já descompactados, de um diretório ou de `s3://` |
| Competência | Detecta a mais recente na origem | Sempre informada em `--competencia` |
| Nome do arquivo no controle | `Estabelecimentos0.zip` | Nome do CSV (ex.: `K3241.K03200Y0.D61114.ESTABELE`) |
| Etapas | Um comando (`run`) encadeia tudo | Um comando por etapa, executados à mão |
| Retenção | Remove a collection anterior no início da carga seguinte | Nunca remove collections versionadas |
| Rollback | `swap --to` | Manual, pelo `mongosh` (seção acima) |
| Modo teste | Não existe (há a `previa`, sem MongoDB) | `--teste` e `--limite`, com o prefixo `poc_teste_` |
| Remoção de uma competência | Não existe | `remover --competencia AAAA-MM --confirmar` |

Uma competência publicada pela PoC fica como `concluida` no `carga_controle`. Se o job oficial rodar depois no mesmo database, ele entende que essa competência já foi carregada e não a refaz.
