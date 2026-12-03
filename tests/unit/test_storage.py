"""Testes de ``storage``: ``file://`` e ``memory://``, sem nuvem."""

import ast
import uuid
from pathlib import Path

import pytest

from cnpj_loader import storage

DIR_SRC = Path(storage.__file__).parent
SDKS_DE_NUVEM = {"boto3", "botocore", "aiobotocore", "s3fs", "azure", "adlfs"}


@pytest.fixture(params=["file", "memory"])
def raw(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    """``RAW_STORAGE_URL`` de teste (o ``memory://`` é global: prefixo único)."""
    if request.param == "file":
        return f"{(tmp_path / 'bucket').as_uri()}/raw"
    return f"memory://teste-{uuid.uuid4().hex}/raw"


def test_enviar_existe_tamanho_baixar(raw: str, tmp_path: Path) -> None:
    url = f"{raw}/2026-11/Estabelecimentos0.zip"
    origem = tmp_path / "origem.zip"
    origem.write_bytes(b"conteudo do zip" * 100)

    assert not storage.existe(url)
    storage.enviar(origem, url)
    assert storage.existe(url)
    assert storage.tamanho(url) == 1500

    destino = tmp_path / "copia.zip"
    storage.baixar(url, destino)
    assert destino.read_bytes() == origem.read_bytes()


def test_enviar_substitui_objeto_existente(raw: str, tmp_path: Path) -> None:
    url = f"{raw}/2026-11/Estabelecimentos0.zip"
    arquivo = tmp_path / "a.zip"
    arquivo.write_bytes(b"x" * 10)
    storage.enviar(arquivo, url)
    arquivo.write_bytes(b"y" * 3)
    storage.enviar(arquivo, url)
    assert storage.tamanho(url) == 3


def test_tamanho_de_objeto_inexistente_falha(raw: str) -> None:
    with pytest.raises(FileNotFoundError):
        storage.tamanho(f"{raw}/2026-11/nao_existe.zip")


@pytest.mark.parametrize("modulo", ["storage.py", "source.py"])
def test_sem_import_de_sdk_de_nuvem(modulo: str) -> None:
    arvore = ast.parse((DIR_SRC / modulo).read_text(encoding="utf-8"))
    importados = set()
    for no in ast.walk(arvore):
        if isinstance(no, ast.Import):
            importados |= {a.name.split(".")[0] for a in no.names}
        elif isinstance(no, ast.ImportFrom) and no.module:
            importados.add(no.module.split(".")[0])
    assert importados.isdisjoint(SDKS_DE_NUVEM), importados
