"""Testes de integração do ``run`` ponta a ponta (docs/arquitetura.md, seção 5).

Origem WebDAV simulada por um servidor HTTP local (thread), storage ``file://`` em
``tmp_path`` e o Mongo do compose. Cada competência publicada tem dois zips: a
amostra anonimizada (254 linhas) e um sintético com 60 CNPJs alfanuméricos.
"""

import argparse
import io
import json
import logging
import os
import subprocess
import sys
import threading
import zipfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pymongo.database import Database

from cnpj_loader import cli, config, control, loader, source, storage, swap, validate

pytestmark = pytest.mark.integration

PREFIXO = "/dav"
TOTAL = 254 + 60  # documentos por competência publicada com os zips padrão


class Origem:
    """Estado do servidor simulado: competências publicadas e requisições."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.competencias: dict[str, dict[str, bytes]] = {}  # AAAA-MM → zips
        self.requisicoes: list[tuple[str, str]] = []  # (método, caminho relativo)


def _listagem(caminho: str, itens: dict[str, int | None]) -> bytes:
    """XML de ``PROPFIND`` (Nextcloud); tamanho ``None`` = pasta."""

    def resposta(href: str, tamanho: int | None) -> str:
        if tamanho is None:
            props = "<d:resourcetype><d:collection/></d:resourcetype>"
        else:
            props = (
                f"<d:resourcetype/><d:getcontentlength>{tamanho}</d:getcontentlength>"
            )
        return (
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )

    corpo = resposta(f"{PREFIXO}/{caminho}", None) + "".join(
        resposta(f"{PREFIXO}/{caminho}{nome}{'/' if t is None else ''}", t)
        for nome, t in itens.items()
    )
    return f'<d:multistatus xmlns:d="DAV:">{corpo}</d:multistatus>'.encode()


def _handler(origem: Origem) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _responder(self, codigo: int, corpo: bytes) -> None:
            self.send_response(codigo)
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_PROPFIND(self) -> None:
            caminho = self.path.removeprefix(f"{PREFIXO}/")
            origem.requisicoes.append(("PROPFIND", caminho))
            if caminho == "":
                itens = dict.fromkeys(origem.competencias)
            elif caminho.rstrip("/") in origem.competencias:
                zips = origem.competencias[caminho.rstrip("/")]
                itens = {nome: len(dados) for nome, dados in zips.items()}
            else:
                self.send_error(404)
                return
            self._responder(207, _listagem(caminho, itens))

        def do_GET(self) -> None:
            caminho = self.path.removeprefix(f"{PREFIXO}/")
            origem.requisicoes.append(("GET", caminho))
            competencia, nome = caminho.split("/")
            self._responder(200, origem.competencias[competencia][nome])

    return Handler


@pytest.fixture
def origem() -> Iterator[Origem]:
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    estado = Origem(f"http://127.0.0.1:{servidor.server_port}{PREFIXO}")
    servidor.RequestHandlerClass = _handler(estado)
    thread = threading.Thread(target=servidor.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield estado
    servidor.shutdown()
    servidor.server_close()


def _zip(prefixo: str, quantidade: int) -> bytes:
    """Zip com ``quantidade`` linhas válidas, ``cnpj_basico`` = prefixo + 6 dígitos."""
    linhas = "".join(
        f'"{prefixo}{i:06d}";"0001";"00";"1"' + ';""' * 26 + "\n"
        for i in range(quantidade)
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("K3241.K03200Y1.D61114.ESTABELE", linhas.encode("latin-1"))
    return buffer.getvalue()


def _publicar(
    origem: Origem,
    caminho_amostra: Path,
    competencia: str,
    zips: dict[str, bytes] | None = None,
) -> None:
    origem.competencias[competencia] = zips or {
        "Estabelecimentos0.zip": caminho_amostra.read_bytes(),
        "Estabelecimentos1.zip": _zip("AB", 60),
    }


def _env(db: Database, uri: str, origem: Origem, tmp_path: Path) -> dict[str, str]:
    return {
        "MONGODB_URI": uri,
        "MONGODB_DB": db.name,
        "RAW_STORAGE_URL": f"{(tmp_path / 'bucket').as_uri()}/raw",
        "SOURCE_BASE_URL": origem.url,
        "WORK_DIR": str(tmp_path / "work"),
        "WORKERS": "2",
        "BATCH_SIZE": "100",
        "VALIDATION_SAMPLE": "20",
    }


@pytest.fixture
def cfg(
    db: Database, mongodb_uri: str, origem: Origem, tmp_path: Path
) -> config.Config:
    return config.carregar(_env(db, mongodb_uri, origem, tmp_path))


def _run(cfg: config.Config) -> int:
    return cli.cmd_run(cfg, argparse.Namespace())


def _view_on(db: Database) -> str | None:
    view = next(db.list_collections(filter={"name": swap.VIEW}), None)
    return view and view["options"]["viewOn"]


def _versionadas(db: Database) -> set[str]:
    nomes = db.list_collection_names(filter={"type": "collection"})
    return {n for n in nomes if n.startswith("estabelecimentos_")}


def _status(db: Database, competencia: str) -> str:
    doc = control.obter(db, competencia)
    assert doc is not None
    return doc["status"]


def _assert_competencia_ativa(
    db: Database, competencia: str, anterior: str | None
) -> None:
    """View, controle e collection da ``competencia`` após uma carga completa."""
    nova = validate.nome_collection(competencia)
    assert _view_on(db) == nova
    assert control.collection_ativa(db) == nova
    assert control.collection_anterior(db) == anterior
    assert _status(db, competencia) == control.CONCLUIDA
    assert db[nova].count_documents({}) == TOTAL
    assert db[swap.VIEW].count_documents({}) == TOTAL
    indices = {next(iter(i["key"])) for i in db[nova].list_indexes()}
    assert set(swap.INDICES) <= indices


# --- fluxo completo -----------------------------------------------------------------


def test_ponta_a_ponta_view_aponta_para_a_competencia_e_controle_concluida(
    db: Database,
    cfg: config.Config,
    origem: Origem,
    caminho_amostra: Path,
    tmp_path: Path,
) -> None:
    _publicar(origem, caminho_amostra, "2026-11")

    assert _run(cfg) == 0

    _assert_competencia_ativa(db, "2026-11", None)
    assert control.arquivos_concluidos(db, "2026-11") == [
        "Estabelecimentos0.zip",
        "Estabelecimentos1.zip",
    ]
    for nome, dados in origem.competencias["2026-11"].items():
        assert (tmp_path / "bucket/raw/2026-11" / nome).read_bytes() == dados
    # CNPJ alfanumérico gravado como string.
    assert (
        db[swap.VIEW].find_one({"_id": "AB000000000100"})["cnpj_basico"] == "AB000000"
    )


def test_segunda_execucao_sai_com_zero_sem_baixar_nem_carregar(
    db: Database,
    cfg: config.Config,
    origem: Origem,
    caminho_amostra: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _publicar(origem, caminho_amostra, "2026-11")
    assert _run(cfg) == 0
    origem.requisicoes.clear()
    for alvo, nome in [
        (source, "baixar_competencia"),
        (loader, "cmd_load"),
        (swap, "limpar"),
        (swap, "troca_normal"),
    ]:
        monkeypatch.setattr(alvo, nome, lambda *a, n=nome: pytest.fail(f"chamou {n}"))
    caplog.set_level(logging.INFO)

    assert _run(cfg) == 0

    assert origem.requisicoes == [("PROPFIND", "")]
    assert "nada_a_fazer" in [r.getMessage() for r in caplog.records]
    _assert_competencia_ativa(db, "2026-11", None)


def test_competencia_da_origem_anterior_a_ultima_concluida_nao_faz_nada(
    db: Database, cfg: config.Config, origem: Origem, caminho_amostra: Path
) -> None:
    _publicar(origem, caminho_amostra, "2026-11")
    assert _run(cfg) == 0
    del origem.competencias["2026-11"]
    _publicar(origem, caminho_amostra, "2026-10")

    assert _run(cfg) == 0

    assert _versionadas(db) == {"estabelecimentos_202611"}
    _assert_competencia_ativa(db, "2026-11", None)


@pytest.mark.parametrize(
    ("dias", "codigo"), [(44, 0), (46, 1)], ids=["44-dias", "46-dias"]
)
def test_sem_competencia_nova_ha_mais_de_45_dias_sai_com_erro(
    db: Database,
    cfg: config.Config,
    origem: Origem,
    caminho_amostra: Path,
    caplog: pytest.LogCaptureFixture,
    dias: int,
    codigo: int,
) -> None:
    _publicar(origem, caminho_amostra, "2026-11")
    assert _run(cfg) == 0
    db[control.COLLECTION].update_one(
        {"_id": "2026-11"}, {"$set": {"fim": datetime.now(UTC) - timedelta(days=dias)}}
    )
    caplog.set_level(logging.INFO)

    assert _run(cfg) == codigo

    eventos = [r.getMessage() for r in caplog.records]
    assert ("sem_competencia_nova" in eventos) == (codigo != 0)
    _assert_competencia_ativa(db, "2026-11", None)


def test_nova_competencia_troca_a_view_e_remove_a_de_duas_competencias_atras(
    db: Database, cfg: config.Config, origem: Origem, caminho_amostra: Path
) -> None:
    assert cfg.retention == 1
    _publicar(origem, caminho_amostra, "2026-09")
    assert _run(cfg) == 0
    _publicar(origem, caminho_amostra, "2026-10")
    assert _run(cfg) == 0
    assert _versionadas(db) == {"estabelecimentos_202609", "estabelecimentos_202610"}

    _publicar(origem, caminho_amostra, "2026-11")
    assert _run(cfg) == 0

    _assert_competencia_ativa(db, "2026-11", "estabelecimentos_202610")
    assert _versionadas(db) == {"estabelecimentos_202610", "estabelecimentos_202611"}


def test_validacao_reprovada_sai_com_erro_e_view_fica_na_competencia_anterior(
    db: Database, cfg: config.Config, origem: Origem, caminho_amostra: Path
) -> None:
    _publicar(origem, caminho_amostra, "2026-10")
    assert _run(cfg) == 0
    # Queda de ~97% frente à ativa: reprova a verificação 3 da seção 7.
    _publicar(
        origem, caminho_amostra, "2026-11", {"Estabelecimentos0.zip": _zip("CD", 10)}
    )

    assert _run(cfg) != 0

    _assert_competencia_ativa(db, "2026-10", None)
    assert _status(db, "2026-11") == control.FALHA_VALIDACAO
    assert db["estabelecimentos_202611"].count_documents({}) == 10


# --- interrupção e reexecução -------------------------------------------------------


class Interrupcao(Exception):
    """Simula a morte do job (Spot, OOM) num ponto do fluxo."""


def _antes(m: pytest.MonkeyPatch, alvo: object, nome: str) -> None:
    def falso(*args: object, **kwargs: object) -> None:
        raise Interrupcao(nome)

    m.setattr(alvo, nome, falso)


def _depois(m: pytest.MonkeyPatch, alvo: object, nome: str) -> None:
    real = getattr(alvo, nome)

    def falso(*args: object, **kwargs: object) -> None:
        real(*args, **kwargs)
        raise Interrupcao(nome)

    m.setattr(alvo, nome, falso)


def _carga_parcial(m: pytest.MonkeyPatch) -> None:
    """Carrega só o primeiro zip pendente e morre."""
    real = loader._executar

    def falso(cfg: config.Config, comp: str, col: str, pendentes: list[Path]) -> None:
        real(cfg, comp, col, pendentes[:1])
        raise Interrupcao("carga")

    m.setattr(loader, "_executar", falso)


INTERRUPCOES: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "detectar": lambda m: _antes(m, source, "competencia_mais_recente"),
    "iniciar": lambda m: _depois(m, control, "iniciar"),
    "limpar": lambda m: _depois(m, swap, "limpar"),
    "baixar-1o-zip": lambda m: _depois(m, storage, "enviar"),
    "baixar": lambda m: _depois(m, source, "baixar_competencia"),
    "carregar-1o-zip": _carga_parcial,
    "carregar": lambda m: _depois(m, loader, "cmd_load"),
    "validar": lambda m: _depois(m, validate, "validar"),
    "indexar": lambda m: _antes(m, swap, "trocar"),
    # View já em 2026-11, controle ainda com 2026-10 ativa.
    "trocar-view": lambda m: _antes(m, control, "registrar_troca"),
    # Troca registrada, competência ainda não "concluida": a reexecução não pode
    # apagar a collection de rollback (2026-10).
    "registrar-troca": lambda m: _depois(m, control, "registrar_troca"),
    "concluir": lambda m: _depois(m, control, "definir_status"),
}


@pytest.mark.parametrize("ponto", INTERRUPCOES)
def test_interrompida_em_cada_passo_e_reexecutada_chega_ao_mesmo_estado(
    db: Database,
    cfg: config.Config,
    origem: Origem,
    caminho_amostra: Path,
    monkeypatch: pytest.MonkeyPatch,
    ponto: str,
) -> None:
    _publicar(origem, caminho_amostra, "2026-10")
    assert _run(cfg) == 0
    _publicar(origem, caminho_amostra, "2026-11")

    with monkeypatch.context() as m:
        INTERRUPCOES[ponto](m)
        assert _run(cfg) != 0
    assert _run(cfg) == 0

    _assert_competencia_ativa(db, "2026-11", "estabelecimentos_202610")
    assert _status(db, "2026-10") == control.CONCLUIDA
    assert _versionadas(db) == {"estabelecimentos_202610", "estabelecimentos_202611"}
    assert db["estabelecimentos_202610"].count_documents({}) == TOTAL


# --- logs pelo CLI real (processo e workers) ----------------------------------------


def _cli_run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cnpj_loader.cli", "run"],
        env=os.environ | env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_logs_sao_json_com_campos_de_extra_e_nunca_contem_a_uri_do_mongo(
    db: Database,
    mongodb_uri: str,
    origem: Origem,
    caminho_amostra: Path,
    tmp_path: Path,
) -> None:
    uri = f"{mongodb_uri}/?appName=marcador-da-uri-do-teste"
    _publicar(origem, caminho_amostra, "2026-11")

    resultado = _cli_run(_env(db, uri, origem, tmp_path))

    saida = resultado.stdout + resultado.stderr
    assert resultado.returncode == 0, saida
    assert uri not in saida
    assert "marcador-da-uri-do-teste" not in saida
    eventos = [json.loads(linha) for linha in resultado.stdout.splitlines()]
    assert {e["evento"] for e in eventos} >= {
        "competencia_detectada",
        "download_concluido",
        "fim_arquivo",
        "validacao_aprovada",
        "troca_concluida",
        "run_concluido",
    }
    # Logs dos workers (processos spawn) também saem em JSON, com o extra.
    assert sorted(
        (e["competencia"], e["arquivo"], e["lidas"])
        for e in eventos
        if e["evento"] == "fim_arquivo"
    ) == [
        ("2026-11", "Estabelecimentos0.zip", 254),
        ("2026-11", "Estabelecimentos1.zip", 60),
    ]


def test_excecao_no_run_vira_log_sem_credenciais_e_saida_diferente_de_zero(
    db: Database, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    senha = "S3nh4-d4-c4rg4-t3st3"
    uri = f"mongodb://carga:{senha}@127.0.0.1:9/?serverSelectionTimeoutMS=300"
    _publicar(origem, caminho_amostra, "2026-11")

    resultado = _cli_run(_env(db, uri, origem, tmp_path))

    saida = resultado.stdout + resultado.stderr
    assert resultado.returncode != 0
    assert senha not in saida
    falhas = [
        e
        for e in map(json.loads, resultado.stdout.splitlines())
        if e["evento"] == "falha_run"
    ]
    assert len(falhas) == 1
    assert falhas[0]["nivel"] == "ERROR"
    assert falhas[0]["competencia"] == "2026-11"
    assert falhas[0]["excecao"] == "ServerSelectionTimeoutError"
