"""Linha de comando: ``python -m cnpj_loader.cli <subcomando>``.

Cada subcomando só carrega a configuração, configura os logs (JSON no stdout) e
repassa para ``cmd_*(config, args)`` do módulo correspondente; o código de saída
é o valor devolvido por ela. ``cmd_run`` fica aqui por encadear os demais.

Os módulos que usam o MongoDB (e o próprio ``pymongo``) só são importados quando o
subcomando que os usa é executado: a ``previa`` não importa o ``pymongo``, nem no
processo principal nem nos workers ``spawn`` (que reimportam este módulo).
"""

import argparse
import datetime
import importlib
import logging
import re
import sys
from collections.abc import Callable, Sequence

from cnpj_loader import config, source

Comando = Callable[[config.Config, argparse.Namespace], int]

logger = logging.getLogger(__name__)

_COMPETENCIA = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_PRAZO_COMPETENCIA_NOVA = datetime.timedelta(days=45)


def cmd_run(cfg: config.Config, args: argparse.Namespace) -> int:
    """Subcomando ``run``: fluxo completo do job (docs/arquitetura.md, seção 5).

    Detecta a competência mais recente da origem; se for nova, limpa as
    versionadas antigas, baixa, carrega e faz a troca normal (valida, indexa,
    troca a view, registra e marca ``concluida``). Sem competência nova, sai com
    0, ou com 1 se a última ``concluida`` terminou há mais de 45 dias. Qualquer
    exceção vira log (tipo e mensagem) e saída 1.
    """
    from pymongo import MongoClient

    from cnpj_loader import control, loader, swap, validate

    extra: dict[str, str] = {}
    try:
        competencia = source.competencia_mais_recente(cfg)
        extra["competencia"] = competencia
        nova = validate.nome_collection(competencia)
        # tz_aware: o "fim" do controle volta com fuso, comparável com UTC.
        with MongoClient(cfg.mongodb_uri, tz_aware=True) as cliente:
            db = cliente[cfg.mongodb_db]
            ultima = control.ultima_concluida(db)
            if ultima is not None and competencia <= ultima:
                fim = control.obter(db, ultima)["fim"]
                agora = datetime.datetime.now(datetime.UTC)
                extra |= {"ultima_concluida": ultima, "fim": fim.isoformat()}
                if agora - fim > _PRAZO_COMPETENCIA_NOVA:
                    logger.error("sem_competencia_nova", extra=extra)
                    return 1
                logger.info("nada_a_fazer", extra=extra)
                return 0
            control.iniciar(db, competencia, nova)
            # Já ativa = troca interrompida antes de "concluida": a limpeza
            # apagaria a collection de rollback (a anterior).
            if control.collection_ativa(db) != nova:
                swap.limpar(db, cfg, competencia)
            caminho = source.baixar_competencia(cfg, competencia)
            carga = argparse.Namespace(competencia=competencia, caminho=str(caminho))
            codigo = loader.cmd_load(cfg, carga)
            if codigo != 0:
                logger.error("falha_carga", extra=extra)
                return codigo
            if not swap.troca_normal(db, cfg, competencia):
                return 1
    except Exception:
        logger.exception("falha_run", extra=extra)
        return 1
    logger.info("run_concluido", extra=extra)
    return 0


def competencia(valor: str) -> str:
    """Valida ``AAAA-MM`` (mês de 01 a 12) e devolve o próprio texto."""
    if not _COMPETENCIA.fullmatch(valor):
        raise argparse.ArgumentTypeError(
            f"competência inválida: {valor!r} (formato AAAA-MM, mês de 01 a 12)"
        )
    return valor


def _adiado(modulo: str, nome: str) -> Comando:
    """``cnpj_loader.<modulo>.<nome>``, importado só quando o comando executa."""

    def executar(cfg: config.Config, args: argparse.Namespace) -> int:
        funcao = getattr(importlib.import_module(f"cnpj_loader.{modulo}"), nome)
        return funcao(cfg, args)

    return executar


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cnpj_loader.cli",
        description="Carga mensal dos Estabelecimentos do CNPJ para o MongoDB.",
    )
    sub = parser.add_subparsers(dest="comando", required=True, metavar="comando")

    def comando(nome: str, funcao: Comando, ajuda: str) -> argparse.ArgumentParser:
        p = sub.add_parser(nome, help=ajuda, description=ajuda)
        p.set_defaults(funcao=funcao)
        return p

    comando(
        "run",
        cmd_run,
        "fluxo completo do job (detectar, baixar, carregar, validar, trocar)",
    )
    comando(
        "download", source.cmd_download, "baixa os zips da competência mais recente"
    )
    load = comando(
        "load",
        _adiado("loader", "cmd_load"),
        "carrega zips na collection versionada",
    )
    load.add_argument(
        "--competencia",
        type=competencia,
        required=True,
        metavar="AAAA-MM",
        help="competência dos zips (grava em estabelecimentos_AAAAMM)",
    )
    load.add_argument("caminho", help="arquivo zip ou diretório com os zips")
    validate_ = comando(
        "validate",
        _adiado("validate", "cmd_validate"),
        "valida a collection carregada",
    )
    validate_.add_argument(
        "--competencia",
        type=competencia,
        required=True,
        metavar="AAAA-MM",
        help="competência a validar (collection estabelecimentos_AAAAMM)",
    )
    swap_ = comando(
        "swap", _adiado("swap", "cmd_swap"), "troca a view estabelecimentos"
    )
    destino = swap_.add_mutually_exclusive_group(required=True)
    destino.add_argument(
        "--competencia",
        type=competencia,
        metavar="AAAA-MM",
        help="troca normal: aponta a view para estabelecimentos_AAAAMM",
    )
    destino.add_argument(
        "--to",
        metavar="COLLECTION",
        help="rollback: aponta a view para esta collection (estabelecimentos_AAAAMM)",
    )
    previa = comando(
        "previa",
        _adiado("previa", "cmd_previa"),
        "gera no storage os documentos que seriam carregados, sem MongoDB",
    )
    previa.add_argument(
        "--competencia",
        type=competencia,
        metavar="AAAA-MM",
        help="competência da prévia (padrão: a mais recente da origem)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # A prévia não lê as variáveis do MongoDB e exige PREVIA_STORAGE_URL.
        cfg = config.carregar(previa=args.comando == "previa")
    except config.ErroConfiguracao as erro:
        print(f"erro de configuração: {erro}", file=sys.stderr)
        return 2
    config.configurar_logs()
    return args.funcao(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
