"""Fixtures compartilhadas da suíte.

- ``caminho_amostra``: caminho do zip de amostra (anonimizado) (``tests/fixtures``).
- ``mongodb_uri``: URI do Mongo de testes (``MONGODB_URI_TEST``, definida pelo
  serviço ``dev`` do docker compose).
- ``mongo_client``: um ``MongoClient`` por sessão de testes.
- ``db``: database com nome aleatório, removido ao final de cada teste.
"""

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from pymongo import MongoClient
from pymongo.database import Database

DIR_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def caminho_amostra() -> Path:
    """Zip anonimizado com 254 linhas no formato original da Receita."""
    caminho = DIR_FIXTURES / "Estabelecimentos_amostra.zip"
    assert caminho.is_file(), f"fixture ausente: {caminho}"
    return caminho


@pytest.fixture(scope="session")
def mongodb_uri() -> str:
    """URI do MongoDB de testes. Sem ela, os testes de integração falham."""
    uri = os.environ.get("MONGODB_URI_TEST")
    if not uri:
        pytest.fail(
            "MONGODB_URI_TEST não definida. Rode os testes de integração com "
            "`docker compose run --rm dev pytest -m integration`.",
            pytrace=False,
        )
    return uri


@pytest.fixture(scope="session")
def mongo_client(mongodb_uri: str) -> Iterator[MongoClient]:
    client: MongoClient = MongoClient(mongodb_uri, serverSelectionTimeoutMS=10_000)
    yield client
    client.close()


@pytest.fixture
def db(mongo_client: MongoClient) -> Iterator[Database]:
    """Database exclusivo do teste, com nome aleatório, removido ao final."""
    nome = f"teste_{uuid.uuid4().hex[:16]}"
    yield mongo_client[nome]
    mongo_client.drop_database(nome)
