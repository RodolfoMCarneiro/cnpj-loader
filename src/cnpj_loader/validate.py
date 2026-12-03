"""Validação da collection carregada antes da troca (docs/arquitetura.md, seção 7)."""

import argparse
import logging
from typing import Any

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.read_concern import ReadConcern

from cnpj_loader import control
from cnpj_loader.config import Config

logger = logging.getLogger(__name__)

CAMPOS_OBRIGATORIOS = ("_id", "cnpj_basico", "matriz_filial")


def nome_collection(competencia: str) -> str:
    """``AAAA-MM`` → ``estabelecimentos_AAAAMM``."""
    return "estabelecimentos_" + competencia.replace("-", "")


def _documento_valido(doc: dict[str, Any]) -> bool:
    _id = doc.get("_id")
    return (
        isinstance(_id, str)
        and len(_id) == 14
        and all(campo in doc for campo in CAMPOS_OBRIGATORIOS)
    )


def validar(db: Database, config: Config, competencia: str) -> bool:
    """Executa as quatro verificações da seção 7 (docs/arquitetura.md).

    Lê com ``readConcern: majority``. Reprovada, registra cada falha no log e
    marca a competência como ``falha_validacao`` (uma ``concluida`` não tem o
    status alterado); a collection é preservada.
    """
    leitura = db.with_options(read_concern=ReadConcern("majority"))
    extra = {"competencia": competencia}
    estado = control.obter(leitura, competencia)
    if estado is None:
        logger.error("competencia_nao_iniciada", extra=extra)
        return False

    arquivos = list((estado.get("arquivos") or {}).values())
    lidas, rejeitadas, duplicadas = (
        sum(a.get(campo, 0) for a in arquivos)
        for campo in ("lidas", "rejeitadas", "duplicadas")
    )
    nova = leitura[nome_collection(competencia)]
    total = nova.count_documents({})
    falhas: list[tuple[str, str]] = []

    pendentes = [a["arquivo"] for a in arquivos if a["status"] != control.CONCLUIDO]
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

    ativa = control.collection_ativa(leitura)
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
        if estado["status"] != control.CONCLUIDA:
            control.definir_status(db, competencia, control.FALHA_VALIDACAO)
        return False
    logger.info("validacao_aprovada", extra=extra)
    return True


def cmd_validate(config: Config, args: argparse.Namespace) -> int:
    """Subcomando ``validate``: verificações da seção 7 de docs/arquitetura.md."""
    with MongoClient(config.mongodb_uri) as cliente:
        return 0 if validar(cliente[config.mongodb_db], config, args.competencia) else 1
