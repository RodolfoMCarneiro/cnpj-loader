"""Testes de ``cli``: ``--help`` lista os subcomandos e os argumentos de cada um
seguem docs/arquitetura.md, seção 9 (``--competencia``, ``caminho``, ``--to``)."""

import argparse
import re
import subprocess
import sys

import pytest

from cnpj_loader import cli, config, loader, source, swap, validate

SUBCOMANDOS = ["run", "download", "load", "validate", "swap", "previa"]

SENHA = "S3nh4-d0-t3st3-cli"
ENV = {
    "MONGODB_URI": f"mongodb+srv://carga:{SENHA}@cluster0.exemplo.invalid/",
    "MONGODB_DB": "receita",
    "RAW_STORAGE_URL": "memory://raw",
}


@pytest.fixture
def ambiente(monkeypatch: pytest.MonkeyPatch) -> None:
    for nome, valor in ENV.items():
        monkeypatch.setenv(nome, valor)


def test_help_lista_os_seis_subcomandos() -> None:
    resultado = subprocess.run(
        [sys.executable, "-m", "cnpj_loader.cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert resultado.returncode == 0, resultado.stderr
    listados = re.findall(r"^ {4}(\w+) ", resultado.stdout, flags=re.MULTILINE)
    assert listados == SUBCOMANDOS, resultado.stdout


@pytest.mark.usefixtures("ambiente")
@pytest.mark.parametrize(
    ("argv", "modulo", "funcao", "esperado"),
    [
        (["run"], cli, "cmd_run", {}),
        (["download"], source, "cmd_download", {}),
        (
            ["load", "--competencia", "2026-11", "/data/2026-11"],
            loader,
            "cmd_load",
            {"competencia": "2026-11", "caminho": "/data/2026-11"},
        ),
        (
            ["load", "/data/Estabelecimentos0.zip", "--competencia", "2025-01"],
            loader,
            "cmd_load",
            {"competencia": "2025-01", "caminho": "/data/Estabelecimentos0.zip"},
        ),
        (
            ["validate", "--competencia", "2026-11"],
            validate,
            "cmd_validate",
            {"competencia": "2026-11"},
        ),
        (
            ["swap", "--competencia", "2026-12"],
            swap,
            "cmd_swap",
            {"competencia": "2026-12", "to": None},
        ),
        (
            ["swap", "--to", "estabelecimentos_202610"],
            swap,
            "cmd_swap",
            {"competencia": None, "to": "estabelecimentos_202610"},
        ),
    ],
)
def test_subcomando_repassa_config_e_args_para_cmd(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    modulo: object,
    funcao: str,
    esperado: dict[str, str | None],
) -> None:
    chamadas: list[tuple[config.Config, argparse.Namespace]] = []

    def falso(cfg: config.Config, args: argparse.Namespace) -> int:
        chamadas.append((cfg, args))
        return 7

    monkeypatch.setattr(modulo, funcao, falso)

    assert cli.main(argv) == 7
    assert len(chamadas) == 1
    cfg, args = chamadas[0]
    assert cfg == config.carregar(ENV)
    assert args.comando == argv[0]
    for nome, valor in esperado.items():
        assert getattr(args, nome) == valor, nome


def _falha_no_argparse(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> str:
    """Executa ``cli.main(argv)`` esperando erro do argparse; devolve o stderr."""
    for modulo, funcao in [
        (loader, "cmd_load"),
        (validate, "cmd_validate"),
        (swap, "cmd_swap"),
    ]:
        monkeypatch.setattr(modulo, funcao, lambda cfg, args: pytest.fail("chamou"))

    with pytest.raises(SystemExit) as saida:
        cli.main(argv)

    assert saida.value.code not in (0, None)
    return capsys.readouterr().err


@pytest.mark.usefixtures("ambiente")
@pytest.mark.parametrize(
    "argv",
    [
        ["load", "/data/2026-11"],
        ["validate"],
    ],
)
def test_competencia_ausente_e_erro(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    erro = _falha_no_argparse(monkeypatch, capsys, argv)
    assert "--competencia" in erro


@pytest.mark.usefixtures("ambiente")
@pytest.mark.parametrize(
    "valor",
    ["2026-13", "2026-00", "202611", "2026-1", "26-11", "2026-11-01", "2026/11", ""],
)
@pytest.mark.parametrize(
    "prefixo",
    [["load", "/data"], ["validate"], ["swap"]],
    ids=["load", "validate", "swap"],
)
def test_competencia_em_formato_invalido_e_erro(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefixo: list[str],
    valor: str,
) -> None:
    erro = _falha_no_argparse(monkeypatch, capsys, [*prefixo, "--competencia", valor])
    assert "competência inválida" in erro


@pytest.mark.parametrize("valor", ["2026-01", "2026-09", "2026-10", "2026-12"])
def test_competencia_valida_e_devolvida_sem_alteracao(valor: str) -> None:
    assert cli.competencia(valor) == valor


@pytest.mark.usefixtures("ambiente")
@pytest.mark.parametrize(
    "argv",
    [
        ["swap"],
        ["swap", "--competencia", "2026-11", "--to", "estabelecimentos_202610"],
    ],
    ids=["nenhum", "os-dois"],
)
def test_swap_exige_exatamente_um_entre_competencia_e_to(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    erro = _falha_no_argparse(monkeypatch, capsys, argv)
    assert "--competencia" in erro
    assert "--to" in erro


@pytest.mark.parametrize(
    "argv", [["run", "--competencia", "2026-11"], ["download", "x"]]
)
def test_run_e_download_nao_aceitam_argumentos(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    _falha_no_argparse(monkeypatch, capsys, argv)


@pytest.mark.usefixtures("ambiente")
def test_config_invalida_sai_com_erro_sem_expor_uri(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MONGODB_DB")
    monkeypatch.setattr(cli, "cmd_run", lambda cfg, args: pytest.fail("não chamar"))

    assert cli.main(["run"]) != 0

    saida = capsys.readouterr()
    assert "MONGODB_DB" in saida.err
    assert SENHA not in saida.out + saida.err
