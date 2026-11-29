"""Normalizador de las listas de texto del perfil.

Recorta cada entrada, descarta las vacías o de solo espacios y deduplica
generando una clave de comparación con ``NFD``, eliminación de los caracteres de
categoría ``Mn`` y ``casefold``, conservando la primera forma escrita de cada
grupo. No aplica límites de longitud ni de número de elementos.
"""

from __future__ import annotations

import unicodedata
from dataclasses import replace

from source.api.perfil.models import CAMPOS_LISTA, ContenidoPerfil


def clave_normalizada(texto: str) -> str:
    """Genera la clave de comparación de una entrada del perfil.

    Aplica ``NFD``, elimina los caracteres de categoría ``Mn`` (diacríticos) y
    pasa el resultado a ``casefold``. Dos entradas que solo difieren en
    mayúsculas o tildes comparten clave (DEC-007).

    Args:
        texto: Texto escrito por el usuario.

    Returns:
        La clave de comparación; vacía si el texto no tiene caracteres
        significativos.
    """
    descompuesto = unicodedata.normalize("NFD", texto)
    sin_diacriticos = "".join(
        caracter
        for caracter in descompuesto
        if unicodedata.category(caracter) != "Mn"
    )
    return sin_diacriticos.casefold()


def _normalizar_lista(entradas: list[str]) -> list[str]:
    """Recorta, descarta los vacíos y deduplica una lista de texto.

    Conserva la primera forma escrita de cada grupo de duplicados (DEC-007).

    Args:
        entradas: Entradas escritas por el usuario.

    Returns:
        Las entradas recortadas y sin duplicados, en el orden de entrada.
    """
    vistos: set[str] = set()
    resultado: list[str] = []
    for entrada in entradas:
        recortada = entrada.strip()
        if not recortada:
            continue
        clave = clave_normalizada(recortada)
        if clave in vistos:
            continue
        vistos.add(clave)
        resultado.append(recortada)
    return resultado


def normalizar_contenido(contenido: ContenidoPerfil) -> ContenidoPerfil:
    """Normaliza las seis listas de texto del contenido del perfil.

    Recorta cada entrada, descarta las vacías o de solo espacios y deduplica
    sin distinguir mayúsculas ni tildes, conservando la primera forma escrita
    (SUP-H, DEC-007). ``criterios`` no se modifica aquí: solo se recorta si el
    validador lo exige. Es idempotente y no aplica límites de longitud ni de
    número de elementos (eso corresponde al validador, REQ-019).

    Args:
        contenido: Contenido del perfil tal como llega del cliente.

    Returns:
        Un contenido nuevo con las listas normalizadas.
    """
    listas = {
        campo: _normalizar_lista(getattr(contenido, campo))
        for campo in CAMPOS_LISTA
    }
    return replace(contenido, **listas)
