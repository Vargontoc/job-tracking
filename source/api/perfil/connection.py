"""Conexión SQLite por operación del perfil.

Cada operación abre una conexión nueva al fichero propio del perfil, activa
``journal_mode = WAL``, el ``busy_timeout`` configurado y ``foreign_keys``, y la
cierra al terminar. El contexto de escritura usa ``BEGIN IMMEDIATE`` y confirma
o deshace; no se mantiene ninguna conexión persistente compartida entre hilos.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

# Espera de escritura por defecto, en milisegundos (DEC-009).
BUSY_TIMEOUT_POR_DEFECTO_MS = 5000


class ErrorAlmacenamiento(Exception):
    """Indica un fallo controlado del almacenamiento SQLite del perfil."""


def abrir_conexion(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> sqlite3.Connection:
    """Abre una conexión nueva al fichero SQLite propio del perfil.

    Crea el directorio padre si falta, fija ``isolation_level = None`` para
    controlar las transacciones a mano, activa ``journal_mode = WAL``, configura
    ``busy_timeout`` con el valor indicado, activa ``foreign_keys`` y deja
    ``row_factory`` en ``sqlite3.Row`` para acceder por nombre de columna.

    No mantiene ninguna conexión persistente ni abre conexión de red. El
    llamante es responsable de cerrar la conexión devuelta.

    Args:
        ruta: Ruta al fichero SQLite, relativa a la raíz del proyecto y distinta
            de la del SQLite de ``api-persistencia`` (DEC-001).
        busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).

    Returns:
        Una conexión ``sqlite3`` ya configurada.

    Lanza:
        ErrorAlmacenamiento: si no se puede crear el directorio, abrir el
            fichero o configurar la conexión.
    """
    ruta_path = Path(ruta)
    try:
        ruta_path.parent.mkdir(parents=True, exist_ok=True)
        conexion = sqlite3.connect(str(ruta_path), isolation_level=None)
    except (OSError, sqlite3.Error) as error:
        raise ErrorAlmacenamiento(
            f"No se pudo abrir el almacenamiento del perfil en {ruta_path}."
        ) from error

    try:
        conexion.execute("PRAGMA journal_mode = WAL;")
        conexion.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)};")
        conexion.execute("PRAGMA foreign_keys = ON;")
        conexion.row_factory = sqlite3.Row
    except sqlite3.Error as error:
        conexion.close()
        raise ErrorAlmacenamiento(
            f"No se pudo configurar la conexión del perfil en {ruta_path}."
        ) from error
    except BaseException:
        conexion.close()
        raise

    return conexion


@contextmanager
def conexion_lectura(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> Iterator[sqlite3.Connection]:
    """Contexto de lectura: abre una conexión, la cede y la cierra siempre.

    No abre transacción explícita; cada consulta lee el estado confirmado del
    fichero. Los errores de SQLite se traducen a ``ErrorAlmacenamiento`` y la
    conexión se cierra en un ``finally`` (DEC-009).
    """
    conexion = abrir_conexion(ruta, busy_timeout_ms)
    try:
        yield conexion
    except sqlite3.Error as error:
        raise ErrorAlmacenamiento(
            "Fallo de lectura del almacenamiento del perfil."
        ) from error
    finally:
        conexion.close()


@contextmanager
def transaccion_escritura(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> Iterator[sqlite3.Connection]:
    """Contexto de escritura: abre una conexión y una transacción ``BEGIN IMMEDIATE``.

    ``BEGIN IMMEDIATE`` adquiere el bloqueo de escritura antes de leer la versión
    activa, de modo que dos escritores no se pisan. Confirma con ``COMMIT`` al
    salir sin excepción y deshace con ``ROLLBACK`` ante cualquier excepción. La
    conexión se cierra siempre en un ``finally`` y nunca se comparte entre
    operaciones (DEC-009, ALT-012).

    Lanza:
        ErrorAlmacenamiento: si falla la apertura, el inicio de la transacción,
            la confirmación o cualquier sentencia SQLite del bloque.
    """
    conexion = abrir_conexion(ruta, busy_timeout_ms)
    try:
        try:
            conexion.execute("BEGIN IMMEDIATE;")
        except sqlite3.Error as error:
            raise ErrorAlmacenamiento(
                "No se pudo iniciar la transacción de escritura del perfil."
            ) from error

        try:
            yield conexion
        except BaseException as error:
            _deshacer(conexion)
            if isinstance(error, sqlite3.Error):
                raise ErrorAlmacenamiento(
                    "Fallo del almacenamiento durante la transacción del perfil."
                ) from error
            raise

        try:
            conexion.execute("COMMIT;")
        except sqlite3.Error as error:
            _deshacer(conexion)
            raise ErrorAlmacenamiento(
                "No se pudo confirmar la transacción del perfil."
            ) from error
    finally:
        conexion.close()


def _deshacer(conexion: sqlite3.Connection) -> None:
    """Deshace la transacción abierta sin ocultar el error original."""
    with suppress(sqlite3.Error):
        conexion.execute("ROLLBACK;")
