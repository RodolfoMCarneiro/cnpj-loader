"""Configuração do job: variáveis de ambiente e logs em JSON.

Variáveis descritas em docs/arquitetura.md, seção 9.

Único módulo do projeto que lê ``os.environ``. Nenhuma mensagem de erro, ``repr``
ou ``str`` da ``Config`` contém o valor de ``MONGODB_URI``.
"""

import datetime
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

SOURCE_BASE_URL_PADRAO = (
    "https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9"
)


class ErroConfiguracao(ValueError):
    """Variável de ambiente obrigatória ausente ou com valor inválido."""


@dataclass(frozen=True)
class Config:
    # ``None`` só na prévia, que não lê as variáveis do MongoDB.
    mongodb_uri: str | None = field(repr=False)
    mongodb_db: str | None
    raw_storage_url: str
    # ``None`` fora da prévia, que é o único comando que lê a variável.
    previa_storage_url: str | None
    source_base_url: str
    work_dir: str
    workers: int
    batch_size: int
    min_ratio_previous: float
    max_rejected_ratio: float
    validation_sample: int
    retention: int


def carregar(env: Mapping[str, str] | None = None, *, previa: bool = False) -> Config:
    """Lê e valida a configuração.

    ``env`` substitui ``os.environ`` por inteiro (não é completado com ele) e não
    é alterado. Variável vazia (ou só com espaços) conta como ausente.

    Com ``previa=True`` (subcomando ``previa``, docs/arquitetura.md seção 5),
    ``MONGODB_URI`` e ``MONGODB_DB`` não são lidas (ficam ``None``) e
    ``PREVIA_STORAGE_URL`` é obrigatória; nos demais comandos é o contrário.
    """
    fonte: Mapping[str, str] = os.environ if env is None else env

    def valor(nome: str) -> str | None:
        bruto = fonte.get(nome)
        if bruto is None or not bruto.strip():
            return None
        return bruto.strip()

    def obrigatoria(nome: str) -> str:
        lido = valor(nome)
        if lido is None:
            raise ErroConfiguracao(
                f"variável de ambiente obrigatória {nome} ausente ou vazia"
            )
        return lido

    def inteiro(nome: str, padrao: int) -> int:
        lido = valor(nome)
        if lido is None:
            return padrao
        if not (lido.isascii() and lido.isdigit()) or int(lido) < 1:
            raise ErroConfiguracao(
                f"variável de ambiente {nome} inválida: esperado inteiro maior ou "
                f"igual a 1, recebido {lido!r}"
            )
        return int(lido)

    def proporcao(nome: str, padrao: float) -> float:
        lido = valor(nome)
        if lido is None:
            return padrao
        try:
            numero = float(lido)
        except ValueError:
            numero = math.nan
        if not 0.0 <= numero <= 1.0:
            raise ErroConfiguracao(
                f"variável de ambiente {nome} inválida: esperado número entre 0 e 1 "
                f"(ponto como separador decimal), recebido {lido!r}"
            )
        return numero

    def url(nome: str, lido: str, aceito: Callable[[str], bool], esperado: str) -> str:
        if not aceito(lido):
            raise ErroConfiguracao(
                f"variável de ambiente {nome} inválida: esperado {esperado}"
            )
        return lido

    mongodb_uri: str | None = None
    mongodb_db: str | None = None
    previa_storage_url: str | None = None
    if previa:
        previa_storage_url = url(
            "PREVIA_STORAGE_URL",
            obrigatoria("PREVIA_STORAGE_URL"),
            lambda v: "://" in v,
            "URL com protocolo (ex.: s3://bucket/prefixo, file://...)",
        )
    else:
        mongodb_uri = url(
            "MONGODB_URI",
            obrigatoria("MONGODB_URI"),
            lambda v: v.startswith(("mongodb://", "mongodb+srv://")),
            "URI iniciando por mongodb:// ou mongodb+srv://",
        )
        mongodb_db = obrigatoria("MONGODB_DB")
    raw_storage_url = url(
        "RAW_STORAGE_URL",
        obrigatoria("RAW_STORAGE_URL"),
        lambda v: "://" in v,
        "URL com protocolo (ex.: s3://bucket/raw, abfs://container/raw, file://...)",
    )
    source_base_url = url(
        "SOURCE_BASE_URL",
        valor("SOURCE_BASE_URL") or SOURCE_BASE_URL_PADRAO,
        lambda v: v.startswith(("https://", "http://")),
        "URL iniciando por https:// ou http://",
    )

    return Config(
        mongodb_uri=mongodb_uri,
        mongodb_db=mongodb_db,
        raw_storage_url=raw_storage_url,
        previa_storage_url=previa_storage_url,
        source_base_url=source_base_url,
        work_dir=valor("WORK_DIR") or "/data",
        workers=inteiro("WORKERS", 8),
        batch_size=inteiro("BATCH_SIZE", 5000),
        min_ratio_previous=proporcao("MIN_RATIO_PREVIOUS", 0.98),
        max_rejected_ratio=proporcao("MAX_REJECTED_RATIO", 0.0001),
        validation_sample=inteiro("VALIDATION_SAMPLE", 100),
        retention=inteiro("RETENTION", 1),
    )


# Atributos que todo LogRecord tem; os demais vieram de ``extra``.
_ATRIBUTOS_DO_REGISTRO = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
}
# Usuário e senha de uma URI do Mongo que porventura chegue a uma mensagem.
_CREDENCIAL_NA_URI = re.compile(r"(mongodb(?:\+srv)?://)[^@/\s]+@")


class FormatadorJson(logging.Formatter):
    """Uma linha JSON por evento: horário UTC, nível, logger, evento (a mensagem)
    e os campos de ``extra``. Exceção vira só tipo e mensagem."""

    def format(self, record: logging.LogRecord) -> str:
        evento = {
            "horario": datetime.datetime.fromtimestamp(
                record.created, datetime.UTC
            ).isoformat(timespec="milliseconds"),
            "nivel": record.levelname,
            "logger": record.name,
            "evento": record.getMessage(),
        }
        evento |= {
            k: v for k, v in vars(record).items() if k not in _ATRIBUTOS_DO_REGISTRO
        }
        if record.exc_info and record.exc_info[1] is not None:
            evento["excecao"] = type(record.exc_info[1]).__name__
            evento["erro"] = str(record.exc_info[1])
        linha = json.dumps(evento, ensure_ascii=False, default=str)
        return _CREDENCIAL_NA_URI.sub(r"\1***@", linha)


def configurar_logs() -> None:
    """Logs em JSON no stdout, nível INFO. Chamada pelo CLI e por cada worker da
    carga (processos ``spawn`` não herdam a configuração do pai)."""
    saida = logging.StreamHandler(sys.stdout)
    saida.setFormatter(FormatadorJson())
    logging.basicConfig(level=logging.INFO, handlers=[saida], force=True)
    # O httpx loga cada requisição em INFO; o source já loga os eventos do download.
    logging.getLogger("httpx").setLevel(logging.WARNING)
