"""Storage raw via ``fsspec`` (``s3://``, ``abfs://``, ``file://``, ``memory://``).

Único módulo em que um SDK de nuvem pode entrar, e só indiretamente, via
``fsspec``: o protocolo da URL escolhe a implementação (``s3fs``, ``adlfs``...).
As funções recebem a URL completa do objeto (ex.:
``RAW_STORAGE_URL/AAAA-MM/arquivo.zip``).
"""

import os
from pathlib import Path

from fsspec.core import url_to_fs
from fsspec.implementations.local import LocalFileSystem


def existe(url: str) -> bool:
    fs, caminho = url_to_fs(url)
    return fs.exists(caminho)


def tamanho(url: str) -> int:
    """Tamanho em bytes. Objeto inexistente → ``FileNotFoundError``."""
    fs, caminho = url_to_fs(url)
    return fs.size(caminho)


def enviar(local: Path, url: str) -> None:
    """Copia o arquivo local para ``url``, substituindo o que houver lá."""
    fs, caminho = url_to_fs(url)
    if isinstance(fs, LocalFileSystem):
        # Só o disco local exige criar as pastas. Em object storage não há pastas
        # e o ``makedirs`` consultaria o bucket, fora do prefixo permitido ao job.
        fs.makedirs(os.path.dirname(caminho), exist_ok=True)
    fs.put_file(os.fspath(local), caminho)


def baixar(url: str, local: Path) -> None:
    """Copia ``url`` para o arquivo local (a pasta de destino já deve existir)."""
    fs, caminho = url_to_fs(url)
    fs.get_file(caminho, os.fspath(local))
