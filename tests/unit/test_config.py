"""Testes de ``config.carregar(env=None) -> Config`` (docs/arquitetura.md, seção 9).

A documentação define as variáveis, quais são obrigatórias e os valores padrão, mas não
os nomes dos atributos de ``Config``. Por isso nenhum teste lê um atributo pelo
nome: os padrões são verificados comparando todos os valores de uma ``Config``
carregada sem a variável com os de uma carregada com o valor padrão explícito.
"""

import dataclasses
import logging
import re
import traceback

import pytest

from cnpj_loader import config

SENHA = "S3nh4-Sup3r-S3cr3ta-9f2c"
URI_SECRETA = (
    f"mongodb+srv://usuario_carga:{SENHA}@cluster0.exemplo.invalid/"
    "?retryWrites=true&w=majority"
)

# Obrigatórias, com os exemplos de docs/arquitetura.md (seção 9, "Configuração").
OBRIGATORIAS = {
    "MONGODB_URI": URI_SECRETA,
    "MONGODB_DB": "receita",
    "RAW_STORAGE_URL": "s3://bucket/raw",
}

# Opcionais, com o valor padrão documentado.
PADROES = {
    "SOURCE_BASE_URL": (
        "https://arquivos.receitafederal.gov.br/public.php/dav/files/YggdBLfdninEJX9"
    ),
    "WORK_DIR": "/data",
    "WORKERS": "8",
    "BATCH_SIZE": "5000",
    "MIN_RATIO_PREVIOUS": "0.98",
    "MAX_REJECTED_RATIO": "0.0001",
    "VALIDATION_SAMPLE": "100",
    "RETENTION": "1",
}

# Valores válidos diferentes do padrão (prova de que o padrão é observável).
ALTERNATIVOS = {
    "SOURCE_BASE_URL": "https://origem.exemplo.test/dav/files/outro",
    "WORK_DIR": "/outro",
    "WORKERS": "3",
    "BATCH_SIZE": "1000",
    "MIN_RATIO_PREVIOUS": "0.5",
    "MAX_REJECTED_RATIO": "0.01",
    "VALIDATION_SAMPLE": "10",
    "RETENTION": "2",
}
assert set(ALTERNATIVOS) == set(PADROES)

ENV_COMPLETO = {**OBRIGATORIAS, **PADROES}

VARIAVEIS = list(ENV_COMPLETO)
NUMERICAS = [
    "WORKERS",
    "BATCH_SIZE",
    "MIN_RATIO_PREVIOUS",
    "MAX_REJECTED_RATIO",
    "VALIDATION_SAMPLE",
    "RETENTION",
]


@pytest.fixture(autouse=True)
def _ambiente_limpo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Garante que nenhuma variável do projeto venha do ambiente do container."""
    for nome in VARIAVEIS:
        monkeypatch.delenv(nome, raising=False)


def _env(**alteracoes: str | None) -> dict[str, str]:
    """Cópia do ambiente completo; valor ``None`` remove a variável."""
    env = dict(ENV_COMPLETO)
    for nome, valor in alteracoes.items():
        if valor is None:
            env.pop(nome, None)
        else:
            env[nome] = valor
    return env


def _texto_completo(exc: BaseException) -> str:
    """Mensagem, repr e traceback (com exceções encadeadas) da exceção."""
    return "\n".join([str(exc), repr(exc), "".join(traceback.format_exception(exc))])


def _erro_ao_carregar(env: dict[str, str]) -> Exception | None:
    """Exceção levantada por ``carregar`` (de qualquer tipo), ou ``None``."""
    try:
        config.carregar(env)
    except Exception as exc:  # noqa: BLE001 - o tipo do erro não é documentado
        return exc
    return None


def _assert_mensagem_clara(
    erro: BaseException, variavel: str, valor: str | None = None
) -> None:
    """A mensagem cita a variável e diz, em palavras, qual é o problema.

    A documentação não fixa o texto, então nenhuma redação é exigida. São rejeitados:
    ``KeyError`` cru (``str()`` é só ``'NOME'``) e mensagem que, sem o nome da
    variável e sem o valor recebido, não tenha nenhuma palavra (ex.: ``NOME``,
    ``'NOME'``, ``NOME=abc``).
    """
    assert type(erro) is not KeyError, f"KeyError cru não é mensagem clara: {erro!r}"
    mensagem = str(erro)
    assert variavel in mensagem, f"mensagem não cita {variavel}: {mensagem!r}"
    resto = mensagem.replace(variavel, " ")
    if valor:
        resto = re.sub(rf"(?<!\w){re.escape(valor)}(?!\w)", " ", resto)
    palavras = re.findall(r"[^\W\d_]{3,}", resto)
    assert palavras, f"mensagem sem explicação além do nome/valor: {mensagem!r}"


def _assert_sem_segredo(texto: str) -> None:
    assert URI_SECRETA not in texto
    assert SENHA not in texto


# --- carga ----------------------------------------------------------------


def test_carregar_com_dicionario_completo() -> None:
    cfg = config.carregar(_env())
    assert isinstance(cfg, config.Config)


def test_carregar_sem_argumento_usa_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    for nome, valor in ENV_COMPLETO.items():
        monkeypatch.setenv(nome, valor)
    assert isinstance(config.carregar(), config.Config)

    monkeypatch.delenv("MONGODB_URI")
    with pytest.raises(Exception, match="MONGODB_URI") as info:
        config.carregar()
    _assert_mensagem_clara(info.value, "MONGODB_URI")


def test_dicionario_informado_nao_e_completado_com_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for nome, valor in ENV_COMPLETO.items():
        monkeypatch.setenv(nome, valor)
    with pytest.raises(Exception, match="MONGODB_URI") as info:
        config.carregar(_env(MONGODB_URI=None))
    _assert_mensagem_clara(info.value, "MONGODB_URI")


def test_carregar_nao_altera_o_dicionario_informado() -> None:
    env = _env()
    config.carregar(env)
    assert env == ENV_COMPLETO


# --- variáveis obrigatórias -------------------------------------------------


def test_falta_mongodb_uri_falha_com_mensagem_clara() -> None:
    with pytest.raises(Exception, match="MONGODB_URI") as info:
        config.carregar(_env(MONGODB_URI=None))
    _assert_mensagem_clara(info.value, "MONGODB_URI")
    _assert_sem_segredo(_texto_completo(info.value))


@pytest.mark.parametrize("ausente", list(OBRIGATORIAS))
def test_obrigatoria_ausente_falha_com_mensagem_clara(ausente: str) -> None:
    with pytest.raises(Exception, match=ausente) as info:
        config.carregar(_env(**{ausente: None}))
    _assert_mensagem_clara(info.value, ausente)
    _assert_sem_segredo(_texto_completo(info.value))


def test_so_mongodb_uri_informada_falha_sem_expor_uri() -> None:
    with pytest.raises(Exception, match=r"MONGODB_DB|RAW_STORAGE_URL") as info:
        config.carregar({"MONGODB_URI": URI_SECRETA})
    citada = "MONGODB_DB" if "MONGODB_DB" in str(info.value) else "RAW_STORAGE_URL"
    _assert_mensagem_clara(info.value, citada)
    _assert_sem_segredo(_texto_completo(info.value))


# --- variáveis opcionais e padrões ------------------------------------------------


def _valores(cfg: object) -> dict[str, object]:
    """Todos os valores da ``Config``, sem depender dos nomes dos atributos.

    Aceita dataclass, NamedTuple, modelo pydantic ou objeto com ``__dict__``.
    Valores que não são tipos simples são comparados pelo ``repr``.
    """
    if dataclasses.is_dataclass(cfg) and not isinstance(cfg, type):
        brutos = {f.name: getattr(cfg, f.name) for f in dataclasses.fields(cfg)}
    elif hasattr(cfg, "_asdict"):
        brutos = dict(cfg._asdict())
    elif hasattr(cfg, "model_dump"):
        brutos = dict(cfg.model_dump())
    else:
        brutos = dict(vars(cfg))
    simples = (str, int, float, bool, type(None))
    return {k: v if isinstance(v, simples) else repr(v) for k, v in brutos.items()}


@pytest.mark.parametrize("ausente", list(PADROES))
def test_opcional_ausente_carrega(ausente: str) -> None:
    assert isinstance(config.carregar(_env(**{ausente: None})), config.Config)


@pytest.mark.parametrize("variavel", list(PADROES))
def test_opcional_ausente_assume_o_padrao_documentado(variavel: str) -> None:
    sem = _valores(config.carregar(_env(**{variavel: None})))
    com_padrao = _valores(config.carregar(_env(**{variavel: PADROES[variavel]})))
    alternativo = _valores(config.carregar(_env(**{variavel: ALTERNATIVOS[variavel]})))

    assert sem == com_padrao
    # Garante que a comparação enxerga a variável (não é trivialmente igual).
    assert alternativo != com_padrao


def test_so_obrigatorias_carrega_com_todos_os_padroes() -> None:
    minima = config.carregar(dict(OBRIGATORIAS))
    assert isinstance(minima, config.Config)
    assert _valores(minima) == _valores(config.carregar(_env()))


# --- validação ----------------------------------------------------------


@pytest.mark.parametrize("variavel", NUMERICAS)
@pytest.mark.parametrize("valor", ["abc", "8x", "um"])
def test_valor_numerico_invalido_falha_com_nome_da_variavel(
    variavel: str, valor: str
) -> None:
    with pytest.raises(Exception, match=variavel) as info:
        config.carregar(_env(**{variavel: valor}))
    _assert_mensagem_clara(info.value, variavel, valor)
    _assert_sem_segredo(_texto_completo(info.value))


# --- sigilo de MONGODB_URI ------------------------------------------------------


def test_repr_e_str_da_config_nao_expoem_uri() -> None:
    cfg = config.carregar(_env())
    _assert_sem_segredo(repr(cfg))
    _assert_sem_segredo(str(cfg))
    _assert_sem_segredo(f"{cfg}")


def test_carregar_nao_escreve_uri_na_saida_nem_no_log(
    capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    config.carregar(_env())
    with pytest.raises(Exception, match="WORKERS"):
        config.carregar(_env(WORKERS="abc"))
    with pytest.raises(Exception, match="MONGODB_URI"):
        config.carregar(_env(MONGODB_URI=None))

    saida = capfd.readouterr()
    _assert_sem_segredo(saida.out)
    _assert_sem_segredo(saida.err)
    _assert_sem_segredo(caplog.text)
    for registro in caplog.records:
        _assert_sem_segredo(registro.getMessage())
