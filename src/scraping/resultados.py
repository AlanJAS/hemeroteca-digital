"""Classificação conservadora das respostas da HDB."""
import re
from enum import Enum, auto


class ResultadoBusca(Enum):
    PASTA_INEXISTENTE = auto()
    VAZIO = auto()
    INDEFINIDO = auto()


def classificar_texto(texto):
    normalizado = " ".join(texto.casefold().split())
    if "folder not found" in normalizado:
        return ResultadoBusca.PASTA_INEXISTENTE
    if re.search(
        r"nenhum(?:a)?\s+(?:registro|resultado|documento|acervo)\s+(?:encontrad[oa]|localizad[oa])"
        r"|n[aã]o\s+(?:foram\s+)?encontrad[oa]s?\s+(?:registros|resultados|documentos|acervos)"
        r"|no records to display", normalizado
    ):
        return ResultadoBusca.VAZIO
    return ResultadoBusca.INDEFINIDO
