"""Pruebas unitarias del migrador propio del esquema del perfil (TASK-004)."""

import sqlite3

import pytest

from source.api.perfil.connection import abrir_conexion
from source.api.perfil.migrations import (
    MIGRACIONES,
    ErrorMigracion,
    migrar,
    obtener_version_actual,
)


# ---------------------------------------------------------------------------
# Fixtures y utilidades
# ---------------------------------------------------------------------------

@pytest.fixture
def ruta_db(tmp_path):
    """Devuelve la ruta de una base de datos temporal vacía del perfil."""
    return tmp_path / "job_emcan_perfil.db"


@pytest.fixture
def conexion(ruta_db):
    """Abre una conexión al fichero temporal del perfil y la cierra al final."""
    conn = abrir_conexion(ruta_db)
    yield conn
    conn.close()


def _tablas(conexion: sqlite3.Connection) -> set[str]:
    """Devuelve los nombres de las tablas del fichero."""
    return {
        fila[0]
        for fila in conexion.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _columnas(conexion: sqlite3.Connection, tabla: str) -> dict[str, dict]:
    """Devuelve tipo, notnull y pk de cada columna de la tabla."""
    return {
        fila["name"]: {
            "tipo": fila["type"].upper(),
            "notnull": fila["notnull"],
            "pk": fila["pk"],
        }
        for fila in conexion.execute(f"PRAGMA table_info({tabla})").fetchall()
    }


def _insertar_version(conexion: sqlite3.Connection) -> int:
    """Inserta una versión mínima y devuelve el número asignado por SQLite."""
    cursor = conexion.execute(
        "INSERT INTO perfil_version (contenido, creado_en) VALUES (?, ?)",
        ('{"sectores": ["Técnico"]}', "2026-11-28T10:00:00Z"),
    )
    return cursor.lastrowid


# ---------------------------------------------------------------------------
# Esquema inicial
# ---------------------------------------------------------------------------

class TestEsquemaInicial:
    """Tras migrar desde cero existen las tres tablas con sus columnas."""

    def test_tablas_existen(self, conexion):
        migrar(conexion)
        tablas = _tablas(conexion)
        assert "schema_version_perfil" in tablas
        assert "perfil_version" in tablas
        assert "perfil_activo" in tablas

    def test_columnas_schema_version_perfil(self, conexion):
        migrar(conexion)
        columnas = _columnas(conexion, "schema_version_perfil")
        assert set(columnas) == {"version", "applied_at"}
        assert columnas["version"]["tipo"] == "INTEGER"
        assert columnas["version"]["pk"] == 1
        assert columnas["applied_at"]["tipo"] == "TEXT"
        assert columnas["applied_at"]["notnull"] == 1

    def test_columnas_perfil_version(self, conexion):
        migrar(conexion)
        columnas = _columnas(conexion, "perfil_version")
        assert set(columnas) == {"version", "contenido", "creado_en"}
        assert columnas["version"]["tipo"] == "INTEGER"
        assert columnas["version"]["pk"] == 1
        assert columnas["contenido"]["tipo"] == "TEXT"
        assert columnas["contenido"]["notnull"] == 1
        assert columnas["creado_en"]["tipo"] == "TEXT"
        assert columnas["creado_en"]["notnull"] == 1

    def test_perfil_version_usa_autoincrement(self, conexion):
        migrar(conexion)
        sql = conexion.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='perfil_version'"
        ).fetchone()[0]
        assert "AUTOINCREMENT" in sql.upper()

    def test_columnas_perfil_activo(self, conexion):
        migrar(conexion)
        columnas = _columnas(conexion, "perfil_activo")
        assert set(columnas) == {"id", "version"}
        assert columnas["id"]["tipo"] == "INTEGER"
        assert columnas["id"]["pk"] == 1
        assert columnas["version"]["tipo"] == "INTEGER"
        assert columnas["version"]["notnull"] == 1

    def test_clave_foranea_hacia_perfil_version(self, conexion):
        migrar(conexion)
        claves = conexion.execute(
            "PRAGMA foreign_key_list(perfil_activo)"
        ).fetchall()
        assert len(claves) == 1
        assert claves[0]["table"] == "perfil_version"
        assert claves[0]["from"] == "version"
        assert claves[0]["to"] == "version"
        assert str(claves[0]["on_delete"]).upper() == "RESTRICT"


# ---------------------------------------------------------------------------
# Restricciones y monotonicidad
# ---------------------------------------------------------------------------

class TestRestricciones:
    """Las restricciones del esquema conceptual rechazan datos inválidos."""

    def test_autoincrement_no_reutiliza_version_borrada(self, conexion):
        migrar(conexion)
        assert _insertar_version(conexion) == 1
        assert _insertar_version(conexion) == 2
        conexion.execute("DELETE FROM perfil_version WHERE version = 2")
        assert _insertar_version(conexion) == 3
        versiones = [
            fila[0]
            for fila in conexion.execute(
                "SELECT version FROM perfil_version ORDER BY version"
            ).fetchall()
        ]
        assert versiones == [1, 3]

    def test_check_id_igual_a_uno_rechaza_otro_id(self, conexion):
        migrar(conexion)
        assert _insertar_version(conexion) == 1
        with pytest.raises(sqlite3.IntegrityError):
            conexion.execute(
                "INSERT INTO perfil_activo (id, version) VALUES (2, 1)"
            )

    def test_clave_foranea_rechaza_version_inexistente(self, conexion):
        migrar(conexion)
        assert conexion.execute("PRAGMA foreign_keys;").fetchone()[0] != 0
        with pytest.raises(sqlite3.IntegrityError):
            conexion.execute(
                "INSERT INTO perfil_activo (id, version) VALUES (1, 999)"
            )


# ---------------------------------------------------------------------------
# Tabla de versión y aislamiento del esquema
# ---------------------------------------------------------------------------

class TestTablaVersion:
    """La versión del esquema se guarda en la tabla propia del perfil."""

    def test_version_registrada_con_applied_at(self, conexion):
        version = migrar(conexion)
        assert version == len(MIGRACIONES)
        fila = conexion.execute(
            "SELECT version, applied_at FROM schema_version_perfil "
            "WHERE version = ?",
            (len(MIGRACIONES),),
        ).fetchone()
        assert fila is not None
        assert fila["version"] == len(MIGRACIONES)
        assert fila["applied_at"]

    def test_obtener_version_actual(self, conexion):
        assert obtener_version_actual(conexion) == 0
        migrar(conexion)
        assert obtener_version_actual(conexion) == len(MIGRACIONES)

    def test_no_existe_schema_version_ni_ofertas(self, conexion):
        migrar(conexion)
        tablas = _tablas(conexion)
        assert "schema_version" not in tablas
        assert "ofertas" not in tablas


# ---------------------------------------------------------------------------
# Idempotencia
# ---------------------------------------------------------------------------

class TestIdempotencia:
    """Un fichero ya migrado no reejecuta ninguna migración."""

    def test_no_reejecuta_y_conserva_aplicado_en(self, conexion):
        version_1 = migrar(conexion)
        conexion.execute(
            "UPDATE schema_version_perfil SET applied_at = 'ya-estaba' "
            "WHERE version = ?",
            (version_1,),
        )
        version_2 = migrar(conexion)
        assert version_2 == version_1
        fila = conexion.execute(
            "SELECT applied_at FROM schema_version_perfil WHERE version = ?",
            (version_1,),
        ).fetchone()
        assert fila["applied_at"] == "ya-estaba"

    def test_migrar_dos_veces_no_falla(self, conexion):
        migrar(conexion)
        migrar(conexion)


# ---------------------------------------------------------------------------
# Errores controlados: versión futura, fichero ajeno y conexión no utilizable
# ---------------------------------------------------------------------------

class TestErroresControlados:
    """Los ficheros problemáticos producen error sin sobrescribirse."""

    def test_version_futura_no_modifica_el_fichero(self, ruta_db):
        conn = abrir_conexion(ruta_db)
        try:
            migrar(conn)
            conn.execute(
                "INSERT INTO schema_version_perfil (version, applied_at) "
                "VALUES (999, 'futuro')"
            )
        finally:
            conn.close()

        bytes_antes = ruta_db.read_bytes()

        conn_2 = abrir_conexion(ruta_db)
        try:
            with pytest.raises(ErrorMigracion, match="versión futura"):
                migrar(conn_2)
        finally:
            conn_2.close()

        assert ruta_db.read_bytes() == bytes_antes

        conn_3 = abrir_conexion(ruta_db)
        try:
            fila = conn_3.execute(
                "SELECT MAX(version) FROM schema_version_perfil"
            ).fetchone()
            assert fila[0] == 999
        finally:
            conn_3.close()

    def test_fichero_no_sqlite_no_se_sobrescribe(self, tmp_path):
        ruta = tmp_path / "corrupto.db"
        contenido = b"esto no es una base de datos SQLite"
        ruta.write_bytes(contenido)

        conn = sqlite3.connect(str(ruta))
        try:
            with pytest.raises(ErrorMigracion):
                migrar(conn)
        finally:
            conn.close()

        assert ruta.read_bytes() == contenido

    def test_conexion_no_utilizable_produce_error_controlado(self, ruta_db):
        conn = abrir_conexion(ruta_db)
        conn.close()
        with pytest.raises(ErrorMigracion):
            migrar(conn)


# ---------------------------------------------------------------------------
# Migración fallida
# ---------------------------------------------------------------------------

class TestMigracionFallida:
    """Una migración que falla deja el esquema en su estado anterior."""

    def test_deshace_la_migracion_y_conserva_la_version(self, conexion):
        assert migrar(conexion) == 1

        from source.api.perfil import migrations as mod

        def _migracion_fallida(c):
            c.execute("CREATE TABLE tabla_efimera (id INTEGER)")
            raise RuntimeError("fallo intencionado")

        originales = mod.MIGRACIONES
        mod.MIGRACIONES = list(originales) + [_migracion_fallida]
        try:
            with pytest.raises(ErrorMigracion, match="fallo intencionado"):
                migrar(conexion)
        finally:
            mod.MIGRACIONES = originales

        assert "tabla_efimera" not in _tablas(conexion)
        assert obtener_version_actual(conexion) == 1
