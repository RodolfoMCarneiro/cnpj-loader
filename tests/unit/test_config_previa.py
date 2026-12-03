"""Testes de ``config.carregar(env, previa=True)`` (docs/arquitetura.md, seção 9).

Na prévia, ``MONGODB_URI`` e ``MONGODB_DB`` não são exigidas (nem lidas) e
``PREVIA_STORAGE_URL`` é obrigatória; nos demais comandos, o contrário.
"""

import pytest

from cnpj_loader import config

URI = "mongodb+srv://carga:S3nh4-pr3v14@cluster0.exemplo.invalid/"
PREVIA = {
    "RAW_STORAGE_URL": "s3://bucket/raw",
    "PREVIA_STORAGE_URL": "s3://outro-bucket/caminho",
}
DEMAIS = {
    "MONGODB_URI": URI,
    "MONGODB_DB": "receita",
    "RAW_STORAGE_URL": "s3://bucket/raw",
}


def test_previa_carrega_sem_variaveis_do_mongo() -> None:
    cfg = config.carregar(PREVIA, previa=True)

    assert cfg.mongodb_uri is None
    assert cfg.mongodb_db is None
    assert cfg.previa_storage_url == "s3://outro-bucket/caminho"
    assert cfg.raw_storage_url == "s3://bucket/raw"


def test_previa_ignora_as_variaveis_do_mongo_mesmo_informadas() -> None:
    cfg = config.carregar(PREVIA | DEMAIS, previa=True)

    assert cfg.mongodb_uri is None
    assert cfg.mongodb_db is None
    assert "S3nh4" not in repr(cfg)


@pytest.mark.parametrize("ausente", ["PREVIA_STORAGE_URL", "RAW_STORAGE_URL"])
@pytest.mark.parametrize("valor", [None, "", "   "])
def test_previa_exige_previa_storage_url_e_raw_storage_url(
    ausente: str, valor: str | None
) -> None:
    env = dict(PREVIA)
    if valor is None:
        del env[ausente]
    else:
        env[ausente] = valor

    with pytest.raises(config.ErroConfiguracao, match=ausente) as info:
        config.carregar(env, previa=True)

    assert "obrigatória" in str(info.value)


def test_previa_storage_url_sem_protocolo_e_invalida() -> None:
    with pytest.raises(config.ErroConfiguracao, match="PREVIA_STORAGE_URL") as info:
        config.carregar(PREVIA | {"PREVIA_STORAGE_URL": "bucket/caminho"}, previa=True)

    assert "inválida" in str(info.value)


def test_demais_comandos_nao_exigem_nem_leem_previa_storage_url() -> None:
    assert config.carregar(DEMAIS).previa_storage_url is None
    assert config.carregar(DEMAIS | PREVIA).previa_storage_url is None
    assert config.carregar(DEMAIS | {"PREVIA_STORAGE_URL": "invalida"}) == (
        config.carregar(DEMAIS)
    )


@pytest.mark.parametrize("ausente", ["MONGODB_URI", "MONGODB_DB"])
def test_demais_comandos_continuam_exigindo_as_variaveis_do_mongo(ausente: str) -> None:
    env = {k: v for k, v in (DEMAIS | PREVIA).items() if k != ausente}

    with pytest.raises(config.ErroConfiguracao, match=ausente) as info:
        config.carregar(env)

    assert URI not in str(info.value)
