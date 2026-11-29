"""Modelos y DTOs del perfil de búsqueda.

El contenido del perfil con sus seis listas de texto y el texto libre
``criterios``, el DTO de versión, la entrada del historial, las respuestas de
las operaciones de consulta, guardado, rollback y validación previa, y el
modelo de error común con ``codigo``, ``mensaje`` y ``detalles``.

Sin ORM ni modelos Pydantic: dataclasses con ``dataclasses.asdict`` para armar
las respuestas. El contenido se serializa a JSON con ``ensure_ascii=False`` y,
al leer, las claves ausentes se tratan como lista vacía (campos de lista) o
cadena vacía (``criterios``), de modo que futuros campos no rompan las
versiones antiguas (DEC-002).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

# Códigos del modelo de error común del diseño.
VALIDACION_ERROR = "VALIDACION_ERROR"
PARAMETRO_INVALIDO = "PARAMETRO_INVALIDO"
PERFIL_NO_ENCONTRADO = "PERFIL_NO_ENCONTRADO"
CONFLICTO_VERSION = "CONFLICTO_VERSION"
ERROR_ALMACENAMIENTO = "ERROR_ALMACENAMIENTO"
SERVICIO_NO_DISPONIBLE = "SERVICIO_NO_DISPONIBLE"

# Campos estructurados del perfil: seis listas de texto (SUP-D).
CAMPOS_LISTA = (
    "sectores",
    "municipios",
    "provincias",
    "contrato",
    "jornada",
    "palabras_clave",
)


@dataclass
class ContenidoPerfil:
    """Contenido completo de una versión del perfil.

    Atributos:
        sectores: Sectores profesionales de interés.
        municipios: Municipios de interés.
        provincias: Provincias de interés (admite varias, REQ-006).
        contrato: Tipos de contrato de interés.
        jornada: Tipos de jornada de interés.
        palabras_clave: Palabras clave adicionales (REQ-007).
        criterios: Criterios de interés en lenguaje natural (REQ-005).
    """

    sectores: list[str] = field(default_factory=list)
    municipios: list[str] = field(default_factory=list)
    provincias: list[str] = field(default_factory=list)
    contrato: list[str] = field(default_factory=list)
    jornada: list[str] = field(default_factory=list)
    palabras_clave: list[str] = field(default_factory=list)
    criterios: str = ""


@dataclass
class ErrorValidacionCampo:
    """Error de validación de un campo de contenido del perfil.

    Atributos:
        campo: Nombre del campo que incumple la regla.
        mensaje: Descripción legible del error.
    """

    campo: str = ""
    mensaje: str = ""


@dataclass
class PerfilVersion:
    """Versión concreta del perfil con su contenido completo.

    Atributos:
        version: Número de versión, monótono creciente.
        creado_en: Marca temporal de creación (ISO 8601 UTC).
        perfil: Contenido de la versión.
    """

    version: int = 0
    creado_en: str = ""
    perfil: ContenidoPerfil = field(default_factory=ContenidoPerfil)


@dataclass
class EntradaHistorial:
    """Entrada del historial: solo metadatos de la versión, sin contenido.

    Atributos:
        version: Número de versión.
        creado_en: Marca temporal de creación (ISO 8601 UTC).
        activa: Indica si es la versión activa.
    """

    version: int = 0
    creado_en: str = ""
    activa: bool = False


@dataclass
class RespuestaActivo:
    """Respuesta de la consulta del perfil activo.

    Atributos:
        version_activa: Número de la versión activa (0 si no hay perfil).
        perfil: Contenido de la versión activa, o ``None`` si no hay perfil.
    """

    version_activa: int = 0
    perfil: ContenidoPerfil | None = None


@dataclass
class RespuestaVersiones:
    """Respuesta del historial completo de versiones.

    Atributos:
        version_activa: Número de la versión activa (0 si no hay perfil).
        versiones: Entradas del historial en orden ascendente.
    """

    version_activa: int = 0
    versiones: list[EntradaHistorial] = field(default_factory=list)


@dataclass
class RespuestaGuardado:
    """Respuesta de un guardado o de un rollback: versión activa y contenido.

    Atributos:
        version_activa: Número de la versión recién activada.
        perfil: Contenido de la versión activa.
    """

    version_activa: int = 0
    perfil: ContenidoPerfil = field(default_factory=ContenidoPerfil)


@dataclass
class RespuestaValidacion:
    """Resultado de la validación previa de un borrador.

    Es el resultado normal de la operación, no el modelo de error común
    (DEC-011).

    Atributos:
        valido: Indica si el borrador cumple todas las reglas.
        errores: Errores de validación, con el campo y el mensaje de cada uno.
    """

    valido: bool = True
    errores: list[ErrorValidacionCampo] = field(default_factory=list)


@dataclass
class ErrorComun:
    """Modelo de error común de los endpoints del perfil.

    Atributos:
        codigo: Identificador corto del error (constantes de este módulo).
        mensaje: Descripción legible del error.
        detalles: Información adicional según el error, o ``None``.
    """

    codigo: str = ""
    mensaje: str = ""
    detalles: Any | None = None


# ---------------------------------------------------------------------------
# Serialización del contenido
# ---------------------------------------------------------------------------

def contenido_a_json(contenido: ContenidoPerfil) -> str:
    """Serializa el contenido del perfil a JSON en UTF-8 sin escapes.

    Usa ``ensure_ascii=False`` para conservar tildes, eñes y caracteres
    Unicode tal cual (DEC-002, NFR-004).

    Args:
        contenido: Contenido del perfil a serializar.

    Returns:
        El objeto JSON con las seis listas y ``criterios``.
    """
    return json.dumps(asdict(contenido), ensure_ascii=False)


def contenido_desde_json(texto: str) -> ContenidoPerfil:
    """Reconstruye el contenido del perfil desde el JSON almacenado.

    Las claves ausentes se leen como lista vacía (campos de lista) o cadena
    vacía (``criterios``), de modo que futuros campos no rompan las versiones
    antiguas (DEC-002).

    Args:
        texto: Contenido JSON de la columna ``perfil_version.contenido``.

    Returns:
        El contenido del perfil.

    Lanza:
        ValueError: si el JSON no es un objeto o un campo tiene un tipo
            incorrecto.
    """
    datos = json.loads(texto)
    if not isinstance(datos, dict):
        raise ValueError("El contenido del perfil debe ser un objeto JSON.")

    listas: dict[str, list[str]] = {}
    for campo in CAMPOS_LISTA:
        valor = datos.get(campo, [])
        if not isinstance(valor, list):
            raise ValueError(f"El campo '{campo}' del perfil debe ser una lista.")
        listas[campo] = list(valor)

    criterios = datos.get("criterios", "")
    if not isinstance(criterios, str):
        raise ValueError("El campo 'criterios' del perfil debe ser texto.")

    return ContenidoPerfil(criterios=criterios, **listas)
