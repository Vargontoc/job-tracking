"""Conexiones SQLite por operación del encaje.

Ofrece tres contextos que abren y cierran su propia conexión en cada uso, sin
ninguna conexión persistente compartida entre hilos ni
``check_same_thread=False``:

- :func:`abrir_conexion_cache`: la caché propia del encaje, con el directorio
  padre creado, ``journal_mode = WAL``, ``busy_timeout`` y ``foreign_keys``.
- :func:`abrir_conexion_lectura_ofertas`: el fichero compartido de ofertas en
  modo ``mode=ro``, que no lo crea si no existe y comprueba la tabla
  ``ofertas``.
- :func:`abrir_conexion_escritura_embedding`: el mismo fichero de ofertas en
  modo escritura (``mode=rw``) para actualizar únicamente las columnas del
  embedding.

:func:`transaccion_escritura` ejecuta ``BEGIN IMMEDIATE``, confirma con
``COMMIT`` y deshace con ``ROLLBACK``.

Solo los fallos de apertura y configuración de cada contexto (conexión,
``PRAGMA`` y verificación de la tabla ``ofertas``) se traducen a
:class:`ErrorAlmacenamiento` con un motivo estable, sin propagar el mensaje en
bruto ni rutas del sistema de ficheros. Las excepciones que lance el bloque
``with`` del llamador se propagan sin transformar: un ``sqlite3.IntegrityError``
de un ``CHECK`` o de una clave primaria y un ``sqlite3.OperationalError`` de su
SQL deben poder distinguirse aguas arriba. ``transaccion_escritura`` sí traduce
los fallos de SQLite que ocurren dentro de su transacción (DEC-009, ALT-011,
ALT-013, ALT-014).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote

#: Espera de escritura por defecto, en milisegundos (DEC-009).
BUSY_TIMEOUT_POR_DEFECTO_MS = 5000

#: Motivo: SQLite agotó la espera por una escritura concurrente.
MOTIVO_OCUPADO = "ocupado"
#: Motivo: el fichero SQLite no existe (no se crea).
MOTIVO_INEXISTENTE = "inexistente"
#: Motivo: el fichero existe pero no es un SQLite válido.
MOTIVO_NO_VALIDO = "no_valido"
#: Motivo: el SQLite es válido pero no contiene la tabla ``ofertas``.
MOTIVO_SIN_TABLA_OFERTAS = "sin_tabla_ofertas"
#: Motivo: SQLite ha rechazado una escritura sobre una conexión de solo lectura.
MOTIVO_SOLO_LECTURA = "solo_lectura"
#: Motivo: SQLite ha rechazado una consulta (reservado: los contextos ya no
#: transforman los errores del bloque ``with`` del llamador).
MOTIVO_CONSULTA = "consulta"
#: Motivo: SQLite ha rechazado una escritura.
MOTIVO_ESCRITURA = "escritura"
#: Motivo: no se pudo crear el directorio o abrir el fichero.
MOTIVO_APERTURA = "apertura"

_TABLA_OFERTAS = "ofertas"

_MENSAJES = {
    MOTIVO_OCUPADO: "el almacenamiento está ocupado y se agotó la espera.",
    MOTIVO_INEXISTENTE: "el fichero no existe.",
    MOTIVO_NO_VALIDO: "el fichero no es un SQLite válido.",
    MOTIVO_SIN_TABLA_OFERTAS: f"el fichero no contiene la tabla '{_TABLA_OFERTAS}'.",
    MOTIVO_SOLO_LECTURA: "el almacenamiento es de solo lectura.",
    MOTIVO_CONSULTA: "SQLite ha rechazado la consulta.",
    MOTIVO_ESCRITURA: "SQLite ha rechazado la escritura.",
    MOTIVO_APERTURA: "no se pudo abrir el almacenamiento.",
}


class ErrorAlmacenamiento(Exception):
    """Indica un fallo controlado del almacenamiento SQLite del encaje.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue la
            ocupación de SQLite, un fichero inexistente, uno que no es SQLite
            válido, uno sin la tabla ``ofertas`` y un rechazo de SQLite.
        mensaje: Descripción breve y estable del fallo, sin la ruta del fichero
            ni el mensaje en bruto de SQLite.
    """

    def __init__(self, motivo: str, mensaje: str | None = None) -> None:
        self.motivo = motivo
        self.mensaje = mensaje or _MENSAJES.get(
            motivo, "fallo de almacenamiento."
        )
        super().__init__(f"Error de almacenamiento ({motivo}): {self.mensaje}")


@contextmanager
def abrir_conexion_cache(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> Iterator[sqlite3.Connection]:
    """Abre la caché propia del encaje y la cierra al salir.

    Crea el directorio padre si falta, activa ``journal_mode = WAL``, configura
    ``busy_timeout`` con el valor indicado, activa ``foreign_keys`` y deja la
    conexión con ``isolation_level = None`` y ``row_factory = sqlite3.Row``.
    No mantiene ninguna conexión persistente ni la comparte entre hilos.

    Args:
        ruta: Ruta al fichero SQLite propio de la caché
            (``data/job_emcan_encaje.db``), distinta del fichero de ofertas
            (DEC-001).
        busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).

    Yields:
        Una conexión ``sqlite3`` ya configurada, cerrada en un ``finally``.

    Lanza:
        ErrorAlmacenamiento: si no se puede crear el directorio, abrir el
            fichero o configurar la conexión. Los errores que lance el bloque
            ``with`` del llamador se propagan sin transformar.
    """
    ruta_path = Path(ruta)
    try:
        ruta_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ErrorAlmacenamiento(
            MOTIVO_APERTURA,
            "no se pudo preparar el directorio de la caché.",
        ) from error

    try:
        conexion = sqlite3.connect(str(ruta_path), isolation_level=None)
    except sqlite3.Error as error:
        raise _traducir(error, MOTIVO_APERTURA) from error

    try:
        try:
            conexion.execute(
                f"PRAGMA busy_timeout = {int(busy_timeout_ms)};"
            ).fetchone()
            conexion.execute("PRAGMA journal_mode = WAL;").fetchone()
            conexion.execute("PRAGMA foreign_keys = ON;")
            conexion.row_factory = sqlite3.Row
        except sqlite3.Error as error:
            raise _traducir(error, MOTIVO_APERTURA) from error

        yield conexion
    finally:
        conexion.close()


@contextmanager
def abrir_conexion_lectura_ofertas(
    ruta: str | Path,
) -> Iterator[sqlite3.Connection]:
    """Abre el fichero compartido de ofertas en modo solo lectura y lo cierra.

    No crea el fichero si no existe, comprueba que contiene la tabla ``ofertas``
    y no permite escribir: cualquier intento de escritura lo rechaza SQLite.
    La conexión se abre con ``mode=ro`` y ``busy_timeout`` y se cierra en un
    ``finally`` (DEC-009, ALT-011).

    Args:
        ruta: Ruta al fichero SQLite de ``api-persistencia``
            (``data/job_emcan.db``).

    Yields:
        Una conexión ``sqlite3`` de solo lectura, cerrada en un ``finally``.

    Lanza:
        ErrorAlmacenamiento: si el fichero no existe, no es un SQLite válido o
            no contiene la tabla ``ofertas``. Los errores que lance el bloque
            ``with`` del llamador (incluido el rechazo de escritura de SQLite)
            se propagan sin transformar.
    """
    ruta_path = Path(ruta)
    if not ruta_path.is_file():
        raise ErrorAlmacenamiento(MOTIVO_INEXISTENTE)

    try:
        conexion = sqlite3.connect(
            _uri_sqlite(ruta_path, "ro"),
            uri=True,
            isolation_level=None,
        )
    except sqlite3.Error as error:
        raise _traducir(error, MOTIVO_NO_VALIDO) from error

    try:
        try:
            conexion.row_factory = sqlite3.Row
            conexion.execute(
                f"PRAGMA busy_timeout = {BUSY_TIMEOUT_POR_DEFECTO_MS};"
            ).fetchone()
            if not _tiene_tabla_ofertas(conexion):
                raise ErrorAlmacenamiento(MOTIVO_SIN_TABLA_OFERTAS)
        except ErrorAlmacenamiento:
            raise
        except sqlite3.DatabaseError as error:
            raise _traducir(error, MOTIVO_NO_VALIDO) from error

        yield conexion
    finally:
        conexion.close()


@contextmanager
def abrir_conexion_escritura_embedding(
    ruta: str | Path,
    busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
) -> Iterator[sqlite3.Connection]:
    """Abre el fichero de ofertas en modo escritura para el embedding.

    Abre en modo ``mode=rw`` (sin crear el fichero si falta), configura
    ``busy_timeout`` y deja ``isolation_level = None`` para que el llamante
    envuelva la operación en :func:`transaccion_escritura` y ejecute solo el
    ``UPDATE`` de las cinco columnas del embedding (DEC-002, SUP-002).

    Args:
        ruta: Ruta al fichero SQLite de ``api-persistencia``
            (``data/job_emcan.db``).
        busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).

    Yields:
        Una conexión ``sqlite3`` de escritura, cerrada en un ``finally``.

    Lanza:
        ErrorAlmacenamiento: si el fichero no existe, no se puede abrir o no se
            puede configurar la conexión. Los errores de SQLite que lance el
            ``UPDATE`` del llamador se propagan sin transformar.
    """
    ruta_path = Path(ruta)
    if not ruta_path.is_file():
        raise ErrorAlmacenamiento(MOTIVO_INEXISTENTE)

    try:
        conexion = sqlite3.connect(
            _uri_sqlite(ruta_path, "rw"),
            uri=True,
            isolation_level=None,
        )
    except sqlite3.Error as error:
        raise _traducir(error, MOTIVO_APERTURA) from error

    try:
        try:
            conexion.row_factory = sqlite3.Row
            conexion.execute(
                f"PRAGMA busy_timeout = {int(busy_timeout_ms)};"
            ).fetchone()
        except sqlite3.Error as error:
            raise _traducir(error, MOTIVO_APERTURA) from error

        yield conexion
    finally:
        conexion.close()


@contextmanager
def transaccion_escritura(
    conexion: sqlite3.Connection,
) -> Iterator[sqlite3.Connection]:
    """Envuelve una escritura en una transacción ``BEGIN IMMEDIATE``.

    ``BEGIN IMMEDIATE`` adquiere el bloqueo de escritura antes de leer, de modo
    que dos escritores concurrentes se serializan con WAL y ``busy_timeout``.
    Confirma con ``COMMIT`` al salir sin excepción y deshace con ``ROLLBACK``
    ante cualquier excepción. No abre ni cierra la conexión: eso corresponde al
    contexto que la creó (DEC-009, ALT-013, ALT-014).

    Args:
        conexion: Conexión ``sqlite3`` ya abierta por una de las factorías.

    Yields:
        La misma conexión, dentro de la transacción.

    Lanza:
        ErrorAlmacenamiento: si falla el inicio de la transacción, una
            sentencia SQLite del bloque o la confirmación.
    """
    try:
        conexion.execute("BEGIN IMMEDIATE;")
    except sqlite3.Error as error:
        raise _traducir(error, MOTIVO_ESCRITURA) from error

    try:
        yield conexion
    except ErrorAlmacenamiento:
        _deshacer(conexion)
        raise
    except sqlite3.Error as error:
        _deshacer(conexion)
        raise _traducir(error, MOTIVO_ESCRITURA) from error
    except BaseException:
        _deshacer(conexion)
        raise

    try:
        conexion.execute("COMMIT;")
    except sqlite3.Error as error:
        _deshacer(conexion)
        raise _traducir(error, MOTIVO_ESCRITURA) from error


def _uri_sqlite(ruta: Path, modo: str) -> str:
    """Construye la URI de SQLite con el modo de apertura indicado."""
    return f"file:{quote(ruta.as_posix(), safe='/:')}?mode={modo}"


def _tiene_tabla_ofertas(conexion: sqlite3.Connection) -> bool:
    """Comprueba en ``sqlite_master`` que la tabla ``ofertas`` existe."""
    fila = conexion.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_TABLA_OFERTAS,),
    ).fetchone()
    return fila is not None


def _traducir(
    error: sqlite3.Error, motivo_por_defecto: str
) -> ErrorAlmacenamiento:
    """Traduce un error de SQLite a un error controlado con su motivo."""
    codigo = getattr(error, "sqlite_errorcode", None)
    base = codigo & 0xFF if isinstance(codigo, int) else None
    if base in (
        getattr(sqlite3, "SQLITE_BUSY", 5),
        getattr(sqlite3, "SQLITE_LOCKED", 6),
    ):
        return ErrorAlmacenamiento(MOTIVO_OCUPADO)
    if base == getattr(sqlite3, "SQLITE_READONLY", 8):
        return ErrorAlmacenamiento(MOTIVO_SOLO_LECTURA)
    if base == getattr(sqlite3, "SQLITE_NOTADB", 26):
        return ErrorAlmacenamiento(MOTIVO_NO_VALIDO)
    return ErrorAlmacenamiento(motivo_por_defecto)


def _deshacer(conexion: sqlite3.Connection) -> None:
    """Deshace la transacción abierta sin ocultar el error original."""
    with suppress(sqlite3.Error):
        conexion.execute("ROLLBACK;")
