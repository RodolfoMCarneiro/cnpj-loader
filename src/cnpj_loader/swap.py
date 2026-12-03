"""Índices, troca da view ``estabelecimentos``, rollback e retenção.

Ver docs/arquitetura.md, seção 8.
"""

import argparse
import logging
import re

from pymongo import MongoClient
from pymongo.database import Database

from cnpj_loader import control, validate
from cnpj_loader.config import Config

logger = logging.getLogger(__name__)

VIEW = "estabelecimentos"
INDICES = ("cnpj_basico", "cnae_principal", "endereco.uf")
_VERSIONADA = re.compile(r"estabelecimentos_[0-9]{4}(0[1-9]|1[0-2])")


def trocar(db: Database, nova: str) -> None:
    """Cria ou altera a view para ``nova`` e registra a troca no controle.

    Reexecutada com a view já em ``nova``, preserva a anterior registrada.
    """
    ativa = control.collection_ativa(db)
    if db.list_collection_names(filter={"name": VIEW}):
        db.command("collMod", VIEW, viewOn=nova, pipeline=[])
    else:
        db.create_collection(VIEW, viewOn=nova, pipeline=[])
    anterior = control.collection_anterior(db) if nova == ativa else ativa
    control.registrar_troca(db, nova, anterior)


def troca_normal(db: Database, config: Config, competencia: str) -> bool:
    """Valida, indexa, troca a view e marca a competência ``concluida``."""
    if not validate.validar(db, config, competencia):
        return False
    nova = validate.nome_collection(competencia)
    for campo in INDICES:
        db[nova].create_index(campo)
    trocar(db, nova)
    control.definir_status(db, competencia, control.CONCLUIDA)
    logger.info("troca_concluida", extra={"competencia": competencia})
    return True


def rollback(db: Database, destino: str) -> bool:
    """Aponta a view para ``destino`` sem validar; recusa nome inválido ou
    collection inexistente. Não altera o status das competências."""
    if not _VERSIONADA.fullmatch(destino) or not db.list_collection_names(
        filter={"name": destino, "type": "collection"}
    ):
        logger.error("rollback_recusado", extra={"collection": destino})
        return False
    trocar(db, destino)
    logger.info("rollback_concluido", extra={"collection": destino})
    return True


def limpar(db: Database, config: Config, competencia: str) -> list[str]:
    """Dropa as ``estabelecimentos_AAAAMM`` excedentes à retenção.

    Mantém a ativa do controle, a lida pela view (``viewOn``, caso divirjam após
    uma troca interrompida), a da ``competencia`` em carga e as
    ``RETENTION - 1`` outras mais recentes. Devolve os nomes removidos.
    """
    view = next(db.list_collections(filter={"name": VIEW}), None)
    preservadas = {
        control.collection_ativa(db),
        view and view["options"].get("viewOn"),
        validate.nome_collection(competencia),
    }
    outras = sorted(
        (
            nome
            for nome in db.list_collection_names(filter={"type": "collection"})
            if _VERSIONADA.fullmatch(nome) and nome not in preservadas
        ),
        reverse=True,
    )
    removidas = outras[config.retention - 1 :]
    for nome in removidas:
        db.drop_collection(nome)
        logger.info(
            "collection_removida",
            extra={"competencia": competencia, "collection": nome},
        )
    return removidas


def cmd_swap(config: Config, args: argparse.Namespace) -> int:
    """Subcomando ``swap``: ``--competencia AAAA-MM`` (troca normal) ou
    ``--to <collection>`` (rollback manual)."""
    with MongoClient(config.mongodb_uri) as cliente:
        db = cliente[config.mongodb_db]
        if args.to is not None:
            return 0 if rollback(db, args.to) else 1
        return 0 if troca_normal(db, config, args.competencia) else 1
