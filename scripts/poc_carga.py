"""PoC: carga manual dos Estabelecimentos do CNPJ no MongoDB a partir de CSVs
já descompactados (diretório local ou prefixo ``s3://``).

Script único e autônomo: não importa o pacote ``cnpj_loader``, mas replica a
mesma lógica (parser, carga, validação, índices, view e controle), de modo que o
resultado no MongoDB é o mesmo que o job oficial deixaria. Roteiro completo em
``docs/poc-ec2.md``.

Requisitos: Python 3.9+ e ``pip install "pymongo[zstd]"``. Para ler direto de
``s3://`` (sem copiar para o disco), também ``pip install s3fs``.

Variáveis de ambiente:
  MONGODB_URI          obrigatória (mongodb:// ou mongodb+srv://); nunca é logada
  MONGODB_DB           obrigatória (nome do database)
  BATCH_SIZE           documentos por insert_many            (padrão 5000)
  MIN_RATIO_PREVIOUS   mínimo em relação à collection ativa   (padrão 0.98)
  MAX_REJECTED_RATIO   máximo de linhas rejeitadas            (padrão 0.0001)
  VALIDATION_SAMPLE    documentos na amostra da validação     (padrão 100)

Passo a passo (carga de teste, isolada pelo prefixo ``poc_teste_``):
  python3 poc_carga.py verificar    --origem /dados/202611
  python3 poc_carga.py carregar     --competencia 2026-11 --origem /dados/202611 \\
                                    --teste --limite 100000
  python3 poc_carga.py validar      --competencia 2026-11 --teste
  python3 poc_carga.py publicar     --competencia 2026-11 --teste
  python3 poc_carga.py status       --competencia 2026-11 --teste
  python3 poc_carga.py limpar-teste

Carga completa (nomes oficiais: estabelecimentos_AAAAMM, view estabelecimentos,
carga_controle):
  python3 poc_carga.py carregar     --competencia 2026-11 --origem /dados/202611
  python3 poc_carga.py validar      --competencia 2026-11
  python3 poc_carga.py publicar     --competencia 2026-11
  python3 poc_carga.py status       --competencia 2026-11

Apagar o que a PoC criou para a competência (sem --confirmar, só simula):
  python3 poc_carga.py remover      --competencia 2026-11
  python3 poc_carga.py remover      --competencia 2026-11 --confirmar

Todo comando pode ser interrompido e reexecutado. Códigos de saída: 0 sucesso,
1 falha (carga, validação reprovada), 2 erro de configuração ou de argumentos.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import io
import json
import logging
import os
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from typing import Any, BinaryIO, Iterator, Mapping, Sequence  # noqa: UP035

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import BulkWriteError
from pymongo.read_concern import ReadConcern

logger = logging.getLogger("poc_carga")

PREFIXO_TESTE = "poc_teste_"
_COMPETENCIA = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


# --------------------------------------------------------------------------- #
# Configuração e logs (equivalente a config.py)
# --------------------------------------------------------------------------- #


class ErroConfiguracao(Exception):
    """Variável de ambiente ausente ou inválida."""


@dataclass(frozen=True)
class Config:
    mongodb_uri: str
    mongodb_db: str
    batch_size: int
    min_ratio_previous: float
    max_rejected_ratio: float
    validation_sample: int


def _inteiro(env: Mapping[str, str], nome: str, padrao: int) -> int:
    valor = env.get(nome, "").strip()
    if not valor:
        return padrao
    if not (valor.isascii() and valor.isdigit()) or int(valor) < 1:
        raise ErroConfiguracao(f"{nome} deve ser um inteiro maior ou igual a 1")
    return int(valor)


def _proporcao(env: Mapping[str, str], nome: str, padrao: float) -> float:
    valor = env.get(nome, "").strip()
    if not valor:
        return padrao
    try:
        numero = float(valor)
    except ValueError:
        numero = -1.0
    if not 0 <= numero <= 1:
        raise ErroConfiguracao(f"{nome} deve ser um número entre 0 e 1")
    return numero


def carregar_config(env: Mapping[str, str] | None = None) -> Config:
    """Lê a configuração das variáveis de ambiente (único ponto do script)."""
    env = os.environ if env is None else env
    uri = env.get("MONGODB_URI", "").strip()
    if not uri:
        raise ErroConfiguracao("MONGODB_URI não definida")
    if not uri.startswith(("mongodb://", "mongodb+srv://")):
        # A mensagem nunca mostra o valor da URI.
        raise ErroConfiguracao(
            "MONGODB_URI deve começar com mongodb:// ou mongodb+srv://"
        )
    banco = env.get("MONGODB_DB", "").strip()
    if not banco:
        raise ErroConfiguracao("MONGODB_DB não definida")
    return Config(
        mongodb_uri=uri,
        mongodb_db=banco,
        batch_size=_inteiro(env, "BATCH_SIZE", 5000),
        min_ratio_previous=_proporcao(env, "MIN_RATIO_PREVIOUS", 0.98),
        max_rejected_ratio=_proporcao(env, "MAX_REJECTED_RATIO", 0.0001),
        validation_sample=_inteiro(env, "VALIDATION_SAMPLE", 100),
    )


_UTC = datetime.timezone.utc  # noqa: UP017 (compatível com Python 3.9)
_ATRIBUTOS_DO_REGISTRO = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}
_CREDENCIAL_NA_URI = re.compile(r"(mongodb(?:\+srv)?://)[^@/\s]+@")


class FormatadorJson(logging.Formatter):
    """Uma linha JSON por evento, com os campos de ``extra``."""

    def format(self, record: logging.LogRecord) -> str:
        evento = {
            "horario": datetime.datetime.fromtimestamp(record.created, _UTC).isoformat(
                timespec="milliseconds"
            ),
            "nivel": record.levelname,
            "logger": record.name,
            "evento": record.getMessage(),
        }
        evento.update(
            {k: v for k, v in vars(record).items() if k not in _ATRIBUTOS_DO_REGISTRO}
        )
        if record.exc_info and record.exc_info[1] is not None:
            evento["excecao"] = type(record.exc_info[1]).__name__
            evento["erro"] = str(record.exc_info[1])
        linha = json.dumps(evento, ensure_ascii=False, default=str)
        return _CREDENCIAL_NA_URI.sub(r"\1***@", linha)


def configurar_logs() -> None:
    saida = logging.StreamHandler(sys.stdout)
    saida.setFormatter(FormatadorJson())
    logging.basicConfig(level=logging.INFO, handlers=[saida], force=True)


# --------------------------------------------------------------------------- #
# Nomes no database
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Nomes:
    """Nomes das collections e da view. ``prefixo`` só é usado no modo teste."""

    prefixo: str = ""

    @property
    def view(self) -> str:
        return self.prefixo + "estabelecimentos"

    @property
    def controle(self) -> str:
        return self.prefixo + "carga_controle"

    def collection(self, competencia: str) -> str:
        """``AAAA-MM`` → ``estabelecimentos_AAAAMM``."""
        return self.prefixo + "estabelecimentos_" + competencia.replace("-", "")


def _nomes(args: argparse.Namespace) -> Nomes:
    return Nomes(PREFIXO_TESTE if getattr(args, "teste", False) else "")


# --------------------------------------------------------------------------- #
# Origem: diretório local ou URL (s3://...), sempre em streaming
# --------------------------------------------------------------------------- #


def _remoto(caminho: str) -> bool:
    return "://" in caminho


def nome_arquivo(caminho: str) -> str:
    if _remoto(caminho):
        return caminho.rstrip("/").rsplit("/", 1)[-1]
    return os.path.basename(caminho)


def listar_arquivos(origem: str) -> list[tuple[str, int]]:
    """Arquivos do nível superior da origem, em ordem alfabética, com o tamanho.

    Tudo que estiver na origem é tratado como um único conjunto. Ficam de fora
    subdiretórios, arquivos vazios (ex.: ``_SUCCESS``, marcadores de pasta do S3)
    e arquivos ocultos (nome iniciado por ``.``).
    """
    if _remoto(origem):
        from fsspec.core import url_to_fs  # só é exigido para origem remota

        fs, raiz = url_to_fs(origem)
        encontrados = [
            (fs.unstrip_protocol(item["name"]), int(item.get("size") or 0))
            for item in fs.ls(raiz, detail=True)
            if item.get("type") == "file"
        ]
    elif os.path.isdir(origem):
        encontrados = [
            (entrada.path, entrada.stat().st_size)
            for entrada in os.scandir(origem)
            if entrada.is_file()
        ]
    elif os.path.isfile(origem):
        encontrados = [(origem, os.path.getsize(origem))]
    else:
        encontrados = []
    return sorted(
        (caminho, tamanho)
        for caminho, tamanho in encontrados
        if tamanho > 0 and not nome_arquivo(caminho).startswith(".")
    )


def _abrir(caminho: str) -> BinaryIO:
    if _remoto(caminho):
        import fsspec

        return fsspec.open(caminho, "rb").open()
    return open(caminho, "rb")


# --------------------------------------------------------------------------- #
# Parser (cópia de parser.py; a leitura troca o zip por um CSV já extraído)
# --------------------------------------------------------------------------- #

NUM_COLUNAS = 30
TAMANHOS_CNPJ = (8, 4, 2)  # cnpj_basico, cnpj_ordem, cnpj_dv


def linhas(caminho: str) -> Iterator[list[str]]:
    """Linhas do CSV, em streaming: latin-1, ``;``, aspas ``"``, sem cabeçalho."""
    with _abrir(caminho) as bruto:
        texto = io.TextIOWrapper(bruto, encoding="latin-1", newline="")
        limpo = (linha.replace("\x00", "") for linha in texto)
        yield from csv.reader(limpo, delimiter=";", quotechar='"')


def _data(valor: str) -> str | None:
    """``AAAAMMDD`` → ``AAAA-MM-DD``; zerada, vazia ou inválida → ``None``."""
    if len(valor) != 8 or not (valor.isascii() and valor.isdigit()):
        return None
    try:
        data = datetime.date(int(valor[:4]), int(valor[4:6]), int(valor[6:]))
    except ValueError:
        return None
    return data.isoformat()


def _sem_vazios(campos: dict[str, Any]) -> dict[str, Any]:
    """Remove campos vazios (``""``, ``None``, lista ou subdocumento vazio)."""
    return {k: v for k, v in campos.items() if v not in ("", None, [], {})}


def para_documento(campos: Sequence[str]) -> dict[str, Any] | None:
    """Linha de 30 colunas → documento; ``None`` se a linha deve ser rejeitada.

    O CNPJ é sempre string (zeros à esquerda e CNPJ alfanumérico).
    """
    if len(campos) != NUM_COLUNAS:
        return None
    (
        cnpj_basico,
        cnpj_ordem,
        cnpj_dv,
        matriz_filial,
        nome_fantasia,
        situacao_cadastral,
        data_situacao_cadastral,
        motivo_situacao_cadastral,
        nome_cidade_exterior,
        pais,
        data_inicio_atividade,
        cnae_fiscal_principal,
        cnae_fiscal_secundaria,
        tipo_logradouro,
        logradouro,
        numero,
        complemento,
        bairro,
        cep,
        uf,
        municipio,
        ddd_1,
        telefone_1,
        ddd_2,
        telefone_2,
        ddd_fax,
        fax,
        correio_eletronico,
        situacao_especial,
        data_situacao_especial,
    ) = (c.strip() for c in campos)

    if (len(cnpj_basico), len(cnpj_ordem), len(cnpj_dv)) != TAMANHOS_CNPJ:
        return None
    cnpj = cnpj_basico + cnpj_ordem + cnpj_dv
    if not (matriz_filial.isascii() and matriz_filial.isdigit()):
        return None

    cnaes_secundarios = [c.strip() for c in cnae_fiscal_secundaria.split(",")]

    return _sem_vazios(
        {
            "_id": cnpj,
            "cnpj_basico": cnpj_basico,
            "matriz_filial": int(matriz_filial),
            "nome_fantasia": nome_fantasia,
            "situacao": _sem_vazios(
                {
                    "codigo": situacao_cadastral,
                    "data": _data(data_situacao_cadastral),
                    "motivo": motivo_situacao_cadastral,
                }
            ),
            "situacao_especial": _sem_vazios(
                {
                    "descricao": situacao_especial,
                    "data": _data(data_situacao_especial),
                }
            ),
            "data_inicio_atividade": _data(data_inicio_atividade),
            "cnae_principal": cnae_fiscal_principal,
            "cnaes_secundarios": [c for c in cnaes_secundarios if c],
            "endereco": _sem_vazios(
                {
                    "tipo_logradouro": tipo_logradouro,
                    "logradouro": logradouro,
                    "numero": numero,
                    "complemento": complemento,
                    "bairro": bairro,
                    "cep": cep,
                    "uf": uf,
                    "municipio": municipio,
                    "cidade_exterior": nome_cidade_exterior,
                    "pais": pais,
                }
            ),
            "contato": _sem_vazios(
                {
                    "ddd_1": ddd_1,
                    "telefone_1": telefone_1,
                    "ddd_2": ddd_2,
                    "telefone_2": telefone_2,
                    "ddd_fax": ddd_fax,
                    "fax": fax,
                    "email": correio_eletronico.lower(),
                }
            ),
        }
    )


# --------------------------------------------------------------------------- #
# Controle (cópia de control.py)
# --------------------------------------------------------------------------- #

ID_ESTADO = "_estado"
CARREGANDO = "carregando"
FALHA_VALIDACAO = "falha_validacao"
CONCLUIDA = "concluida"
CONCLUIDO = "concluido"
FALHA = "falha"


def _agora() -> datetime.datetime:
    return datetime.datetime.now(_UTC)


def chave_arquivo(arquivo: str) -> str:
    """Chave do arquivo em ``arquivos``: ``.`` vira ``_`` (``$set`` aninharia)."""
    return arquivo.replace(".", "_")


def iniciar(db: Database, nomes: Nomes, competencia: str) -> None:
    """Cria o documento da competência; se já existe, nada é alterado."""
    db[nomes.controle].update_one(
        {"_id": competencia},
        {
            "$setOnInsert": {
                "status": CARREGANDO,
                "collection": nomes.collection(competencia),
                "arquivos": {},
                "inicio": _agora(),
                "fim": None,
            }
        },
        upsert=True,
    )


def obter(db: Database, nomes: Nomes, competencia: str) -> dict[str, Any] | None:
    return db[nomes.controle].find_one({"_id": competencia})


def definir_status(db: Database, nomes: Nomes, competencia: str, status: str) -> None:
    fim = None if status == CARREGANDO else _agora()
    resultado = db[nomes.controle].update_one(
        {"_id": competencia}, {"$set": {"status": status, "fim": fim}}
    )
    if resultado.matched_count == 0:
        raise LookupError(f"competência {competencia} não iniciada no controle")


def marcar_arquivo(
    db: Database,
    nomes: Nomes,
    competencia: str,
    arquivo: str,
    status: str,
    contadores: Mapping[str, int],
) -> None:
    """Grava status e contadores do arquivo (só o subcampo ``arquivos.<chave>``)."""
    registro = {"arquivo": arquivo, "status": status, **contadores}
    resultado = db[nomes.controle].update_one(
        {"_id": competencia},
        {"$set": {f"arquivos.{chave_arquivo(arquivo)}": registro}},
    )
    if resultado.matched_count == 0:
        raise LookupError(f"competência {competencia} não iniciada no controle")


def arquivos_concluidos(db: Database, nomes: Nomes, competencia: str) -> list[str]:
    doc = db[nomes.controle].find_one({"_id": competencia}, {"arquivos": 1})
    arquivos = (doc or {}).get("arquivos") or {}
    return sorted(r["arquivo"] for r in arquivos.values() if r["status"] == CONCLUIDO)


def registrar_troca(db: Database, nomes: Nomes, ativa: str, anterior: str | None):
    db[nomes.controle].update_one(
        {"_id": ID_ESTADO},
        {"$set": {"ativa": ativa, "anterior": anterior}},
        upsert=True,
    )


def _estado(db: Database, nomes: Nomes, campo: str) -> str | None:
    doc = db[nomes.controle].find_one({"_id": ID_ESTADO})
    return None if doc is None else doc.get(campo)


def collection_ativa(db: Database, nomes: Nomes) -> str | None:
    return _estado(db, nomes, "ativa")


def collection_anterior(db: Database, nomes: Nomes) -> str | None:
    return _estado(db, nomes, "anterior")


# --------------------------------------------------------------------------- #
# Carga (cópia de loader.py)
# --------------------------------------------------------------------------- #

CHAVE_DUPLICADA = 11000


def _cliente_carga(uri: str) -> MongoClient:
    return MongoClient(uri, compressors="zstd", w=1)


def _inserir(
    col: Collection, lote: list[dict[str, Any]], contadores: dict[str, int]
) -> None:
    """``insert_many`` sem ordem; chave duplicada (11000) é ignorada e contada.
    Qualquer outro erro de escrita propaga e falha o arquivo."""
    try:
        col.insert_many(lote, ordered=False)
    except BulkWriteError as erro:
        erros = erro.details["writeErrors"]
        if erro.details.get("writeConcernErrors") or any(
            e["code"] != CHAVE_DUPLICADA for e in erros
        ):
            raise
        contadores["inseridas"] += erro.details["nInserted"]
        contadores["duplicadas"] += len(erros)
    else:
        contadores["inseridas"] += len(lote)


def carregar_arquivo(
    db: Database,
    nomes: Nomes,
    competencia: str,
    caminho: str,
    batch_size: int,
    limite: int | None = None,
) -> dict[str, int]:
    """Carrega um CSV em lotes, gravando o progresso no controle a cada lote."""
    arquivo = nome_arquivo(caminho)
    extra = {"competencia": competencia, "arquivo": arquivo}
    contadores = {"lidas": 0, "inseridas": 0, "duplicadas": 0, "rejeitadas": 0}
    col = db[nomes.collection(competencia)]
    lote: list[dict[str, Any]] = []

    def gravar_lote() -> None:
        _inserir(col, lote, contadores)
        lote.clear()
        marcar_arquivo(db, nomes, competencia, arquivo, CARREGANDO, contadores)

    logger.info("inicio_arquivo", extra=extra)
    marcar_arquivo(db, nomes, competencia, arquivo, CARREGANDO, contadores)
    try:
        for numero, campos in enumerate(linhas(caminho), start=1):
            if limite is not None and numero > limite:
                break
            contadores["lidas"] += 1
            documento = para_documento(campos)
            if documento is None:
                contadores["rejeitadas"] += 1
                logger.warning(
                    "linha_rejeitada",
                    extra={**extra, "linha": numero, "colunas": len(campos)},
                )
                continue
            lote.append(documento)
            if len(lote) >= batch_size:
                gravar_lote()
        if lote:
            gravar_lote()
    except Exception:
        marcar_arquivo(db, nomes, competencia, arquivo, FALHA, contadores)
        raise
    marcar_arquivo(db, nomes, competencia, arquivo, CONCLUIDO, contadores)
    logger.info("fim_arquivo", extra={**extra, **contadores})
    return contadores


def _carregar_em_processo(
    config: Config,
    nomes: Nomes,
    competencia: str,
    caminho: str,
    limite: int | None,
) -> bool:
    """Um arquivo, com o seu próprio ``MongoClient`` (criado dentro do processo)."""
    extra = {"competencia": competencia, "arquivo": nome_arquivo(caminho)}
    try:
        with _cliente_carga(config.mongodb_uri) as client:
            carregar_arquivo(
                client[config.mongodb_db],
                nomes,
                competencia,
                caminho,
                config.batch_size,
                limite,
            )
    except BulkWriteError as erro:
        erros = erro.details["writeErrors"] + erro.details.get("writeConcernErrors", [])
        primeiro = next(e for e in erros if e["code"] != CHAVE_DUPLICADA)
        logger.error(
            "falha_arquivo",
            extra={**extra, "codigo": primeiro["code"], "erro": primeiro["errmsg"]},
        )
        return False
    except Exception:
        logger.exception("falha_arquivo", extra=extra)
        return False
    return True


def _executar(
    config: Config,
    nomes: Nomes,
    competencia: str,
    pendentes: list[str],
    limite: int | None,
    workers: int,
) -> list[bool]:
    """Um processo por arquivo (``spawn``); com um worker, roda em sequência."""
    if min(workers, len(pendentes)) == 1:
        return [
            _carregar_em_processo(config, nomes, competencia, caminho, limite)
            for caminho in pendentes
        ]
    opcoes: dict[str, Any] = {
        "max_workers": min(workers, len(pendentes)),
        "mp_context": get_context("spawn"),
        "initializer": configurar_logs,
    }
    if sys.version_info >= (3, 11):  # noqa: UP036 (o script roda a partir do 3.9)
        opcoes["max_tasks_per_child"] = 1
    with ProcessPoolExecutor(**opcoes) as executor:
        futuros = [
            executor.submit(
                _carregar_em_processo, config, nomes, competencia, caminho, limite
            )
            for caminho in pendentes
        ]
        return [futuro.result() for futuro in futuros]


def cmd_carregar(config: Config, args: argparse.Namespace) -> int:
    competencia: str = args.competencia
    nomes = _nomes(args)
    extra = {"competencia": competencia, "collection": nomes.collection(competencia)}

    caminhos = [caminho for caminho, _ in listar_arquivos(args.origem)]
    if not caminhos:
        logger.error("nenhum_arquivo", extra=extra)
        return 1
    repetidos = len(caminhos) - len({nome_arquivo(c) for c in caminhos})
    if repetidos:
        logger.error("nomes_de_arquivo_repetidos", extra=extra)
        return 1

    with _cliente_carga(config.mongodb_uri) as client:
        db = client[config.mongodb_db]
        iniciar(db, nomes, competencia)
        status = obter(db, nomes, competencia)["status"]
        if status == CONCLUIDA:
            logger.info("competencia_concluida", extra=extra)
            return 0
        if status == FALHA_VALIDACAO:
            definir_status(db, nomes, competencia, CARREGANDO)
        concluidos = set(arquivos_concluidos(db, nomes, competencia))

    pendentes = []
    for caminho in caminhos:
        if nome_arquivo(caminho) in concluidos:
            logger.info(
                "arquivo_pulado", extra={**extra, "arquivo": nome_arquivo(caminho)}
            )
        else:
            pendentes.append(caminho)

    resultados = (
        _executar(config, nomes, competencia, pendentes, args.limite, args.workers)
        if pendentes
        else []
    )
    falhas = resultados.count(False)
    logger.info(
        "fim_carga",
        extra={
            **extra,
            "arquivos": len(caminhos),
            "pendentes": len(pendentes),
            "falhas": falhas,
        },
    )
    return 1 if falhas else 0


# --------------------------------------------------------------------------- #
# Validação (cópia de validate.py)
# --------------------------------------------------------------------------- #

CAMPOS_OBRIGATORIOS = ("_id", "cnpj_basico", "matriz_filial")


def _documento_valido(doc: dict[str, Any]) -> bool:
    _id = doc.get("_id")
    return (
        isinstance(_id, str)
        and len(_id) == 14
        and all(campo in doc for campo in CAMPOS_OBRIGATORIOS)
    )


def validar(db: Database, config: Config, nomes: Nomes, competencia: str) -> bool:
    """Cinco verificações: arquivos, contagem, rejeitadas, comparação, amostra."""
    leitura = db.with_options(read_concern=ReadConcern("majority"))
    extra = {"competencia": competencia}
    estado = obter(leitura, nomes, competencia)
    if estado is None:
        logger.error("competencia_nao_iniciada", extra=extra)
        return False

    arquivos = list((estado.get("arquivos") or {}).values())
    lidas, rejeitadas, duplicadas = (
        sum(a.get(campo, 0) for a in arquivos)
        for campo in ("lidas", "rejeitadas", "duplicadas")
    )
    nova = leitura[nomes.collection(competencia)]
    total = nova.count_documents({})
    falhas: list[tuple[str, str]] = []

    pendentes = [a["arquivo"] for a in arquivos if a["status"] != CONCLUIDO]
    if not arquivos or pendentes:
        detalhe = f"não concluídos: {', '.join(pendentes)}" if arquivos else "nenhum"
        falhas.append(("arquivos", detalhe))

    minimo, maximo = lidas - rejeitadas - duplicadas, lidas - rejeitadas
    if not minimo <= total <= maximo:
        falhas.append(("contagem", f"count={total}, esperado de {minimo} a {maximo}"))

    if lidas and rejeitadas / lidas > config.max_rejected_ratio:
        falhas.append(
            ("rejeitadas", f"{rejeitadas}/{lidas} acima de {config.max_rejected_ratio}")
        )

    ativa = collection_ativa(leitura, nomes)
    if ativa is not None:
        total_ativa = leitura[ativa].count_documents({})
        if total < config.min_ratio_previous * total_ativa:
            falhas.append(
                (
                    "comparacao",
                    f"count={total} abaixo de {config.min_ratio_previous} x "
                    f"{total_ativa} ({ativa})",
                )
            )

    amostra = list(nova.aggregate([{"$sample": {"size": config.validation_sample}}]))
    invalidos = sum(not _documento_valido(doc) for doc in amostra)
    if not amostra or invalidos:
        falhas.append(("amostra", f"{invalidos} inválidos em {len(amostra)}"))

    for verificacao, detalhe in falhas:
        logger.error(
            "validacao_reprovada",
            extra={**extra, "verificacao": verificacao, "detalhe": detalhe},
        )
    if falhas:
        if estado["status"] != CONCLUIDA:
            definir_status(db, nomes, competencia, FALHA_VALIDACAO)
        return False
    logger.info(
        "validacao_aprovada",
        extra={**extra, "documentos": total, "lidas": lidas, "rejeitadas": rejeitadas},
    )
    return True


def cmd_validar(config: Config, args: argparse.Namespace) -> int:
    with MongoClient(config.mongodb_uri) as client:
        aprovada = validar(
            client[config.mongodb_db], config, _nomes(args), args.competencia
        )
    return 0 if aprovada else 1


# --------------------------------------------------------------------------- #
# Publicação: índices + view (cópia de swap.py)
# --------------------------------------------------------------------------- #

INDICES = ("cnpj_basico", "cnae_principal", "endereco.uf")


def trocar(db: Database, nomes: Nomes, nova: str) -> None:
    """Cria a view ou aponta-a para ``nova`` (``collMod``) e registra a troca."""
    ativa = collection_ativa(db, nomes)
    if db.list_collection_names(filter={"name": nomes.view}):
        db.command("collMod", nomes.view, viewOn=nova, pipeline=[])
    else:
        db.create_collection(nomes.view, viewOn=nova, pipeline=[])
    anterior = collection_anterior(db, nomes) if nova == ativa else ativa
    registrar_troca(db, nomes, nova, anterior)


def publicar(db: Database, config: Config, nomes: Nomes, competencia: str) -> bool:
    """Valida, cria os índices, troca a view e marca a competência ``concluida``.
    A view só é trocada se a validação passar."""
    extra = {"competencia": competencia}
    if not validar(db, config, nomes, competencia):
        return False
    nova = nomes.collection(competencia)
    for campo in INDICES:
        logger.info("criando_indice", extra={**extra, "campo": campo})
        db[nova].create_index(campo)
    trocar(db, nomes, nova)
    definir_status(db, nomes, competencia, CONCLUIDA)
    logger.info(
        "troca_concluida", extra={**extra, "view": nomes.view, "collection": nova}
    )
    return True


def cmd_publicar(config: Config, args: argparse.Namespace) -> int:
    with MongoClient(config.mongodb_uri) as client:
        ok = publicar(client[config.mongodb_db], config, _nomes(args), args.competencia)
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# Comandos de apoio (só existem na PoC)
# --------------------------------------------------------------------------- #


def _imprimir(dados: Any) -> None:
    print(json.dumps(dados, ensure_ascii=False, indent=2, default=str))


def cmd_verificar(config: Config, args: argparse.Namespace) -> int:
    """Confere o acesso ao Mongo e à origem e mostra uma amostra. Não grava nada."""
    with MongoClient(config.mongodb_uri) as client:
        client.admin.command("ping")
        versao = client.server_info().get("version")

    arquivos = []
    exemplo = None
    for caminho, tamanho in listar_arquivos(args.origem):
        lidas = rejeitadas = 0
        for numero, campos in enumerate(linhas(caminho), start=1):
            if numero > args.linhas:
                break
            lidas += 1
            documento = para_documento(campos)
            if documento is None:
                rejeitadas += 1
            elif exemplo is None:
                exemplo = documento
        arquivos.append(
            {
                "arquivo": nome_arquivo(caminho),
                "bytes": tamanho,
                "linhas_lidas": lidas,
                "rejeitadas": rejeitadas,
            }
        )

    _imprimir(
        {
            "mongodb": {
                "conexao": "ok",
                "versao": versao,
                "database": config.mongodb_db,
            },
            "origem": args.origem,
            "arquivos": arquivos,
            "total_bytes": sum(a["bytes"] for a in arquivos),
            "documento_exemplo": exemplo,
        }
    )
    if not arquivos:
        logger.error("nenhum_arquivo")
        return 1
    if any(a["rejeitadas"] == a["linhas_lidas"] for a in arquivos):
        logger.error("arquivo_fora_do_layout")
        return 1
    return 0


def cmd_status(config: Config, args: argparse.Namespace) -> int:
    """Retrato do database: controle, view, collections e índices. Só leitura."""
    nomes = _nomes(args)
    with MongoClient(config.mongodb_uri) as client:
        db = client[config.mongodb_db]
        filtro = {"_id": args.competencia} if args.competencia else {}
        controle = [
            doc for doc in db[nomes.controle].find(filtro) if doc["_id"] != ID_ESTADO
        ]
        view = next(db.list_collections(filter={"name": nomes.view}), None)
        versionadas = sorted(
            nome
            for nome in db.list_collection_names(filter={"type": "collection"})
            if nome.startswith(nomes.prefixo + "estabelecimentos_")
        )
        _imprimir(
            {
                "database": config.mongodb_db,
                "view": {
                    "nome": nomes.view,
                    "aponta_para": view and view["options"].get("viewOn"),
                },
                "estado": {
                    "ativa": collection_ativa(db, nomes),
                    "anterior": collection_anterior(db, nomes),
                },
                "collections": [
                    {
                        "nome": nome,
                        "documentos_estimados": db[nome].estimated_document_count(),
                        "indices": sorted(db[nome].index_information()),
                    }
                    for nome in versionadas
                ],
                "controle": controle,
            }
        )
    return 0


def cmd_limpar_teste(config: Config, args: argparse.Namespace) -> int:
    """Remove só o que a carga de teste criou (nomes iniciados por ``poc_teste_``)."""
    with MongoClient(config.mongodb_uri) as client:
        db = client[config.mongodb_db]
        for nome in sorted(db.list_collection_names()):
            if nome.startswith(PREFIXO_TESTE):
                db.drop_collection(nome)
                logger.info("removida", extra={"collection": nome})
    return 0


def cmd_remover(config: Config, args: argparse.Namespace) -> int:
    """Apaga o que a PoC criou para uma competência (nomes oficiais).

    Sem ``--confirmar`` só mostra o que seria feito. A view nunca fica apontando
    para uma collection inexistente: se a collection removida é a ativa, a view
    volta para a anterior (quando ela existe) ou é removida junto.
    """
    nomes = Nomes()
    competencia: str = args.competencia
    alvo = nomes.collection(competencia)
    with MongoClient(config.mongodb_uri) as client:
        db = client[config.mongodb_db]
        existentes = set(db.list_collection_names())
        view = next(db.list_collections(filter={"name": nomes.view}), None)
        aponta_para = view and view["options"].get("viewOn")
        ativa = collection_ativa(db, nomes)
        anterior = collection_anterior(db, nomes)
        em_uso = alvo in (ativa, aponta_para)
        volta_para = (
            anterior if em_uso and anterior != alvo and anterior in existentes else None
        )

        acoes: list[tuple[str, str]] = []
        if em_uso and volta_para:
            acoes.append(("view_volta_para", volta_para))
        elif em_uso and view is not None:
            acoes.append(("view_removida", nomes.view))
        if alvo in existentes:
            acoes.append(("collection_removida", alvo))
        if obter(db, nomes, competencia) is not None:
            acoes.append(("controle_removido", competencia))

        extra = {"competencia": competencia, "confirmado": bool(args.confirmar)}
        if not acoes:
            logger.info("nada_a_remover", extra=extra)
            return 0
        if not args.confirmar:
            for acao, objeto in acoes:
                logger.info("simulacao", extra={**extra, "acao": acao, "alvo": objeto})
            logger.warning("nada_foi_removido_use_--confirmar", extra=extra)
            return 0

        # A view é tratada antes do drop: nunca aponta para algo que não existe.
        if em_uso and volta_para:
            db.command("collMod", nomes.view, viewOn=volta_para, pipeline=[])
            registrar_troca(db, nomes, volta_para, None)
        elif em_uso:
            db.drop_collection(nomes.view)
            db[nomes.controle].delete_one({"_id": ID_ESTADO})
        db.drop_collection(alvo)
        db[nomes.controle].delete_one({"_id": competencia})
        if nomes.controle in existentes and db[nomes.controle].count_documents({}) == 0:
            db.drop_collection(nomes.controle)
            acoes.append(("collection_removida", nomes.controle))
        for acao, objeto in acoes:
            logger.info(acao, extra={**extra, "alvo": objeto})
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _competencia(valor: str) -> str:
    if not _COMPETENCIA.fullmatch(valor):
        raise argparse.ArgumentTypeError("use o formato AAAA-MM (ex.: 2026-11)")
    return valor


def _positivo(valor: str) -> int:
    if not (valor.isascii() and valor.isdigit()) or int(valor) < 1:
        raise argparse.ArgumentTypeError("use um inteiro maior ou igual a 1")
    return int(valor)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="poc_carga.py",
        description="PoC: carga manual de Estabelecimentos (CSV) no MongoDB.",
    )
    sub = parser.add_subparsers(dest="comando", required=True)
    origem = "diretório local ou URL (s3://bucket/prefixo/) com os CSVs"
    teste = "usa nomes isolados com o prefixo " + PREFIXO_TESTE

    p = sub.add_parser("verificar", help="testa Mongo e origem; não grava nada")
    p.add_argument("--origem", required=True, help=origem)
    p.add_argument("--linhas", type=_positivo, default=1000, help="linhas por arquivo")
    p.set_defaults(func=cmd_verificar)

    p = sub.add_parser("carregar", help="insere os documentos na collection")
    p.add_argument("--competencia", required=True, type=_competencia)
    p.add_argument("--origem", required=True, help=origem)
    p.add_argument("--workers", type=_positivo, default=4, help="arquivos em paralelo")
    p.add_argument("--teste", action="store_true", help=teste)
    p.add_argument(
        "--limite", type=_positivo, help="linhas por arquivo (só com --teste)"
    )
    p.set_defaults(func=cmd_carregar)

    p = sub.add_parser("validar", help="roda as verificações da carga")
    p.add_argument("--competencia", required=True, type=_competencia)
    p.add_argument("--teste", action="store_true", help=teste)
    p.set_defaults(func=cmd_validar)

    p = sub.add_parser("publicar", help="valida, cria índices e troca a view")
    p.add_argument("--competencia", required=True, type=_competencia)
    p.add_argument("--teste", action="store_true", help=teste)
    p.set_defaults(func=cmd_publicar)

    p = sub.add_parser("status", help="mostra controle, view, contagens e índices")
    p.add_argument("--competencia", type=_competencia)
    p.add_argument("--teste", action="store_true", help=teste)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("limpar-teste", help="remove os objetos " + PREFIXO_TESTE + "*")
    p.set_defaults(func=cmd_limpar_teste)

    p = sub.add_parser(
        "remover", help="apaga collection, controle e view de uma competência"
    )
    p.add_argument("--competencia", required=True, type=_competencia)
    p.add_argument(
        "--confirmar", action="store_true", help="sem isto, só mostra o que faria"
    )
    p.set_defaults(func=cmd_remover)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if getattr(args, "limite", None) is not None and not args.teste:
        # Um arquivo lido pela metade nunca pode ficar "concluido" no controle oficial.
        parser.error("--limite só é aceito junto com --teste")
    configurar_logs()
    try:
        config = carregar_config()
    except ErroConfiguracao as erro:
        logger.error("erro_configuracao", extra={"erro": str(erro)})
        return 2
    try:
        return args.func(config, args)
    except Exception:
        logger.exception("falha_" + args.comando.replace("-", "_"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
