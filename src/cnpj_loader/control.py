"""Estado da carga na collection ``carga_controle`` (docs/arquitetura.md, seção 5).

Um documento por competência (``_id`` = ``AAAA-MM``) e um documento ``_estado``
com a collection ativa e a anterior. Todas as funções recebem o database como
primeiro argumento e usam o nome original do arquivo (``Estabelecimentos0.zip``);
a chave em ``arquivos`` troca ``.`` por ``_``.
"""

import datetime
from collections.abc import Mapping
from typing import Any

from pymongo.database import Database

COLLECTION = "carga_controle"
ID_ESTADO = "_estado"

CARREGANDO = "carregando"
FALHA_VALIDACAO = "falha_validacao"
CONCLUIDA = "concluida"
STATUS_COMPETENCIA = frozenset({CARREGANDO, FALHA_VALIDACAO, CONCLUIDA})

CONCLUIDO = "concluido"
FALHA = "falha"
STATUS_ARQUIVO = frozenset({CARREGANDO, CONCLUIDO, FALHA})

_PADRAO_COMPETENCIA = r"^[0-9]{4}-[0-9]{2}$"


def _agora() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def chave_arquivo(arquivo: str) -> str:
    """Chave do arquivo em ``arquivos``: ``.`` vira ``_`` (``$set`` aninharia)."""
    return arquivo.replace(".", "_")


def iniciar(db: Database, competencia: str, collection: str) -> None:
    """Cria o documento da competência com status ``carregando``.

    Idempotente: se o documento já existe, nada é alterado (o progresso de uma
    competência em andamento é preservado).
    """
    db[COLLECTION].update_one(
        {"_id": competencia},
        {
            "$setOnInsert": {
                "status": CARREGANDO,
                "collection": collection,
                "arquivos": {},
                "inicio": _agora(),
                "fim": None,
            }
        },
        upsert=True,
    )


def obter(db: Database, competencia: str) -> dict[str, Any] | None:
    """Documento da competência como está gravado, ou ``None`` se não existe."""
    return db[COLLECTION].find_one({"_id": competencia})


def definir_status(db: Database, competencia: str, status: str) -> None:
    """Altera o status da competência; ``fim`` é preenchido ao encerrar.

    ``concluida`` e ``falha_validacao`` gravam ``fim`` com o horário atual;
    ``carregando`` volta ``fim`` para ``None``.
    """
    if status not in STATUS_COMPETENCIA:
        raise ValueError(f"status de competência inválido: {status!r}")
    fim = None if status == CARREGANDO else _agora()
    resultado = db[COLLECTION].update_one(
        {"_id": competencia}, {"$set": {"status": status, "fim": fim}}
    )
    if resultado.matched_count == 0:
        raise LookupError(f"competência {competencia} não iniciada no controle")


def marcar_arquivo(
    db: Database,
    competencia: str,
    arquivo: str,
    status: str,
    contadores: Mapping[str, int],
) -> None:
    """Grava status e contadores de um arquivo da competência.

    Atualiza só o subcampo ``arquivos.<chave>`` (``$set``), sem ler nem regravar o
    documento: workers em paralelo, cada um com o seu arquivo, não se sobrescrevem.
    O subdocumento do arquivo é substituído por inteiro a cada chamada.
    """
    if status not in STATUS_ARQUIVO:
        raise ValueError(f"status de arquivo inválido: {status!r}")
    reservados = {"arquivo", "status"} & set(contadores)
    if reservados:
        raise ValueError(f"contadores não podem usar os campos {sorted(reservados)}")
    registro = {"arquivo": arquivo, "status": status, **contadores}
    resultado = db[COLLECTION].update_one(
        {"_id": competencia},
        {"$set": {f"arquivos.{chave_arquivo(arquivo)}": registro}},
    )
    if resultado.matched_count == 0:
        raise LookupError(f"competência {competencia} não iniciada no controle")


def arquivos_concluidos(db: Database, competencia: str) -> list[str]:
    """Nomes originais dos arquivos com status ``concluido``, em ordem."""
    doc = db[COLLECTION].find_one({"_id": competencia}, {"arquivos": 1})
    arquivos = (doc or {}).get("arquivos") or {}
    return sorted(r["arquivo"] for r in arquivos.values() if r["status"] == CONCLUIDO)


def registrar_troca(db: Database, ativa: str, anterior: str | None) -> None:
    """Grava a collection ativa e a anterior no documento ``_estado``."""
    db[COLLECTION].update_one(
        {"_id": ID_ESTADO},
        {"$set": {"ativa": ativa, "anterior": anterior}},
        upsert=True,
    )


def _estado(db: Database, campo: str) -> str | None:
    doc = db[COLLECTION].find_one({"_id": ID_ESTADO})
    return None if doc is None else doc.get(campo)


def collection_ativa(db: Database) -> str | None:
    """Collection para a qual a view aponta, ou ``None`` antes da 1ª troca."""
    return _estado(db, "ativa")


def collection_anterior(db: Database) -> str | None:
    """Collection ativa antes da última troca, ou ``None``."""
    return _estado(db, "anterior")


def ultima_concluida(db: Database) -> str | None:
    """Maior competência (``AAAA-MM``) com status ``concluida``, ou ``None``."""
    doc = db[COLLECTION].find_one(
        {"_id": {"$regex": _PADRAO_COMPETENCIA}, "status": CONCLUIDA},
        {"_id": 1},
        sort=[("_id", -1)],
    )
    return None if doc is None else doc["_id"]
