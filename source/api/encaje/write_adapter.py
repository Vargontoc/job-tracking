"""Adaptador de escritura acotada del embedding.

Actualiza en el fichero compartido de ofertas únicamente las columnas
``embedding``, ``embedding_model_name``, ``embedding_model_version``,
``embedding_dim`` y ``fecha_ultima_actualizacion``, con una sentencia filtrada
por la clave natural de la oferta. La serialización ``float32`` del vector se
resuelve de forma local y explícita en este módulo, sin depender del
repositorio de ``api-persistencia``.

La escritura va en una transacción: si falla se deshace y no queda ningún
embedding a medias. Si la oferta no existe no se inserta ninguna fila nueva; se
comunica un fallo controlado (DEC-002, DEC-016, ALT-014).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from source.api.encaje.connection import (
    BUSY_TIMEOUT_POR_DEFECTO_MS,
    MOTIVO_APERTURA,
    MOTIVO_ESCRITURA,
    MOTIVO_INEXISTENTE,
    MOTIVO_NO_VALIDO,
    MOTIVO_OCUPADO,
    MOTIVO_SOLO_LECTURA,
    ErrorAlmacenamiento,
    abrir_conexion_escritura_embedding,
    transaccion_escritura,
)

# ---------------------------------------------------------------------------
# Motivos y error controlado
# ---------------------------------------------------------------------------

#: Motivo: la clave natural no existe y no se inserta ninguna oferta.
MOTIVO_OFERTA_INEXISTENTE = "oferta_inexistente"
#: Motivo: la dimensión indicada no coincide con la longitud del vector.
MOTIVO_DIMENSION_INVALIDA = "dimension_invalida"

#: Motivos de almacenamiento que se conservan al traducir el error de la
#: conexión; cualquier otro se comunica como :data:`MOTIVO_ESCRITURA`.
_MOTIVOS_ALMACENAMIENTO = (
    MOTIVO_INEXISTENTE,
    MOTIVO_NO_VALIDO,
    MOTIVO_OCUPADO,
    MOTIVO_SOLO_LECTURA,
    MOTIVO_APERTURA,
    MOTIVO_ESCRITURA,
)

_MENSAJES = {
    MOTIVO_OFERTA_INEXISTENTE: (
        "la oferta no existe; no se inserta ninguna fila nueva."
    ),
    MOTIVO_DIMENSION_INVALIDA: (
        "la dimensión indicada no coincide con la longitud del vector."
    ),
    MOTIVO_INEXISTENTE: "el fichero de ofertas no existe.",
    MOTIVO_NO_VALIDO: "el fichero de ofertas no es un SQLite válido.",
    MOTIVO_OCUPADO: "el almacenamiento está ocupado y se agotó la espera.",
    MOTIVO_SOLO_LECTURA: "el almacenamiento es de solo lectura.",
    MOTIVO_APERTURA: "no se pudo abrir el almacenamiento.",
    MOTIVO_ESCRITURA: "SQLite ha rechazado la escritura.",
}


class ErrorEscrituraEmbedding(Exception):
    """Indica un fallo controlado de la escritura del embedding.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue una
            oferta inexistente, una dimensión inconsistente y los fallos de
            almacenamiento (fichero inexistente, ocupado, no válido o una
            escritura rechazada por SQLite).
        mensaje: Descripción breve y estable del fallo, sin la ruta del fichero
            ni el mensaje en bruto de SQLite.
    """

    def __init__(self, motivo: str, mensaje: str | None = None) -> None:
        self.motivo = motivo
        self.mensaje = mensaje or _MENSAJES.get(
            motivo, _MENSAJES[MOTIVO_ESCRITURA]
        )
        super().__init__(
            f"Error de escritura del embedding ({motivo}): {self.mensaje}"
        )


# ---------------------------------------------------------------------------
# Sentencia
# ---------------------------------------------------------------------------

#: Único ``UPDATE`` permitido: solo las cinco columnas del embedding y el
#: filtro por la clave natural de la oferta (DEC-002, SUP-002).
_SQL_UPDATE_EMBEDDING = """
UPDATE ofertas
SET embedding = ?,
    embedding_model_name = ?,
    embedding_model_version = ?,
    embedding_dim = ?,
    fecha_ultima_actualizacion = ?
WHERE comunidad = ? AND codigo = ?;
"""


# ---------------------------------------------------------------------------
# Serialización local
# ---------------------------------------------------------------------------

def serializar_vector(vector: Sequence[float] | np.ndarray) -> bytes:
    """Serializa un vector como bytes contiguos de ``float32``.

    Reproduce la representación que usa ``api-persistencia`` (``float32`` de
    cuatro bytes por componente) sin importar su código, conforme a DEC-002.

    Args:
        vector: Componentes del vector de embedding.

    Returns:
        Los bytes contiguos en orden little-endian.
    """
    return np.ascontiguousarray(np.asarray(vector, dtype="<f4")).tobytes()


# ---------------------------------------------------------------------------
# Adaptador
# ---------------------------------------------------------------------------

class AdaptadorEscrituraEmbedding:
    """Escribe el embedding de una oferta en ``data/job_emcan.db``.

    Cada escritura abre una conexión propia en modo escritura, ejecuta un único
    ``UPDATE`` dentro de ``BEGIN IMMEDIATE`` y la cierra al terminar. No crea el
    fichero si no existe, no inserta ofertas y no mantiene ninguna conexión
    entre llamadas (DEC-002, DEC-009, SUP-C-002).
    """

    def __init__(
        self,
        ruta_bd: str | Path,
        busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
    ) -> None:
        """Inicializa el adaptador.

        Args:
            ruta_bd: Ruta al fichero SQLite compartido de ofertas
                (``data/job_emcan.db``).
            busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).
        """
        self._ruta_bd = str(ruta_bd)
        self._busy_timeout_ms = int(busy_timeout_ms)

    def escribir_embedding(
        self,
        comunidad: str,
        codigo: str,
        vector: Sequence[float] | np.ndarray,
        modelo: str,
        digest: str,
        dimension: int,
    ) -> None:
        """Actualiza las cinco columnas del embedding de una oferta.

        El vector se serializa como ``float32`` contiguo. ``embedding_model_name``
        guarda el nombre del modelo, ``embedding_model_version`` el digest de
        ``/api/tags`` y ``embedding_dim`` la dimensión real del vector. La
        sentencia va filtrada por ``(comunidad, codigo)`` y solo toca esas cinco
        columnas, incluida ``fecha_ultima_actualizacion``.

        Args:
            comunidad: Comunidad de la clave natural de la oferta.
            codigo: Código de la clave natural de la oferta.
            vector: Componentes del vector de embedding.
            modelo: Nombre del modelo de embeddings configurado.
            digest: Digest del modelo devuelto por ``/api/tags`` (DEC-016).
            dimension: Dimensión del vector; debe coincidir con su longitud.

        Raises:
            ErrorEscrituraEmbedding: si la dimensión no coincide con la longitud
                del vector, si la oferta no existe (no se inserta ninguna fila)
                o si SQLite rechaza la escritura; en ese caso la transacción se
                deshace y la fila conserva sus valores previos (ALT-014).
        """
        datos = serializar_vector(vector)
        dimension = int(dimension)
        if dimension <= 0 or dimension * 4 != len(datos):
            raise ErrorEscrituraEmbedding(MOTIVO_DIMENSION_INVALIDA)

        try:
            with abrir_conexion_escritura_embedding(
                self._ruta_bd, self._busy_timeout_ms
            ) as conexion:
                with transaccion_escritura(conexion):
                    cursor = conexion.execute(
                        _SQL_UPDATE_EMBEDDING,
                        (
                            datos,
                            modelo,
                            digest,
                            dimension,
                            _ahora(),
                            comunidad,
                            codigo,
                        ),
                    )
                    if cursor.rowcount == 0:
                        raise ErrorEscrituraEmbedding(MOTIVO_OFERTA_INEXISTENTE)
        except ErrorAlmacenamiento as error:
            raise _traducir(error) from error
        except sqlite3.Error as error:
            raise ErrorEscrituraEmbedding(MOTIVO_ESCRITURA) from error


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _ahora() -> str:
    """Marca temporal UTC en ISO 8601, como la escribe ``api-persistencia``."""
    return datetime.now(timezone.utc).isoformat()


def _traducir(error: ErrorAlmacenamiento) -> ErrorEscrituraEmbedding:
    """Traduce un ``ErrorAlmacenamiento`` sin propagar su mensaje interno."""
    motivo = (
        error.motivo
        if error.motivo in _MOTIVOS_ALMACENAMIENTO
        else MOTIVO_ESCRITURA
    )
    return ErrorEscrituraEmbedding(motivo)
