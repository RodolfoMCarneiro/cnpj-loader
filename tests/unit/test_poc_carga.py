"""Testes unitários de ``scripts/poc_carga.py``.

A PoC é um script autônomo que copia a lógica do pacote. O ponto central aqui é
garantir que ela produz exatamente os mesmos documentos que ``cnpj_loader.parser``.
"""

import sys
import zipfile
from pathlib import Path

import pytest

from cnpj_loader import parser

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

import poc_carga

VALIDA = [
    "12ABC345",
    "0001",
    "35",
    "1",
    " EXEMPLO ",
    "02",
    "20150310",
    "00",
    "",
    "",
    "20150310",
    "6201501",
    "6202300,,6311900",
    "RUA",
    "EXEMPLO",
    "100",
    "",
    "CENTRO",
    "01001000",
    "SP",
    "7107",
    "11",
    "30000000",
    "",
    "",
    "",
    "",
    "CONTATO@EXAMPLE.COM",
    "",
    "00000000",
]


def _com(indice: int, valor: str) -> list[str]:
    linha = list(VALIDA)
    linha[indice] = valor
    return linha


@pytest.fixture
def csv_extraido(caminho_amostra: Path, tmp_path: Path) -> Path:
    with zipfile.ZipFile(caminho_amostra) as zf:
        destino = tmp_path / zf.namelist()[0]
        destino.write_bytes(zf.read(zf.namelist()[0]))
    return destino


def test_leitura_do_csv_extraido_igual_a_do_zip(
    caminho_amostra: Path, csv_extraido: Path
) -> None:
    do_zip = list(parser.linhas(caminho_amostra))
    assert do_zip
    assert list(poc_carga.linhas(str(csv_extraido))) == do_zip


def test_documentos_da_amostra_iguais_aos_do_parser(caminho_amostra: Path) -> None:
    for campos in parser.linhas(caminho_amostra):
        assert poc_carga.para_documento(campos) == parser.para_documento(campos)


@pytest.mark.parametrize(
    "campos",
    [
        VALIDA,
        VALIDA[:-1],
        [*VALIDA, ""],
        _com(0, "1234567"),
        _com(0, "00000001"),
        _com(1, "001"),
        _com(2, "5"),
        _com(3, ""),
        _com(3, "x"),
        _com(3, "-1"),
        _com(3, "²"),
        _com(6, "20230231"),
        _com(6, "0"),
        _com(10, "   "),
        _com(12, ""),
        _com(12, " , "),
        _com(4, "com\x00nulo"),
        [f"  {c}  " for c in VALIDA],
        [""] * 30,
    ],
)
def test_casos_de_borda_iguais_aos_do_parser(campos: list[str]) -> None:
    assert poc_carga.para_documento(campos) == parser.para_documento(campos)


def test_cnpj_e_sempre_string() -> None:
    doc = poc_carga.para_documento(_com(0, "00000001"))
    assert doc is not None
    assert doc["_id"] == "00000001000135"
    assert doc["cnpj_basico"] == "00000001"


def test_listar_arquivos_trata_a_origem_como_um_conjunto(tmp_path: Path) -> None:
    (tmp_path / "b.ESTABELE").write_bytes(b"xx")
    (tmp_path / "a.csv").write_bytes(b"x")
    (tmp_path / "_SUCCESS").write_bytes(b"")
    (tmp_path / ".oculto").write_bytes(b"x")
    (tmp_path / "subdir").mkdir()
    (tmp_path / "subdir" / "c.csv").write_bytes(b"x")

    arquivos = poc_carga.listar_arquivos(str(tmp_path))

    assert [(poc_carga.nome_arquivo(c), t) for c, t in arquivos] == [
        ("a.csv", 1),
        ("b.ESTABELE", 2),
    ]
    assert poc_carga.listar_arquivos(str(tmp_path / "nao_existe")) == []
    assert poc_carga.listar_arquivos(str(tmp_path / "a.csv")) == [
        (str(tmp_path / "a.csv"), 1)
    ]


def test_listar_arquivos_em_origem_remota() -> None:
    import fsspec

    fs = fsspec.filesystem("memory")
    fs.pipe("/poc/competencia=202611/b.ESTABELE", b"xx")
    fs.pipe("/poc/competencia=202611/a.ESTABELE", b"x")
    fs.pipe("/poc/competencia=202611/_SUCCESS", b"")
    try:
        arquivos = poc_carga.listar_arquivos("memory://poc/competencia=202611/")
        assert [(poc_carga.nome_arquivo(c), t) for c, t in arquivos] == [
            ("a.ESTABELE", 1),
            ("b.ESTABELE", 2),
        ]
        assert all(c.startswith("memory://") for c, _ in arquivos)
    finally:
        fs.rm("/poc", recursive=True)


def test_nomes_oficiais_e_de_teste() -> None:
    oficial = poc_carga.Nomes()
    assert oficial.collection("2026-11") == "estabelecimentos_202611"
    assert oficial.view == "estabelecimentos"
    assert oficial.controle == "carga_controle"

    teste = poc_carga.Nomes(poc_carga.PREFIXO_TESTE)
    assert teste.collection("2026-11") == "poc_teste_estabelecimentos_202611"
    assert teste.view == "poc_teste_estabelecimentos"
    assert teste.controle == "poc_teste_carga_controle"


def test_config_padroes_iguais_aos_do_projeto() -> None:
    cfg = poc_carga.carregar_config(
        {"MONGODB_URI": "mongodb://usuario:senha@host.invalid", "MONGODB_DB": "receita"}
    )
    assert (cfg.batch_size, cfg.validation_sample) == (5000, 100)
    assert (cfg.min_ratio_previous, cfg.max_rejected_ratio) == (0.98, 0.0001)


@pytest.mark.parametrize(
    "env",
    [
        {"MONGODB_DB": "receita"},
        {"MONGODB_URI": "mongodb://host.invalid"},
        {"MONGODB_URI": "http://usuario:segredo@host.invalid", "MONGODB_DB": "x"},
        {"MONGODB_URI": "mongodb://host.invalid", "MONGODB_DB": "x", "BATCH_SIZE": "0"},
        {
            "MONGODB_URI": "mongodb://host.invalid",
            "MONGODB_DB": "x",
            "MAX_REJECTED_RATIO": "2",
        },
    ],
)
def test_config_invalida_nao_expoe_a_uri(env: dict[str, str]) -> None:
    with pytest.raises(poc_carga.ErroConfiguracao) as erro:
        poc_carga.carregar_config(env)
    assert "segredo" not in str(erro.value)
    assert "host.invalid" not in str(erro.value)


def test_limite_sem_teste_e_recusado(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as saida:
        poc_carga.main(
            ["carregar", "--competencia", "2026-11", "--origem", "/x", "--limite", "5"]
        )
    assert saida.value.code == 2
    assert "--limite" in capsys.readouterr().err


@pytest.mark.parametrize("competencia", ["202611", "2026-13", "2026-1"])
def test_competencia_fora_do_formato_e_recusada(competencia: str) -> None:
    with pytest.raises(SystemExit) as saida:
        poc_carga.main(["validar", "--competencia", competencia])
    assert saida.value.code == 2
