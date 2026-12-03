"""Testes de ``parser.linhas`` e ``parser.para_documento``.

Regras em docs/arquitetura.md, seções 3 e 6.

Casos de borda usam linhas sintéticas montadas aqui; o restante usa o zip de
amostra anonimizada (``tests/fixtures/Estabelecimentos_amostra.zip``).
"""

import copy
import re
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from cnpj_loader import parser

# Layout de 30 colunas, na ordem de docs/arquitetura.md (seção 3).
LAYOUT = [
    "cnpj_basico",
    "cnpj_ordem",
    "cnpj_dv",
    "identificador_matriz_filial",
    "nome_fantasia",
    "situacao_cadastral",
    "data_situacao_cadastral",
    "motivo_situacao_cadastral",
    "nome_cidade_exterior",
    "pais",
    "data_inicio_atividade",
    "cnae_fiscal_principal",
    "cnae_fiscal_secundaria",
    "tipo_logradouro",
    "logradouro",
    "numero",
    "complemento",
    "bairro",
    "cep",
    "uf",
    "municipio",
    "ddd_1",
    "telefone_1",
    "ddd_2",
    "telefone_2",
    "ddd_fax",
    "fax",
    "correio_eletronico",
    "situacao_especial",
    "data_situacao_especial",
]
assert len(LAYOUT) == 30

# Linha que produz exatamente o documento de exemplo de docs/arquitetura.md (seção 3).
CAMPOS_EXEMPLO = {
    "cnpj_basico": "12ABC345",
    "cnpj_ordem": "01DE",
    "cnpj_dv": "35",
    "identificador_matriz_filial": "1",
    "nome_fantasia": "EXEMPLO",
    "situacao_cadastral": "02",
    "data_situacao_cadastral": "20150310",
    "motivo_situacao_cadastral": "00",
    "nome_cidade_exterior": "MIAMI",
    "pais": "249",
    "data_inicio_atividade": "20150310",
    "cnae_fiscal_principal": "6201501",
    "cnae_fiscal_secundaria": "6202300,6311900",
    "tipo_logradouro": "RUA",
    "logradouro": "EXEMPLO",
    "numero": "100",
    "complemento": "SALA 1",
    "bairro": "CENTRO",
    "cep": "01001000",
    "uf": "SP",
    "municipio": "7107",
    "ddd_1": "11",
    "telefone_1": "30000000",
    "ddd_2": "11",
    "telefone_2": "30000001",
    "ddd_fax": "11",
    "fax": "30000002",
    "correio_eletronico": "CONTATO@EXEMPLO.COM.BR",
    "situacao_especial": "RECUPERACAO JUDICIAL",
    "data_situacao_especial": "20200115",
}

DOCUMENTO_EXEMPLO: dict[str, Any] = {
    "_id": "12ABC34501DE35",
    "cnpj_basico": "12ABC345",
    "matriz_filial": 1,
    "nome_fantasia": "EXEMPLO",
    "situacao": {"codigo": "02", "data": "2015-03-10", "motivo": "00"},
    "situacao_especial": {"descricao": "RECUPERACAO JUDICIAL", "data": "2020-01-15"},
    "data_inicio_atividade": "2015-03-10",
    "cnae_principal": "6201501",
    "cnaes_secundarios": ["6202300", "6311900"],
    "endereco": {
        "tipo_logradouro": "RUA",
        "logradouro": "EXEMPLO",
        "numero": "100",
        "complemento": "SALA 1",
        "bairro": "CENTRO",
        "cep": "01001000",
        "uf": "SP",
        "municipio": "7107",
        "cidade_exterior": "MIAMI",
        "pais": "249",
    },
    "contato": {
        "ddd_1": "11",
        "telefone_1": "30000000",
        "ddd_2": "11",
        "telefone_2": "30000001",
        "ddd_fax": "11",
        "fax": "30000002",
        "email": "contato@exemplo.com.br",
    },
}

# Coluna do layout → caminho no documento (docs/arquitetura.md, "Mapeamento"), para
# campos de texto simples (sem conversão).
CAMINHO_TEXTO = {
    "nome_fantasia": ("nome_fantasia",),
    "situacao_cadastral": ("situacao", "codigo"),
    "motivo_situacao_cadastral": ("situacao", "motivo"),
    "nome_cidade_exterior": ("endereco", "cidade_exterior"),
    "pais": ("endereco", "pais"),
    "cnae_fiscal_principal": ("cnae_principal",),
    "tipo_logradouro": ("endereco", "tipo_logradouro"),
    "logradouro": ("endereco", "logradouro"),
    "numero": ("endereco", "numero"),
    "complemento": ("endereco", "complemento"),
    "bairro": ("endereco", "bairro"),
    "cep": ("endereco", "cep"),
    "uf": ("endereco", "uf"),
    "municipio": ("endereco", "municipio"),
    "ddd_1": ("contato", "ddd_1"),
    "telefone_1": ("contato", "telefone_1"),
    "ddd_2": ("contato", "ddd_2"),
    "telefone_2": ("contato", "telefone_2"),
    "ddd_fax": ("contato", "ddd_fax"),
    "fax": ("contato", "fax"),
    "situacao_especial": ("situacao_especial", "descricao"),
}

CAMINHO_DATA = {
    "data_situacao_cadastral": ("situacao", "data"),
    "data_inicio_atividade": ("data_inicio_atividade",),
    "data_situacao_especial": ("situacao_especial", "data"),
}

NOME_MEMBRO = "K3241.K03200Y0.D61114.ESTABELE"


# --- auxiliares -------------------------------------------------------------


def linha(**alteracoes: str) -> list[str]:
    """Linha de 30 campos a partir do documento de exemplo, com alterações."""
    desconhecidos = set(alteracoes) - set(LAYOUT)
    assert not desconhecidos, desconhecidos
    campos = {**CAMPOS_EXEMPLO, **alteracoes}
    return [campos[nome] for nome in LAYOUT]


def esperado_sem(*caminho: str, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Documento esperado sem o campo ``caminho`` (e sem subdocumento vazio)."""
    doc = copy.deepcopy(DOCUMENTO_EXEMPLO if base is None else base)
    *pais, folha = caminho
    alvo = doc
    for chave in pais:
        alvo = alvo[chave]
    del alvo[folha]
    if pais and not doc[pais[0]]:
        del doc[pais[0]]
    return doc


def obter(doc: dict[str, Any], caminho: Iterable[str]) -> Any:
    for chave in caminho:
        doc = doc[chave]
    return doc


def presente(doc: dict[str, Any], caminho: Iterable[str]) -> bool:
    try:
        obter(doc, caminho)
    except KeyError:
        return False
    return True


def para_csv(linhas_campos: Iterable[list[str]]) -> bytes:
    """Serializa como a Receita: tudo entre aspas, ``;``, LF, latin-1."""
    texto = "".join(
        ";".join(f'"{c}"' for c in campos) + "\n" for campos in linhas_campos
    )
    return texto.encode("latin-1")


def escrever_zip(
    destino: Path,
    conteudo: bytes,
    compressao: int = zipfile.ZIP_DEFLATED,
) -> Path:
    with zipfile.ZipFile(destino, "w", compression=compressao) as zf:
        zf.writestr(NOME_MEMBRO, conteudo)
    return destino


def documentos(caminho_zip: Path) -> Iterator[dict[str, Any] | None]:
    for campos in parser.linhas(caminho_zip):
        yield parser.para_documento(campos)


def valores_folha(valor: Any) -> Iterator[Any]:
    if isinstance(valor, dict):
        for v in valor.values():
            yield from valores_folha(v)
    elif isinstance(valor, list):
        for v in valor:
            yield from valores_folha(v)
    else:
        yield valor


@pytest.fixture(scope="module")
def docs_amostra(caminho_amostra: Path) -> dict[str, dict[str, Any]]:
    """Documentos da amostra indexados por ``_id``."""
    resultado: dict[str, dict[str, Any]] = {}
    for doc in documentos(caminho_amostra):
        assert doc is not None
        resultado[doc["_id"]] = doc
    return resultado


# --- linha válida → documento ---------------------------------------------------


def test_linha_completa_vira_documento_de_exemplo() -> None:
    assert parser.para_documento(linha()) == DOCUMENTO_EXEMPLO


def test_id_tem_14_caracteres_e_e_string() -> None:
    doc = parser.para_documento(linha())
    assert doc is not None
    assert type(doc["_id"]) is str
    assert len(doc["_id"]) == 14
    assert type(doc["cnpj_basico"]) is str


def test_cnpj_ordem_e_dv_nao_sao_gravados_separadamente() -> None:
    doc = parser.para_documento(linha())
    assert doc is not None
    assert "cnpj_ordem" not in doc
    assert "cnpj_dv" not in doc


@pytest.mark.parametrize(("valor", "esperado"), [("1", 1), ("2", 2)])
def test_matriz_filial_e_inteiro(valor: str, esperado: int) -> None:
    doc = parser.para_documento(linha(identificador_matriz_filial=valor))
    assert doc is not None
    assert type(doc["matriz_filial"]) is int
    assert doc["matriz_filial"] == esperado


def test_linha_completa_da_amostra(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    # Latin-1, espaço à esquerda em tipo_logradouro, e-mail em maiúsculas,
    # DDD/telefone zerados (não são datas: gravados como vêm).
    assert docs_amostra["40000238000132"] == {
        "_id": "40000238000132",
        "cnpj_basico": "40000238",
        "matriz_filial": 1,
        "nome_fantasia": "FANTASIA 239",
        "situacao": {"codigo": "04", "data": "2024-06-02", "motivo": "63"},
        "data_inicio_atividade": "2021-03-13",
        "cnae_principal": "8011101",
        "endereco": {
            "tipo_logradouro": "RUA",
            "logradouro": "DO COMÉRCIO",
            "numero": "72",
            "bairro": "VILA SÃO JOSÉ",
            "cep": "01916370",
            "uf": "SP",
            "municipio": "7107",
            "pais": "105",
        },
        "contato": {
            "ddd_1": "5511",
            "telefone_1": "52205357",
            "ddd_2": "0000",
            "telefone_2": "00000000",
            "email": "contato239@example.com",
        },
    }


def test_linha_da_amostra_de_estabelecimento_no_exterior(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    assert docs_amostra["40000250000147"] == {
        "_id": "40000250000147",
        "cnpj_basico": "40000250",
        "matriz_filial": 1,
        "nome_fantasia": "FANTASIA 251",
        "situacao": {"codigo": "02", "data": "2021-03-15", "motivo": "00"},
        "data_inicio_atividade": "2021-03-15",
        "cnae_principal": "7311400",
        "endereco": {
            "logradouro": "400 PLACEHOLDER SQUARE",
            "numero": "S/N",
            "complemento": "SUITE 251",
            "bairro": "MIAMI",
            "uf": "EX",
            "municipio": "9707",
            "cidade_exterior": "MIAMI",
            "pais": "249",
        },
        "contato": {
            "ddd_1": "0000",
            "telefone_1": "00000000",
            "email": "contato251@example.com",
        },
    }


def test_linha_da_amostra_com_situacao_especial(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    doc = docs_amostra["40000221000185"]
    assert doc["situacao_especial"] == {
        "descricao": "RECUPERACAO JUDICIAL",
        "data": "2026-03-10",
    }
    assert doc["cnaes_secundarios"] == ["4679699", "4744099", "8211300"]


# --- CNPJ ---------------------------------------------------------------------


def test_cnpj_com_zeros_a_esquerda_e_preservado() -> None:
    doc = parser.para_documento(
        linha(cnpj_basico="00012345", cnpj_ordem="0001", cnpj_dv="07")
    )
    assert doc is not None
    assert doc["_id"] == "00012345000107"
    assert doc["cnpj_basico"] == "00012345"


def test_cnpj_todo_zerado_e_preservado() -> None:
    doc = parser.para_documento(
        linha(cnpj_basico="00000000", cnpj_ordem="0000", cnpj_dv="00")
    )
    assert doc is not None
    assert doc["_id"] == "00000000000000"
    assert doc["cnpj_basico"] == "00000000"


def test_cnpj_alfanumerico_e_preservado() -> None:
    doc = parser.para_documento(
        linha(cnpj_basico="12ABC345", cnpj_ordem="01DE", cnpj_dv="35")
    )
    assert doc is not None
    assert doc["_id"] == "12ABC34501DE35"
    assert doc["cnpj_basico"] == "12ABC345"


def test_cnpj_com_zeros_a_esquerda_da_amostra(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    doc = docs_amostra["00000217000607"]
    assert doc["cnpj_basico"] == "00000217"
    assert doc["matriz_filial"] == 2
    assert doc["cnae_principal"] == "0113000"
    assert doc["cnaes_secundarios"] == ["0161003"]


# --- datas --------------------------------------------------------------------


@pytest.mark.parametrize("coluna", list(CAMINHO_DATA))
@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("20150310", "2015-03-10"),
        ("20240229", "2024-02-29"),
        ("19991231", "1999-12-31"),
        ("20260101", "2026-01-01"),
    ],
)
def test_data_valida_vira_string_iso(coluna: str, valor: str, esperado: str) -> None:
    doc = parser.para_documento(linha(**{coluna: valor}))
    assert doc is not None
    data = obter(doc, CAMINHO_DATA[coluna])
    assert type(data) is str
    assert data == esperado


@pytest.mark.parametrize("coluna", list(CAMINHO_DATA))
@pytest.mark.parametrize(
    "valor",
    [
        "0",
        "00000000",
        "",
        "20230231",  # 31 de fevereiro
        "20230229",  # 2023 não é bissexto
        "20231301",  # mês 13
        "20230100",  # dia 0
        "20230000",
        "2023021",  # 7 dígitos
        "ABCDEFGH",
    ],
)
def test_data_zerada_vazia_ou_invalida_deixa_campo_ausente(
    coluna: str, valor: str
) -> None:
    doc = parser.para_documento(linha(**{coluna: valor}))
    assert doc == esperado_sem(*CAMINHO_DATA[coluna])


def test_situacao_sem_data_mantem_codigo_e_motivo() -> None:
    doc = parser.para_documento(linha(data_situacao_cadastral="00000000"))
    assert doc is not None
    assert doc["situacao"] == {"codigo": "02", "motivo": "00"}


def test_situacao_especial_sem_data_mantem_descricao() -> None:
    doc = parser.para_documento(linha(data_situacao_especial="0"))
    assert doc is not None
    assert doc["situacao_especial"] == {"descricao": "RECUPERACAO JUDICIAL"}


# --- campos vazios e strip ---------------------------------------------------------


@pytest.mark.parametrize("coluna", list(CAMINHO_TEXTO))
@pytest.mark.parametrize("vazio", ["", "   "])
def test_campo_vazio_nao_aparece_no_documento(coluna: str, vazio: str) -> None:
    doc = parser.para_documento(linha(**{coluna: vazio}))
    assert doc == esperado_sem(*CAMINHO_TEXTO[coluna])


def test_email_vazio_nao_aparece_no_documento() -> None:
    doc = parser.para_documento(linha(correio_eletronico=""))
    assert doc == esperado_sem("contato", "email")


def test_subdocumento_sem_campos_nao_e_gravado() -> None:
    vazios = dict.fromkeys(
        [
            "situacao_cadastral",
            "data_situacao_cadastral",
            "motivo_situacao_cadastral",
            "nome_cidade_exterior",
            "pais",
            "tipo_logradouro",
            "logradouro",
            "numero",
            "complemento",
            "bairro",
            "cep",
            "uf",
            "municipio",
            "ddd_1",
            "telefone_1",
            "ddd_2",
            "telefone_2",
            "ddd_fax",
            "fax",
            "correio_eletronico",
            "situacao_especial",
            "data_situacao_especial",
        ],
        "",
    )
    doc = parser.para_documento(linha(**vazios))
    assert doc is not None
    for sub in ("situacao", "endereco", "contato", "situacao_especial"):
        assert sub not in doc


def test_linha_minima_so_com_identificacao() -> None:
    vazios = {c: "" for c in LAYOUT[4:]}
    doc = parser.para_documento(linha(**vazios))
    assert doc == {
        "_id": "12ABC34501DE35",
        "cnpj_basico": "12ABC345",
        "matriz_filial": 1,
    }


def test_strings_sao_gravadas_sem_espacos_nas_pontas() -> None:
    com_espacos = {
        coluna: f"  {CAMPOS_EXEMPLO[coluna]}   "
        for coluna in [*CAMINHO_TEXTO, "correio_eletronico"]
    }
    assert parser.para_documento(linha(**com_espacos)) == DOCUMENTO_EXEMPLO


def test_strip_nao_altera_espacos_internos() -> None:
    complemento = "EDIFICIO EXEMPLO            TORRE FICTICIA          SALA 101"
    doc = parser.para_documento(linha(complemento=f"      {complemento}"))
    assert doc is not None
    assert doc["endereco"]["complemento"] == complemento


@pytest.mark.parametrize(
    ("coluna", "valor"),
    [
        ("numero", "S/N"),
        ("numero", "SN"),
        ("numero", "000000"),
        ("ddd_1", "0000"),
        ("telefone_1", "00000000"),
        ("cep", "01001000"),
        ("cnae_fiscal_principal", "0113000"),
        ("situacao_cadastral", "2"),
        ("situacao_cadastral", "08"),
        ("municipio", "0001"),
    ],
)
def test_valores_sao_gravados_como_vem(coluna: str, valor: str) -> None:
    doc = parser.para_documento(linha(**{coluna: valor}))
    assert doc is not None
    assert obter(doc, CAMINHO_TEXTO[coluna]) == valor


def test_email_e_gravado_em_minusculas() -> None:
    doc = parser.para_documento(linha(correio_eletronico=" Contato@Exemplo.COM.BR "))
    assert doc is not None
    assert doc["contato"]["email"] == "contato@exemplo.com.br"


# --- CNAE secundário ------------------------------------------------------------


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("6202300,6311900", ["6202300", "6311900"]),
        ("5819100", ["5819100"]),
        (
            "5320202,8130300,4321500,4322301,4330404",
            ["5320202", "8130300", "4321500", "4322301", "4330404"],
        ),
        ("0161003,0113000", ["0161003", "0113000"]),
    ],
)
def test_cnae_secundario_vira_lista(valor: str, esperado: list[str]) -> None:
    doc = parser.para_documento(linha(cnae_fiscal_secundaria=valor))
    assert doc is not None
    assert type(doc["cnaes_secundarios"]) is list
    assert doc["cnaes_secundarios"] == esperado


@pytest.mark.parametrize("vazio", ["", "  "])
def test_cnae_secundario_vazio_deixa_campo_ausente(vazio: str) -> None:
    doc = parser.para_documento(linha(cnae_fiscal_secundaria=vazio))
    assert doc == esperado_sem("cnaes_secundarios")


# --- número de colunas ------------------------------------------------------------


@pytest.mark.parametrize("quantidade", [0, 1, 3, 29, 31, 40])
def test_linha_com_numero_de_colunas_diferente_de_30_retorna_none(
    quantidade: int,
) -> None:
    base = linha()
    campos = (base * 2)[:quantidade]
    assert len(campos) == quantidade
    assert parser.para_documento(campos) is None


def test_linha_com_coluna_extra_vazia_retorna_none() -> None:
    assert parser.para_documento([*linha(), ""]) is None


# --- rejeição: matriz/filial e tamanho do CNPJ (docs/arquitetura.md, seção 3) -------


@pytest.mark.parametrize("valor", ["", "   ", "X", "M", "1A", "um"])
def test_matriz_filial_nao_inteiro_retorna_none(valor: str) -> None:
    assert parser.para_documento(linha(identificador_matriz_filial=valor)) is None


@pytest.mark.parametrize(
    ("basico", "ordem", "dv"),
    [
        ("1234567", "0001", "07"),  # 13 caracteres
        ("12345678", "0001", "7"),  # 13
        ("12345678", "00001", "07"),  # 15
        ("123456789", "0001", "07"),  # 15
        ("12ABC34", "01DE", "35"),  # alfanumérico com 13
        ("", "", ""),
        ("12345678", "", ""),
        ("   ", "0001", "07"),
    ],
)
def test_cnpj_com_tamanho_diferente_de_14_retorna_none(
    basico: str, ordem: str, dv: str
) -> None:
    campos = linha(cnpj_basico=basico, cnpj_ordem=ordem, cnpj_dv=dv)
    assert parser.para_documento(campos) is None


def test_cnpj_com_espacos_nas_pontas_tem_tamanho_medido_apos_strip() -> None:
    doc = parser.para_documento(
        linha(cnpj_basico=" 12ABC345 ", cnpj_ordem=" 01DE", cnpj_dv="35  ")
    )
    assert doc is not None
    assert doc["_id"] == "12ABC34501DE35"
    assert doc["cnpj_basico"] == "12ABC345"


@pytest.mark.parametrize(
    ("basico", "ordem", "dv"),
    [
        ("12ABC345", "01DE", "35"),
        ("ABCDEFGH", "IJKL", "MN"),
        ("00000000", "0000", "00"),
    ],
)
def test_cnpj_com_letras_e_14_caracteres_e_aceito(
    basico: str, ordem: str, dv: str
) -> None:
    doc = parser.para_documento(linha(cnpj_basico=basico, cnpj_ordem=ordem, cnpj_dv=dv))
    assert doc is not None
    assert doc["_id"] == basico + ordem + dv


def test_zip_com_linhas_rejeitadas_por_conteudo_continua_lendo(tmp_path: Path) -> None:
    linhas_zip = [
        linha(cnpj_basico="11111111", identificador_matriz_filial=""),
        linha(cnpj_basico="22222222", identificador_matriz_filial="X"),
        linha(cnpj_basico="3333333"),  # CNPJ com 13 caracteres
        linha(cnpj_basico="44444444"),
    ]
    caminho = escrever_zip(tmp_path / "rejeitadas.zip", para_csv(linhas_zip))

    resultado = list(documentos(caminho))

    assert resultado[:3] == [None, None, None]
    assert resultado[3] is not None
    assert resultado[3]["_id"] == "4444444401DE35"


def test_zip_com_linha_de_colunas_erradas_continua_lendo(tmp_path: Path) -> None:
    curta = linha(cnpj_basico="11111111")[:29]
    longa = [*linha(cnpj_basico="22222222"), "EXTRA"]
    boa = linha(cnpj_basico="33333333")
    caminho = escrever_zip(tmp_path / "e.zip", para_csv([curta, longa, boa]))

    resultado = list(documentos(caminho))

    assert len(resultado) == 3
    assert resultado[0] is None
    assert resultado[1] is None
    assert resultado[2] is not None
    assert resultado[2]["cnpj_basico"] == "33333333"


# --- NUL e encoding -------------------------------------------------------------------


def test_bytes_nul_sao_removidos(tmp_path: Path) -> None:
    campos = linha(
        nome_fantasia="EXEM\x00PLO",
        complemento="\x00",
        logradouro="\x00EXEMPLO\x00",
    )
    caminho = escrever_zip(tmp_path / "nul.zip", para_csv([campos, linha()]))

    lidas = list(parser.linhas(caminho))
    assert len(lidas) == 2
    for lida in lidas:
        assert len(lida) == 30
        assert all("\x00" not in c for c in lida)

    doc = parser.para_documento(lidas[0])
    assert doc == esperado_sem("endereco", "complemento")


def test_acentuacao_latin1_e_lida_corretamente(tmp_path: Path) -> None:
    campos = linha(
        logradouro="SÃO JOÃO DA AMOSTRA",
        bairro="VILA IMAGINÁRIA",
        complemento="1º ANDAR - 2ª SOBRELOJA",
        nome_fantasia="AÇAÍ & CIA ÜBER",
    )
    caminho = escrever_zip(tmp_path / "latin1.zip", para_csv([campos]))

    (doc,) = list(documentos(caminho))

    assert doc is not None
    assert doc["endereco"]["logradouro"] == "SÃO JOÃO DA AMOSTRA"
    assert doc["endereco"]["bairro"] == "VILA IMAGINÁRIA"
    assert doc["endereco"]["complemento"] == "1º ANDAR - 2ª SOBRELOJA"
    assert doc["nome_fantasia"] == "AÇAÍ & CIA ÜBER"


def test_acentuacao_latin1_da_amostra(docs_amostra: dict[str, dict[str, Any]]) -> None:
    assert docs_amostra["40000221000185"]["endereco"]["bairro"] == (
        "JARDIM DAS ACÁCIAS"
    )
    textos = [v for d in docs_amostra.values() for v in valores_folha(d)]
    assert "1º DE MAIO" in textos
    assert "1° DE MAIO" in textos
    # Sem mojibake (latin-1 lido como UTF-8 ou vice-versa).
    assert not any(isinstance(t, str) and ("Ã£" in t or "�" in t) for t in textos)


# --- leitura do zip de amostra ----------------------------------------------------


def test_linhas_retorna_iterador(caminho_amostra: Path) -> None:
    resultado = parser.linhas(caminho_amostra)
    assert isinstance(resultado, Iterator)


def test_amostra_e_lida_inteira(caminho_amostra: Path) -> None:
    lidas = list(parser.linhas(caminho_amostra))
    assert len(lidas) == 254  # composição da amostra (README, "Dados de teste")
    for campos in lidas:
        assert len(campos) == 30
        assert all(isinstance(c, str) for c in campos)
        assert all("\x00" not in c for c in campos)


def test_amostra_nao_tem_rejeicoes(caminho_amostra: Path) -> None:
    resultado = list(documentos(caminho_amostra))
    assert len(resultado) == 254
    assert sum(1 for d in resultado if d is None) == 0


def test_amostra_gera_ids_unicos_iguais_a_concatenacao(caminho_amostra: Path) -> None:
    ids = []
    for campos in parser.linhas(caminho_amostra):
        doc = parser.para_documento(campos)
        assert doc is not None
        assert type(doc["_id"]) is str
        assert len(doc["_id"]) == 14
        assert doc["_id"] == "".join(c.strip() for c in campos[:3])
        assert doc["cnpj_basico"] == campos[0].strip()
        ids.append(doc["_id"])
    assert len(set(ids)) == 254
    assert any(i.startswith("0") for i in ids)  # zeros à esquerda presentes


def test_amostra_tem_a_composicao_esperada(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    docs = list(docs_amostra.values())
    assert Counter(d["matriz_filial"] for d in docs).keys() == {1, 2}
    assert {d["situacao"]["codigo"] for d in docs} == {"01", "02", "03", "04", "08"}
    assert sum(1 for d in docs if d["endereco"].get("uf") == "EX") == 8
    assert sum(1 for d in docs if "situacao_especial" in d) == 1
    assert any(len(d.get("cnaes_secundarios", [])) > 1 for d in docs)


def test_documentos_da_amostra_respeitam_as_regras_de_transformacao(
    docs_amostra: dict[str, dict[str, Any]],
) -> None:
    padrao_data = re.compile(r"\d{4}-\d{2}-\d{2}")
    for doc in docs_amostra.values():
        for sub in ("situacao", "endereco", "contato", "situacao_especial"):
            if sub in doc:
                assert isinstance(doc[sub], dict)
                assert doc[sub], f"subdocumento vazio gravado: {sub}"
        if "cnaes_secundarios" in doc:
            assert doc["cnaes_secundarios"], "lista vazia gravada"
        for valor in valores_folha(doc):
            assert valor is not None
            if isinstance(valor, str):
                assert valor != ""
                assert valor == valor.strip()
        for caminho in CAMINHO_DATA.values():
            if presente(doc, caminho):
                assert padrao_data.fullmatch(obter(doc, caminho))
        email = doc.get("contato", {}).get("email")
        if email is not None:
            assert email == email.lower()


def test_linhas_le_em_streaming(tmp_path: Path) -> None:
    """``linhas`` entrega a primeira linha antes de ler o arquivo inteiro.

    O zip é gravado sem compressão e o conteúdo da última linha é adulterado
    depois de gravado: o CRC só é conferido quando a leitura chega ao fim do
    arquivo. Uma implementação que lê tudo antes de entregar a primeira linha
    falha já no primeiro ``next``.
    """
    total = 20_000
    conteudo = para_csv(
        linha(cnpj_basico=f"{i:08d}", nome_fantasia=f"LINHA {i}") for i in range(total)
    )
    caminho = escrever_zip(tmp_path / "grande.zip", conteudo, zipfile.ZIP_STORED)

    bruto = bytearray(caminho.read_bytes())
    posicao = bruto.rfind(f"LINHA {total - 1}".encode())
    assert posicao > 0
    bruto[posicao] = ord("X")
    caminho.write_bytes(bytes(bruto))

    # Premissa do teste: ler o membro inteiro detecta a adulteração.
    with zipfile.ZipFile(caminho) as zf, pytest.raises(zipfile.BadZipFile):
        zf.read(NOME_MEMBRO)

    iterador = iter(parser.linhas(caminho))
    primeira = next(iterador)
    assert list(primeira[:3]) == ["00000000", "01DE", "35"]
    assert primeira[4] == "LINHA 0"
