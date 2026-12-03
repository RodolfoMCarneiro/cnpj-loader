"""Testes de integração do ``loader`` (docs/arquitetura.md, seções 5 e 6).

Os workers rodam em processos ``spawn``: o que é simulado com ``monkeypatch`` só
vale para chamadas diretas de ``carregar_arquivo`` no processo do teste. Para
provar que um arquivo não foi lido de novo, os zips são trocados por bytes que
não formam um zip: qualquer leitura falharia.
"""

import argparse
import logging
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pymongo.database import Database
from pymongo.errors import BulkWriteError

from cnpj_loader import config, control, loader, parser

pytestmark = pytest.mark.integration

COMP = "2026-11"
COL = "estabelecimentos_202611"
AMOSTRA = "Estabelecimentos_amostra.zip"
LINHAS_AMOSTRA = 254
NAO_E_ZIP = b"isto nao e um zip"


def _config(db: Database, uri: str, **extra: str) -> config.Config:
    return config.carregar(
        {
            "MONGODB_URI": uri,
            "MONGODB_DB": db.name,
            "RAW_STORAGE_URL": "memory://raw",
            "BATCH_SIZE": "100",
            **extra,
        }
    )


def _args(caminho: Path) -> argparse.Namespace:
    return argparse.Namespace(competencia=COMP, caminho=str(caminho))


def _arquivos(db: Database) -> dict[str, dict[str, Any]]:
    """Subdocumentos de ``arquivos`` do controle, indexados pelo nome original."""
    doc = control.obter(db, COMP)
    assert doc is not None
    return {r["arquivo"]: r for r in doc["arquivos"].values()}


def _linha(cnpj_basico: str, colunas: int = 30, **campos: str) -> str:
    """Linha no formato da origem (``;``, aspas), com 30 colunas por padrão."""
    valores = [""] * 30
    valores[:4] = [cnpj_basico, "0001", "00", "1"]
    for indice, valor in campos.items():
        valores[int(indice.removeprefix("c")) - 1] = valor
    valores = (valores + [""] * colunas)[:colunas]
    return ";".join(f'"{v}"' for v in valores) + "\n"


def _zip(caminho: Path, linhas: list[str]) -> Path:
    with zipfile.ZipFile(caminho, "w") as zf:
        zf.writestr("K3241.K03200Y1.D61114.ESTABELE", "".join(linhas).encode("latin-1"))
    return caminho


def _zips_distintos(diretorio: Path, tamanhos: list[int]) -> list[Path]:
    """Um zip por tamanho, com CNPJs distintos entre todos os zips."""
    diretorio.mkdir(exist_ok=True)
    caminhos = []
    for n, tamanho in enumerate(tamanhos):
        linhas = [_linha(f"{n}{i:07d}") for i in range(tamanho)]
        caminhos.append(_zip(diretorio / f"Estabelecimentos{n}.zip", linhas))
    return caminhos


# --- carga da amostra ----------------------------------------------------------------


def test_carga_da_amostra_insere_lidas_menos_rejeitadas(
    db: Database, mongodb_uri: str, caminho_amostra: Path
) -> None:
    assert loader.cmd_load(_config(db, mongodb_uri), _args(caminho_amostra)) == 0

    registro = _arquivos(db)[AMOSTRA]
    assert set(registro) == {
        "arquivo",
        "status",
        "lidas",
        "inseridas",
        "duplicadas",
        "rejeitadas",
    }
    assert registro["status"] == "concluido"
    assert registro["lidas"] == LINHAS_AMOSTRA
    assert registro["duplicadas"] == 0
    esperado = registro["lidas"] - registro["rejeitadas"]
    assert registro["inseridas"] == esperado
    assert db[COL].count_documents({}) == esperado
    assert control.obter(db, COMP)["collection"] == COL


def test_recarregar_a_amostra_nao_altera_a_contagem(
    db: Database, caminho_amostra: Path
) -> None:
    control.iniciar(db, COMP, COL)
    primeira = loader.carregar_arquivo(db, COMP, COL, caminho_amostra, 100)
    segunda = loader.carregar_arquivo(db, COMP, COL, caminho_amostra, 100)

    validas = primeira["lidas"] - primeira["rejeitadas"]
    assert db[COL].count_documents({}) == validas
    assert segunda == {
        "lidas": primeira["lidas"],
        "inseridas": 0,
        "duplicadas": validas,
        "rejeitadas": primeira["rejeitadas"],
    }
    assert _arquivos(db)[AMOSTRA]["status"] == "concluido"


def test_carga_interrompida_e_reexecutada_termina_com_a_contagem_correta(
    db: Database,
    mongodb_uri: str,
    caminho_amostra: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lote, lotes_antes_da_falha = 50, 2
    original = parser.linhas

    def interrompida(caminho: Any) -> Iterator[list[str]]:
        for numero, campos in enumerate(original(caminho)):
            if numero == lote * lotes_antes_da_falha:
                raise RuntimeError("interrupção simulada")
            yield campos

    monkeypatch.setattr(parser, "linhas", interrompida)
    control.iniciar(db, COMP, COL)
    with pytest.raises(RuntimeError, match="interrupção simulada"):
        loader.carregar_arquivo(db, COMP, COL, caminho_amostra, lote)
    gravadas = lote * lotes_antes_da_falha
    assert db[COL].count_documents({}) == gravadas
    assert _arquivos(db)[AMOSTRA]["status"] == "falha"
    monkeypatch.undo()

    cfg = _config(db, mongodb_uri, BATCH_SIZE=str(lote))
    assert loader.cmd_load(cfg, _args(caminho_amostra)) == 0

    registro = _arquivos(db)[AMOSTRA]
    validas = registro["lidas"] - registro["rejeitadas"]
    assert registro["status"] == "concluido"
    assert registro["lidas"] == LINHAS_AMOSTRA
    assert registro["duplicadas"] == gravadas
    assert registro["inseridas"] == validas - gravadas
    assert db[COL].count_documents({}) == validas


def test_erro_de_escrita_diferente_de_11000_propaga_e_marca_falha(
    db: Database, mongodb_uri: str, caminho_amostra: Path
) -> None:
    # Validador que aceita só matrizes: as filiais da amostra falham com 121.
    db.create_collection(COL, validator={"matriz_filial": 1})
    control.iniciar(db, COMP, COL)

    with pytest.raises(BulkWriteError) as erro:
        loader.carregar_arquivo(db, COMP, COL, caminho_amostra, 100)
    assert {e["code"] for e in erro.value.details["writeErrors"]} - {11000}
    assert _arquivos(db)[AMOSTRA]["status"] == "falha"

    assert loader.cmd_load(_config(db, mongodb_uri), _args(caminho_amostra)) != 0
    assert _arquivos(db)[AMOSTRA]["status"] == "falha"


def test_rejeitadas_sao_contadas_e_logadas_sem_o_conteudo(
    db: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    segredo = "CONTEUDO DA LINHA REJEITADA"
    caminho = _zip(
        tmp_path / "Estabelecimentos0.zip",
        [
            _linha("00000001"),
            _linha("00000002", colunas=29, c5=segredo),
            _linha("00000003"),
            _linha("00000004", colunas=31, c5=segredo),
            _linha("00000005", c4="X", c5=segredo),
            _linha("00000006", c2="001", c5=segredo),
        ],
    )
    control.iniciar(db, COMP, COL)
    caplog.set_level(logging.WARNING, logger=loader.__name__)

    contadores = loader.carregar_arquivo(db, COMP, COL, caminho, 100)

    assert contadores == {"lidas": 6, "inseridas": 2, "duplicadas": 0, "rejeitadas": 4}
    assert _arquivos(db)["Estabelecimentos0.zip"]["rejeitadas"] == 4
    assert db[COL].count_documents({}) == 2
    rejeitadas = [r for r in caplog.records if r.getMessage() == "linha_rejeitada"]
    assert [r.linha for r in rejeitadas] == [2, 4, 5, 6]
    for registro in rejeitadas:
        assert registro.competencia == COMP
        assert registro.arquivo == "Estabelecimentos0.zip"
    assert segredo not in caplog.text
    assert not any(segredo in str(vars(r)) for r in caplog.records)


# --- pool de processos e retomada ----------------------------------------------------


@pytest.mark.parametrize("workers", [1, 3])
def test_tres_zips_carregam_a_soma(
    db: Database, mongodb_uri: str, tmp_path: Path, workers: int
) -> None:
    tamanhos = [10, 20, 30]
    _zips_distintos(tmp_path, tamanhos)
    cfg = _config(db, mongodb_uri, WORKERS=str(workers), BATCH_SIZE="7")

    assert loader.cmd_load(cfg, _args(tmp_path)) == 0

    assert db[COL].count_documents({}) == sum(tamanhos)
    arquivos = _arquivos(db)
    assert sorted(arquivos) == [f"Estabelecimentos{n}.zip" for n in range(3)]
    for n, tamanho in enumerate(tamanhos):
        registro = arquivos[f"Estabelecimentos{n}.zip"]
        assert registro["status"] == "concluido"
        assert registro["lidas"] == registro["inseridas"] == tamanho


def test_reexecucao_apos_sucesso_nao_le_nenhum_arquivo(
    db: Database, mongodb_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caminhos = _zips_distintos(tmp_path, [5, 6, 7])
    cfg = _config(db, mongodb_uri, WORKERS="3")
    assert loader.cmd_load(cfg, _args(tmp_path)) == 0
    antes = _arquivos(db)

    for caminho in caminhos:
        caminho.write_bytes(NAO_E_ZIP)

    def proibido(*_: object) -> None:
        raise AssertionError("nenhum arquivo deveria ser lido")

    monkeypatch.setattr(parser, "linhas", proibido)
    monkeypatch.setattr(loader, "_executar", proibido)

    assert loader.cmd_load(cfg, _args(tmp_path)) == 0
    assert _arquivos(db) == antes
    assert db[COL].count_documents({}) == 18


def test_falha_em_um_worker_e_reexecucao_processa_so_o_que_faltou(
    db: Database, mongodb_uri: str, tmp_path: Path
) -> None:
    bom0, ruim, bom2 = _zips_distintos(tmp_path, [10, 20, 30])
    ruim.write_bytes(NAO_E_ZIP)
    cfg = _config(db, mongodb_uri, WORKERS="3", BATCH_SIZE="7")

    assert loader.cmd_load(cfg, _args(tmp_path)) != 0
    arquivos = _arquivos(db)
    assert arquivos[bom0.name]["status"] == "concluido"
    assert arquivos[bom2.name]["status"] == "concluido"
    assert arquivos[ruim.name]["status"] == "falha"
    assert db[COL].count_documents({}) == 40

    # Os concluídos viram lixo (qualquer leitura falharia); o que falhou é corrigido.
    bom0.write_bytes(NAO_E_ZIP)
    bom2.write_bytes(NAO_E_ZIP)
    _zip(ruim, [_linha(f"1{i:07d}") for i in range(20)])

    assert loader.cmd_load(cfg, _args(tmp_path)) == 0
    arquivos = _arquivos(db)
    assert {r["status"] for r in arquivos.values()} == {"concluido"}
    assert arquivos[ruim.name]["inseridas"] == 20
    assert db[COL].count_documents({}) == 60


# --- status da competência -----------------------------------------------------------


def test_carga_volta_falha_validacao_para_carregando(
    db: Database, mongodb_uri: str, caminho_amostra: Path
) -> None:
    control.iniciar(db, COMP, COL)
    control.definir_status(db, COMP, "falha_validacao")

    assert loader.cmd_load(_config(db, mongodb_uri), _args(caminho_amostra)) == 0
    assert control.obter(db, COMP)["status"] == "carregando"


def test_competencia_concluida_nao_le_nem_grava_nada(
    db: Database,
    mongodb_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "Estabelecimentos0.zip").write_bytes(NAO_E_ZIP)
    control.iniciar(db, COMP, COL)
    control.definir_status(db, COMP, "concluida")
    antes = control.obter(db, COMP)

    def proibido(*_: object) -> None:
        raise AssertionError("nenhum arquivo deveria ser lido")

    monkeypatch.setattr(parser, "linhas", proibido)
    monkeypatch.setattr(loader, "_executar", proibido)
    caplog.set_level(logging.INFO, logger=loader.__name__)

    assert loader.cmd_load(_config(db, mongodb_uri), _args(tmp_path)) == 0
    assert control.obter(db, COMP) == antes
    assert COL not in db.list_collection_names()
    assert "competencia_concluida" in [r.getMessage() for r in caplog.records]


# --- casos sem Mongo ---------------------------------------------------------------
# Ficam aqui porque tests/unit/test_loader.py colide com este arquivo no pytest
# (mesmo nome de módulo, sem __init__.py nos diretórios de teste).


class _ColecaoFalsa:
    """Coleção cujo ``insert_many`` levanta o ``BulkWriteError`` informado."""

    def __init__(self, detalhes: dict[str, Any] | None = None) -> None:
        self.detalhes = detalhes

    def insert_many(self, lote: list[dict[str, Any]], ordered: bool) -> None:
        assert ordered is False
        if self.detalhes is not None:
            raise BulkWriteError(self.detalhes)


def _contadores() -> dict[str, int]:
    return {"lidas": 0, "inseridas": 0, "duplicadas": 0, "rejeitadas": 0}


def _erro(codigo: int) -> dict[str, Any]:
    return {"code": codigo, "errmsg": f"erro {codigo}", "op": {"_id": "0" * 14}}


def test_lote_sem_erro_conta_todos_como_inseridos() -> None:
    contadores = _contadores()
    loader._inserir(_ColecaoFalsa(), [{}] * 5, contadores)  # type: ignore[arg-type]
    assert contadores["inseridas"] == 5
    assert contadores["duplicadas"] == 0


def test_chave_duplicada_e_ignorada_e_contada() -> None:
    contadores = _contadores()
    detalhes = {"writeErrors": [_erro(11000), _erro(11000)], "nInserted": 3}
    loader._inserir(_ColecaoFalsa(detalhes), [{}] * 5, contadores)  # type: ignore[arg-type]
    assert contadores["inseridas"] == 3
    assert contadores["duplicadas"] == 2


@pytest.mark.parametrize(
    "detalhes",
    [
        {"writeErrors": [_erro(11000), _erro(121)], "nInserted": 3},
        {
            "writeErrors": [],
            "writeConcernErrors": [{"code": 64, "errmsg": "timeout"}],
            "nInserted": 5,
        },
    ],
    ids=["outro_codigo", "write_concern"],
)
def test_outros_erros_de_escrita_propagam(detalhes: dict[str, Any]) -> None:
    with pytest.raises(BulkWriteError):
        loader._inserir(_ColecaoFalsa(detalhes), [{}] * 5, _contadores())  # type: ignore[arg-type]


def test_diretorio_lista_so_os_zips_em_ordem(tmp_path: Path) -> None:
    for nome in ["Estabelecimentos1.zip", "Estabelecimentos0.zip", "LEIAME.txt"]:
        (tmp_path / nome).write_bytes(b"")
    (tmp_path / "sub.zip").mkdir()

    assert [p.name for p in loader._zips(tmp_path)] == [
        "Estabelecimentos0.zip",
        "Estabelecimentos1.zip",
    ]
    arquivo = tmp_path / "Estabelecimentos1.zip"
    assert loader._zips(arquivo) == [arquivo]
    assert loader._zips(tmp_path / "inexistente.zip") == []


@pytest.mark.parametrize("caminho", ["vazio", "inexistente.zip"])
def test_load_sem_zip_falha_sem_acessar_o_mongo(
    tmp_path: Path, caminho: str, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "vazio").mkdir()
    cfg = config.carregar(
        {
            # Porta fechada: qualquer acesso ao Mongo levantaria erro de conexão.
            "MONGODB_URI": "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=1",
            "MONGODB_DB": "receita",
            "RAW_STORAGE_URL": "memory://raw",
        }
    )
    args = argparse.Namespace(competencia="2026-11", caminho=str(tmp_path / caminho))

    assert loader.cmd_load(cfg, args) != 0
    assert "nenhum_zip" in caplog.text
