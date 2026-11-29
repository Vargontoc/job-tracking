"""Pruebas unitarias de la conexión SQLite por operación del perfil."""

import os
import sqlite3
import threading
from pathlib import Path

import pytest

from source.api.perfil.connection import (
    ErrorAlmacenamiento,
    abrir_conexion,
    conexion_lectura,
    transaccion_escritura,
)

RAIZ_PROYECTO = Path(__file__).resolve().parents[2]
RUTA_PERSISTENCIA = RAIZ_PROYECTO / "data" / "job_emcan.db"
RUTA_MODULO = RAIZ_PROYECTO / "source" / "api" / "perfil" / "connection.py"


def _crear_tabla(ruta: Path) -> None:
    """Crea la tabla de prueba con una transacción de escritura del perfil."""
    with transaccion_escritura(ruta, 5000) as conexion:
        conexion.execute(
            "CREATE TABLE IF NOT EXISTS escrituras ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "hilo TEXT NOT NULL, "
            "valor INTEGER NOT NULL);"
        )


def _contar_escrituras(ruta: Path) -> int:
    """Cuenta las filas de la tabla de prueba con una conexión de lectura."""
    with conexion_lectura(ruta, 5000) as conexion:
        return conexion.execute("SELECT COUNT(*) FROM escrituras;").fetchone()[0]


def test_crea_directorio_y_fichero_sqlite(tmp_path) -> None:
    """Con una ruta inexistente, la operación crea el directorio y el fichero."""
    ruta = tmp_path / "nuevo" / "perfil.db"
    assert not ruta.exists()

    _crear_tabla(ruta)

    assert ruta.parent.is_dir()
    assert ruta.is_file()


def test_journal_mode_es_wal_tras_la_operacion(tmp_path) -> None:
    """PRAGMA journal_mode devuelve wal incluso en una conexión posterior."""
    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)

    with conexion_lectura(ruta, 5000) as conexion:
        modo = conexion.execute("PRAGMA journal_mode;").fetchone()[0]

    assert str(modo).lower() == "wal"


def test_busy_timeout_usa_el_valor_configurado(tmp_path) -> None:
    """PRAGMA busy_timeout devuelve el valor pedido en cada conexión."""
    ruta = tmp_path / "perfil.db"

    with conexion_lectura(ruta, 1234) as conexion:
        assert conexion.execute("PRAGMA busy_timeout;").fetchone()[0] == 1234

    with conexion_lectura(ruta, 5000) as conexion:
        assert conexion.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000


def test_foreign_keys_activo_en_la_conexion(tmp_path) -> None:
    """PRAGMA foreign_keys devuelve un valor distinto de cero."""
    ruta = tmp_path / "perfil.db"

    with conexion_lectura(ruta, 5000) as conexion:
        assert conexion.execute("PRAGMA foreign_keys;").fetchone()[0] != 0


def test_row_factory_permite_acceso_por_nombre(tmp_path) -> None:
    """La conexión usa sqlite3.Row y permite leer columnas por su nombre."""
    ruta = tmp_path / "perfil.db"

    with conexion_lectura(ruta, 5000) as conexion:
        fila = conexion.execute("SELECT 7 AS valor;").fetchone()

    assert fila["valor"] == 7


def test_escritura_confirmada_persiste(tmp_path) -> None:
    """Una escritura dentro del contexto confirmado queda persistida."""
    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)

    with transaccion_escritura(ruta, 5000) as conexion:
        conexion.execute(
            "INSERT INTO escrituras (hilo, valor) VALUES ('a', 1);"
        )

    assert _contar_escrituras(ruta) == 1


def test_escritura_deshecha_no_persiste(tmp_path) -> None:
    """Una excepción dentro del contexto deshace la escritura y se propaga."""
    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)

    with pytest.raises(ValueError):
        with transaccion_escritura(ruta, 5000) as conexion:
            conexion.execute(
                "INSERT INTO escrituras (hilo, valor) VALUES ('b', 2);"
            )
            raise ValueError("fallo simulado durante la transacción")

    assert _contar_escrituras(ruta) == 0


def test_no_queda_conexion_abierta_tras_la_operacion(tmp_path) -> None:
    """Tras cada operación se puede renombrar el fichero (no hay conexión abierta)."""
    ruta = tmp_path / "perfil.db"
    destino = tmp_path / "renombrado.db"
    _crear_tabla(ruta)

    os.replace(ruta, destino)

    assert destino.is_file()
    assert not ruta.exists()


def test_no_toca_el_sqlite_de_persistencia(tmp_path) -> None:
    """Las operaciones del perfil no crean ni modifican data/job_emcan.db."""
    estado_antes = None
    if RUTA_PERSISTENCIA.exists():
        stat = RUTA_PERSISTENCIA.stat()
        estado_antes = (stat.st_mtime_ns, stat.st_size)

    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)
    with transaccion_escritura(ruta, 5000) as conexion:
        conexion.execute("INSERT INTO escrituras (hilo, valor) VALUES ('c', 3);")

    if estado_antes is None:
        assert not RUTA_PERSISTENCIA.exists()
    else:
        stat = RUTA_PERSISTENCIA.stat()
        assert (stat.st_mtime_ns, stat.st_size) == estado_antes


def test_dos_escritores_concurrentes_sin_error_no_controlado(tmp_path) -> None:
    """Dos hilos escriben sin SQLITE_BUSY sin control ni datos corruptos (ALT-012)."""
    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)

    num_hilos = 2
    inserciones_por_hilo = 5
    barrera = threading.Barrier(num_hilos)
    errores: list[BaseException] = []
    exitos = [0] * num_hilos

    def escritor(indice: int) -> None:
        barrera.wait()
        for valor in range(inserciones_por_hilo):
            try:
                with transaccion_escritura(ruta, 5000) as conexion:
                    conexion.execute(
                        "INSERT INTO escrituras (hilo, valor) VALUES (?, ?);",
                        (f"hilo-{indice}", valor),
                    )
            except BaseException as error:  # noqa: BLE001
                errores.append(error)
                return
            exitos[indice] += 1

    hilos = [
        threading.Thread(target=escritor, args=(indice,))
        for indice in range(num_hilos)
    ]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join(timeout=30)

    assert not any(hilo.is_alive() for hilo in hilos)
    for error in errores:
        assert isinstance(error, ErrorAlmacenamiento), (
            f"Error SQLite no controlado: {error!r}"
        )
    assert _contar_escrituras(ruta) == sum(exitos)


def test_error_de_sqlite_se_traduce_en_error_controlado(tmp_path) -> None:
    """Abrir sobre un directorio produce ErrorAlmacenamiento, no el error bruto."""
    directorio = tmp_path / "directorio"
    directorio.mkdir()

    with pytest.raises(ErrorAlmacenamiento) as info:
        abrir_conexion(directorio, 5000)

    assert isinstance(info.value.__cause__, (sqlite3.Error, OSError))


def test_error_sqlite_durante_la_transaccion_se_traduce(tmp_path) -> None:
    """Un error SQLite dentro del bloque se traduce y deshace la escritura."""
    ruta = tmp_path / "perfil.db"
    _crear_tabla(ruta)

    with pytest.raises(ErrorAlmacenamiento) as info:
        with transaccion_escritura(ruta, 5000) as conexion:
            conexion.execute(
                "INSERT INTO escrituras (hilo, valor) VALUES ('d', 4);"
            )
            conexion.execute("INSERT INTO tabla_inexistente VALUES (1);")

    assert isinstance(info.value.__cause__, sqlite3.Error)
    assert _contar_escrituras(ruta) == 0


def test_la_escritura_usa_begin_immediate() -> None:
    """El contexto de escritura adquiere el bloqueo con BEGIN IMMEDIATE."""
    codigo = RUTA_MODULO.read_text(encoding="utf-8")

    assert "BEGIN IMMEDIATE" in codigo


def test_no_abre_conexiones_de_red() -> None:
    """El componente no importa módulos de red ni exige servidor de base de datos."""
    codigo = RUTA_MODULO.read_text(encoding="utf-8")

    for modulo in ("socket", "httpx", "requests", "urllib"):
        assert f"import {modulo}" not in codigo
