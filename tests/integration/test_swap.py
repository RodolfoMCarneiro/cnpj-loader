"""Testes de integração de ``swap`` (docs/arquitetura.md, seção 8): índices, view,
rollback e retenção. Documentos e controle são gravados diretamente, sem o
``loader``."""

import argparse
from typing import Any

import pytest
from pymongo.database import Database

from cnpj_loader import config, control, swap, validate

pytestmark = pytest.mark.integration


def _config(db: Database, uri: str, **env: str) -> config.Config:
    return config.carregar(
        {"MONGODB_URI": uri, "MONGODB_DB": db.name, "RAW_STORAGE_URL": "memory://raw"}
        | env
    )


def _carregar(db: Database, competencia: str, n: int, lidas: int | None = None) -> str:
    """Simula a carga: ``n`` documentos e controle com ``lidas`` (padrão ``n``)."""
    nome = validate.nome_collection(competencia)
    db[nome].insert_many(
        {
            "_id": f"{competencia[:4]}{i:08d}01",
            "cnpj_basico": f"{competencia[:4]}{i:04d}",
            "matriz_filial": 1,
            "competencia": competencia,
        }
        for i in range(n)
    )
    control.iniciar(db, competencia, nome)
    contadores = {
        "lidas": n if lidas is None else lidas,
        "inseridas": n,
        "duplicadas": 0,
        "rejeitadas": 0,
    }
    control.marcar_arquivo(
        db, competencia, "Estabelecimentos0.zip", "concluido", contadores
    )
    return nome


def _swap(
    cfg: config.Config, competencia: str | None = None, to: str | None = None
) -> int:
    return swap.cmd_swap(cfg, argparse.Namespace(competencia=competencia, to=to))


def _view(db: Database) -> dict[str, Any] | None:
    return next(db.list_collections(filter={"name": "estabelecimentos"}), None)


def _view_on(db: Database) -> str:
    view = _view(db)
    assert view is not None
    assert view["type"] == "view"
    return view["options"]["viewOn"]


def _status(db: Database, competencia: str) -> str:
    doc = control.obter(db, competencia)
    assert doc is not None
    return doc["status"]


# --- troca normal -------------------------------------------------------------------


def test_primeira_troca_cria_view_e_segunda_altera(
    db: Database, mongodb_uri: str
) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)

    assert _swap(cfg, "2026-10") == 0
    assert _view_on(db) == outubro
    assert control.collection_ativa(db) == outubro
    assert control.collection_anterior(db) is None
    assert _status(db, "2026-10") == "concluida"

    novembro = _carregar(db, "2026-11", 12)
    assert _swap(cfg, "2026-11") == 0
    assert _view_on(db) == novembro
    assert control.collection_ativa(db) == novembro
    assert control.collection_anterior(db) == outubro
    assert _status(db, "2026-11") == "concluida"
    assert db[outubro].count_documents({}) == 10

    pela_view = list(db["estabelecimentos"].find())
    assert len(pela_view) == 12
    assert {d["competencia"] for d in pela_view} == {"2026-11"}


def test_indices_existem_antes_da_troca(
    db: Database, mongodb_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    nova = _carregar(db, "2026-11", 5)
    original = swap.trocar
    vistos: list[set[str]] = []

    def trocar(banco: Database, nome: str) -> None:
        vistos.append(
            {
                chave
                for i in db[nova].index_information().values()
                for chave, _ in i["key"]
            }
        )
        assert _view(db) is None
        original(banco, nome)

    monkeypatch.setattr(swap, "trocar", trocar)

    assert _swap(_config(db, mongodb_uri), "2026-11") == 0
    assert vistos == [{"_id", "cnpj_basico", "cnae_principal", "endereco.uf"}]
    assert _view_on(db) == nova


@pytest.mark.parametrize(
    ("ativa_n", "nova_n", "lidas"),
    [(10, 5, 6), (100, 90, 90)],
    ids=["contagem-divergente", "queda-frente-a-ativa"],
)
def test_validacao_reprovada_nao_troca(
    db: Database, mongodb_uri: str, ativa_n: int, nova_n: int, lidas: int
) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", ativa_n)
    assert _swap(cfg, "2026-10") == 0
    novembro = _carregar(db, "2026-11", nova_n, lidas)

    assert _swap(cfg, "2026-11") != 0

    assert _view_on(db) == outubro
    assert control.collection_ativa(db) == outubro
    assert _status(db, "2026-11") == "falha_validacao"
    assert db[novembro].count_documents({}) == nova_n
    assert not set(db[novembro].index_information()) - {"_id_"}


def test_excesso_de_rejeitadas_nao_troca(db: Database, mongodb_uri: str) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)
    assert _swap(cfg, "2026-10") == 0
    novembro = validate.nome_collection("2026-11")
    db[novembro].insert_many(
        {"_id": f"{i:012d}01", "cnpj_basico": f"{i:08d}", "matriz_filial": 1}
        for i in range(99)
    )
    control.iniciar(db, "2026-11", novembro)
    control.marcar_arquivo(
        db,
        "2026-11",
        "Estabelecimentos0.zip",
        "concluido",
        {"lidas": 100, "inseridas": 99, "duplicadas": 0, "rejeitadas": 1},
    )

    assert _swap(cfg, "2026-11") != 0
    assert _view_on(db) == outubro
    assert _status(db, "2026-11") == "falha_validacao"


def test_primeira_troca_reprovada_nao_cria_view(db: Database, mongodb_uri: str) -> None:
    _carregar(db, "2026-11", 5, lidas=10)

    assert _swap(_config(db, mongodb_uri), "2026-11") != 0
    assert _view(db) is None
    assert control.collection_ativa(db) is None


def test_troca_reexecutada_preserva_a_anterior(db: Database, mongodb_uri: str) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)
    novembro = _carregar(db, "2026-11", 10)
    assert _swap(cfg, "2026-10") == 0
    assert _swap(cfg, "2026-11") == 0

    assert _swap(cfg, "2026-11") == 0

    assert _view_on(db) == novembro
    assert control.collection_ativa(db) == novembro
    assert control.collection_anterior(db) == outubro


# --- rollback -----------------------------------------------------------------------


def test_rollback_aponta_view_e_atualiza_controle(
    db: Database, mongodb_uri: str
) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)
    novembro = _carregar(db, "2026-11", 12)
    assert _swap(cfg, "2026-10") == 0
    assert _swap(cfg, "2026-11") == 0

    assert _swap(cfg, to=outubro) == 0

    assert _view_on(db) == outubro
    assert control.collection_ativa(db) == outubro
    assert control.collection_anterior(db) == novembro
    assert _status(db, "2026-11") == "concluida"
    assert db["estabelecimentos"].count_documents({}) == 10


def test_rollback_nao_valida(db: Database, mongodb_uri: str) -> None:
    """Collection sem controle e que reprovaria na validação é aceita."""
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)
    assert _swap(cfg, "2026-10") == 0
    db["estabelecimentos_202609"].insert_one({"_id": "curto"})

    assert _swap(cfg, to="estabelecimentos_202609") == 0
    assert _view_on(db) == "estabelecimentos_202609"
    assert control.collection_anterior(db) == outubro
    assert control.obter(db, "2026-09") is None


@pytest.mark.parametrize(
    "destino",
    ["estabelecimentos_202609", "outra", "estabelecimentos", "estabelecimentos_202613"],
    ids=["inexistente", "fora-do-padrao", "a-view", "mes-invalido"],
)
def test_rollback_recusa_destino_invalido(
    db: Database, mongodb_uri: str, destino: str
) -> None:
    cfg = _config(db, mongodb_uri)
    outubro = _carregar(db, "2026-10", 10)
    assert _swap(cfg, "2026-10") == 0
    db["outra"].insert_one({"_id": 1})
    db["estabelecimentos_202613"].insert_one({"_id": 1})

    assert _swap(cfg, to=destino) != 0

    assert _view_on(db) == outubro
    assert control.collection_ativa(db) == outubro
    assert control.collection_anterior(db) is None


# --- limpeza (retenção) -------------------------------------------------------------


def _versionadas(db: Database) -> list[str]:
    return sorted(n for n in db.list_collection_names() if n.startswith("estab"))


@pytest.mark.parametrize(
    ("retencao", "esperadas"),
    [
        ("1", ["202610", "202612"]),
        ("2", ["202610", "202611", "202612"]),
        ("3", ["202609", "202610", "202611", "202612"]),
        ("10", ["202607", "202608", "202609", "202610", "202611", "202612"]),
    ],
)
def test_limpar_respeita_retencao(
    db: Database, mongodb_uri: str, retencao: str, esperadas: list[str]
) -> None:
    for mes in ["202607", "202608", "202609", "202610", "202611", "202612"]:
        db[f"estabelecimentos_{mes}"].insert_one({"_id": mes})
    db["outra"].insert_one({"_id": 1})
    swap.trocar(db, "estabelecimentos_202610")

    removidas = swap.limpar(db, _config(db, mongodb_uri, RETENTION=retencao), "2026-12")

    nomes = ["estabelecimentos", *(f"estabelecimentos_{m}" for m in esperadas)]
    assert _versionadas(db) == nomes
    assert set(removidas).isdisjoint(nomes)
    assert {"outra", "carga_controle"} <= set(db.list_collection_names())
    assert _view_on(db) == "estabelecimentos_202610"


def test_limpar_nunca_dropa_ativa_nem_em_carga(db: Database, mongodb_uri: str) -> None:
    """Ativa mais antiga que as demais (após rollback) e em carga ainda vazia."""
    for mes in ["202608", "202609", "202610", "202611"]:
        db[f"estabelecimentos_{mes}"].insert_one({"_id": mes})
    db.create_collection("estabelecimentos_202612")
    swap.trocar(db, "estabelecimentos_202608")

    swap.limpar(db, _config(db, mongodb_uri), "2026-12")

    assert _versionadas(db) == [
        "estabelecimentos",
        "estabelecimentos_202608",
        "estabelecimentos_202612",
    ]


def test_limpar_preserva_a_collection_da_view_quando_diverge_do_controle(
    db: Database, mongodb_uri: str
) -> None:
    """``swap --to`` interrompido entre ``collMod`` e ``registrar_troca``."""
    for mes in ["202609", "202610", "202611"]:
        db[f"estabelecimentos_{mes}"].insert_one({"_id": mes})
    swap.trocar(db, "estabelecimentos_202611")
    db.command("collMod", "estabelecimentos", viewOn="estabelecimentos_202609")

    swap.limpar(db, _config(db, mongodb_uri), "2026-12")

    assert control.collection_ativa(db) == "estabelecimentos_202611"
    assert _versionadas(db) == [
        "estabelecimentos",
        "estabelecimentos_202609",
        "estabelecimentos_202611",
    ]


def test_limpar_sem_ativa(db: Database, mongodb_uri: str) -> None:
    for mes in ["202610", "202611"]:
        db[f"estabelecimentos_{mes}"].insert_one({"_id": mes})

    removidas = swap.limpar(db, _config(db, mongodb_uri), "2026-11")

    assert removidas == ["estabelecimentos_202610"]
    assert _versionadas(db) == ["estabelecimentos_202611"]
