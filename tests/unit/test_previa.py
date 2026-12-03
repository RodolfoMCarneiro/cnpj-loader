"""Testes de ``previa`` (docs/arquitetura.md, seção 5, "Prévia (sem MongoDB)").

Origem WebDAV simulada por um servidor HTTP local (thread), storage ``file://`` em
``tmp_path`` (e ``memory://`` no teste de um arquivo só, em processo). Nada acessa a
internet nem o MongoDB.
"""

import argparse
import gzip
import io
import json
import logging
import os
import subprocess
import sys
import threading
import tracemalloc
import uuid
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import fsspec
import pytest

from cnpj_loader import config, parser, previa

PREFIXO = "/dav"
CSV = "K3241.K03200Y1.D61114.ESTABELE"


# --- origem simulada -------------------------------------------------------------


class Origem:
    def __init__(self, url: str) -> None:
        self.url = url
        self.competencias: dict[str, dict[str, bytes]] = {}  # AAAA-MM → zips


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
            competencia, nome = self.path.removeprefix(f"{PREFIXO}/").split("/")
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


# --- zips ------------------------------------------------------------------------


def _linha(
    basico: str = "12345678",
    ordem: str = "0001",
    dv: str = "95",
    matriz: str = "1",
    nome: str = "",
    email: str = "",
    colunas: int = 30,
) -> str:
    campos = [basico, ordem, dv, matriz, nome, *[""] * 22, email, "", ""]
    campos = (campos + [""] * colunas)[:colunas]
    return ";".join(f'"{c}"' for c in campos) + "\n"


# Válidas e rejeitadas (docs/arquitetura.md, seção 3): CNPJ alfanumérico, zeros
# à esquerda, acentos (latin-1 na origem), NUL e as três causas de rejeição.
SINTETICO = [
    _linha("12ABC345", "01DE", "35", nome="AÇÚCAR SÃO JOÃO", email="CONTATO@EX.COM"),
    _linha("00012345", "0001", "01", "2"),
    _linha(colunas=29),
    _linha("1234567"),
    _linha(matriz=""),
    _linha("00000001", nome="NUL\x00NO MEIO"),
    _linha(colunas=31),
]
SINTETICO_LIDAS, SINTETICO_REJEITADAS = 7, 4


def _zip(linhas: list[str], membros: int = 1) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(membros):
            zf.writestr(f"{CSV}{i or ''}", "".join(linhas).encode("latin-1"))
    return buffer.getvalue()


def _publicar(
    origem: Origem, caminho_amostra: Path, competencia: str = "2026-11"
) -> dict[str, bytes]:
    zips = {
        "Estabelecimentos0.zip": caminho_amostra.read_bytes(),
        "Estabelecimentos1.zip": _zip(SINTETICO),
    }
    origem.competencias[competencia] = zips
    return zips


# --- configuração e leitura da saída ------------------------------------------------


def _env(origem: Origem, tmp_path: Path) -> dict[str, str]:
    return {
        "RAW_STORAGE_URL": f"{(tmp_path / 'bucket').as_uri()}/raw",
        "PREVIA_STORAGE_URL": f"{(tmp_path / 'previa-bucket').as_uri()}/prefixo",
        "SOURCE_BASE_URL": origem.url,
        "WORK_DIR": str(tmp_path / "work"),
        "WORKERS": "2",
    }


@pytest.fixture
def cfg(origem: Origem, tmp_path: Path) -> config.Config:
    return config.carregar(_env(origem, tmp_path), previa=True)


def _args(competencia: str | None = "2026-11") -> argparse.Namespace:
    return argparse.Namespace(comando="previa", competencia=competencia)


def _saida(tmp_path: Path, competencia: str = "2026-11") -> Path:
    return tmp_path / "previa-bucket" / "prefixo" / competencia


def _documentos(arquivo: Path) -> list[dict[str, Any]]:
    with gzip.open(arquivo, "rt", encoding="utf-8") as entrada:
        return [json.loads(linha) for linha in entrada]


def _jsonl(arquivo: Path) -> list[dict[str, Any]]:
    return [json.loads(linha) for linha in arquivo.read_text("utf-8").splitlines()]


def _esperado(zip_bytes: bytes, tmp_path: Path, nome: str) -> tuple[list, list]:
    """Documentos e rejeitadas segundo ``parser``, lidos do mesmo zip."""
    local = tmp_path / "esperado" / nome
    local.parent.mkdir(exist_ok=True)
    local.write_bytes(zip_bytes)
    documentos, rejeitadas = [], []
    for numero, campos in enumerate(parser.linhas(local), start=1):
        documento = parser.para_documento(campos)
        if documento is None:
            rejeitadas.append(
                {
                    "arquivo": nome,
                    "linha": numero,
                    "colunas": len(campos),
                    "campos": campos,
                }
            )
        else:
            documentos.append(documento)
    return documentos, rejeitadas


# --- geração --------------------------------------------------------------------


def test_gera_jsonl_gz_rejeitadas_e_resumo_por_zip_na_pasta_da_competencia(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    zips = _publicar(origem, caminho_amostra)

    assert previa.cmd_previa(cfg, _args()) == 0

    assert sorted(p.name for p in _saida(tmp_path).iterdir()) == [
        "Estabelecimentos0.jsonl.gz",
        "Estabelecimentos0.rejeitadas.jsonl",
        "Estabelecimentos1.jsonl.gz",
        "Estabelecimentos1.rejeitadas.jsonl",
        "resumo.json",
    ]
    # Download igual ao do run: os zips também ficam no storage raw.
    for nome, dados in zips.items():
        assert (tmp_path / "bucket/raw/2026-11" / nome).read_bytes() == dados


def test_documentos_sao_os_do_parser_com_cnpj_string_e_id(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    zips = _publicar(origem, caminho_amostra)

    assert previa.cmd_previa(cfg, _args()) == 0

    for nome, dados in zips.items():
        esperados, _ = _esperado(dados, tmp_path, nome)
        gerados = _documentos(_saida(tmp_path) / f"{Path(nome).stem}.jsonl.gz")
        assert gerados == esperados
        assert all(isinstance(d["_id"], str) and len(d["_id"]) == 14 for d in gerados)
    sinteticos = _documentos(_saida(tmp_path) / "Estabelecimentos1.jsonl.gz")
    assert [d["_id"] for d in sinteticos] == [
        "12ABC34501DE35",
        "00012345000101",
        "00000001000195",
    ]
    assert sinteticos[0]["cnpj_basico"] == "12ABC345"
    assert sinteticos[0]["nome_fantasia"] == "AÇÚCAR SÃO JOÃO"
    assert sinteticos[2]["nome_fantasia"] == "NULNO MEIO"
    # UTF-8 sem escapar acentos.
    with gzip.open(_saida(tmp_path) / "Estabelecimentos1.jsonl.gz") as bruto:
        conteudo = bruto.read()
    assert "AÇÚCAR SÃO JOÃO".encode() in conteudo
    assert b"\\u00" not in conteudo


def test_rejeitadas_tem_arquivo_linha_colunas_e_campos(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    zips = _publicar(origem, caminho_amostra)

    assert previa.cmd_previa(cfg, _args()) == 0

    _, esperadas = _esperado(
        zips["Estabelecimentos1.zip"], tmp_path, "Estabelecimentos1.zip"
    )
    geradas = _jsonl(_saida(tmp_path) / "Estabelecimentos1.rejeitadas.jsonl")
    assert geradas == esperadas
    assert [(r["linha"], r["colunas"]) for r in geradas] == [
        (3, 29),
        (4, 30),
        (5, 30),
        (7, 31),
    ]
    # A amostra não tem rejeitadas: arquivo existe e está vazio.
    assert (_saida(tmp_path) / "Estabelecimentos0.rejeitadas.jsonl").read_bytes() == b""


def test_resumo_tem_contagens_por_arquivo_e_total_e_proporcao_informativa(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    _publicar(origem, caminho_amostra)
    antes = datetime.now(UTC).replace(microsecond=0)

    # 4 rejeitadas em 261 lidas: muito acima de MAX_REJECTED_RATIO, e sai com 0.
    assert previa.cmd_previa(cfg, _args()) == 0

    resumo = json.loads((_saida(tmp_path) / "resumo.json").read_text("utf-8"))
    gerado_em = datetime.fromisoformat(resumo.pop("gerado_em"))
    assert gerado_em.utcoffset().total_seconds() == 0
    assert antes <= gerado_em <= datetime.now(UTC)
    proporcao = SINTETICO_REJEITADAS / SINTETICO_LIDAS
    total = SINTETICO_REJEITADAS / (254 + SINTETICO_LIDAS)
    assert resumo == {
        "competencia": "2026-11",
        "max_rejected_ratio": 0.0001,
        "arquivos": {
            "Estabelecimentos0.zip": {
                "lidas": 254,
                "aceitas": 254,
                "rejeitadas": 0,
                "proporcao_rejeitadas": 0.0,
                "acima_do_limite": False,
            },
            "Estabelecimentos1.zip": {
                "lidas": SINTETICO_LIDAS,
                "aceitas": SINTETICO_LIDAS - SINTETICO_REJEITADAS,
                "rejeitadas": SINTETICO_REJEITADAS,
                "proporcao_rejeitadas": proporcao,
                "acima_do_limite": True,
            },
        },
        "total": {
            "lidas": 254 + SINTETICO_LIDAS,
            "aceitas": 254 + SINTETICO_LIDAS - SINTETICO_REJEITADAS,
            "rejeitadas": SINTETICO_REJEITADAS,
            "proporcao_rejeitadas": total,
            "acima_do_limite": True,
        },
    }


def test_sem_competencia_usa_a_mais_recente_da_origem(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    _publicar(origem, caminho_amostra, "2026-10")
    _publicar(origem, caminho_amostra, "2026-11")

    assert previa.cmd_previa(cfg, _args(None)) == 0

    assert (_saida(tmp_path, "2026-11") / "resumo.json").is_file()
    assert not _saida(tmp_path, "2026-10").exists()


def test_reexecucao_sobrescreve_tudo_e_sai_com_zero(
    cfg: config.Config, origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    _publicar(origem, caminho_amostra)
    assert previa.cmd_previa(cfg, _args()) == 0
    originais = {p.name: p.read_bytes() for p in _saida(tmp_path).iterdir()}
    for nome in originais:
        (_saida(tmp_path) / nome).write_bytes(b"lixo")

    assert previa.cmd_previa(cfg, _args()) == 0

    for nome, conteudo in originais.items():
        regerado = (_saida(tmp_path) / nome).read_bytes()
        assert regerado != b"lixo", nome
        if nome.endswith(".jsonl.gz"):
            assert gzip.decompress(regerado) == gzip.decompress(conteudo)
        elif nome != "resumo.json":
            assert regerado == conteudo


def test_falha_em_um_zip_sai_com_1_sem_resumo_e_os_demais_seguem(
    cfg: config.Config,
    origem: Origem,
    caminho_amostra: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _publicar(origem, caminho_amostra)
    # Zip íntegro com dois CSVs: o parser recusa (um CSV por zip) dentro do worker.
    origem.competencias["2026-11"]["Estabelecimentos2.zip"] = _zip(SINTETICO, 2)
    caplog.set_level(logging.INFO)

    assert previa.cmd_previa(cfg, _args()) == 1

    gerados = {p.name for p in _saida(tmp_path).iterdir()}
    assert "Estabelecimentos0.jsonl.gz" in gerados
    assert "Estabelecimentos1.jsonl.gz" in gerados
    assert "resumo.json" not in gerados
    falhas = [r for r in caplog.records if r.getMessage() == "falha_previa"]
    assert [r.arquivos_com_falha for r in falhas] == [["Estabelecimentos2.zip"]]


def test_falha_na_origem_sai_com_1(
    cfg: config.Config, origem: Origem, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    assert previa.cmd_previa(cfg, _args("2026-11")) == 1

    assert "falha_previa" in [r.getMessage() for r in caplog.records]


def test_gerar_arquivo_envia_para_memory(
    origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    prefixo = f"previa-{uuid.uuid4().hex}"
    env = _env(origem, tmp_path) | {"PREVIA_STORAGE_URL": f"memory://{prefixo}"}
    cfg = config.carregar(env, previa=True)
    fs = fsspec.filesystem("memory")
    try:
        contadores = previa.gerar_arquivo(cfg, "2026-11", caminho_amostra)

        assert contadores == {"lidas": 254, "aceitas": 254, "rejeitadas": 0}
        dados = fs.cat_file(f"/{prefixo}/2026-11/Estabelecimentos_amostra.jsonl.gz")
        esperados, _ = _esperado(caminho_amostra.read_bytes(), tmp_path, "amostra.zip")
        documentos = [
            json.loads(linha) for linha in gzip.decompress(dados).splitlines()
        ]
        assert documentos == esperados
        assert (
            fs.cat_file(f"/{prefixo}/2026-11/Estabelecimentos_amostra.rejeitadas.jsonl")
            == b""
        )
    finally:
        fs.rm(f"/{prefixo}", recursive=True)


def test_leitura_e_escrita_em_streaming(cfg: config.Config, tmp_path: Path) -> None:
    # ~24 MB de CSV descompactado; o zip comprime para bem menos.
    linhas = [
        _linha(f"{i:08d}", nome=f"EMPRESA {i} " + "X" * 300) for i in range(60_000)
    ]
    caminho = tmp_path / "Estabelecimentos9.zip"
    caminho.write_bytes(_zip(linhas))
    del linhas

    tracemalloc.start()
    try:
        contadores = previa.gerar_arquivo(cfg, "2026-11", caminho)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert contadores["aceitas"] == 60_000
    assert pico < 8 * 1024 * 1024, f"pico de {pico / 2**20:.1f} MiB"


# --- CLI em subprocesso: sem variáveis nem import do MongoDB ------------------------

# Carregado por todo processo Python (inclusive os workers spawn) via PYTHONPATH:
# qualquer import do pymongo levanta ImportError.
BLOQUEIO_PYMONGO = """
import sys


class _BloqueioPymongo:
    def find_spec(self, nome, caminho=None, alvo=None):
        if nome == "pymongo" or nome.startswith("pymongo."):
            raise ImportError(f"pymongo bloqueado na previa: {nome}")
        return None


sys.meta_path.insert(0, _BloqueioPymongo())
"""


def _ambiente_sem_mongo(tmp_path: Path, env: dict[str, str]) -> dict[str, str]:
    bloqueio = tmp_path / "bloqueio"
    bloqueio.mkdir()
    (bloqueio / "sitecustomize.py").write_text(BLOQUEIO_PYMONGO, encoding="utf-8")
    ambiente = {
        k: v for k, v in os.environ.items() if k not in ("MONGODB_URI", "MONGODB_DB")
    }
    caminhos = [str(bloqueio), os.environ.get("PYTHONPATH", "")]
    return ambiente | env | {"PYTHONPATH": os.pathsep.join(filter(None, caminhos))}


def test_cli_previa_roda_sem_variaveis_do_mongo_e_sem_importar_pymongo(
    origem: Origem, caminho_amostra: Path, tmp_path: Path
) -> None:
    _publicar(origem, caminho_amostra)
    ambiente = _ambiente_sem_mongo(tmp_path, _env(origem, tmp_path))

    # O bloqueio funciona: importar o pymongo falha nesse ambiente.
    controle = subprocess.run(
        [sys.executable, "-c", "import pymongo"],
        env=ambiente,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert controle.returncode != 0
    assert "pymongo bloqueado na previa" in controle.stderr

    resultado = subprocess.run(
        [sys.executable, "-m", "cnpj_loader.cli", "previa", "--competencia", "2026-11"],
        env=ambiente,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert resultado.returncode == 0, resultado.stdout + resultado.stderr
    assert (_saida(tmp_path) / "resumo.json").is_file()
    eventos = [json.loads(linha) for linha in resultado.stdout.splitlines()]
    # Logs dos workers (spawn) em JSON, com competência e arquivo.
    assert sorted(
        (e["arquivo"], e["lidas"]) for e in eventos if e["evento"] == "fim_arquivo"
    ) == [("Estabelecimentos0.zip", 254), ("Estabelecimentos1.zip", SINTETICO_LIDAS)]
    assert "previa_concluida" in {e["evento"] for e in eventos}
