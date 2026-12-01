"""Modelos y DTOs del encaje.

Reúne el DTO de un encaje con su puntuación y su motivo, el estado de una
tarea de fondo con su progreso y sus ofertas fallidas, el pendiente de
embedding o de encaje, la respuesta del listado de pendientes, el resultado
interno de una puntuación, la clave de caché de cinco campos y el modelo de
error común con ``codigo``, ``mensaje`` y ``detalles``.

Sin ORM ni modelos Pydantic: dataclasses con ``dataclasses.asdict`` para armar
las respuestas. Los estados, los tipos y los códigos de error se declaran como
constantes para que endpoints, tareas y contrato usen los mismos literales.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Estados de tarea y de pendiente, y tipos de tarea
# ---------------------------------------------------------------------------

ESTADO_TAREA_EN_CURSO = "en_curso"
ESTADO_TAREA_INTERRUMPIDA = "interrumpida"
ESTADO_TAREA_COMPLETADA = "completada"
ESTADO_TAREA_CANCELADA = "cancelada"
ESTADO_TAREA_FALLIDA = "fallida"

#: Estados válidos de una tarea de fondo (REQ-013).
ESTADOS_TAREA = (
    ESTADO_TAREA_EN_CURSO,
    ESTADO_TAREA_INTERRUMPIDA,
    ESTADO_TAREA_COMPLETADA,
    ESTADO_TAREA_CANCELADA,
    ESTADO_TAREA_FALLIDA,
)

TIPO_TAREA_EMBEDDINGS = "embeddings"
TIPO_TAREA_RECALC = "recalc"

#: Tipos válidos de una tarea de fondo (REQ-013).
TIPOS_TAREA = (TIPO_TAREA_EMBEDDINGS, TIPO_TAREA_RECALC)

ESTADO_PENDIENTE_SIN_EMBEDDING = "sin_embedding"
ESTADO_PENDIENTE_SIN_ENCAJE = "sin_encaje"
ESTADO_PENDIENTE_AMBOS = "ambos"

#: Estados válidos de un pendiente de embedding o de encaje (REQ-014).
ESTADOS_PENDIENTE = (
    ESTADO_PENDIENTE_SIN_EMBEDDING,
    ESTADO_PENDIENTE_SIN_ENCAJE,
    ESTADO_PENDIENTE_AMBOS,
)

# ---------------------------------------------------------------------------
# Códigos del modelo de error común
# ---------------------------------------------------------------------------

SERVICIO_NO_DISPONIBLE = "SERVICIO_NO_DISPONIBLE"
OLLAMA_NO_DISPONIBLE = "OLLAMA_NO_DISPONIBLE"
MOTOR_OCUPADO = "MOTOR_OCUPADO"
RESPUESTA_MODELO_INVALIDA = "RESPUESTA_MODELO_INVALIDA"
PARAMETRO_INVALIDO = "PARAMETRO_INVALIDO"
OFERTA_NO_ENCONTRADA = "OFERTA_NO_ENCONTRADA"
ENCAJE_NO_ENCONTRADO = "ENCAJE_NO_ENCONTRADO"
TAREA_NO_ENCONTRADA = "TAREA_NO_ENCONTRADA"
ERROR_ALMACENAMIENTO = "ERROR_ALMACENAMIENTO"

#: Códigos de error que usan los endpoints del encaje.
CODIGOS_ERROR = (
    SERVICIO_NO_DISPONIBLE,
    OLLAMA_NO_DISPONIBLE,
    MOTOR_OCUPADO,
    RESPUESTA_MODELO_INVALIDA,
    PARAMETRO_INVALIDO,
    OFERTA_NO_ENCONTRADA,
    ENCAJE_NO_ENCONTRADO,
    TAREA_NO_ENCONTRADA,
    ERROR_ALMACENAMIENTO,
)


# ---------------------------------------------------------------------------
# Validaciones comunes
# ---------------------------------------------------------------------------

def _validar_puntuacion(puntuacion: int | None) -> None:
    """Valida que la puntuación sea un entero de 0 a 10 o ``None``.

    Rechaza los valores fraccionados, los booleanos (que en Python son
    enteros) y los enteros fuera del rango 0–10 (SUP-007).
    """
    if puntuacion is None:
        return
    if isinstance(puntuacion, bool) or not isinstance(puntuacion, int):
        raise ValueError(
            "La puntuación debe ser un entero entre 0 y 10, o None."
        )
    if not 0 <= puntuacion <= 10:
        raise ValueError("La puntuación debe estar entre 0 y 10.")


def _validar_motivo(motivo: str) -> None:
    """Valida que el motivo sea texto no vacío (REQ-006, DEC-011)."""
    if not isinstance(motivo, str) or not motivo.strip():
        raise ValueError("El motivo es obligatorio y no puede estar vacío.")


def _validar_texto_hash(texto_hash: str) -> None:
    """Valida que el hash del texto esté presente (DEC-003)."""
    if not isinstance(texto_hash, str) or not texto_hash.strip():
        raise ValueError("El texto_hash es obligatorio y no puede estar vacío.")


# ---------------------------------------------------------------------------
# DTOs de respuesta
# ---------------------------------------------------------------------------

@dataclass
class FalloOferta:
    """Oferta que no se pudo procesar en una tarea de fondo.

    Atributos:
        comunidad: Comunidad de la oferta.
        codigo: Código de la oferta.
        error: Código del error que impidió procesarla.
    """

    comunidad: str = ""
    codigo: str = ""
    error: str = ""


@dataclass
class Encaje:
    """Encaje de una oferta contra una versión del perfil.

    Atributos:
        comunidad: Comunidad de la oferta.
        codigo: Código de la oferta.
        perfil_activo: Versión activa del perfil en el momento de la respuesta.
        version_perfil: Versión del perfil contra la que se puntuó.
        modelo: Modelo de puntuación usado.
        version_prompt: Versión del prompt usada.
        evaluable: ``False`` solo si la oferta carece de texto evaluable.
        puntuacion: Entero de 0 a 10, o ``None`` sin perfil o sin evaluación.
        motivo: Motivo del encaje o texto informativo; nunca nulo ni vacío.
        creado_en: Marca temporal ISO 8601 UTC del cálculo.
    """

    comunidad: str
    codigo: str
    perfil_activo: int
    version_perfil: int
    modelo: str
    version_prompt: int
    evaluable: bool
    puntuacion: int | None
    motivo: str
    creado_en: str

    def __post_init__(self) -> None:
        _validar_puntuacion(self.puntuacion)
        _validar_motivo(self.motivo)


@dataclass
class EstadoTarea:
    """Estado y progreso de una tarea de fondo del encaje.

    Atributos:
        id: Identificador único de la ejecución.
        tipo: ``embeddings`` o ``recalc``.
        estado: Uno de los cinco estados de tarea válidos.
        total: Total de ofertas a procesar.
        procesadas: Ofertas ya procesadas.
        exitos: Ofertas procesadas con éxito.
        fallos: Ofertas con error.
        ofertas_fallidas: Fallos concretos de la tarea.
        creado_en: Marca temporal ISO 8601 UTC de creación.
        finalizada_en: Marca temporal de finalización, o ``None``.
    """

    id: str
    tipo: str
    estado: str
    total: int = 0
    procesadas: int = 0
    exitos: int = 0
    fallos: int = 0
    ofertas_fallidas: list[FalloOferta] = field(default_factory=list)
    creado_en: str = ""
    finalizada_en: str | None = None

    def __post_init__(self) -> None:
        if self.tipo not in TIPOS_TAREA:
            raise ValueError(f"Tipo de tarea no válido: '{self.tipo}'.")
        if self.estado not in ESTADOS_TAREA:
            raise ValueError(f"Estado de tarea no válido: '{self.estado}'.")


@dataclass
class Pendiente:
    """Oferta pendiente de embedding, de encaje o de ambos.

    Atributos:
        comunidad: Comunidad de la oferta.
        codigo: Código de la oferta.
        estado: ``sin_embedding``, ``sin_encaje`` o ``ambos``.
        tiene_texto: Indica si la oferta conserva texto evaluable.
    """

    comunidad: str = ""
    codigo: str = ""
    estado: str = ESTADO_PENDIENTE_SIN_EMBEDDING
    tiene_texto: bool = True

    def __post_init__(self) -> None:
        if self.estado not in ESTADOS_PENDIENTE:
            raise ValueError(f"Estado de pendiente no válido: '{self.estado}'.")


@dataclass
class RespuestaPendientes:
    """Respuesta de ``GET /encaje/pendientes``.

    Atributos:
        perfil_activo: Versión activa del perfil, o ``0`` si no hay perfil.
        pendientes: Ofertas con texto pendientes de embedding o de encaje.
    """

    perfil_activo: int = 0
    pendientes: list[Pendiente] = field(default_factory=list)


@dataclass
class ErrorComun:
    """Modelo de error común de los endpoints del encaje.

    Atributos:
        codigo: Identificador corto del error (constantes de este módulo).
        mensaje: Descripción legible del error.
        detalles: Información adicional según el error, o ``None``.
    """

    codigo: str = ""
    mensaje: str = ""
    detalles: Any | None = None


# ---------------------------------------------------------------------------
# Resultado interno y clave de caché
# ---------------------------------------------------------------------------

@dataclass
class ResultadoEncaje:
    """Resultado interno de puntuar una oferta o de declararla no evaluable.

    Distingue una oferta no evaluable (``evaluable`` falso y ``puntuacion``
    nula) de una oferta puntuada e incorpora el ``texto_hash`` con el que se
    calculó, para invalidar la caché cuando cambie el texto (DEC-003).

    Atributos:
        evaluable: Indica si la oferta tiene texto evaluable.
        puntuacion: Entero de 0 a 10, o ``None``.
        motivo: Motivo del encaje o texto informativo; nunca nulo ni vacío.
        texto_hash: Hash del texto con el que se calculó, también si está vacío.
    """

    evaluable: bool
    puntuacion: int | None
    motivo: str
    texto_hash: str

    def __post_init__(self) -> None:
        _validar_puntuacion(self.puntuacion)
        _validar_motivo(self.motivo)
        _validar_texto_hash(self.texto_hash)
        if not self.evaluable and self.puntuacion is not None:
            raise ValueError(
                "Una oferta no evaluable no puede tener puntuación."
            )


@dataclass(frozen=True)
class ClaveCache:
    """Clave de caché de un encaje, con sus cinco campos.

    Al ser congelada es inmutable y hashable: dos claves con el mismo
    contenido son iguales y pueden usarse en un conjunto o como clave de
    diccionario (SUP-010, DEC-003).

    Atributos:
        comunidad: Comunidad de la oferta.
        codigo: Código de la oferta.
        version_perfil: Versión del perfil contra la que se puntuó.
        modelo_encaje: Nombre del modelo de puntuación.
        version_prompt: Versión del prompt usada.
    """

    comunidad: str
    codigo: str
    version_perfil: int
    modelo_encaje: str
    version_prompt: int
