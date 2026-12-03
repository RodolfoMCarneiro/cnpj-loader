"""Testes de integração de ``control`` (docs/arquitetura.md, seção 5).

Todas as funções recebem o database como primeiro argumento.
"""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database

from cnpj_loader import control

pytestmark = pytest.mark.integration

CONTROLE = "carga_controle"
COMP = "2026-11"
COL = "estabelecimentos_202611"


def _chave(nome: str) -> str:
    """Chave do arquivo em ``arquivos`` (docs/arquitetura.md, seção 5): ``.``→``_``."""
    return nome.replace(".", "_")


def _arquivos(db: Database, competencia: str = COMP) -> dict[str, dict[str, Any]]:
    """Subdocumentos de ``arquivos`` (como gravados), indexados pelo nome original.

    Confere o formato documentado: chave = nome com ``.`` trocado por ``_`` e nome
    original no campo ``arquivo``.
    """
    doc = control.obter(db, competencia)
    assert doc is not None
    por_nome: dict[str, dict[str, Any]] = {}
    for chave, registro in (doc.get("arquivos") or {}).items():
        assert "." not in chave, f"chave com ponto: {chave!r}"
        nome = registro.get("arquivo")
        assert isinstance(nome, str), f"subdocumento {chave!r} sem o campo 'arquivo'"
        assert chave == _chave(nome)
        por_nome[nome] = registro
    return por_nome


def _contem(atual: dict[str, Any], esperado: dict[str, Any]) -> bool:
    return all(atual.get(k) == v for k, v in esperado.items())


# --- iniciar / obter ----------------------------------------------------------------


def test_iniciar_cria_documento_da_competencia(db: Database) -> None:
    control.iniciar(db, COMP, COL)

    bruto = db[CONTROLE].find_one({"_id": COMP})
    assert bruto is not None
    assert bruto["status"] == "carregando"
    assert bruto["collection"] == COL
    assert bruto.get("inicio") is not None
    assert bruto.get("fim") is None
    assert not bruto.get("arquivos")


def test_obter_retorna_estado_da_competencia(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.iniciar(db, "2026-10", "estabelecimentos_202610")

    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "carregando"
    assert doc["collection"] == COL

    anterior = control.obter(db, "2026-10")
    assert anterior is not None
    assert anterior["collection"] == "estabelecimentos_202610"


def test_obter_reflete_alteracoes(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(
        db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 10, "rejeitadas": 1}
    )
    control.definir_status(db, COMP, "concluida")

    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "concluida"
    assert _contem(
        doc["arquivos"]["Estabelecimentos0_zip"],
        {
            "arquivo": "Estabelecimentos0.zip",
            "status": "concluido",
            "lidas": 10,
            "rejeitadas": 1,
        },
    )


def test_obter_competencia_inexistente_devolve_none(db: Database) -> None:
    assert control.obter(db, COMP) is None

    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.registrar_troca(db, "estabelecimentos_202610", None)
    assert control.obter(db, COMP) is None


def test_iniciar_e_idempotente(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.iniciar(db, COMP, COL)

    assert db[CONTROLE].count_documents({"_id": COMP}) == 1
    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "carregando"
    assert doc["collection"] == COL


def test_iniciar_nao_apaga_progresso_de_competencia_em_andamento(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(
        db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 100, "rejeitadas": 2}
    )
    control.marcar_arquivo(db, COMP, "Estabelecimentos1.zip", "carregando", {})

    control.iniciar(db, COMP, COL)

    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "carregando"
    assert doc["collection"] == COL
    assert set(doc["arquivos"]) == {"Estabelecimentos0_zip", "Estabelecimentos1_zip"}
    arquivos = _arquivos(db)
    assert set(arquivos) == {"Estabelecimentos0.zip", "Estabelecimentos1.zip"}
    assert _contem(
        arquivos["Estabelecimentos0.zip"],
        {"status": "concluido", "lidas": 100, "rejeitadas": 2},
    )
    assert arquivos["Estabelecimentos1.zip"]["status"] == "carregando"
    assert set(control.arquivos_concluidos(db, COMP)) == {"Estabelecimentos0.zip"}


# --- definir_status ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["carregando", "falha_validacao", "concluida"])
def test_definir_status(db: Database, status: str) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(
        db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 5, "rejeitadas": 0}
    )

    control.definir_status(db, COMP, status)

    bruto = db[CONTROLE].find_one({"_id": COMP})
    assert bruto is not None
    assert bruto["status"] == status
    assert bruto["collection"] == COL
    assert set(control.arquivos_concluidos(db, COMP)) == {"Estabelecimentos0.zip"}


def test_definir_status_afeta_so_a_competencia_informada(db: Database) -> None:
    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.iniciar(db, COMP, COL)

    control.definir_status(db, COMP, "falha_validacao")

    outra = control.obter(db, "2026-10")
    assert outra is not None
    assert outra["status"] == "carregando"


# --- marcar_arquivo / arquivos_concluidos -----------------------------------------


def test_marcar_arquivo_registra_status_e_contadores(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    contadores = {
        "lidas": 6712345,
        "inseridas": 6712340,
        "duplicadas": 3,
        "rejeitadas": 2,
    }

    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", contadores)

    registro = _arquivos(db)["Estabelecimentos0.zip"]
    assert _contem(registro, {"status": "concluido", **contadores})


def test_marcar_arquivo_grava_no_formato_documentado(db: Database) -> None:
    """Chave sem ponto (``Estabelecimentos0_zip``) e nome original em ``arquivo``."""
    control.iniciar(db, COMP, COL)

    control.marcar_arquivo(
        db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 7, "rejeitadas": 2}
    )

    bruto = db[CONTROLE].find_one({"_id": COMP})
    assert bruto is not None
    assert set(bruto["arquivos"]) == {"Estabelecimentos0_zip"}
    assert _contem(
        bruto["arquivos"]["Estabelecimentos0_zip"],
        {
            "arquivo": "Estabelecimentos0.zip",
            "status": "concluido",
            "lidas": 7,
            "rejeitadas": 2,
        },
    )
    # O "." não pode ter virado caminho aninhado (arquivos.Estabelecimentos0.zip).
    assert "Estabelecimentos0" not in bruto["arquivos"]


def test_arquivos_concluidos_devolve_nomes_originais(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1})
    control.marcar_arquivo(db, COMP, "Estabelecimentos1.zip", "concluido", {"lidas": 2})

    assert sorted(control.arquivos_concluidos(db, COMP)) == [
        "Estabelecimentos0.zip",
        "Estabelecimentos1.zip",
    ]


def test_marcar_arquivo_atualiza_o_mesmo_arquivo(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    nome = "Estabelecimentos3.zip"

    control.marcar_arquivo(db, COMP, nome, "carregando", {"lidas": 0})
    assert _arquivos(db)[nome]["status"] == "carregando"

    control.marcar_arquivo(db, COMP, nome, "falha", {"lidas": 50})
    assert _contem(_arquivos(db)[nome], {"status": "falha", "lidas": 50})

    control.marcar_arquivo(db, COMP, nome, "concluido", {"lidas": 99, "rejeitadas": 1})
    assert _contem(
        _arquivos(db)[nome], {"status": "concluido", "lidas": 99, "rejeitadas": 1}
    )
    assert set(_arquivos(db)) == {nome}


def test_marcar_arquivo_preserva_os_demais_arquivos(db: Database) -> None:
    control.iniciar(db, COMP, COL)

    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1})
    control.marcar_arquivo(
        db, COMP, "Estabelecimentos1.zip", "carregando", {"lidas": 2}
    )
    control.marcar_arquivo(db, COMP, "Estabelecimentos2.zip", "falha", {"lidas": 3})

    arquivos = _arquivos(db)
    assert set(arquivos) == {
        "Estabelecimentos0.zip",
        "Estabelecimentos1.zip",
        "Estabelecimentos2.zip",
    }
    assert _contem(
        arquivos["Estabelecimentos0.zip"], {"status": "concluido", "lidas": 1}
    )
    assert _contem(
        arquivos["Estabelecimentos1.zip"], {"status": "carregando", "lidas": 2}
    )
    assert _contem(arquivos["Estabelecimentos2.zip"], {"status": "falha", "lidas": 3})

    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "carregando"
    assert doc["collection"] == COL


def test_marcar_arquivo_afeta_so_a_competencia_informada(db: Database) -> None:
    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.iniciar(db, COMP, COL)

    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1})

    assert not _arquivos(db, "2026-10")
    assert list(control.arquivos_concluidos(db, "2026-10")) == []


def test_arquivos_concluidos(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1})
    control.marcar_arquivo(db, COMP, "Estabelecimentos1.zip", "carregando", {})
    control.marcar_arquivo(db, COMP, "Estabelecimentos2.zip", "falha", {"lidas": 2})

    assert set(control.arquivos_concluidos(db, COMP)) == {"Estabelecimentos0.zip"}

    control.marcar_arquivo(db, COMP, "Estabelecimentos1.zip", "concluido", {"lidas": 3})
    control.marcar_arquivo(db, COMP, "Estabelecimentos2.zip", "concluido", {"lidas": 4})

    concluidos = list(control.arquivos_concluidos(db, COMP))
    assert sorted(concluidos) == [
        "Estabelecimentos0.zip",
        "Estabelecimentos1.zip",
        "Estabelecimentos2.zip",
    ]


def test_arquivos_concluidos_sem_nenhum_concluido(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "carregando", {})

    assert list(control.arquivos_concluidos(db, COMP)) == []


def test_marcar_arquivo_em_paralelo_nao_perde_atualizacoes(
    db: Database, mongodb_uri: str
) -> None:
    """Workers simultâneos (cada um com o seu cliente) gravando arquivos distintos."""
    control.iniciar(db, COMP, COL)
    n_workers = 10
    rodadas = 30
    barreira = threading.Barrier(n_workers)

    def worker(i: int) -> None:
        cliente: MongoClient = MongoClient(mongodb_uri)
        try:
            banco = cliente[db.name]
            nome = f"Estabelecimentos{i}.zip"
            barreira.wait(timeout=30)
            for r in range(rodadas):
                control.marcar_arquivo(banco, COMP, nome, "carregando", {"lidas": r})
            control.marcar_arquivo(
                banco, COMP, nome, "concluido", {"lidas": 1000 + i, "rejeitadas": i}
            )
        finally:
            cliente.close()

    with ThreadPoolExecutor(max_workers=n_workers) as executor:
        for futuro in [executor.submit(worker, i) for i in range(n_workers)]:
            futuro.result()

    nomes = {f"Estabelecimentos{i}.zip" for i in range(n_workers)}
    arquivos = _arquivos(db)
    assert set(arquivos) == nomes
    for i in range(n_workers):
        assert _contem(
            arquivos[f"Estabelecimentos{i}.zip"],
            {"status": "concluido", "lidas": 1000 + i, "rejeitadas": i},
        )
    assert set(control.arquivos_concluidos(db, COMP)) == nomes


class _ColecaoComConcorrente:
    """Collection real que, logo após cada ``find_one``, dispara ``ao_ler``.

    Simula outro worker gravando entre a leitura e a escrita de quem chamou.
    Uma implementação que lê o documento, altera em memória e regrava perde
    essa gravação; uma atualização por subcampo (``$set``) a preserva.
    """

    def __init__(self, real: Collection, ao_ler: Callable[[], None]) -> None:
        self._real = real
        self._ao_ler = ao_ler

    def find_one(self, *args: Any, **kwargs: Any) -> Any:
        resultado = self._real.find_one(*args, **kwargs)
        self._ao_ler()
        return resultado

    def __getattr__(self, nome: str) -> Any:
        return getattr(self._real, nome)


class _DatabaseComConcorrente:
    def __init__(self, real: Database, ao_ler: Callable[[], None]) -> None:
        self._real = real
        self._ao_ler = ao_ler

    def _envolver(self, colecao: Collection) -> _ColecaoComConcorrente:
        return _ColecaoComConcorrente(colecao, self._ao_ler)

    def __getitem__(self, nome: str) -> _ColecaoComConcorrente:
        return self._envolver(self._real[nome])

    def get_collection(self, *args: Any, **kwargs: Any) -> _ColecaoComConcorrente:
        return self._envolver(self._real.get_collection(*args, **kwargs))

    def __getattr__(self, nome: str) -> Any:
        valor = getattr(self._real, nome)
        if isinstance(valor, Collection):
            return self._envolver(valor)
        return valor


def test_marcar_arquivo_atualiza_por_subcampo_sem_regravar_documento(
    db: Database,
) -> None:
    control.iniciar(db, COMP, COL)
    gravou = False

    def outro_worker() -> None:
        nonlocal gravou
        if not gravou:
            gravou = True
            control.marcar_arquivo(
                db, COMP, "Estabelecimentos9.zip", "concluido", {"lidas": 9}
            )

    banco = _DatabaseComConcorrente(db, outro_worker)
    control.marcar_arquivo(
        banco, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1}
    )
    outro_worker()  # se a implementação não leu nada, grava agora

    arquivos = _arquivos(db)
    assert set(arquivos) == {"Estabelecimentos0.zip", "Estabelecimentos9.zip"}
    assert _contem(
        arquivos["Estabelecimentos0.zip"], {"status": "concluido", "lidas": 1}
    )
    assert _contem(
        arquivos["Estabelecimentos9.zip"], {"status": "concluido", "lidas": 9}
    )


# --- registrar_troca / collection_ativa / collection_anterior ------------------------


def test_registrar_troca_grava_documento_de_estado(db: Database) -> None:
    control.registrar_troca(db, "estabelecimentos_202611", "estabelecimentos_202610")

    estado = db[CONTROLE].find_one({"_id": "_estado"})
    assert estado is not None
    assert estado["ativa"] == "estabelecimentos_202611"
    assert estado["anterior"] == "estabelecimentos_202610"


def test_collection_ativa_e_anterior(db: Database) -> None:
    control.registrar_troca(db, "estabelecimentos_202611", "estabelecimentos_202610")

    assert control.collection_ativa(db) == "estabelecimentos_202611"
    assert control.collection_anterior(db) == "estabelecimentos_202610"


def test_registrar_troca_sobrescreve_a_troca_anterior(db: Database) -> None:
    control.registrar_troca(db, "estabelecimentos_202611", "estabelecimentos_202610")
    control.registrar_troca(db, "estabelecimentos_202612", "estabelecimentos_202611")

    assert control.collection_ativa(db) == "estabelecimentos_202612"
    assert control.collection_anterior(db) == "estabelecimentos_202611"
    assert db[CONTROLE].count_documents({"_id": "_estado"}) == 1


def test_collection_ativa_e_anterior_sem_estado_devolvem_none(db: Database) -> None:
    assert control.collection_ativa(db) is None
    assert control.collection_anterior(db) is None

    # Competências existentes não criam o documento _estado.
    control.iniciar(db, COMP, COL)
    control.definir_status(db, COMP, "concluida")
    assert control.collection_ativa(db) is None
    assert control.collection_anterior(db) is None


def test_registrar_troca_sem_anterior(db: Database) -> None:
    """Primeira carga: ``registrar_troca(ativa, None)`` é aceito."""
    control.registrar_troca(db, "estabelecimentos_202611", None)

    assert control.collection_ativa(db) == "estabelecimentos_202611"
    assert control.collection_anterior(db) is None
    estado = db[CONTROLE].find_one({"_id": "_estado"})
    assert estado is not None
    assert estado["ativa"] == "estabelecimentos_202611"
    assert estado.get("anterior") is None

    control.registrar_troca(db, "estabelecimentos_202612", "estabelecimentos_202611")
    assert control.collection_ativa(db) == "estabelecimentos_202612"
    assert control.collection_anterior(db) == "estabelecimentos_202611"


def test_collection_ativa_e_anterior_leem_o_documento_de_estado(db: Database) -> None:
    """Estado gravado no formato documentado (ex.: ajuste manual no mongosh)."""
    db[CONTROLE].insert_one(
        {
            "_id": "_estado",
            "ativa": "estabelecimentos_202609",
            "anterior": "estabelecimentos_202608",
        }
    )

    assert control.collection_ativa(db) == "estabelecimentos_202609"
    assert control.collection_anterior(db) == "estabelecimentos_202608"


def test_registrar_troca_nao_altera_competencias(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.marcar_arquivo(db, COMP, "Estabelecimentos0.zip", "concluido", {"lidas": 1})

    control.registrar_troca(db, COL, "estabelecimentos_202610")

    doc = control.obter(db, COMP)
    assert doc is not None
    assert doc["status"] == "carregando"
    assert set(control.arquivos_concluidos(db, COMP)) == {"Estabelecimentos0.zip"}


# --- ultima_concluida -------------------------------------------------------------


def test_ultima_concluida(db: Database) -> None:
    for competencia in ["2026-08", "2026-09", "2026-10"]:
        control.iniciar(
            db, competencia, "estabelecimentos_" + competencia.replace("-", "")
        )
        control.definir_status(db, competencia, "concluida")
    control.iniciar(db, "2026-11", "estabelecimentos_202611")
    control.definir_status(db, "2026-11", "falha_validacao")
    control.iniciar(db, "2026-12", "estabelecimentos_202612")
    control.registrar_troca(db, "estabelecimentos_202610", "estabelecimentos_202609")

    assert control.ultima_concluida(db) == "2026-10"


def test_ultima_concluida_acompanha_nova_conclusao(db: Database) -> None:
    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.definir_status(db, "2026-10", "concluida")
    control.iniciar(db, COMP, COL)
    assert control.ultima_concluida(db) == "2026-10"

    control.definir_status(db, COMP, "concluida")
    assert control.ultima_concluida(db) == COMP


def test_ultima_concluida_ignora_competencia_em_carga_e_reprovada(db: Database) -> None:
    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.definir_status(db, "2026-10", "concluida")
    control.iniciar(db, COMP, COL)
    control.definir_status(db, COMP, "falha_validacao")
    control.iniciar(db, "2026-12", "estabelecimentos_202612")

    assert control.ultima_concluida(db) == "2026-10"


def test_ultima_concluida_devolve_string_da_competencia(db: Database) -> None:
    control.iniciar(db, COMP, COL)
    control.definir_status(db, COMP, "concluida")

    resultado = control.ultima_concluida(db)
    assert type(resultado) is str
    assert resultado == "2026-11"


def test_ultima_concluida_e_a_maior_competencia_mesmo_fora_de_ordem(
    db: Database,
) -> None:
    control.iniciar(db, "2026-11", "estabelecimentos_202611")
    control.definir_status(db, "2026-11", "concluida")
    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.definir_status(db, "2026-10", "concluida")

    assert control.ultima_concluida(db) == "2026-11"


def test_ultima_concluida_sem_concluida_devolve_none(db: Database) -> None:
    assert control.ultima_concluida(db) is None

    control.iniciar(db, "2026-10", "estabelecimentos_202610")
    control.definir_status(db, "2026-10", "falha_validacao")
    control.iniciar(db, COMP, COL)
    control.registrar_troca(db, "estabelecimentos_202609", None)

    assert control.ultima_concluida(db) is None
