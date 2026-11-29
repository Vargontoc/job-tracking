"""Validador del perfil de búsqueda.

Comprueba el contenido mínimo, la longitud de cada entrada, el número máximo de
elementos por lista, la longitud de ``criterios``, los caracteres de control no
permitidos y el tamaño total del payload, acumulando todos los errores con su
campo (ALT-004). También detecta que un contenido normalizado es idéntico al de
la versión activa, para informar de «sin cambios» (REQ-015, DEC-006).

Los límites se reciben de :class:`ConfigPerfil` y no se fijan en el código
(NFR-005). El tamaño del payload se comprueba sobre el cuerpo en bruto, antes de
parsear y procesar los campos (REQ-027, ALT-003).
"""

from __future__ import annotations

import unicodedata

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.models import (
    CAMPOS_LISTA,
    ContenidoPerfil,
    ErrorValidacionCampo,
    RespuestaValidacion,
)
from source.api.perfil.normalizer import clave_normalizada

# El contenido mínimo no se imputa a un campo concreto: se identifica con el
# propio perfil.
CAMPO_CONTENIDO_MINIMO = "perfil"

# En ``criterios`` se admiten el tabulador y los saltos de línea propios de un
# texto libre; en las listas no se admite ningún carácter de control.
_CONTROL_PERMITIDO_CRITERIOS = frozenset("\t\n\r")

# Mismo DTO que la respuesta de ``POST /perfil/validar`` (DEC-011).
ResultadoValidacion = RespuestaValidacion


def _tiene_caracter_control(
    texto: str, permitidos: frozenset[str] = frozenset()
) -> bool:
    """Indica si el texto contiene un carácter de control no permitido.

    Se consideran caracteres de control los de categoría Unicode ``Cc``.

    Args:
        texto: Texto a revisar.
        permitidos: Caracteres de control admitidos en el texto.

    Returns:
        ``True`` si hay al menos un carácter de control no permitido.
    """
    return any(
        unicodedata.category(caracter) == "Cc" and caracter not in permitidos
        for caracter in texto
    )


def _tiene_contenido(contenido: ContenidoPerfil) -> bool:
    """Indica si el contenido tiene al menos un valor no vacío (REQ-017).

    Args:
        contenido: Contenido del perfil.

    Returns:
        ``True`` si alguna lista tiene una entrada con texto o si ``criterios``
        no está vacío.
    """
    if contenido.criterios.strip():
        return True
    return any(
        entrada.strip()
        for campo in CAMPOS_LISTA
        for entrada in getattr(contenido, campo)
    )


def validar(
    contenido_normalizado: ContenidoPerfil, limites: ConfigPerfil
) -> ResultadoValidacion:
    """Valida el contenido del perfil y acumula todos los errores.

    Comprueba el contenido mínimo (REQ-017, SUP-F), la longitud máxima de cada
    entrada, el número máximo de elementos por lista, la longitud máxima de
    ``criterios`` y la ausencia de caracteres de control no permitidos
    (REQ-019). Cada regla produce como mucho un error por campo, de modo que no
    se oculta ninguna regla incumplida (ALT-004). Los límites se toman de la
    configuración, nunca de constantes del código (NFR-005).

    Args:
        contenido_normalizado: Contenido con las listas ya normalizadas
            (TASK-006).
        limites: Configuración del perfil con los límites de validación.

    Returns:
        El resultado de validez y la lista de errores, cada uno con su campo y
        su mensaje.
    """
    errores: list[ErrorValidacionCampo] = []

    if not _tiene_contenido(contenido_normalizado):
        errores.append(
            ErrorValidacionCampo(
                campo=CAMPO_CONTENIDO_MINIMO,
                mensaje=(
                    "El perfil no puede estar vacío: indica al menos un campo "
                    "estructurado o un criterio."
                ),
            )
        )

    for campo in CAMPOS_LISTA:
        entradas = getattr(contenido_normalizado, campo)
        if len(entradas) > limites.maximo_elementos_por_lista:
            errores.append(
                ErrorValidacionCampo(
                    campo=campo,
                    mensaje=(
                        "Supera el máximo de "
                        f"{limites.maximo_elementos_por_lista} elementos por "
                        "lista."
                    ),
                )
            )
        if any(
            len(entrada) > limites.longitud_maxima_elemento
            for entrada in entradas
        ):
            errores.append(
                ErrorValidacionCampo(
                    campo=campo,
                    mensaje=(
                        "Una entrada supera la longitud máxima de "
                        f"{limites.longitud_maxima_elemento} caracteres."
                    ),
                )
            )
        if any(_tiene_caracter_control(entrada) for entrada in entradas):
            errores.append(
                ErrorValidacionCampo(
                    campo=campo,
                    mensaje="Contiene caracteres de control no permitidos.",
                )
            )

    criterios = contenido_normalizado.criterios
    if len(criterios) > limites.longitud_maxima_criterios:
        errores.append(
            ErrorValidacionCampo(
                campo="criterios",
                mensaje=(
                    "Supera la longitud máxima de "
                    f"{limites.longitud_maxima_criterios} caracteres."
                ),
            )
        )
    if _tiene_caracter_control(criterios, _CONTROL_PERMITIDO_CRITERIOS):
        errores.append(
            ErrorValidacionCampo(
                campo="criterios",
                mensaje="Contiene caracteres de control no permitidos.",
            )
        )

    return ResultadoValidacion(valido=not errores, errores=errores)


def comprobar_tamano_payload(tamano_bytes: int, limite: int) -> bool:
    """Indica si el cuerpo en bruto cabe en el límite configurado.

    Se aplica sobre el tamaño del cuerpo antes de parsear, de modo que un
    payload que supera el límite se rechaza sin analizar los campos
    (REQ-027, ALT-003, NFR-005).

    Args:
        tamano_bytes: Tamaño del cuerpo de la petición en bytes.
        limite: Tamaño máximo permitido en bytes.

    Returns:
        ``True`` si el tamaño está dentro del límite.
    """
    return 0 <= tamano_bytes <= limite


def _claves(entradas: list[str]) -> list[str]:
    """Genera la clave normalizada de cada entrada, sin recortar el orden."""
    return [clave_normalizada(entrada.strip()) for entrada in entradas]


def sin_cambios(
    contenido_normalizado: ContenidoPerfil,
    contenido_activo: ContenidoPerfil,
) -> bool:
    """Indica si el contenido coincide con el de la versión activa.

    Compara cada lista y ``criterios`` con la clave del normalizador
    (:func:`clave_normalizada`), de modo que las diferencias que solo afectan a
    mayúsculas o tildes no cuentan como cambios (REQ-015, SUP-H, DEC-007). Solo
    informa: el endpoint de guardado es quien traduce el resultado a 409
    (ALT-005).

    Args:
        contenido_normalizado: Contenido a guardar, ya normalizado.
        contenido_activo: Contenido de la versión activa.

    Returns:
        ``True`` si no hay ningún cambio real respecto a la versión activa.
    """
    for campo in CAMPOS_LISTA:
        if _claves(getattr(contenido_normalizado, campo)) != _claves(
            getattr(contenido_activo, campo)
        ):
            return False
    return clave_normalizada(
        contenido_normalizado.criterios.strip()
    ) == clave_normalizada(contenido_activo.criterios.strip())
