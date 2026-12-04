"""Testes de integração de ``scripts/poc_carga.py``.

O script é executado como na EC2 (``python scripts/poc_carga.py <comando>``), em
subprocesso, contra o Mongo do compose e um diretório local com os CSVs extraídos
da amostra, divididos em dois arquivos.
"""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from pymongo.database import Database

from cnpj_loader import parser

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

import poc_carga

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).parents[2] / "scripts" / "poc_carga.py"
COMP = "2026-11"
COL = "estabelecimentos_202611"
VIEW = "estabelecimentos"
CONTROLE = "carga_controle"
ARQUIVOS = ("K3241.K03200Y0.D61114.ESTABELE", "K3241.K03200Y1.D61114.ESTABELE")
CORTE = 150


@pytest.fixture
def origem(caminho_amostra: Path, tmp_path: Path) -> Path:
    """Diretório com a amostra extraída em dois CSVs, mais o que deve ser ignorado."""
    with zipfile.ZipFile(caminho_amostra) as zf:
        bruto = zf.read(zf.namelist()[0])
    registros = bruto.splitlines(keepends=True)
    pasta = tmp_path / "competencia=202611"
    pasta.mkdir()
    (pasta / ARQUIVOS[0]).write_bytes(b"".join(registros[:CORTE]))
    (pasta / ARQUIVOS[1]).write_bytes(b"".join(registros[CORTE:]))
    (pasta / "_SUCCESS").write_bytes(b"")
    (pasta / "subdir").mkdir()
    return pasta


@pytest.fixture
def esperados(caminho_amostra: Path) -> dict[str, dict[str, Any]]:
    """Documentos que o parser do projeto gera para a amostra, por ``_id``."""
    docs = (parser.para_documento(campos) for campos in parser.linhas(caminho_amostra))
    return {doc["_id"]: doc for doc in docs if doc is not None}


@pytest.fixture
def rodar(db: Database, mongodb_uri: str):
    def _rodar(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        ambiente = {
            **os.environ,
            "MONGODB_URI": mongodb_uri,
            "MONGODB_DB": db.name,
            "BATCH_SIZE": "40",
            "MAX_REJECTED_RATIO": "0.5",
            **env,
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=ambiente,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    return _rodar


def _collections(db: Database) -> set[str]:
    """Collections e views do database, sem as internas (``system.views``)."""
    return {n for n in db.list_collection_names() if not n.startswith("system.")}


def _eventos(resultado: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [json.loads(linha) for linha in resultado.stdout.splitlines()]


def _carregar(rodar, origem: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return rodar("carregar", "--competencia", COMP, "--origem", str(origem), *extra)


def test_os_dois_csvs_somam_a_amostra(origem: Path, caminho_amostra: Path) -> None:
    lidas = [
        campos
        for caminho, _ in poc_carga.listar_arquivos(str(origem))
        for campos in poc_carga.linhas(caminho)
    ]
    assert lidas == list(parser.linhas(caminho_amostra))


def test_verificar_nao_grava_nada(rodar, origem: Path, db: Database) -> None:
    resultado = rodar("verificar", "--origem", str(origem))

    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    saida = json.loads(resultado.stdout)
    assert [a["arquivo"] for a in saida["arquivos"]] == list(ARQUIVOS)
    assert len(saida["documento_exemplo"]["_id"]) == 14
    assert _collections(db) == set()


def test_carga_de_teste_e_depois_carga_completa(
    rodar, origem: Path, db: Database, esperados: dict[str, dict[str, Any]]
) -> None:
    # 1. Carga de teste: nomes isolados, poucas linhas por arquivo.
    resultado = _carregar(rodar, origem, "--teste", "--limite", "30", "--workers", "2")
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert rodar("validar", "--competencia", COMP, "--teste").returncode == 0
    assert rodar("publicar", "--competencia", COMP, "--teste").returncode == 0

    nomes = _collections(db)
    assert nomes == {
        "poc_teste_estabelecimentos_202611",
        "poc_teste_estabelecimentos",
        "poc_teste_carga_controle",
    }
    total_teste = db["poc_teste_estabelecimentos"].count_documents({})
    assert 0 < total_teste <= 60
    status = json.loads(rodar("status", "--competencia", COMP, "--teste").stdout)
    assert status["view"]["aponta_para"] == "poc_teste_estabelecimentos_202611"
    assert status["controle"][0]["status"] == "concluida"

    # 2. Limpeza do teste: sobra o database vazio.
    assert rodar("limpar-teste").returncode == 0
    assert _collections(db) == set()

    # 3. Carga completa com os nomes oficiais.
    resultado = _carregar(rodar, origem, "--workers", "2")
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert VIEW not in _collections(db)
    assert set(db[COL].index_information()) == {"_id_"}

    assert rodar("validar", "--competencia", COMP).returncode == 0
    assert VIEW not in _collections(db)

    resultado = rodar("publicar", "--competencia", COMP)
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr

    # Mesmos documentos que o parser do projeto gera, lidos pela view.
    assert {doc["_id"]: doc for doc in db[VIEW].find()} == esperados
    assert set(db[COL].index_information()) == {
        "_id_",
        "cnpj_basico_1",
        "cnae_principal_1",
        "endereco.uf_1",
    }
    view = next(db.list_collections(filter={"name": VIEW}))
    assert view["type"] == "view"
    assert view["options"]["viewOn"] == COL

    controle = db[CONTROLE].find_one({"_id": COMP})
    assert controle["status"] == "concluida"
    assert controle["collection"] == COL
    assert controle["fim"] is not None
    assert set(controle["arquivos"]) == {a.replace(".", "_") for a in ARQUIVOS}
    assert all(a["status"] == "concluido" for a in controle["arquivos"].values())
    assert sum(a["lidas"] for a in controle["arquivos"].values()) == 254
    assert db[CONTROLE].find_one({"_id": "_estado"}) == {
        "_id": "_estado",
        "ativa": COL,
        "anterior": None,
    }

    # 4. Competência concluída: nova carga não faz nada.
    resultado = _carregar(rodar, origem)
    assert resultado.returncode == 0
    assert "competencia_concluida" in [e["evento"] for e in _eventos(resultado)]


def test_reexecucao_pula_concluidos_e_ignora_duplicadas(
    rodar, origem: Path, db: Database, esperados: dict[str, dict[str, Any]]
) -> None:
    assert _carregar(rodar, origem, "--workers", "1").returncode == 0
    total = db[COL].count_documents({})
    assert total == len(esperados)

    # Simula a interrupção do segundo arquivo: volta a "carregando".
    chave = ARQUIVOS[1].replace(".", "_")
    db[CONTROLE].update_one(
        {"_id": COMP}, {"$set": {f"arquivos.{chave}.status": "carregando"}}
    )

    resultado = _carregar(rodar, origem)
    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    eventos = _eventos(resultado)
    pulados = [e["arquivo"] for e in eventos if e["evento"] == "arquivo_pulado"]
    assert pulados == [ARQUIVOS[0]]

    refeito = db[CONTROLE].find_one({"_id": COMP})["arquivos"][chave]
    assert refeito["status"] == "concluido"
    assert refeito["inseridas"] == 0
    assert refeito["duplicadas"] == refeito["lidas"] - refeito["rejeitadas"] > 0
    assert db[COL].count_documents({}) == total

    # A contagem continua dentro da faixa: a validação passa.
    assert rodar("publicar", "--competencia", COMP).returncode == 0


def test_validacao_reprovada_nao_cria_a_view(rodar, origem: Path, db: Database) -> None:
    assert _carregar(rodar, origem).returncode == 0
    db[COL].delete_many({"matriz_filial": 1})

    resultado = rodar("publicar", "--competencia", COMP)

    assert resultado.returncode == 1
    reprovadas = [
        e["verificacao"]
        for e in _eventos(resultado)
        if e["evento"] == "validacao_reprovada"
    ]
    assert "contagem" in reprovadas
    assert VIEW not in _collections(db)
    assert set(db[COL].index_information()) == {"_id_"}
    assert db[CONTROLE].find_one({"_id": COMP})["status"] == "falha_validacao"
    assert db[CONTROLE].find_one({"_id": "_estado"}) is None


def test_validar_sem_carga_reprova(rodar, db: Database) -> None:
    resultado = rodar("validar", "--competencia", COMP)

    assert resultado.returncode == 1
    assert "competencia_nao_iniciada" in [e["evento"] for e in _eventos(resultado)]
    assert _collections(db) == set()


def test_limite_sem_teste_nao_toca_no_database(
    rodar, origem: Path, db: Database
) -> None:
    resultado = _carregar(rodar, origem, "--limite", "10")

    assert resultado.returncode == 2
    assert _collections(db) == set()


def test_origem_vazia_falha(rodar, tmp_path: Path, db: Database) -> None:
    resultado = _carregar(rodar, tmp_path)

    assert resultado.returncode == 1
    assert "nenhum_arquivo" in [e["evento"] for e in _eventos(resultado)]
    assert _collections(db) == set()


def test_erro_de_configuracao_sai_com_2_sem_expor_a_uri(rodar) -> None:
    resultado = rodar(
        "validar",
        "--competencia",
        COMP,
        MONGODB_URI="http://usuario:segredo@host.invalid",
    )

    assert resultado.returncode == 2
    assert "segredo" not in resultado.stdout + resultado.stderr


def test_limpar_teste_preserva_os_nomes_oficiais(
    rodar, origem: Path, db: Database
) -> None:
    assert _carregar(rodar, origem).returncode == 0
    assert rodar("publicar", "--competencia", COMP).returncode == 0
    assert _carregar(rodar, origem, "--teste", "--limite", "20").returncode == 0
    antes = db[COL].count_documents({})

    assert rodar("limpar-teste").returncode == 0

    assert _collections(db) == {COL, VIEW, CONTROLE}
    assert db[COL].count_documents({}) == antes


def _publicar(rodar, origem: Path, competencia: str) -> None:
    carga = rodar("carregar", "--competencia", competencia, "--origem", str(origem))
    assert carga.returncode == 0, carga.stdout + carga.stderr
    assert rodar("publicar", "--competencia", competencia).returncode == 0


def test_remover_sem_confirmar_so_simula(rodar, origem: Path, db: Database) -> None:
    _publicar(rodar, origem, COMP)
    antes = db[COL].count_documents({})

    resultado = rodar("remover", "--competencia", COMP)

    assert resultado.returncode == 0
    simuladas = {
        (e["acao"], e["alvo"])
        for e in _eventos(resultado)
        if e["evento"] == "simulacao"
    }
    assert simuladas == {
        ("view_removida", VIEW),
        ("collection_removida", COL),
        ("controle_removido", COMP),
    }
    assert _collections(db) == {COL, VIEW, CONTROLE}
    assert db[COL].count_documents({}) == antes
    assert db[CONTROLE].find_one({"_id": COMP})["status"] == "concluida"


def test_remover_confirmado_deixa_o_database_limpo(
    rodar, origem: Path, db: Database
) -> None:
    _publicar(rodar, origem, COMP)

    resultado = rodar("remover", "--competencia", COMP, "--confirmar")

    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert _collections(db) == set()

    # Reexecução: não há mais nada a remover.
    de_novo = rodar("remover", "--competencia", COMP, "--confirmar")
    assert de_novo.returncode == 0
    assert "nada_a_remover" in [e["evento"] for e in _eventos(de_novo)]

    # E a competência pode ser carregada do zero.
    _publicar(rodar, origem, COMP)
    assert _collections(db) == {COL, VIEW, CONTROLE}


def test_remover_carga_ainda_nao_publicada(rodar, origem: Path, db: Database) -> None:
    assert _carregar(rodar, origem).returncode == 0

    assert rodar("remover", "--competencia", COMP, "--confirmar").returncode == 0

    assert _collections(db) == set()


def test_remover_a_ativa_devolve_a_view_para_a_anterior(
    rodar, origem: Path, db: Database
) -> None:
    _publicar(rodar, origem, "2026-10")
    _publicar(rodar, origem, COMP)
    assert next(db.list_collections(filter={"name": VIEW}))["options"]["viewOn"] == COL

    assert rodar("remover", "--competencia", COMP, "--confirmar").returncode == 0

    anterior = "estabelecimentos_202610"
    assert _collections(db) == {anterior, VIEW, CONTROLE}
    view = next(db.list_collections(filter={"name": VIEW}))
    assert view["options"]["viewOn"] == anterior
    assert db[VIEW].count_documents({}) == db[anterior].count_documents({}) > 0
    assert db[CONTROLE].find_one({"_id": "_estado"}) == {
        "_id": "_estado",
        "ativa": anterior,
        "anterior": None,
    }
    assert db[CONTROLE].find_one({"_id": COMP}) is None
    assert db[CONTROLE].find_one({"_id": "2026-10"})["status"] == "concluida"


def test_remover_a_que_nao_esta_ativa_nao_mexe_na_view(
    rodar, origem: Path, db: Database
) -> None:
    _publicar(rodar, origem, "2026-10")
    _publicar(rodar, origem, COMP)

    assert rodar("remover", "--competencia", "2026-10", "--confirmar").returncode == 0

    assert _collections(db) == {COL, VIEW, CONTROLE}
    assert next(db.list_collections(filter={"name": VIEW}))["options"]["viewOn"] == COL
    assert db[CONTROLE].find_one({"_id": "_estado"})["ativa"] == COL
