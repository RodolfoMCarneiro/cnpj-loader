"""Prévia da carga no storage, sem MongoDB (docs/arquitetura.md, seção 5, "Prévia").

Baixa a competência como o ``run`` e, com um zip por processo do pool, grava em
``PREVIA_STORAGE_URL/AAAA-MM/`` exatamente os documentos que a carga inseriria
(``<zip>.jsonl.gz``), as linhas rejeitadas (``<zip>.rejeitadas.jsonl``) e, no fim,
o ``resumo.json``. Não importa o ``pymongo`` e não lê nem grava ``carga_controle``.
"""

import argparse
import datetime
import gzip
import json
import logging
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from cnpj_loader import parser, source, storage
from cnpj_loader.config import Config, configurar_logs

logger = logging.getLogger(__name__)

RESUMO = "resumo.json"


def _pasta_local(config: Config, competencia: str) -> Path:
    """``WORK_DIR/previa/AAAA-MM``: fora da pasta dos zips (``WORK_DIR/AAAA-MM``)."""
    pasta = Path(config.work_dir) / "previa" / competencia
    pasta.mkdir(parents=True, exist_ok=True)
    return pasta


def _enviar(config: Config, competencia: str, local: Path) -> None:
    destino = f"{config.previa_storage_url.rstrip('/')}/{competencia}/{local.name}"
    storage.enviar(local, destino)


def _linha_json(objeto: dict[str, Any]) -> str:
    return json.dumps(objeto, ensure_ascii=False) + "\n"


def gerar_arquivo(
    config: Config, competencia: str, caminho_zip: Path
) -> dict[str, int]:
    """Gera e envia o ``.jsonl.gz`` e o ``.rejeitadas.jsonl`` de um zip.

    Lê e escreve em streaming (uma linha por vez). Devolve os contadores
    ``lidas``, ``aceitas`` e ``rejeitadas``.
    """
    extra = {"competencia": competencia, "arquivo": caminho_zip.name}
    pasta = _pasta_local(config, competencia)
    documentos = pasta / f"{caminho_zip.stem}.jsonl.gz"
    rejeitadas = pasta / f"{caminho_zip.stem}.rejeitadas.jsonl"
    contadores = {"lidas": 0, "aceitas": 0, "rejeitadas": 0}

    logger.info("inicio_arquivo", extra=extra)
    with (
        gzip.open(
            documentos, "wt", encoding="utf-8", newline="\n", compresslevel=6
        ) as saida,
        rejeitadas.open("w", encoding="utf-8", newline="\n") as saida_rejeitadas,
    ):
        # Mesma numeração de linha do loader: número do registro CSV, a partir de 1.
        for numero, campos in enumerate(parser.linhas(caminho_zip), start=1):
            contadores["lidas"] += 1
            documento = parser.para_documento(campos)
            if documento is None:
                contadores["rejeitadas"] += 1
                rejeitada = {
                    "arquivo": caminho_zip.name,
                    "linha": numero,
                    "colunas": len(campos),
                    "campos": campos,
                }
                saida_rejeitadas.write(_linha_json(rejeitada))
            else:
                contadores["aceitas"] += 1
                saida.write(_linha_json(documento))
    _enviar(config, competencia, documentos)
    _enviar(config, competencia, rejeitadas)
    logger.info("fim_arquivo", extra={**extra, **contadores})
    return contadores


def _gerar_em_processo(
    config: Config, competencia: str, caminho_zip: Path
) -> dict[str, int] | None:
    """Tarefa do worker. Em falha, loga e devolve ``None`` para os demais seguirem."""
    try:
        return gerar_arquivo(config, competencia, caminho_zip)
    except Exception:
        logger.exception(
            "falha_arquivo",
            extra={"competencia": competencia, "arquivo": caminho_zip.name},
        )
        return None


def _executar(
    config: Config, competencia: str, zips: list[Path]
) -> list[dict[str, int] | None]:
    """Um zip por processo, no máximo ``WORKERS`` ao mesmo tempo (como no loader)."""
    with ProcessPoolExecutor(
        max_workers=min(config.workers, len(zips)),
        mp_context=get_context("spawn"),
        max_tasks_per_child=1,
        initializer=configurar_logs,
    ) as executor:
        return list(
            executor.map(_gerar_em_processo, repeat(config), repeat(competencia), zips)
        )


def _com_proporcao(contadores: dict[str, int], limite: float) -> dict[str, Any]:
    lidas = contadores["lidas"]
    proporcao = contadores["rejeitadas"] / lidas if lidas else 0.0
    return {
        **contadores,
        "proporcao_rejeitadas": proporcao,
        "acima_do_limite": proporcao > limite,
    }


def _resumo(
    config: Config, competencia: str, por_arquivo: dict[str, dict[str, int]]
) -> dict[str, Any]:
    limite = config.max_rejected_ratio
    total = {
        chave: sum(c[chave] for c in por_arquivo.values())
        for chave in ("lidas", "aceitas", "rejeitadas")
    }
    return {
        "competencia": competencia,
        "gerado_em": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "max_rejected_ratio": limite,
        "arquivos": {
            nome: _com_proporcao(c, limite) for nome, c in por_arquivo.items()
        },
        "total": _com_proporcao(total, limite),
    }


def cmd_previa(config: Config, args: argparse.Namespace) -> int:
    """Subcomando ``previa [--competencia AAAA-MM]``.

    Sem ``--competencia``, usa a mais recente da origem. Devolve 0 se todos os
    zips foram processados e enviados e o resumo gravado; 1 em qualquer falha
    (sem ``resumo.json`` novo). Rejeitadas acima do limite só geram aviso.
    """
    extra: dict[str, Any] = {}
    try:
        competencia = args.competencia or source.competencia_mais_recente(config)
        extra["competencia"] = competencia
        pasta_zips = source.baixar_competencia(config, competencia)
        zips = sorted(p for p in pasta_zips.glob("*.zip") if p.is_file())
        if not zips:
            logger.error("nenhum_zip", extra=extra)
            return 1
        resultados = _executar(config, competencia, zips)
        falhas = [z.name for z, r in zip(zips, resultados, strict=True) if r is None]
        if falhas:
            logger.error("falha_previa", extra={**extra, "arquivos_com_falha": falhas})
            return 1
        por_arquivo = {z.name: r for z, r in zip(zips, resultados, strict=True) if r}
        resumo = _resumo(config, competencia, por_arquivo)
        local = _pasta_local(config, competencia) / RESUMO
        local.write_text(
            json.dumps(resumo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        _enviar(config, competencia, local)
    except Exception:
        logger.exception("falha_previa", extra=extra)
        return 1
    if resumo["total"]["acima_do_limite"]:
        logger.warning("rejeitadas_acima_do_limite", extra={**extra, **resumo["total"]})
    logger.info("previa_concluida", extra={**extra, **resumo["total"]})
    return 0
