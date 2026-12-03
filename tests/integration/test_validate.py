"""Testes de integração de ``validate`` (docs/arquitetura.md, seção 7).

Documentos e controle são gravados diretamente, sem o ``loader``.
"""

import argparse
import logging
from typing import Any

import pytest
from pymongo import MongoClient, monitoring
from pymongo.database import Database

from cnpj_loader import config, control, validate

pytestmark = pytest.mark.integration

COMP = "2026-11"
NOVA = "estabelecimentos_202611"
ATIVA = "estabelecimentos_202610"


def _config(db: Database, uri: str, **env: str) -> config.Config:
    return config.carregar(
        {"MONGODB_URI": uri, "MONGODB_DB": db.name, "RAW_STORAGE_URL": "memory://raw"}
        | env
    )


def _docs(n: int) -> list[dict[str, Any]]:
    return [
        {"_id": f"{i:012d}01", "cnpj_basico": f"{i:012d}"[:8], "matriz_filial": 1}
        for i in range(n)
    ]


def _preparar(
    db: Database,
    docs: int | list[dict[str, Any]],
    *contadores: dict[str, int],
    competencia: str = COMP,
) -> None:
    """Grava os documentos na collection da competência e um arquivo por contador."""
    docs = _docs(docs) if isinstance(docs, int) else docs
    control.iniciar(db, competencia, validate.nome_collection(competencia))
    if docs:
        db[validate.nome_collection(competencia)].insert_many(docs)
    for i, c in enumerate(contadores):
        cheio = {"lidas": 0, "inseridas": 0, "duplicadas": 0, "rejeitadas": 0} | c
        control.marcar_arquivo(
            db, competencia, f"Estabelecimentos{i}.zip", "concluido", cheio
        )


def _status(db: Database) -> str:
    doc = control.obter(db, COMP)
    assert doc is not None
    return doc["status"]


def test_aprovada_sem_collection_ativa(db: Database, mongodb_uri: str) -> None:
    _preparar(db, 150, {"lidas": 100}, {"lidas": 50})

    assert validate.validar(db, _config(db, mongodb_uri), COMP)
    assert _status(db) == "carregando"


@pytest.mark.parametrize(
    ("total", "aprovada"),
    [(89, False), (90, True), (95, True), (100, True), (101, False)],
)
def test_contagem_na_faixa(
    db: Database, mongodb_uri: str, total: int, aprovada: bool
) -> None:
    """Σ(lidas - rej - dup) = 90 ≤ count ≤ Σ(lidas - rej) = 100."""
    _preparar(
        db,
        total,
        {"lidas": 60, "rejeitadas": 1, "duplicadas": 6},
        {"lidas": 41, "duplicadas": 4},
    )
    cfg = _config(db, mongodb_uri, MAX_REJECTED_RATIO="0.1")

    assert validate.validar(db, cfg, COMP) is aprovada
    assert _status(db) == ("carregando" if aprovada else "falha_validacao")


@pytest.mark.parametrize(("rejeitadas", "aprovada"), [(1, True), (2, False)])
def test_proporcao_de_rejeitadas_usa_menor_ou_igual(
    db: Database, mongodb_uri: str, rejeitadas: int, aprovada: bool
) -> None:
    """1/100 = 0,01 passa com ``MAX_REJECTED_RATIO=0.01``; 2/100 reprova."""
    _preparar(db, 100 - rejeitadas, {"lidas": 100, "rejeitadas": rejeitadas})
    cfg = _config(db, mongodb_uri, MAX_REJECTED_RATIO="0.01")

    assert validate.validar(db, cfg, COMP) is aprovada


@pytest.mark.parametrize(("total", "aprovada"), [(98, True), (97, False)])
def test_comparacao_com_a_collection_ativa(
    db: Database, mongodb_uri: str, total: int, aprovada: bool
) -> None:
    db[ATIVA].insert_many(_docs(100))
    control.registrar_troca(db, ATIVA, None)
    _preparar(db, total, {"lidas": total})

    assert validate.validar(db, _config(db, mongodb_uri), COMP) is aprovada


def test_comparacao_usa_a_ativa_e_nao_a_ultima_concluida(
    db: Database, mongodb_uri: str
) -> None:
    """Após rollback, a ativa (menor) é a referência, não a última concluída."""
    db["estabelecimentos_202609"].insert_many(_docs(50))
    db[ATIVA].insert_many(_docs(100))
    control.iniciar(db, "2026-10", ATIVA)
    control.definir_status(db, "2026-10", "concluida")
    control.registrar_troca(db, "estabelecimentos_202609", ATIVA)
    _preparar(db, 60, {"lidas": 60})

    assert validate.validar(db, _config(db, mongodb_uri), COMP)


def test_primeira_carga_passa_na_comparacao(db: Database, mongodb_uri: str) -> None:
    _preparar(db, 1, {"lidas": 1})

    assert control.collection_ativa(db) is None
    assert validate.validar(db, _config(db, mongodb_uri), COMP)


@pytest.mark.parametrize(
    "ruim",
    [
        {"_id": "1234567800011", "cnpj_basico": "12345678", "matriz_filial": 1},
        {"_id": 12345678000101, "cnpj_basico": "12345678", "matriz_filial": 1},
        {"_id": "12345678000101", "matriz_filial": 1},
        {"_id": "12345678000101", "cnpj_basico": "12345678"},
    ],
    ids=["id-13", "id-int", "sem-cnpj-basico", "sem-matriz-filial"],
)
def test_amostra_reprova_documento_invalido(
    db: Database, mongodb_uri: str, ruim: dict[str, Any]
) -> None:
    _preparar(db, [*_docs(9), ruim], {"lidas": 10})
    cfg = _config(db, mongodb_uri, VALIDATION_SAMPLE="10")

    assert not validate.validar(db, cfg, COMP)
    assert _status(db) == "falha_validacao"


def test_collection_vazia_reprova(
    db: Database, mongodb_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _preparar(db, 0, {"lidas": 0})

    with caplog.at_level(logging.ERROR, logger="cnpj_loader.validate"):
        assert not validate.validar(db, _config(db, mongodb_uri), COMP)
    assert _status(db) == "falha_validacao"
    assert [r.verificacao for r in caplog.records] == ["amostra"]


@pytest.mark.parametrize("status", [None, "carregando", "falha"])
def test_sem_arquivos_ou_arquivo_nao_concluido_reprova(
    db: Database,
    mongodb_uri: str,
    caplog: pytest.LogCaptureFixture,
    status: str | None,
) -> None:
    if status is None:
        _preparar(db, 10)  # controle sem nenhum arquivo
    else:
        _preparar(db, 10, {"lidas": 10})
        control.marcar_arquivo(db, COMP, "Estabelecimentos7.zip", status, {})

    with caplog.at_level(logging.ERROR, logger="cnpj_loader.validate"):
        assert not validate.validar(db, _config(db, mongodb_uri), COMP)

    assert _status(db) == "falha_validacao"
    detalhe = {r.verificacao: r.detalhe for r in caplog.records}["arquivos"]
    if status is not None:
        assert "Estabelecimentos7.zip" in detalhe
        assert "Estabelecimentos0.zip" not in detalhe


def test_reprovada_nao_altera_competencia_concluida(
    db: Database, mongodb_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _preparar(db, 10, {"lidas": 50})
    control.definir_status(db, COMP, "concluida")

    with caplog.at_level(logging.ERROR, logger="cnpj_loader.validate"):
        assert not validate.validar(db, _config(db, mongodb_uri), COMP)

    assert _status(db) == "concluida"
    assert [r.verificacao for r in caplog.records] == ["contagem"]


def test_competencia_nao_iniciada_reprova(db: Database, mongodb_uri: str) -> None:
    db[NOVA].insert_many(_docs(10))

    assert not validate.validar(db, _config(db, mongodb_uri), COMP)
    assert control.obter(db, COMP) is None


def test_reprovada_preserva_a_collection_e_loga(
    db: Database, mongodb_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _preparar(db, 10, {"lidas": 50})

    with caplog.at_level(logging.INFO, logger="cnpj_loader.validate"):
        assert not validate.validar(db, _config(db, mongodb_uri), COMP)

    assert db[NOVA].count_documents({}) == 10
    reprovadas = [r for r in caplog.records if r.getMessage() == "validacao_reprovada"]
    assert [r.verificacao for r in reprovadas] == ["contagem"]
    assert all(r.competencia == COMP for r in reprovadas)
    assert mongodb_uri not in caplog.text


def test_aprovada_loga(
    db: Database, mongodb_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    _preparar(db, 10, {"lidas": 10})

    with caplog.at_level(logging.INFO, logger="cnpj_loader.validate"):
        assert validate.validar(db, _config(db, mongodb_uri), COMP)

    [registro] = [r for r in caplog.records if r.getMessage() == "validacao_aprovada"]
    assert registro.competencia == COMP


class _Comandos(monitoring.CommandListener):
    def __init__(self) -> None:
        self.iniciados: list[monitoring.CommandStartedEvent] = []

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        self.iniciados.append(event)

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        pass


def test_le_com_read_concern_majority(db: Database, mongodb_uri: str) -> None:
    db[ATIVA].insert_many(_docs(10))
    control.registrar_troca(db, ATIVA, None)
    _preparar(db, 10, {"lidas": 10})
    ouvinte = _Comandos()

    with MongoClient(mongodb_uri, event_listeners=[ouvinte]) as cliente:
        assert validate.validar(cliente[db.name], _config(db, mongodb_uri), COMP)

    leituras = [e for e in ouvinte.iniciados if e.command_name in ("find", "aggregate")]
    alvos = {e.command[e.command_name] for e in leituras}
    assert {"carga_controle", NOVA, ATIVA} <= alvos
    assert all(e.command.get("readConcern") == {"level": "majority"} for e in leituras)


def test_cmd_validate_devolve_codigo_de_saida(db: Database, mongodb_uri: str) -> None:
    _preparar(db, 10, {"lidas": 10})
    cfg = _config(db, mongodb_uri)
    args = argparse.Namespace(competencia=COMP)

    assert validate.cmd_validate(cfg, args) == 0

    db[NOVA].delete_one({})
    db[NOVA].insert_one({"_id": "curto", "cnpj_basico": "x", "matriz_filial": 1})
    assert validate.cmd_validate(cfg, args) != 0
    assert _status(db) == "falha_validacao"
