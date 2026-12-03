"""Testes do formatador de logs (``config.FormatadorJson``)."""

import json
import logging
import sys

from cnpj_loader import config


def _formatar(nivel: int, mensagem: str, **extra: object) -> dict[str, object]:
    registro = logging.LogRecord(
        "cnpj_loader.x", nivel, __file__, 1, mensagem, (), None
    )
    registro.__dict__.update(extra)
    linha = config.FormatadorJson().format(registro)
    assert "\n" not in linha
    return json.loads(linha)


def test_evento_vira_uma_linha_json_com_os_campos_de_extra() -> None:
    evento = _formatar(
        logging.INFO, "fim_arquivo", competencia="2026-11", arquivo="E0.zip", lidas=3
    )

    assert evento.pop("horario").endswith("+00:00")
    assert evento == {
        "nivel": "INFO",
        "logger": "cnpj_loader.x",
        "evento": "fim_arquivo",
        "competencia": "2026-11",
        "arquivo": "E0.zip",
        "lidas": 3,
    }


def test_excecao_vira_tipo_e_mensagem_sem_traceback() -> None:
    try:
        raise LookupError("competência 2026-11 não iniciada")
    except LookupError:
        registro = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "falha_run", (), sys.exc_info()
        )
    evento = json.loads(config.FormatadorJson().format(registro))

    assert evento["excecao"] == "LookupError"
    assert evento["erro"] == "competência 2026-11 não iniciada"
    assert "Traceback" not in json.dumps(evento)


def test_credencial_de_uri_do_mongo_e_mascarada() -> None:
    segredo = "S3nh4-n0-l0g"
    evento = _formatar(
        logging.ERROR,
        f"falhou em mongodb+srv://carga:{segredo}@cluster0.exemplo.net/receita",
        detalhe=f"mongodb://carga:{segredo}@h1:27017,h2:27017/?tls=true",
    )

    assert segredo not in json.dumps(evento)
    assert (
        evento["evento"] == "falhou em mongodb+srv://***@cluster0.exemplo.net/receita"
    )
    assert evento["detalhe"] == "mongodb://***@h1:27017,h2:27017/?tls=true"
