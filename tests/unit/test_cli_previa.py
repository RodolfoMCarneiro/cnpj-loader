"""Testes do subcomando ``previa [--competencia AAAA-MM]`` do CLI."""

import argparse

import pytest

from cnpj_loader import cli, config, previa

ENV_PREVIA = {
    "RAW_STORAGE_URL": "memory://raw",
    "PREVIA_STORAGE_URL": "memory://previa",
}
VARIAVEIS = ["MONGODB_URI", "MONGODB_DB", "RAW_STORAGE_URL", "PREVIA_STORAGE_URL"]


@pytest.fixture(autouse=True)
def ambiente(monkeypatch: pytest.MonkeyPatch) -> None:
    """Só as variáveis da prévia: nada do MongoDB no ambiente."""
    for nome in VARIAVEIS:
        monkeypatch.delenv(nome, raising=False)
    for nome, valor in ENV_PREVIA.items():
        monkeypatch.setenv(nome, valor)


@pytest.fixture
def chamadas(monkeypatch: pytest.MonkeyPatch) -> list[argparse.Namespace]:
    registro: list[argparse.Namespace] = []

    def falso(cfg: config.Config, args: argparse.Namespace) -> int:
        assert cfg == config.carregar(ENV_PREVIA, previa=True)
        registro.append(args)
        return 7

    monkeypatch.setattr(previa, "cmd_previa", falso)
    return registro


@pytest.mark.parametrize(
    ("argv", "competencia"),
    [(["previa"], None), (["previa", "--competencia", "2026-11"], "2026-11")],
    ids=["mais-recente", "informada"],
)
def test_previa_repassa_para_cmd_previa_sem_variaveis_do_mongo(
    chamadas: list[argparse.Namespace], argv: list[str], competencia: str | None
) -> None:
    assert cli.main(argv) == 7

    assert len(chamadas) == 1
    assert chamadas[0].comando == "previa"
    assert chamadas[0].competencia == competencia


@pytest.mark.parametrize("valor", ["2026-13", "202611", ""])
def test_previa_com_competencia_invalida_e_erro(
    chamadas: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
    valor: str,
) -> None:
    with pytest.raises(SystemExit) as saida:
        cli.main(["previa", "--competencia", valor])

    assert saida.value.code not in (0, None)
    assert "competência inválida" in capsys.readouterr().err
    assert chamadas == []


def test_previa_sem_previa_storage_url_sai_com_erro_de_configuracao(
    chamadas: list[argparse.Namespace],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PREVIA_STORAGE_URL")

    assert cli.main(["previa"]) == 2

    assert "PREVIA_STORAGE_URL" in capsys.readouterr().err
    assert chamadas == []


@pytest.mark.parametrize(
    "argv", [["run"], ["download"], ["validate", "--competencia", "2026-11"]]
)
def test_demais_comandos_continuam_exigindo_mongodb_uri(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: pytest.fail("não chamar"))

    assert cli.main(argv) == 2

    assert "MONGODB_URI" in capsys.readouterr().err
