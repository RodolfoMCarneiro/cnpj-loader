"""Leitura dos zips de Estabelecimentos e conversão de linha em documento.

Layout, regras de transformação e documento resultante: docs/arquitetura.md, seção 3.
"""

import csv
import datetime
import io
import zipfile
from collections.abc import Iterator, Sequence
from os import PathLike
from typing import Any

NUM_COLUNAS = 30
TAMANHOS_CNPJ = (8, 4, 2)  # cnpj_basico, cnpj_ordem, cnpj_dv


def linhas(caminho_zip: str | PathLike[str]) -> Iterator[list[str]]:
    """Campos de cada linha do CSV do zip, em streaming e sem bytes NUL.

    O zip deve ter exatamente um membro (um CSV por zip, docs/arquitetura.md
    seção 3). Nada é descompactado para o disco nem carregado inteiro em memória.
    """
    with zipfile.ZipFile(caminho_zip) as zf:
        membros = zf.namelist()
        if len(membros) != 1:
            raise ValueError(
                f"esperado exatamente um arquivo no zip {caminho_zip}, "
                f"encontrados {len(membros)}"
            )
        with zf.open(membros[0]) as bruto:
            texto = io.TextIOWrapper(bruto, encoding="latin-1", newline="")
            limpo = (linha.replace("\x00", "") for linha in texto)
            yield from csv.reader(limpo, delimiter=";", quotechar='"')


def _data(valor: str) -> str | None:
    """``AAAAMMDD`` → ``AAAA-MM-DD``; zerada, vazia ou inválida → ``None``."""
    if len(valor) != 8 or not (valor.isascii() and valor.isdigit()):
        return None
    try:
        data = datetime.date(int(valor[:4]), int(valor[4:6]), int(valor[6:]))
    except ValueError:
        return None
    return data.isoformat()


def _sem_vazios(campos: dict[str, Any]) -> dict[str, Any]:
    """Remove campos vazios (``""``, ``None``, lista ou subdocumento vazio)."""
    return {k: v for k, v in campos.items() if v not in ("", None, [], {})}


def para_documento(campos: Sequence[str]) -> dict[str, Any] | None:
    """Converte os 30 campos de uma linha no documento (docs/arquitetura.md, seção 3).

    Devolve ``None`` (linha rejeitada) se a linha não tem 30 colunas, se
    ``identificador_matriz_filial`` não é inteiro ou se ``cnpj_basico``,
    ``cnpj_ordem`` ou ``cnpj_dv`` (após ``strip()``) não têm 8, 4 e 2
    caracteres. O CNPJ é sempre string e não é validado como numérico.
    """
    if len(campos) != NUM_COLUNAS:
        return None
    (
        cnpj_basico,
        cnpj_ordem,
        cnpj_dv,
        matriz_filial,
        nome_fantasia,
        situacao_cadastral,
        data_situacao_cadastral,
        motivo_situacao_cadastral,
        nome_cidade_exterior,
        pais,
        data_inicio_atividade,
        cnae_fiscal_principal,
        cnae_fiscal_secundaria,
        tipo_logradouro,
        logradouro,
        numero,
        complemento,
        bairro,
        cep,
        uf,
        municipio,
        ddd_1,
        telefone_1,
        ddd_2,
        telefone_2,
        ddd_fax,
        fax,
        correio_eletronico,
        situacao_especial,
        data_situacao_especial,
    ) = (c.strip() for c in campos)

    if (len(cnpj_basico), len(cnpj_ordem), len(cnpj_dv)) != TAMANHOS_CNPJ:
        return None
    cnpj = cnpj_basico + cnpj_ordem + cnpj_dv
    if not (matriz_filial.isascii() and matriz_filial.isdigit()):
        return None

    cnaes_secundarios = [c.strip() for c in cnae_fiscal_secundaria.split(",")]

    return _sem_vazios(
        {
            "_id": cnpj,
            "cnpj_basico": cnpj_basico,
            "matriz_filial": int(matriz_filial),
            "nome_fantasia": nome_fantasia,
            "situacao": _sem_vazios(
                {
                    "codigo": situacao_cadastral,
                    "data": _data(data_situacao_cadastral),
                    "motivo": motivo_situacao_cadastral,
                }
            ),
            "situacao_especial": _sem_vazios(
                {
                    "descricao": situacao_especial,
                    "data": _data(data_situacao_especial),
                }
            ),
            "data_inicio_atividade": _data(data_inicio_atividade),
            "cnae_principal": cnae_fiscal_principal,
            "cnaes_secundarios": [c for c in cnaes_secundarios if c],
            "endereco": _sem_vazios(
                {
                    "tipo_logradouro": tipo_logradouro,
                    "logradouro": logradouro,
                    "numero": numero,
                    "complemento": complemento,
                    "bairro": bairro,
                    "cep": cep,
                    "uf": uf,
                    "municipio": municipio,
                    "cidade_exterior": nome_cidade_exterior,
                    "pais": pais,
                }
            ),
            "contato": _sem_vazios(
                {
                    "ddd_1": ddd_1,
                    "telefone_1": telefone_1,
                    "ddd_2": ddd_2,
                    "telefone_2": telefone_2,
                    "ddd_fax": ddd_fax,
                    "fax": fax,
                    "email": correio_eletronico.lower(),
                }
            ),
        }
    )
