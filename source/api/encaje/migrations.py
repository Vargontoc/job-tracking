"""Migrador del esquema propio de la caché de encajes.

Crea y mantiene su propia tabla de versión ``schema_version`` en el fichero
SQLite de la caché y aplica migraciones numeradas secuenciales y
transaccionales. La migración inicial crea las tablas de encajes, hashes de
texto, tareas, fallos de tareas y control de versión del perfil.

Una versión de esquema futura, un fichero que no es SQLite o un fichero que no
se puede abrir producen un error controlado sin sobrescribir el fichero; un
fichero ya migrado no reejecuta nada. La tabla de versión pertenece a este
fichero propio: se distingue por el fichero, no por el nombre, y no se comparte
con la de ``api-persistencia`` (SUP-001, DEC-001, ALT-012).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from source.api.encaje.connection import (
    BUSY_TIMEOUT_POR_DEFECTO_MS,
    MOTIVO_NO_VALIDO as MOTIVO_NO_VALIDO_ALMACENAMIENTO,
    ErrorAlmacenamiento,
    abrir_conexion_cache,
    transaccion_escritura,
)

#: Nombre de la tabla de versión del fichero propio de la caché.
TABLA_VERSION = "schema_version"


class ErrorMigracion(Exception):
    """Indica un fallo controlado al leer o aplicar el esquema de la caché.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue una
            versión futura, un fichero que no es SQLite válido, un fichero que
            no se puede abrir y una migración que ha fallado.
        mensaje: Descripción breve del fallo, sin la ruta del fichero ni el
            mensaje en bruto de SQLite.
    """

    def __init__(self, motivo: str, mensaje: str | None = None) -> None:
        self.motivo = motivo
        self.mensaje = mensaje or _MENSAJES.get(motivo, "fallo de migración.")
        super().__init__(f"Error de migración ({motivo}): {self.mensaje}")


#: Motivo: el esquema almacenado es más nuevo que el que conoce el código.
MOTIVO_VERSION_FUTURA = "version_futura"
#: Motivo: el fichero no es un SQLite válido.
MOTIVO_NO_VALIDO = "no_valido"
#: Motivo: el fichero no se puede abrir o no es utilizable.
MOTIVO_NO_ABRIBLE = "no_abrible"
#: Motivo: una migración ha fallado y la transacción se ha deshecho.
MOTIVO_FALLO_MIGRACION = "fallo_migracion"
#: Motivo: SQLite ha rechazado una escritura (ocupado, permisos, etc.).
MOTIVO_ESCRITURA = "escritura"

_MENSAJES = {
    MOTIVO_VERSION_FUTURA: (
        "el esquema almacenado es más nuevo que el que conoce la aplicación."
    ),
    MOTIVO_NO_VALIDO: "el fichero no es un SQLite válido.",
    MOTIVO_NO_ABRIBLE: "no se pudo abrir la caché de encajes.",
    MOTIVO_FALLO_MIGRACION: (
        "una migración ha fallado y el esquema ha quedado en el estado anterior."
    ),
    MOTIVO_ESCRITURA: "SQLite ha rechazado una escritura del esquema.",
}


# ---------------------------------------------------------------------------
# Migración 001: esquema inicial de la caché de encajes
# ---------------------------------------------------------------------------

def _migracion_001(conexion: sqlite3.Connection) -> None:
    """Crea las cinco tablas propias de la caché de encajes.

    - ``encajes``: resultado de puntuar una oferta con una clave de cinco
      campos, con ``CHECK`` de rango en la puntuación y los dos índices del
      diseño (DEC-003, SUP-010).
    - ``embedding_texto_hash``: hash del texto embebido por oferta y versión
      del modelo (digest), para no volver a llamar a Ollama (DEC-016).
    - ``tareas``: estado y progreso de cada ejecución de fondo (DEC-010).
    - ``tareas_fallos``: ofertas que no se pudieron procesar en una tarea, con
      clave foránea a ``tareas(id)`` y borrado en cascada.
    - ``control_perfil``: última versión de perfil recalculada sin fallos y
      flag de recálculo pendiente, forzada a una sola fila con
      ``CHECK (id = 1)`` (DEC-015).

    No contiene ninguna tabla ni columna de oferta: el esquema propio no
    duplica la tabla ``ofertas`` de ``api-persistencia`` (SUP-001).
    """
    sentencias = [
        """CREATE TABLE encajes (
            comunidad TEXT NOT NULL,
            codigo TEXT NOT NULL,
            version_perfil INTEGER NOT NULL,
            modelo_encaje TEXT NOT NULL,
            version_prompt INTEGER NOT NULL,
            evaluable INTEGER NOT NULL,
            puntuacion INTEGER
                CHECK (puntuacion IS NULL OR (puntuacion BETWEEN 0 AND 10)),
            motivo TEXT NOT NULL,
            texto_hash TEXT NOT NULL,
            creado_en TEXT NOT NULL,
            PRIMARY KEY (
                comunidad, codigo, version_perfil, modelo_encaje, version_prompt
            )
        )""",
        """CREATE INDEX idx_encajes_oferta
            ON encajes (comunidad, codigo)""",
        """CREATE INDEX idx_encajes_version
            ON encajes (version_perfil, modelo_encaje, version_prompt)""",
        """CREATE TABLE embedding_texto_hash (
            comunidad TEXT NOT NULL,
            codigo TEXT NOT NULL,
            modelo TEXT NOT NULL,
            version_modelo TEXT NOT NULL,
            hash_texto TEXT NOT NULL,
            generado_en TEXT NOT NULL,
            PRIMARY KEY (comunidad, codigo, modelo, version_modelo)
        )""",
        """CREATE TABLE tareas (
            id TEXT PRIMARY KEY,
            tipo TEXT NOT NULL,
            estado TEXT NOT NULL,
            total INTEGER NOT NULL,
            procesadas INTEGER NOT NULL,
            exitos INTEGER NOT NULL,
            fallos INTEGER NOT NULL,
            creado_en TEXT NOT NULL,
            finalizada_en TEXT
        )""",
        """CREATE TABLE tareas_fallos (
            tarea_id TEXT NOT NULL,
            comunidad TEXT NOT NULL,
            codigo TEXT NOT NULL,
            error TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            FOREIGN KEY (tarea_id) REFERENCES tareas(id) ON DELETE CASCADE
        )""",
        """CREATE INDEX idx_tareas_fallos_tarea
            ON tareas_fallos (tarea_id)""",
        """CREATE TABLE control_perfil (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            ultima_version_perfil INTEGER,
            recalc_pendiente INTEGER NOT NULL DEFAULT 0,
            actualizado_en TEXT NOT NULL
        )""",
    ]
    for sentencia in sentencias:
        conexion.execute(sentencia)


# ---------------------------------------------------------------------------
# Lista ordenada de migraciones (índice + 1 = número de versión)
# ---------------------------------------------------------------------------

MIGRACIONES = [_migracion_001]


# ---------------------------------------------------------------------------
# Funciones de versión
# ---------------------------------------------------------------------------

def _existe_tabla_version(conexion: sqlite3.Connection) -> bool:
    """Comprueba en ``sqlite_master`` que existe la tabla de versión propia."""
    fila = conexion.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (TABLA_VERSION,),
    ).fetchone()
    return fila is not None


def _asegurar_tabla_version(conexion: sqlite3.Connection) -> None:
    """Crea la tabla de versión del fichero propio si no existe."""
    conexion.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TABLA_VERSION} (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )


def _leer_version(conexion: sqlite3.Connection) -> int:
    """Devuelve la versión almacenada, o 0 si la tabla de versión no existe."""
    if not _existe_tabla_version(conexion):
        return 0
    fila = conexion.execute(
        f"SELECT MAX(version) FROM {TABLA_VERSION}"
    ).fetchone()
    return fila[0] if fila and fila[0] is not None else 0


def obtener_version_actual(conexion: sqlite3.Connection) -> int:
    """Devuelve la versión del esquema de la caché sin aplicar migraciones.

    No crea ni modifica ninguna tabla: un fichero sin la tabla de versión se
    considera en la versión 0.

    Args:
        conexion: Conexión SQLite abierta sobre el fichero propio de la caché.

    Returns:
        La versión del esquema (0 si no hay ninguna migración aplicada).

    Lanza:
        ErrorMigracion: si el fichero no es un SQLite válido o la conexión no
            permite leer el esquema.
    """
    try:
        return _leer_version(conexion)
    except sqlite3.Error as error:
        raise _traducir_lectura(error) from error


# ---------------------------------------------------------------------------
# Función pública
# ---------------------------------------------------------------------------

def migrar(conexion: sqlite3.Connection) -> int:
    """Aplica las migraciones pendientes sobre la conexión dada.

    - Crea la tabla de versión ``schema_version`` propia si no existe.
    - Si la versión almacenada supera la última migración disponible, aborta
      con ``ErrorMigracion`` sin modificar el esquema (versión futura,
      ALT-012).
    - Aplica cada migración pendiente en su propia transacción y registra la
      versión con su ``applied_at``; un fichero ya migrado no reejecuta nada.
    - Si una migración falla, deshace la transacción y aborta: el esquema
      queda en el estado anterior.
    - Un fichero que no es un SQLite válido o una conexión no utilizable
      produce ``ErrorMigracion`` sin sobrescribir el fichero (NFR-004).

    Args:
        conexion: Conexión SQLite abierta sobre el fichero propio de la caché
            (la abre el llamante, no este módulo).

    Returns:
        La versión del esquema tras aplicar las migraciones.

    Lanza:
        ErrorMigracion: si la versión es futura, el fichero no es válido, una
            migración falla o SQLite rechaza una escritura del esquema.
    """
    try:
        _asegurar_tabla_version(conexion)
        version_actual = _leer_version(conexion)
    except sqlite3.Error as error:
        raise _traducir_lectura(error) from error

    ultima_version = len(MIGRACIONES)
    if version_actual > ultima_version:
        raise ErrorMigracion(
            MOTIVO_VERSION_FUTURA,
            f"el esquema está en la versión {version_actual} y la última "
            f"migración disponible es la {ultima_version}.",
        )

    for numero, funcion in enumerate(MIGRACIONES, start=1):
        if numero <= version_actual:
            continue
        try:
            with transaccion_escritura(conexion):
                funcion(conexion)
                conexion.execute(
                    f"INSERT INTO {TABLA_VERSION} (version, applied_at) "
                    "VALUES (?, ?)",
                    (numero, datetime.now(timezone.utc).isoformat()),
                )
        except Exception as error:
            raise ErrorMigracion(
                MOTIVO_FALLO_MIGRACION,
                f"la migración {numero:03d} ha fallado.",
            ) from error

    try:
        return _leer_version(conexion)
    except sqlite3.Error as error:
        raise _traducir_lectura(error) from error


def migrar_cache(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> int:
    """Abre la caché propia, aplica sus migraciones y cierra la conexión.

    Es el punto de entrada del arranque: crea el fichero y su directorio si
    faltan, migra en una conexión por operación y cierra al terminar. Un
    fichero que no es SQLite válido o que no se puede abrir produce
    ``ErrorMigracion`` sin sobrescribirlo, para que quien arranca marque
    ``encaje_disponible = false`` y solo ``/encaje`` responda ``503``
    (DEC-008, ALT-012).

    Args:
        ruta: Ruta al fichero SQLite propio de la caché
            (``data/job_emcan_encaje.db``), distinta del fichero de ofertas.
        busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).

    Returns:
        La versión del esquema tras aplicar las migraciones.

    Lanza:
        ErrorMigracion: si el fichero no se puede abrir, no es un SQLite
            válido, está en versión futura o una migración falla.
    """
    try:
        with abrir_conexion_cache(ruta, busy_timeout_ms) as conexion:
            return migrar(conexion)
    except ErrorAlmacenamiento as error:
        motivo = (
            MOTIVO_NO_VALIDO
            if error.motivo == MOTIVO_NO_VALIDO_ALMACENAMIENTO
            else MOTIVO_NO_ABRIBLE
        )
        raise ErrorMigracion(motivo, error.mensaje) from error


def _traducir_lectura(error: sqlite3.Error) -> ErrorMigracion:
    """Traduce un error de lectura del esquema a un error controlado."""
    if isinstance(error, sqlite3.DatabaseError) and not isinstance(
        error, sqlite3.OperationalError
    ):
        return ErrorMigracion(
            MOTIVO_NO_VALIDO, "el fichero no es un SQLite válido."
        )
    return ErrorMigracion(
        MOTIVO_ESCRITURA, "no se pudo leer el esquema de la caché."
    )
