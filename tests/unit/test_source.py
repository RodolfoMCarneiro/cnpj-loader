"""Testes de ``source``: origem WebDAV simulada por um servidor HTTP local
(thread), storage ``file://`` em ``tmp_path``. Nada acessa a internet."""

import argparse
import io
import threading
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from tenacity import wait_none

from cnpj_loader import config, source, storage

DIR_FIXTURES = Path(__file__).parent.parent / "fixtures"
PREFIXO = "/public.php/dav/files/YggdBLfdninEJX9"


class Origem:
    """Estado do servidor simulado, montado por cada teste."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.listagens: dict[str, bytes] = {}  # "" (raiz) ou "AAAA-MM/" → XML
        self.arquivos: dict[str, bytes] = {}  # "AAAA-MM/arquivo.zip" → conteúdo
        self.falhas: dict[str, list[str]] = {}  # próximos GETs: "503" ou "cortar"
        self.gets: list[tuple[str, str | None]] = []  # (caminho, cabeçalho Range)


def _handler(origem: Origem) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _relativo(self) -> str:
            return self.path.removeprefix(f"{PREFIXO}/")

        def do_PROPFIND(self) -> None:
            corpo = origem.listagens.get(self._relativo())
            if corpo is None or self.headers.get("Depth") != "1":
                self.send_error(400)
                return
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self) -> None:
            caminho, faixa = self._relativo(), self.headers.get("Range")
            origem.gets.append((caminho, faixa))
            pendentes = origem.falhas.get(caminho, [])
            falha = pendentes.pop(0) if pendentes else None
            if falha == "503":
                self.send_error(503)
                return
            dados = origem.arquivos[caminho]
            inicio = int(faixa.removeprefix("bytes=").removesuffix("-")) if faixa else 0
            corpo = dados[inicio:]
            self.send_response(206 if faixa else 200)
            if faixa:
                fim = len(dados) - 1
                self.send_header("Content-Range", f"bytes {inicio}-{fim}/{len(dados)}")
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("ETag", '"etag"')
            self.end_headers()
            if falha == "cortar":  # envia metade e fecha a conexão
                corpo = corpo[: len(corpo) // 2]
            self.wfile.write(corpo)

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


@pytest.fixture(autouse=True)
def sem_espera(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "_ESPERA", wait_none())


@pytest.fixture
def cfg(origem: Origem, tmp_path: Path) -> config.Config:
    return config.carregar(
        {
            "MONGODB_URI": "mongodb://localhost:27017",
            "MONGODB_DB": "teste",
            "RAW_STORAGE_URL": f"{(tmp_path / 'bucket').as_uri()}/raw",
            "SOURCE_BASE_URL": origem.url,
            "WORK_DIR": str(tmp_path / "work"),
        }
    )


def listagem(caminho: str, itens: dict[str, int | None]) -> bytes:
    """XML de ``PROPFIND`` no formato do Nextcloud; tamanho ``None`` = pasta."""

    def resposta(href: str, tamanho: int | None) -> str:
        if tamanho is None:
            props = "<d:resourcetype><d:collection/></d:resourcetype>"
        else:
            props = (
                f"<d:resourcetype/><d:getcontentlength>{tamanho}</d:getcontentlength>"
            )
        return (
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
            "<d:getlastmodified>Mon, 16 Nov 2026 10:10:13 GMT</d:getlastmodified>"
            f"{props}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            "</d:response>"
        )

    corpo = resposta(f"{PREFIXO}/{caminho}", None) + "".join(
        resposta(f"{PREFIXO}/{caminho}{nome}{'/' if t is None else ''}", t)
        for nome, t in itens.items()
    )
    return (
        f'<?xml version="1.0"?>\n<d:multistatus xmlns:d="DAV:">{corpo}</d:multistatus>'
    ).encode()


def zip_valido(semente: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("K3241.K03200Y1.D61114.ESTABELE", f'"{semente}";"0001"\n' * 2000)
    return buffer.getvalue()


def publicar(origem: Origem, competencia: str, zips: dict[str, bytes]) -> None:
    """Raiz com a competência e a pasta com os zips e outros arquivos."""
    origem.listagens[""] = listagem("", {"2026-10": None, competencia: None})
    itens: dict[str, int | None] = {"Empresas0.zip": 10}
    itens |= {nome: len(dados) for nome, dados in zips.items()}
    origem.listagens[f"{competencia}/"] = listagem(f"{competencia}/", itens)
    for nome, dados in zips.items():
        origem.arquivos[f"{competencia}/{nome}"] = dados


def gets_de(origem: Origem, arquivo: str) -> list[str | None]:
    return [faixa for caminho, faixa in origem.gets if caminho.endswith(arquivo)]


# Listagem


def test_listagem_real_competencia_mais_recente_e_todos_os_zips(
    origem: Origem, cfg: config.Config
) -> None:
    origem.listagens[""] = (DIR_FIXTURES / "listagem_origem.xml").read_bytes()
    origem.listagens["2026-11/"] = (
        DIR_FIXTURES / "listagem_origem_2026-11.xml"
    ).read_bytes()

    competencia = source.competencia_mais_recente(cfg)
    zips = source.listar_zips(cfg, competencia)

    assert competencia == "2026-11"
    assert sorted(zips) == sorted(f"Estabelecimentos{n}.zip" for n in range(10))
    assert zips["Estabelecimentos0.zip"] == 2321438760
    assert zips["Estabelecimentos9.zip"] == 357878259


def test_listagem_quantidade_de_zips_e_pastas_vem_da_origem(
    origem: Origem, cfg: config.Config
) -> None:
    origem.listagens[""] = listagem(
        "",
        {
            "2026-11": None,
            "2027-01": None,
            "2027-13": None,  # não é competência
            "temp": None,
            "2099-01": 5,  # arquivo, não pasta
            "cnpj.tar.gz": 64,
        },
    )
    origem.listagens["2027-01/"] = listagem(
        "2027-01/",
        {
            "Estabelecimentos0.zip": 1,
            "Estabelecimentos1.zip": 2,
            "Estabelecimentos12.zip": 3,
            "Empresas0.zip": 4,
            "Estabelecimentos.zip": 5,
            "subpasta": None,
        },
    )

    competencia = source.competencia_mais_recente(cfg)

    assert competencia == "2027-01"
    assert source.listar_zips(cfg, competencia) == {
        "Estabelecimentos0.zip": 1,
        "Estabelecimentos1.zip": 2,
        "Estabelecimentos12.zip": 3,
    }


@pytest.mark.parametrize(
    "raiz",
    [
        b"<!DOCTYPE html><html><body>Nextcloud</body></html>",
        b'<?xml version="1.0"?><lista><arquivo>2026-11</arquivo></lista>',
        b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"></d:multistatus>',
        listagem("", {"cnpj.tar.gz": 64, "dados": None}),
    ],
    ids=["html", "outro-xml", "multistatus-vazio", "sem-pasta-AAAA-MM"],
)
def test_raiz_com_layout_diferente_gera_erro_explicito(
    origem: Origem, cfg: config.Config, raiz: bytes
) -> None:
    origem.listagens[""] = raiz
    with pytest.raises(source.ErroOrigem, match="layout da origem mudou"):
        source.competencia_mais_recente(cfg)


@pytest.mark.parametrize(
    "pasta",
    [
        listagem("2026-11/", {"Empresas0.zip": 1, "Socios0.zip": 2}),
        listagem("2026-11/", {"Estabelecimentos0.zip": 1}).replace(
            b"<d:getcontentlength>1</d:getcontentlength>", b""
        ),
        b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
        b"<d:propstat/></d:response></d:multistatus>",
    ],
    ids=["sem-estabelecimentos", "sem-tamanho", "sem-href"],
)
def test_pasta_com_layout_diferente_gera_erro_explicito(
    origem: Origem, cfg: config.Config, pasta: bytes
) -> None:
    origem.listagens["2026-11/"] = pasta
    with pytest.raises(source.ErroOrigem, match="layout da origem mudou"):
        source.listar_zips(cfg, "2026-11")


# Download


def test_download_baixa_para_work_dir_e_envia_ao_storage(
    origem: Origem, cfg: config.Config, tmp_path: Path
) -> None:
    zips = {
        "Estabelecimentos0.zip": zip_valido("A"),
        "Estabelecimentos1.zip": zip_valido("B"),
    }
    publicar(origem, "2026-11", zips)

    assert source.cmd_download(cfg, argparse.Namespace()) == 0

    pasta = tmp_path / "work" / "2026-11"
    for nome, dados in zips.items():
        assert (pasta / nome).read_bytes() == dados
        remoto = f"{cfg.raw_storage_url}/2026-11/{nome}"
        assert storage.tamanho(remoto) == len(dados)
    assert (tmp_path / "bucket" / "raw" / "2026-11" / "Estabelecimentos0.zip").is_file()
    assert sorted(caminho for caminho, _ in origem.gets) == [
        "2026-11/Estabelecimentos0.zip",
        "2026-11/Estabelecimentos1.zip",
    ]
    assert all(faixa is None for _, faixa in origem.gets)


def test_falha_transitoria_e_repetida(origem: Origem, cfg: config.Config) -> None:
    dados = zip_valido("A")
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": dados})
    origem.falhas["2026-11/Estabelecimentos0.zip"] = ["503", "503"]

    pasta = source.baixar_competencia(cfg, "2026-11")

    assert len(gets_de(origem, "Estabelecimentos0.zip")) == 3
    assert (pasta / "Estabelecimentos0.zip").read_bytes() == dados


def test_falha_persistente_desiste_apos_as_tentativas(
    origem: Origem, cfg: config.Config
) -> None:
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": zip_valido("A")})
    origem.falhas["2026-11/Estabelecimentos0.zip"] = ["503"] * 100

    with pytest.raises(source.httpx.HTTPStatusError):
        source.baixar_competencia(cfg, "2026-11")

    assert len(gets_de(origem, "Estabelecimentos0.zip")) == source._TENTATIVAS
    assert not storage.existe(f"{cfg.raw_storage_url}/2026-11/Estabelecimentos0.zip")


def test_conexao_cortada_e_retomada_por_range(
    origem: Origem, cfg: config.Config
) -> None:
    dados = zip_valido("A")
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": dados})
    origem.falhas["2026-11/Estabelecimentos0.zip"] = ["cortar"]

    pasta = source.baixar_competencia(cfg, "2026-11")

    primeira, segunda = gets_de(origem, "Estabelecimentos0.zip")
    assert primeira is None
    assert segunda is not None
    inicio = int(segunda.removeprefix("bytes=").removesuffix("-"))
    assert 0 < inicio < len(dados)
    assert (pasta / "Estabelecimentos0.zip").read_bytes() == dados


def test_download_interrompido_retoma_na_reexecucao(
    origem: Origem, cfg: config.Config, tmp_path: Path
) -> None:
    dados = zip_valido("A")
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": dados})
    parcial = tmp_path / "work" / "2026-11" / "Estabelecimentos0.zip"
    parcial.parent.mkdir(parents=True)
    parcial.write_bytes(dados[:1000])

    source.baixar_competencia(cfg, "2026-11")

    assert gets_de(origem, "Estabelecimentos0.zip") == ["bytes=1000-"]
    assert parcial.read_bytes() == dados


def test_tamanho_divergente_falha_sem_enviar_ao_storage(
    origem: Origem, cfg: config.Config
) -> None:
    dados = zip_valido("A")
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": dados})
    origem.listagens["2026-11/"] = listagem(
        "2026-11/", {"Estabelecimentos0.zip": len(dados) + 10}
    )

    with pytest.raises(source.ErroOrigem, match="tamanho divergente"):
        source.baixar_competencia(cfg, "2026-11")

    assert len(gets_de(origem, "Estabelecimentos0.zip")) == 1
    assert not storage.existe(f"{cfg.raw_storage_url}/2026-11/Estabelecimentos0.zip")


def test_arquivo_no_storage_com_mesmo_tamanho_nao_e_baixado(
    origem: Origem, cfg: config.Config, tmp_path: Path
) -> None:
    no_storage, desatualizado = zip_valido("A"), zip_valido("B")
    publicar(
        origem,
        "2026-11",
        {"Estabelecimentos0.zip": no_storage, "Estabelecimentos1.zip": desatualizado},
    )
    previo = tmp_path / "previo.zip"
    previo.write_bytes(no_storage)
    storage.enviar(previo, f"{cfg.raw_storage_url}/2026-11/Estabelecimentos0.zip")
    previo.write_bytes(b"tamanho diferente")
    storage.enviar(previo, f"{cfg.raw_storage_url}/2026-11/Estabelecimentos1.zip")

    pasta = source.baixar_competencia(cfg, "2026-11")

    assert gets_de(origem, "Estabelecimentos0.zip") == []
    assert len(gets_de(origem, "Estabelecimentos1.zip")) == 1
    assert (pasta / "Estabelecimentos0.zip").read_bytes() == no_storage
    assert (pasta / "Estabelecimentos1.zip").read_bytes() == desatualizado
    remoto = f"{cfg.raw_storage_url}/2026-11/Estabelecimentos1.zip"
    assert storage.tamanho(remoto) == len(desatualizado)

    origem.gets.clear()
    assert source.cmd_download(cfg, argparse.Namespace()) == 0
    assert origem.gets == []


def _crc_errado() -> bytes:
    dados = bytearray(zip_valido("A"))
    meio = dados.index(b'"A"')  # conteúdo armazenado sem compressão
    dados[meio + 1] = ord("Z")
    return bytes(dados)


@pytest.mark.parametrize(
    "dados", [b"isto nao e um zip" * 50, _crc_errado()], ids=["nao-zip", "crc"]
)
def test_zip_corrompido_e_detectado_antes_do_storage(
    origem: Origem, cfg: config.Config, tmp_path: Path, dados: bytes
) -> None:
    publicar(origem, "2026-11", {"Estabelecimentos0.zip": dados})

    with pytest.raises(source.ErroOrigem, match="zip corrompido"):
        source.baixar_competencia(cfg, "2026-11")

    assert not storage.existe(f"{cfg.raw_storage_url}/2026-11/Estabelecimentos0.zip")
    assert not (tmp_path / "work" / "2026-11" / "Estabelecimentos0.zip").exists()
