"""Migrador propio del esquema del perfil.

Crea y mantiene la tabla de versión ``schema_version_perfil`` y aplica
migraciones numeradas y transaccionales sobre el fichero SQLite propio del
perfil: la tabla ``perfil_version`` con las versiones inmutables y la tabla
``perfil_activo`` con una única fila de versión activa. Una versión de esquema
futura o un fichero que no se puede abrir se comunica como error controlado sin
sobrescribir el fichero, para que el perfil quede no disponible.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timezone


class ErrorMigracion(Exception):
    """Indica un fallo controlado al leer o aplicar el esquema del perfil."""


# ---------------------------------------------------------------------------
# Migración 001: esquema inicial del perfil
# ---------------------------------------------------------------------------

def _migracion_001(conexion: sqlite3.Connection) -> None:
    """Crea las dos tablas propias del perfil.

    - ``perfil_version``: versiones inmutables del perfil. La columna
      ``version`` es ``INTEGER PRIMARY KEY AUTOINCREMENT`` para que SQLite
      asigne el siguiente entero monótono sin reutilizar números (DEC-010).
    - ``perfil_activo``: puntero único a la versión vigente, forzado a una sola
      fila con ``CHECK (id = 1)`` y con clave foránea a ``perfil_version``
      (DEC-003, DEC-001).

    No contiene ninguna tabla ni columna de oferta (REQ-023, SUP-A).
    """
    sentencias = [
        """CREATE TABLE perfil_version (
            version INTEGER PRIMARY KEY AUTOINCREMENT,
            contenido TEXT NOT NULL,
            creado_en TEXT NOT NULL
        )""",
        """CREATE TABLE perfil_activo (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            version INTEGER NOT NULL,
            FOREIGN KEY (version) REFERENCES perfil_version(version)
                ON DELETE RESTRICT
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

def _asegurar_tabla_version(conexion: sqlite3.Connection) -> None:
    """Crea ``schema_version_perfil`` si no existe.

    La tabla de versión es propia del perfil: no se crea ni se consulta la
    tabla ``schema_version`` de ``api-persistencia`` (SUP-A).
    """
    conexion.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version_perfil (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )


def _version_actual(conexion: sqlite3.Connection) -> int:
    """Devuelve la versión del esquema del perfil, o 0 si no hay ninguna."""
    fila = conexion.execute(
        "SELECT MAX(version) FROM schema_version_perfil"
    ).fetchone()
    return fila[0] if fila and fila[0] is not None else 0


def obtener_version_actual(conexion: sqlite3.Connection) -> int:
    """Devuelve la versión del esquema del perfil sin aplicar migraciones.

    Args:
        conexion: Conexión SQLite abierta sobre el fichero propio del perfil.

    Returns:
        La versión del esquema (0 si no hay ninguna migración aplicada).

    Lanza:
        ErrorMigracion: si la conexión no es utilizable o el fichero no es un
            SQLite válido.
    """
    try:
        _asegurar_tabla_version(conexion)
        return _version_actual(conexion)
    except sqlite3.Error as error:
        raise ErrorMigracion(
            "No se pudo leer la versión del esquema del perfil: "
            f"{error}"
        ) from error


# ---------------------------------------------------------------------------
# Transacción de cada migración
# ---------------------------------------------------------------------------

@contextmanager
def _transaccion(conexion: sqlite3.Connection) -> Iterator[None]:
    """Aplica una migración en una transacción y la deshace si falla."""
    conexion.execute("BEGIN;")
    try:
        yield
    except BaseException:
        _deshacer(conexion)
        raise
    else:
        conexion.execute("COMMIT;")


def _deshacer(conexion: sqlite3.Connection) -> None:
    """Deshace la transacción abierta sin ocultar el error original."""
    with suppress(sqlite3.Error):
        conexion.execute("ROLLBACK;")


# ---------------------------------------------------------------------------
# Función pública
# ---------------------------------------------------------------------------

def migrar(conexion: sqlite3.Connection) -> int:
    """Aplica las migraciones pendientes sobre la conexión dada.

    - Crea ``schema_version_perfil`` si no existe.
    - Si la versión almacenada supera la última migración disponible, aborta
      con ``ErrorMigracion`` sin modificar el fichero (versión futura,
      ALT-011).
    - Aplica cada migración pendiente en su propia transacción y registra la
      versión con su ``applied_at``.
    - Si una migración falla, deshace la transacción y aborta: el esquema
      queda en el estado anterior (NFR-002).
    - Un fichero que no es un SQLite válido o una conexión no utilizable
      produce ``ErrorMigracion`` sin sobrescribir el fichero (NFR-007).

    Args:
        conexion: Conexión SQLite abierta (no se abre internamente).

    Returns:
        La versión del esquema tras aplicar las migraciones.

    Lanza:
        ErrorMigracion: si la versión es futura, el fichero no es válido o una
            migración falla.
    """
    try:
        _asegurar_tabla_version(conexion)
        version_actual = _version_actual(conexion)
    except sqlite3.Error as error:
        raise ErrorMigracion(
            "No se pudo leer el esquema del perfil: el fichero no es un "
            f"SQLite válido o no se puede abrir ({error})."
        ) from error

    ultima_version = len(MIGRACIONES)
    if version_actual > ultima_version:
        raise ErrorMigracion(
            f"El esquema del perfil está en la versión {version_actual}, "
            f"pero la última migración disponible es la {ultima_version}. "
            "No se puede continuar (versión futura)."
        )

    for idx, funcion in enumerate(MIGRACIONES, start=1):
        if idx <= version_actual:
            continue
        try:
            with _transaccion(conexion):
                funcion(conexion)
                conexion.execute(
                    "INSERT INTO schema_version_perfil (version, applied_at) "
                    "VALUES (?, ?)",
                    (idx, datetime.now(timezone.utc).isoformat()),
                )
        except Exception as exc:
            raise ErrorMigracion(
                f"La migración {idx:03d} del perfil ha fallado: {exc}"
            ) from exc

    return _version_actual(conexion)
