"""Repositorio de versiones del perfil y puntero de versión activa.

El guardado lee la versión activa, inserta la versión nueva y actualiza el
puntero en una sola transacción ``BEGIN IMMEDIATE``, de modo que un fallo no
deje versiones parciales ni cambie la versión activa. Ofrece además las
lecturas del perfil activo, del historial y de una versión concreta, y el
rollback por copia del contenido de una versión anterior a una versión nueva.

Cada método abre y cierra su propia conexión al fichero SQLite propio del
perfil (DEC-009) a través de ``connection.py``; el número de versión lo asigna
SQLite con ``AUTOINCREMENT`` (DEC-010). No existe ninguna operación de
actualización ni de borrado de versiones (REQ-003, REQ-014) y nunca se escribe
en el SQLite de ``api-persistencia`` (SUP-A).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from source.api.perfil.connection import (
    BUSY_TIMEOUT_POR_DEFECTO_MS,
    ErrorAlmacenamiento,
    conexion_lectura,
    transaccion_escritura,
)
from source.api.perfil.models import (
    ContenidoPerfil,
    EntradaHistorial,
    PerfilVersion,
    contenido_a_json,
    contenido_desde_json,
)

# Consulta del perfil activo: el puntero único (id = 1) resuelto contra la
# versión que referencia (DEC-003).
_SQL_ACTIVO = (
    "SELECT pv.version, pv.creado_en, pv.contenido "
    "FROM perfil_activo AS pa "
    "JOIN perfil_version AS pv ON pv.version = pa.version "
    "WHERE pa.id = 1"
)

# Historial completo en orden ascendente y sin el contenido de cada versión
# (REQ-009): solo número, marca temporal y marca de activa.
_SQL_HISTORIAL = (
    "SELECT pv.version, pv.creado_en, (pv.version = pa.version) AS activa "
    "FROM perfil_version AS pv "
    "LEFT JOIN perfil_activo AS pa ON pa.id = 1 "
    "ORDER BY pv.version ASC"
)

# Lectura del contenido de una versión concreta (REQ-010).
_SQL_VERSION = (
    "SELECT version, creado_en, contenido FROM perfil_version WHERE version = ?"
)


# ---------------------------------------------------------------------------
# Excepciones propias
# ---------------------------------------------------------------------------

class ErrorPerfil(Exception):
    """Base de los errores controlados del repositorio del perfil."""


class ConflictoVersion(ErrorPerfil):
    """La versión base no coincide con la activa o el destino ya está activo.

    Cubre el conflicto de concurrencia (ALT-006), el primer guardado con una
    base distinta de ``0`` (ALT-009) y el rollback a la versión ya activa
    (ALT-008).

    Atributos:
        version_base: Versión base enviada por el cliente, si se conoce.
        version_activa: Versión activa en el momento del rechazo, si se conoce.
    """

    def __init__(
        self,
        mensaje: str,
        version_base: int | None = None,
        version_activa: int | None = None,
    ) -> None:
        """Inicializa el conflicto con su mensaje y las versiones implicadas."""
        super().__init__(mensaje)
        self.version_base = version_base
        self.version_activa = version_activa


class VersionInexistente(ErrorPerfil):
    """La versión solicitada no existe en el historial (REQ-010, ALT-002)."""

    def __init__(self, version: int) -> None:
        """Inicializa el error con el número de versión que no existe."""
        super().__init__(f"La versión {version} del perfil no existe.")
        self.version = version


class PerfilInexistente(ErrorPerfil):
    """No hay ningún perfil guardado (REQ-020, DEC-005)."""

    def __init__(self) -> None:
        """Inicializa el error de ausencia de perfil."""
        super().__init__("No existe ningún perfil guardado.")


# ---------------------------------------------------------------------------
# Repositorio
# ---------------------------------------------------------------------------

class RepositorioPerfil:
    """Lee y escribe versiones del perfil sobre su fichero SQLite propio.

    Los errores de almacenamiento se comunican con ``ErrorAlmacenamiento``
    (incluido un ``SQLITE_BUSY`` tras agotar el ``busy_timeout``, ALT-010 y
    ALT-012); la ausencia de perfil, con ``None`` en la lectura del activo o con
    ``PerfilInexistente`` en el rollback; una versión concreta que no existe,
    con ``VersionInexistente``; y una versión base obsoleta o un rollback a la
    versión activa, con ``ConflictoVersion``.
    """

    def __init__(
        self,
        ruta_bd: str | Path,
        busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
    ) -> None:
        """Inicializa el repositorio.

        Args:
            ruta_bd: Ruta al fichero SQLite propio del perfil (DEC-001).
            busy_timeout_ms: Espera de escritura de cada conexión, en
                milisegundos (DEC-009).
        """
        self._ruta_bd = ruta_bd
        self._busy_timeout_ms = busy_timeout_ms

    # -- lecturas ------------------------------------------------------------

    def leer_activo(self) -> PerfilVersion | None:
        """Devuelve el perfil activo con su número de versión y su contenido.

        Returns:
            La versión activa, o ``None`` si no hay ningún perfil guardado
            (REQ-020, DEC-005).

        Lanza:
            ErrorAlmacenamiento: si falla la lectura o el contenido guardado no
                es un JSON válido.
        """
        with conexion_lectura(self._ruta_bd, self._busy_timeout_ms) as conexion:
            fila = conexion.execute(_SQL_ACTIVO).fetchone()
            if fila is None:
                return None
            return _a_version(fila)

    def listar_historial(self) -> list[EntradaHistorial]:
        """Devuelve el historial completo en orden ascendente, sin contenido.

        Cada entrada lleva el número de versión, su marca temporal de creación y
        la marca de activa (REQ-009); el contenido de cada versión no se incluye
        y se consulta con :meth:`leer_version`.

        Returns:
            Las entradas del historial, de la versión menor a la mayor; una
            lista vacía si no hay ninguna versión.

        Lanza:
            ErrorAlmacenamiento: si falla la lectura.
        """
        with conexion_lectura(self._ruta_bd, self._busy_timeout_ms) as conexion:
            filas = conexion.execute(_SQL_HISTORIAL).fetchall()
            return [
                EntradaHistorial(
                    version=int(fila["version"]),
                    creado_en=fila["creado_en"],
                    activa=bool(fila["activa"]),
                )
                for fila in filas
            ]

    def leer_version(self, version: int) -> PerfilVersion:
        """Devuelve el contenido completo de una versión concreta.

        Args:
            version: Número de versión a consultar.

        Returns:
            La versión con su número, su marca temporal y su contenido (REQ-010).

        Lanza:
            TypeError: si ``version`` no es un entero.
            VersionInexistente: si la versión no existe (ALT-002).
            ErrorAlmacenamiento: si falla la lectura o el contenido guardado no
                es un JSON válido.
        """
        _exigir_entero(version, "version")
        with conexion_lectura(self._ruta_bd, self._busy_timeout_ms) as conexion:
            fila = conexion.execute(_SQL_VERSION, (version,)).fetchone()
            if fila is None:
                raise VersionInexistente(version)
            return _a_version(fila)

    # -- escrituras ----------------------------------------------------------

    def guardar(
        self, version_base: int, contenido: ContenidoPerfil
    ) -> PerfilVersion:
        """Crea una versión nueva con el contenido y la activa.

        Todo ocurre en una sola transacción ``BEGIN IMMEDIATE`` (NFR-002): leer
        la versión activa, comprobar ``version_base``, insertar la fila en
        ``perfil_version`` dejando que SQLite asigne ``n+1`` (DEC-010) y
        actualizar o insertar el puntero ``id = 1`` de ``perfil_activo``. Si
        cualquier paso falla, la transacción se deshace y la versión activa no
        cambia.

        Args:
            version_base: Versión sobre la que se basa el cambio. Sin perfil
                guardado solo se acepta ``0`` (ALT-009).
            contenido: Contenido ya normalizado y validado por el validador.

        Returns:
            La versión creada, ya activa, con su número, su marca temporal y su
            contenido.

        Lanza:
            TypeError: si ``version_base`` no es un entero.
            ConflictoVersion: si ``version_base`` no coincide con la activa
                (ALT-006, ALT-009). No se crea ninguna versión.
            ErrorAlmacenamiento: si falla el almacenamiento (ALT-010); la
                transacción se deshace y no queda ninguna versión parcial.
        """
        _exigir_entero(version_base, "version_base")
        texto = contenido_a_json(contenido)
        creado_en = _ahora()

        with transaccion_escritura(self._ruta_bd, self._busy_timeout_ms) as conexion:
            _comprobar_version_base(version_base, _version_activa(conexion))
            version = _insertar_version(conexion, texto, creado_en)
            _activar(conexion, version)

        return PerfilVersion(version=version, creado_en=creado_en, perfil=contenido)

    def rollback(
        self, version_base: int, version_objetivo: int
    ) -> PerfilVersion:
        """Copia una versión anterior a una versión nueva y la activa.

        El contenido de la versión objetivo se copia tal cual a una versión
        ``n+1`` que pasa a ser la activa; la versión original no se modifica
        (REQ-012, SUP-C). La comprobación de ``version_base``, la existencia del
        objetivo y el rechazo del objetivo ya activo ocurren dentro de la misma
        transacción de escritura (ALT-006, ALT-008).

        Args:
            version_base: Versión sobre la que se basa el cambio; debe ser la
                activa.
            version_objetivo: Versión cuyo contenido se copia.

        Returns:
            La versión nueva, ya activa, con el contenido copiado.

        Lanza:
            TypeError: si alguna de las versiones no es un entero.
            PerfilInexistente: si no hay ningún perfil guardado.
            ConflictoVersion: si ``version_base`` no coincide con la activa o si
                el objetivo ya es la versión activa (REQ-026). No se crea
                ninguna versión.
            VersionInexistente: si la versión objetivo no existe (ALT-002). No
                se crea ninguna versión.
            ErrorAlmacenamiento: si falla el almacenamiento (ALT-010).
        """
        _exigir_entero(version_base, "version_base")
        _exigir_entero(version_objetivo, "version_objetivo")
        creado_en = _ahora()

        with transaccion_escritura(self._ruta_bd, self._busy_timeout_ms) as conexion:
            version_activa = _version_activa(conexion)
            if version_activa is None:
                raise PerfilInexistente()
            if version_base != version_activa:
                raise ConflictoVersion(
                    "El perfil ha cambiado: se basaba en la versión "
                    f"{version_base} y la activa es la {version_activa}.",
                    version_base,
                    version_activa,
                )
            if version_objetivo == version_activa:
                raise ConflictoVersion(
                    f"La versión solicitada ({version_objetivo}) ya es la "
                    "activa.",
                    version_base,
                    version_activa,
                )

            fila = conexion.execute(
                "SELECT contenido FROM perfil_version WHERE version = ?",
                (version_objetivo,),
            ).fetchone()
            if fila is None:
                raise VersionInexistente(version_objetivo)

            texto = fila["contenido"]
            version = _insertar_version(conexion, texto, creado_en)
            _activar(conexion, version)
            perfil = _contenido_desde_texto(texto)

        return PerfilVersion(version=version, creado_en=creado_en, perfil=perfil)


# ---------------------------------------------------------------------------
# Helpers de la transacción de escritura
# ---------------------------------------------------------------------------

def _version_activa(conexion: sqlite3.Connection) -> int | None:
    """Devuelve el número de la versión activa, o ``None`` si no hay perfil."""
    fila = conexion.execute(
        "SELECT version FROM perfil_activo WHERE id = 1"
    ).fetchone()
    return int(fila["version"]) if fila is not None else None


def _comprobar_version_base(
    version_base: int, version_activa: int | None
) -> None:
    """Rechaza la escritura si la base no es la activa (ALT-006, ALT-009).

    Sin perfil guardado la versión activa se considera ``0``, de modo que el
    primer guardado solo se acepta con ``version_base = 0`` (REQ-020, DEC-004).
    """
    actual = 0 if version_activa is None else version_activa
    if version_base != actual:
        raise ConflictoVersion(
            "El perfil ha cambiado: se basaba en la versión "
            f"{version_base} y la activa es la {actual}.",
            version_base,
            actual,
        )


def _insertar_version(
    conexion: sqlite3.Connection, texto: str, creado_en: str
) -> int:
    """Inserta la versión y devuelve el número que asigna SQLite (DEC-010)."""
    cursor = conexion.execute(
        "INSERT INTO perfil_version (contenido, creado_en) VALUES (?, ?)",
        (texto, creado_en),
    )
    if cursor.lastrowid is None:
        raise ErrorAlmacenamiento(
            "SQLite no asignó número a la versión nueva del perfil."
        )
    return int(cursor.lastrowid)


def _activar(conexion: sqlite3.Connection, version: int) -> None:
    """Actualiza o inserta el puntero único de la versión activa (DEC-003)."""
    conexion.execute(
        "INSERT INTO perfil_activo (id, version) VALUES (1, ?) "
        "ON CONFLICT (id) DO UPDATE SET version = excluded.version",
        (version,),
    )


# ---------------------------------------------------------------------------
# Helpers de lectura y validación de parámetros
# ---------------------------------------------------------------------------

def _a_version(fila: sqlite3.Row) -> PerfilVersion:
    """Convierte una fila de ``perfil_version`` en el DTO de versión."""
    return PerfilVersion(
        version=int(fila["version"]),
        creado_en=fila["creado_en"],
        perfil=_contenido_desde_texto(fila["contenido"]),
    )


def _contenido_desde_texto(texto: str) -> ContenidoPerfil:
    """Reconstruye el contenido guardado y traduce un JSON inválido."""
    try:
        return contenido_desde_json(texto)
    except ValueError as error:
        raise ErrorAlmacenamiento(
            "El contenido guardado de la versión del perfil no es válido."
        ) from error


def _ahora() -> str:
    """Devuelve la marca temporal de creación en ISO 8601 UTC con ``Z``."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _exigir_entero(valor: int, nombre: str) -> None:
    """Comprueba que un parámetro es un entero y no un booleano.

    El endpoint valida el cuerpo antes de llamar al repositorio (ALT-007); esta
    comprobación cubre el uso directo y distingue un parámetro inválido del
    conflicto de versión.
    """
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise TypeError(f"'{nombre}' debe ser un entero, recibido {valor!r}.")
