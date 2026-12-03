"""Descoberta da competência e download dos zips da Receita.

Origem e fluxo: docs/arquitetura.md, seções 3 e 5.

A origem é o WebDAV público do compartilhamento (``SOURCE_BASE_URL``): listagem
por ``PROPFIND`` com ``Depth: 1`` e download por ``GET``, com retomada por
``Range``. Funções que o ``run`` encadeia:

- ``competencia_mais_recente(config) -> "AAAA-MM"``
- ``listar_zips(config, competencia) -> {"Estabelecimentos0.zip": tamanho, ...}``
- ``baixar_competencia(config, competencia) -> WORK_DIR/AAAA-MM``
"""

import argparse
import logging
import re
import zipfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree

import httpx
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from cnpj_loader import storage
from cnpj_loader.config import Config

logger = logging.getLogger(__name__)

_COMPETENCIA = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_ZIP = re.compile(r"Estabelecimentos[0-9]+\.zip")
_DAV = "{DAV:}"
_TIMEOUT = httpx.Timeout(60.0)
_TENTATIVAS = 8
_ESPERA = wait_exponential(multiplier=2, max=60)


class ErroOrigem(RuntimeError):
    """Origem fora do esperado: layout da listagem, tamanho ou zip corrompido."""


def competencia_mais_recente(config: Config) -> str:
    """Maior pasta ``AAAA-MM`` da raiz; os demais itens da raiz são ignorados."""
    with httpx.Client(timeout=_TIMEOUT) as cliente:
        itens = _listar(cliente, f"{_base(config)}/", {})
    competencias = [n for n, pasta, _ in itens if pasta and _COMPETENCIA.fullmatch(n)]
    if not competencias:
        raise ErroOrigem("layout da origem mudou: nenhuma pasta AAAA-MM na raiz")
    competencia = max(competencias)
    logger.info("competencia_detectada", extra={"competencia": competencia})
    return competencia


def listar_zips(config: Config, competencia: str) -> dict[str, int]:
    """``Estabelecimentos<n>.zip`` da pasta da competência, com o tamanho listado."""
    extra = {"competencia": competencia}
    with httpx.Client(timeout=_TIMEOUT) as cliente:
        itens = _listar(cliente, f"{_base(config)}/{competencia}/", extra)
    zips: dict[str, int] = {}
    for nome, pasta, tamanho in itens:
        if pasta or not _ZIP.fullmatch(nome):
            continue
        if tamanho is None or not (tamanho.isascii() and tamanho.isdigit()):
            raise ErroOrigem(f"layout da origem mudou: {nome} sem tamanho na listagem")
        zips[nome] = int(tamanho)
    if not zips:
        raise ErroOrigem(
            f"layout da origem mudou: nenhum Estabelecimentos<n>.zip em {competencia}"
        )
    logger.info("zips_listados", extra={**extra, "quantidade": len(zips)})
    return dict(sorted(zips.items()))


def baixar_competencia(config: Config, competencia: str) -> Path:
    """Baixa os zips para ``WORK_DIR/AAAA-MM`` e os copia para o storage raw.

    Zip já presente no storage com o tamanho da listagem não é baixado da origem
    de novo (só copiado do storage, se faltar no disco local). Devolve a pasta
    local, que é o ``caminho`` do ``load``.
    """
    pasta = Path(config.work_dir) / competencia
    pasta.mkdir(parents=True, exist_ok=True)
    zips = listar_zips(config, competencia)
    with httpx.Client(timeout=_TIMEOUT) as cliente:
        for nome, tamanho in zips.items():
            extra = {"competencia": competencia, "arquivo": nome}
            local = pasta / nome
            remoto = f"{config.raw_storage_url.rstrip('/')}/{competencia}/{nome}"
            if storage.existe(remoto) and storage.tamanho(remoto) == tamanho:
                if not (local.is_file() and local.stat().st_size == tamanho):
                    storage.baixar(remoto, local)
                logger.info("download_pulado", extra=extra)
                continue
            logger.info("download_inicio", extra={**extra, "tamanho": tamanho})
            url = f"{_base(config)}/{competencia}/{nome}"
            _tentativas(extra)(_baixar, cliente, url, local, tamanho)
            _verificar_zip(local)
            storage.enviar(local, remoto)
            logger.info("download_concluido", extra=extra)
    return pasta


def cmd_download(config: Config, args: argparse.Namespace) -> int:
    """Subcomando ``download``: competência mais recente para WORK_DIR e storage.

    Falhas levantam exceção (código de saída diferente de 0).
    """
    baixar_competencia(config, competencia_mais_recente(config))
    return 0


def _base(config: Config) -> str:
    return config.source_base_url.rstrip("/")


def _transitorio(erro: BaseException) -> bool:
    if isinstance(erro, httpx.HTTPStatusError):
        return erro.response.status_code >= 500 or erro.response.status_code == 429
    return isinstance(erro, httpx.TransportError)


def _tentativas(extra: dict[str, Any]) -> Retrying:
    def antes_de_esperar(estado: RetryCallState) -> None:
        erro = estado.outcome.exception() if estado.outcome else None
        logger.warning(
            "origem_retry",
            extra={
                **extra,
                "tentativa": estado.attempt_number,
                "erro": type(erro).__name__,
            },
        )

    return Retrying(
        stop=stop_after_attempt(_TENTATIVAS),
        wait=_ESPERA,
        retry=retry_if_exception(_transitorio),
        before_sleep=antes_de_esperar,
        reraise=True,
    )


def _listar(
    cliente: httpx.Client, url: str, extra: dict[str, Any]
) -> list[tuple[str, bool, str | None]]:
    """Itens de um ``PROPFIND``: (nome, é pasta, ``getcontentlength``)."""
    resposta = _tentativas(extra)(_propfind, cliente, url)
    try:
        raiz = ElementTree.fromstring(resposta.content)
    except ElementTree.ParseError as erro:
        raise ErroOrigem("layout da origem mudou: listagem não é XML") from erro
    respostas = raiz.findall(f"{_DAV}response")
    if raiz.tag != f"{_DAV}multistatus" or not respostas:
        raise ErroOrigem("layout da origem mudou: listagem não é d:multistatus")
    itens = []
    for item in respostas:
        href = item.findtext(f"{_DAV}href")
        if not href:
            raise ErroOrigem("layout da origem mudou: d:response sem d:href")
        nome = unquote(href.rstrip("/").rsplit("/", 1)[-1])
        pasta = item.find(f".//{_DAV}resourcetype/{_DAV}collection") is not None
        itens.append((nome, pasta, item.findtext(f".//{_DAV}getcontentlength")))
    return itens


def _propfind(cliente: httpx.Client, url: str) -> httpx.Response:
    resposta = cliente.request("PROPFIND", url, headers={"Depth": "1"})
    resposta.raise_for_status()
    return resposta


def _baixar(cliente: httpx.Client, url: str, local: Path, tamanho: int) -> None:
    """Uma tentativa de download, continuando do que já está em disco."""
    inicio = local.stat().st_size if local.is_file() else 0
    if inicio == tamanho:
        return
    if inicio > tamanho:
        inicio = 0
    cabecalhos = {"Range": f"bytes={inicio}-"} if inicio else {}
    with cliente.stream("GET", url, headers=cabecalhos) as resposta:
        resposta.raise_for_status()
        if resposta.status_code == 206:
            recebido = resposta.headers.get("Content-Range")
            esperado = f"bytes {inicio}-{tamanho - 1}/{tamanho}"
        else:  # servidor ignorou o Range: recomeça do zero
            inicio = 0
            recebido = resposta.headers.get("Content-Length")
            esperado = str(tamanho)
        if recebido != esperado:
            raise ErroOrigem(
                f"tamanho divergente de {local.name}: listagem {tamanho} bytes, "
                f"resposta {recebido!r}"
            )
        # Sem chunk_size: grava o que chega, para a retomada não perder um buffer.
        with local.open("ab" if inicio else "wb") as arquivo:
            for bloco in resposta.iter_raw():
                arquivo.write(bloco)
    if local.stat().st_size != tamanho:
        raise ErroOrigem(f"tamanho divergente de {local.name} após o download")


def _verificar_zip(local: Path) -> None:
    """Lê o zip inteiro conferindo o CRC; se corrompido, apaga e levanta erro."""
    try:
        with zipfile.ZipFile(local) as zf:
            corrompido = zf.testzip() is not None
    except (zipfile.BadZipFile, zlib.error, EOFError):
        corrompido = True
    if corrompido:
        local.unlink()
        raise ErroOrigem(f"zip corrompido: {local.name}")
