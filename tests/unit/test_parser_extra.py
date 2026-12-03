"""Testes da correção de ``parser.para_documento``: ``cnpj_basico``,
``cnpj_ordem`` e ``cnpj_dv`` (após ``strip()``) precisam ter 8, 4 e 2
caracteres, cada um; não basta a soma dar 14 (docs/arquitetura.md, seção 3)."""

import pytest

from cnpj_loader import parser


def linha(basico: str, ordem: str, dv: str) -> list[str]:
    """Linha de 30 colunas só com CNPJ e ``identificador_matriz_filial``."""
    return [basico, ordem, dv, "1", *([""] * 26)]


@pytest.mark.parametrize(
    ("basico", "ordem", "dv"),
    [
        ("", "1234567890", "1234"),  # 0/10/4
        ("1234567890", "1234", ""),  # 10/4/0
        ("1234567", "00012", "34"),  # 7/5/2
        ("123456789", "000", "12"),  # 9/3/2
        ("12345678", "000", "123"),  # 8/3/3
        ("12345678", "00012", "3"),  # 8/5/1
        ("1234567", "0001", "123"),  # 7/4/3
        ("123456789", "0001", "1"),  # 9/4/1
        ("12ABC34", "01DE5", "35"),  # alfanumérico 7/5/2
        (" 1234567 ", "00012", " 34 "),  # 7/5/2 após strip
    ],
)
def test_partes_do_cnpj_com_tamanho_errado_somando_14_retornam_none(
    basico: str, ordem: str, dv: str
) -> None:
    assert len((basico + ordem + dv).replace(" ", "")) == 14
    assert parser.para_documento(linha(basico, ordem, dv)) is None


@pytest.mark.parametrize(
    ("basico", "ordem", "dv"),
    [
        ("1234567", "0001", "07"),  # 7/4/2
        ("123456789", "0001", "07"),  # 9/4/2
        ("12345678", "001", "07"),  # 8/3/2
        ("12345678", "00001", "07"),  # 8/5/2
        ("12345678", "0001", "7"),  # 8/4/1
        ("12345678", "0001", "007"),  # 8/4/3
    ],
)
def test_parte_do_cnpj_com_um_caractere_a_mais_ou_a_menos_retorna_none(
    basico: str, ordem: str, dv: str
) -> None:
    assert parser.para_documento(linha(basico, ordem, dv)) is None


@pytest.mark.parametrize(
    ("basico", "ordem", "dv"),
    [
        ("12ABC345", "01DE", "35"),
        ("ABCDEFGH", "IJKL", "MN"),
        ("00012345", "0001", "07"),
        (" 12ABC345 ", " 01DE", "35  "),
    ],
)
def test_partes_com_8_4_2_caracteres_viram_documento(
    basico: str, ordem: str, dv: str
) -> None:
    doc = parser.para_documento(linha(basico, ordem, dv))
    assert doc is not None
    assert doc["_id"] == basico.strip() + ordem.strip() + dv.strip()
    assert doc["cnpj_basico"] == basico.strip()
    assert doc["matriz_filial"] == 1
