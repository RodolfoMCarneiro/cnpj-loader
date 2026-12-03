"""Carga dos zips em ``estabelecimentos_AAAAMM`` com pool de processos.

docs/arquitetura.md, seções 5 e 6: um zip por processo,
``insert_many(ordered=False)`` em lotes, erro de chave duplicada (11000) ignorado e
contado, qualquer outro erro de escrita falha o arquivo. Arquivos ``concluido`` no
controle são pulados.
"""

import argparse
import logging
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import BulkWriteError

from cnpj_loader import control, parser, validate
from cnpj_loader.config import Config, configurar_logs

logger = logging.getLogger(__name__)

CHAVE_DUPLICADA = 11000


def _cliente(config: Config) -> MongoClient:
    return MongoClient(config.mongodb_uri, compressors="zstd", w=1)


def _inserir(
    col: Collection, lote: list[dict[str, Any]], contadores: dict[str, int]
) -> None:
    """Insere o lote e soma ``inseridas`` e ``duplicadas`` (erros 11000).

    Qualquer outro erro de escrita, ou de write concern, é propagado.
    """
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
    competencia: str,
    collection: str,
    caminho: str | Path,
    batch_size: int,
) -> dict[str, int]:
    """Carrega um zip na ``collection`` e registra o progresso no controle.

    O arquivo fica ``carregando`` (contadores atualizados a cada lote) e termina
    ``concluido``; em qualquer exceção é marcado ``falha`` e a exceção propaga.
    Devolve os contadores ``lidas``, ``inseridas``, ``duplicadas`` e ``rejeitadas``.
    """
    arquivo = Path(caminho).name
    extra = {"competencia": competencia, "arquivo": arquivo}
    contadores = {"lidas": 0, "inseridas": 0, "duplicadas": 0, "rejeitadas": 0}
    col = db[collection]
    lote: list[dict[str, Any]] = []

    def gravar_lote() -> None:
        _inserir(col, lote, contadores)
        lote.clear()
        control.marcar_arquivo(db, competencia, arquivo, control.CARREGANDO, contadores)

    logger.info("inicio_arquivo", extra=extra)
    control.marcar_arquivo(db, competencia, arquivo, control.CARREGANDO, contadores)
    try:
        for numero, campos in enumerate(parser.linhas(caminho), start=1):
            contadores["lidas"] += 1
            documento = parser.para_documento(campos)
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
        control.marcar_arquivo(db, competencia, arquivo, control.FALHA, contadores)
        raise
    control.marcar_arquivo(db, competencia, arquivo, control.CONCLUIDO, contadores)
    logger.info("fim_arquivo", extra={**extra, **contadores})
    return contadores


def _carregar_em_processo(
    config: Config, competencia: str, collection: str, caminho: Path
) -> bool:
    """Tarefa do worker: cria o próprio ``MongoClient`` e carrega um zip.

    Em falha (já registrada no controle) loga e devolve ``False``, para que os
    demais arquivos continuem.
    """
    extra = {"competencia": competencia, "arquivo": caminho.name}
    try:
        with _cliente(config) as client:
            carregar_arquivo(
                client[config.mongodb_db],
                competencia,
                collection,
                caminho,
                config.batch_size,
            )
    except BulkWriteError as erro:
        # O texto da exceção traz todos os documentos do lote: loga só um erro.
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


def _zips(caminho: Path) -> list[Path]:
    """O próprio arquivo, ou os ``*.zip`` do diretório em ordem alfabética."""
    if caminho.is_dir():
        return sorted(p for p in caminho.glob("*.zip") if p.is_file())
    return [caminho] if caminho.is_file() else []


def _executar(
    config: Config, competencia: str, collection: str, pendentes: list[Path]
) -> list[bool]:
    """Um zip por processo, no máximo ``WORKERS`` ao mesmo tempo."""
    # spawn: o worker não herda o MongoClient nem as threads do processo pai;
    # max_tasks_per_child=1: um processo (e um MongoClient) por arquivo;
    # initializer: o spawn também não herda a configuração do logging.
    with ProcessPoolExecutor(
        max_workers=min(config.workers, len(pendentes)),
        mp_context=get_context("spawn"),
        max_tasks_per_child=1,
        initializer=configurar_logs,
    ) as executor:
        return list(
            executor.map(
                _carregar_em_processo,
                repeat(config),
                repeat(competencia),
                repeat(collection),
                pendentes,
            )
        )


def cmd_load(config: Config, args: argparse.Namespace) -> int:
    """Subcomando ``load``: carrega um zip ou todos os zips de um diretório.

    Devolve 0 se todos os arquivos terminaram ``concluido`` e 1 caso contrário.
    """
    competencia: str = args.competencia
    collection = validate.nome_collection(competencia)
    extra = {"competencia": competencia}
    caminhos = _zips(Path(args.caminho))
    if not caminhos:
        logger.error("nenhum_zip", extra={**extra, "caminho": str(args.caminho)})
        return 1

    with _cliente(config) as client:
        db = client[config.mongodb_db]
        control.iniciar(db, competencia, collection)
        status = control.obter(db, competencia)["status"]
        if status == control.CONCLUIDA:
            # Nunca grava na collection de uma competência já concluída (a ativa).
            logger.info("competencia_concluida", extra=extra)
            return 0
        if status == control.FALHA_VALIDACAO:
            control.definir_status(db, competencia, control.CARREGANDO)
        concluidos = set(control.arquivos_concluidos(db, competencia))

    pendentes = []
    for caminho in caminhos:
        if caminho.name in concluidos:
            logger.info("arquivo_pulado", extra={**extra, "arquivo": caminho.name})
        else:
            pendentes.append(caminho)
    resultados = (
        _executar(config, competencia, collection, pendentes) if pendentes else []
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
