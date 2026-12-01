"""Pruebas unitarias del migrador de la caché propia del encaje.

Comprueban sobre ``tmp_path`` el esquema inicial de ``source.api.encaje.migrations``
y su migrador secuencial y transaccional: las seis tablas con sus columnas,
claves e índices; el ``CHECK`` de rango de la puntuación; los ``NOT NULL`` del
encaje; la clave foránea de ``tareas_fallos`` y su borrado en cascada;
``control_perfil`` con una sola fila; la tabla de versión del fichero propio;
la ausencia de cualquier tabla ``ofertas``; la no reejecución de un fichero ya
migrado; y los errores controlados de versión futura, fichero corrupto o no
abrible y migración fallida, sin sobrescribir el fichero (DEC-001, DEC-003,
DEC-016, SUP-001, ALT-012, NFR-004).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from source.api.encaje import migrations
from source.api.encaje.connection import abrir_conexion_cache
from source.api.encaje.migrations import (
    MIGRACIONES,
    ErrorMigracion,
    migrar,
    migrar_cache,
    obtener_version_actual,
)

_VERSION_ESPERADA = len(MIGRACIONES)

_COLUMNAS_ESPERADAS = {
    "schema_version": {"version", "applied_at"},
    "encajes": {
        "comunidad",
        "codigo",
        "version_perfil",
        "modelo_encaje",
        "version_prompt",
        "evaluable",
        "puntuacion",
        "motivo",
        "texto_hash",
        "creado_en",
    },
    "embedding_texto_hash": {
        "comunidad",
        "codigo",
        "modelo",
        "version_modelo",
        "hash_texto",
        "generado_en",
    },
    "tareas": {
        "id",
        "tipo",
        "estado",
        "total",
        "procesadas",
        "exitos",
        "fallos",
        "creado_en",
        "finalizada_en",
    },
    "tareas_fallos": {"tarea_id", "comunidad", "codigo", "error", "timestamp"},
    "control_perfil": {
        "id",
        "ultima_version_perfil",
        "recalc_pendiente",
        "actualizado_en",
    },
}

_CLAVE_ENCAJE = {
    "comunidad": "Cantabria",
    "codigo": "OF-1",
    "version_perfil": 3,
    "modelo_encaje": "llama3.1:8b",
    "version_prompt": 1,
    "evaluable": 1,
    "puntuacion": 7,
    "motivo": "Encaja por sector y municipio.",
    "texto_hash": "hash-del-texto",
    "creado_en": "2026-11-30T10:00:00+00:00",
}


def _tablas(ruta: Path) -> set[str]:
    """Devuelve los nombres de las tablas del fichero de la caché."""
    with abrir_conexion_cache(ruta) as conexion:
        return {
            fila["name"]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            )
        }


def _columnas(ruta: Path, tabla: str) -> set[str]:
    """Devuelve las columnas de una tabla de la caché."""
    with abrir_conexion_cache(ruta) as conexion:
        return {
            fila["name"]
            for fila in conexion.execute(f"PRAGMA table_info({tabla});")
        }


def _insertar_encaje(
    conexion: sqlite3.Connection, **cambios: object
) -> None:
    """Inserta un encaje con los valores indicados sobre los de referencia."""
    valores = {**_CLAVE_ENCAJE, **cambios}
    columnas = ", ".join(valores)
    huecos = ", ".join("?" for _ in valores)
    conexion.execute(
        f"INSERT INTO encajes ({columnas}) VALUES ({huecos});",
        tuple(valores.values()),
    )


def _crear_tarea(conexion: sqlite3.Connection, identificador: str) -> None:
    """Inserta una tarea con su progreso inicial."""
    conexion.execute(
        "INSERT INTO tareas (id, tipo, estado, total, procesadas, exitos, "
        "fallos, creado_en, finalizada_en) "
        "VALUES (?, 'embeddings', 'en_curso', 2, 0, 0, 0, ?, NULL);",
        (identificador, "2026-11-30T10:00:00+00:00"),
    )


def _insertar_fallo(
    conexion: sqlite3.Connection, tarea_id: str, codigo: str = "OF-1"
) -> None:
    """Inserta un fallo de tarea."""
    conexion.execute(
        "INSERT INTO tareas_fallos (tarea_id, comunidad, codigo, error, "
        "timestamp) VALUES (?, 'Cantabria', ?, 'ERROR_EMBEDDING', ?);",
        (tarea_id, codigo, "2026-11-30T10:00:00+00:00"),
    )


def test_migrar_crea_las_seis_tablas_con_sus_columnas(tmp_path: Path) -> None:
    """Desde cero existen las seis tablas del diseño con sus columnas."""
    ruta = tmp_path / "nueva" / "job_emcan_encaje.db"

    assert migrar_cache(ruta) == _VERSION_ESPERADA
    assert ruta.is_file()

    tablas = _tablas(ruta)
    assert set(_COLUMNAS_ESPERADAS) <= tablas

    for tabla, columnas in _COLUMNAS_ESPERADAS.items():
        assert _columnas(ruta, tabla) == columnas

    with abrir_conexion_cache(ruta) as conexion:
        indices = {
            fila["name"]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            )
        }
    assert {
        "idx_encajes_oferta",
        "idx_encajes_version",
        "idx_tareas_fallos_tarea",
    } <= indices


def test_claves_primarias_del_esquema(tmp_path: Path) -> None:
    """Las claves primarias del diseño están declaradas en cada tabla."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        clave_encajes = {
            fila["name"]
            for fila in conexion.execute("PRAGMA table_info(encajes);")
            if fila["pk"] > 0
        }
        clave_hash = {
            fila["name"]
            for fila in conexion.execute(
                "PRAGMA table_info(embedding_texto_hash);"
            )
            if fila["pk"] > 0
        }
        clave_control = {
            fila["name"]
            for fila in conexion.execute(
                "PRAGMA table_info(control_perfil);"
            )
            if fila["pk"] > 0
        }

    assert clave_encajes == {
        "comunidad",
        "codigo",
        "version_perfil",
        "modelo_encaje",
        "version_prompt",
    }
    assert clave_hash == {"comunidad", "codigo", "modelo", "version_modelo"}
    assert clave_control == {"id"}


def test_puntuacion_fuera_de_rango_se_rechaza(tmp_path: Path) -> None:
    """El ``CHECK`` rechaza -1 y 11 y acepta 0, 7 y 10."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        for fuera in (-1, 11):
            with pytest.raises(sqlite3.IntegrityError):
                _insertar_encaje(conexion, puntuacion=fuera)

        for indice, valida in enumerate((0, 7, 10), start=1):
            _insertar_encaje(
                conexion, codigo=f"OF-{indice}", puntuacion=valida
            )

        total = conexion.execute("SELECT COUNT(*) FROM encajes;").fetchone()[0]
    assert total == 3


def test_puntuacion_nula_es_admisible(tmp_path: Path) -> None:
    """Un encaje no evaluable se guarda con la puntuación a nulo."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        _insertar_encaje(conexion, evaluable=0, puntuacion=None)
        fila = conexion.execute(
            "SELECT evaluable, puntuacion FROM encajes;"
        ).fetchone()

    assert fila["evaluable"] == 0
    assert fila["puntuacion"] is None


@pytest.mark.parametrize("columna", ["evaluable", "motivo", "texto_hash"])
def test_columnas_no_nulas_del_encaje(
    tmp_path: Path, columna: str
) -> None:
    """``evaluable``, ``motivo`` y ``texto_hash`` rechazan un nulo."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        with pytest.raises(sqlite3.IntegrityError):
            _insertar_encaje(conexion, **{columna: None})


def test_clave_foranea_y_borrado_en_cascada(tmp_path: Path) -> None:
    """Un fallo exige una tarea existente y desaparece al borrar su tarea."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        assert conexion.execute("PRAGMA foreign_keys;").fetchone()[0] != 0

        with pytest.raises(sqlite3.IntegrityError):
            _insertar_fallo(conexion, "tarea-inexistente")

        _crear_tarea(conexion, "tarea-1")
        _insertar_fallo(conexion, "tarea-1")
        assert (
            conexion.execute(
                "SELECT COUNT(*) FROM tareas_fallos;"
            ).fetchone()[0]
            == 1
        )

        conexion.execute("DELETE FROM tareas WHERE id = 'tarea-1';")
        assert (
            conexion.execute(
                "SELECT COUNT(*) FROM tareas_fallos;"
            ).fetchone()[0]
            == 0
        )


def test_control_perfil_solo_admite_id_uno(tmp_path: Path) -> None:
    """``control_perfil`` rechaza cualquier fila con ``id`` distinto de 1."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        conexion.execute(
            "INSERT INTO control_perfil (id, ultima_version_perfil, "
            "recalc_pendiente, actualizado_en) VALUES (1, 3, 0, ?);",
            ("2026-11-30T10:00:00+00:00",),
        )
        for identificador in (2, 0):
            with pytest.raises(sqlite3.IntegrityError):
                conexion.execute(
                    "INSERT INTO control_perfil (id, actualizado_en) "
                    "VALUES (?, ?);",
                    (identificador, "2026-11-30T10:00:00+00:00"),
                )

        total = conexion.execute(
            "SELECT COUNT(*) FROM control_perfil;"
        ).fetchone()[0]
    assert total == 1


def test_schema_version_refleja_la_version_aplicada(tmp_path: Path) -> None:
    """``schema_version`` guarda la versión esperada con su ``applied_at``."""
    ruta = tmp_path / "cache.db"

    assert migrar_cache(ruta) == _VERSION_ESPERADA

    with abrir_conexion_cache(ruta) as conexion:
        filas = list(
            conexion.execute(
                "SELECT version, applied_at FROM schema_version;"
            )
        )

    versiones = [fila["version"] for fila in filas]
    assert versiones and max(versiones) == _VERSION_ESPERADA
    for fila in filas:
        applied_at = fila["applied_at"]
        assert applied_at
        assert datetime.fromisoformat(applied_at).tzinfo is not None


def test_el_esquema_propio_no_contiene_tabla_ofertas(tmp_path: Path) -> None:
    """El fichero propio no duplica la tabla ``ofertas`` de api-persistencia."""
    ruta = tmp_path / "cache.db"
    migrar_cache(ruta)

    tablas = _tablas(ruta)

    assert "ofertas" not in tablas
    assert set(_COLUMNAS_ESPERADAS) <= tablas


def test_fichero_ya_migrado_no_reejecuta_nada(tmp_path: Path) -> None:
    """Migrar dos veces no ejecuta migraciones nuevas ni cambia la versión."""
    ruta = tmp_path / "cache.db"

    version_primera = migrar_cache(ruta)
    with abrir_conexion_cache(ruta) as conexion:
        antes = [
            tuple(fila)
            for fila in conexion.execute(
                "SELECT version, applied_at FROM schema_version;"
            )
        ]

    version_segunda = migrar_cache(ruta)

    with abrir_conexion_cache(ruta) as conexion:
        despues = [
            tuple(fila)
            for fila in conexion.execute(
                "SELECT version, applied_at FROM schema_version;"
            )
        ]

    assert version_primera == version_segunda == _VERSION_ESPERADA
    assert antes == despues
    assert [version for version, _ in despues] == list(
        range(1, _VERSION_ESPERADA + 1)
    )


def test_migrar_y_version_sobre_una_conexion_abierta(tmp_path: Path) -> None:
    """``migrar`` y ``obtener_version_actual`` funcionan sobre una conexión."""
    ruta = tmp_path / "cache.db"

    with abrir_conexion_cache(ruta) as conexion:
        assert obtener_version_actual(conexion) == 0
        assert migrar(conexion) == _VERSION_ESPERADA
        assert obtener_version_actual(conexion) == _VERSION_ESPERADA


def test_obtener_version_actual_no_crea_tablas(tmp_path: Path) -> None:
    """Leer la versión de un fichero vacío no modifica el esquema."""
    ruta = tmp_path / "vacia.db"

    with abrir_conexion_cache(ruta) as conexion:
        assert obtener_version_actual(conexion) == 0

    assert _tablas(ruta) == set()


def test_version_futura_es_error_sin_modificar_el_fichero(
    tmp_path: Path,
) -> None:
    """Una versión superior aborta con error y deja el esquema como estaba."""
    ruta = tmp_path / "futura.db"
    version_futura = _VERSION_ESPERADA + 1

    conexion = sqlite3.connect(ruta)
    try:
        conexion.execute(
            "CREATE TABLE schema_version ("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
        )
        conexion.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?);",
            (version_futura, "2026-11-30T10:00:00+00:00"),
        )
        conexion.commit()
    finally:
        conexion.close()

    with pytest.raises(ErrorMigracion) as excinfo:
        migrar_cache(ruta)

    assert excinfo.value.motivo == migrations.MOTIVO_VERSION_FUTURA

    tablas = _tablas(ruta)
    with abrir_conexion_cache(ruta) as conexion:
        version = conexion.execute(
            "SELECT MAX(version) FROM schema_version;"
        ).fetchone()[0]

    assert tablas == {"schema_version"}
    assert version == version_futura


def test_fichero_no_sqlite_es_error_sin_sobrescribir(tmp_path: Path) -> None:
    """Un fichero que no es SQLite produce error y conserva su contenido."""
    ruta = tmp_path / "corrupta.db"
    contenido = b"x" * 4096
    ruta.write_bytes(contenido)

    with pytest.raises(ErrorMigracion) as excinfo:
        migrar_cache(ruta)

    assert excinfo.value.motivo == migrations.MOTIVO_NO_VALIDO
    assert ruta.read_bytes() == contenido


def test_fichero_no_abrible_es_error_controlado(tmp_path: Path) -> None:
    """Un fichero que no se puede crear produce error y no deja restos."""
    bloqueante = tmp_path / "bloqueante"
    bloqueante.write_text("no es un directorio", encoding="utf-8")
    ruta = bloqueante / "cache.db"

    with pytest.raises(ErrorMigracion) as excinfo:
        migrar_cache(ruta)

    assert excinfo.value.motivo == migrations.MOTIVO_NO_ABRIBLE
    assert not ruta.exists()


def _migracion_rota(conexion: sqlite3.Connection) -> None:
    """Migración de prueba que crea una tabla y falla a mitad."""
    conexion.execute("CREATE TABLE esquema_a_medias (id INTEGER PRIMARY KEY);")
    conexion.execute("CREATE TABLE esto_no_es_sql (")


def test_migracion_fallida_deja_el_estado_anterior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Una migración que falla se deshace y conserva la versión anterior."""
    ruta = tmp_path / "cache.db"
    monkeypatch.setattr(
        migrations, "MIGRACIONES", [migrations.MIGRACIONES[0], _migracion_rota]
    )

    with pytest.raises(ErrorMigracion) as excinfo:
        migrar_cache(ruta)

    assert excinfo.value.motivo == migrations.MOTIVO_FALLO_MIGRACION

    tablas = _tablas(ruta)
    with abrir_conexion_cache(ruta) as conexion:
        version = obtener_version_actual(conexion)

    assert version == 1
    assert {"encajes", "tareas"} <= tablas
    assert "esquema_a_medias" not in tablas
