"""Pruebas unitarias de las conexiones SQLite por operación del encaje.

Comprueban las tres factorías de ``source.api.encaje.connection`` sobre
``tmp_path``: la caché crea el directorio y el fichero, activa WAL, el
``busy_timeout`` configurado y ``foreign_keys``; la lectura del fichero de
ofertas es de solo lectura, no crea el fichero y distingue un SQLite sin la
tabla ``ofertas`` y un fichero no válido; la escritura del embedding abre en
modo escritura; las transacciones confirman o deshacen; no queda ninguna
conexión abierta; dos escritores concurrentes se serializan; un
``SQLITE_BUSY`` agotado y un fallo de escritura se traducen a un error
controlado; y no se abre ni se altera el SQLite de ``api-perfil`` ni el de
``api-historico`` (DEC-001, DEC-009, SUP-001, ALT-011, ALT-013, ALT-014).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import pytest

from source.api.encaje.connection import (
    MOTIVO_INEXISTENTE,
    MOTIVO_NO_VALIDO,
    MOTIVO_OCUPADO,
    MOTIVO_SIN_TABLA_OFERTAS,
    ErrorAlmacenamiento,
    abrir_conexion_cache,
    abrir_conexion_escritura_embedding,
    abrir_conexion_lectura_ofertas,
    transaccion_escritura,
)

_ESQUEMA_OFERTAS = """
CREATE TABLE ofertas (
    comunidad TEXT NOT NULL,
    codigo TEXT NOT NULL,
    estado TEXT,
    interesada INTEGER,
    ocupacion TEXT,
    municipio TEXT,
    provincia TEXT,
    texto_libre TEXT,
    contacto TEXT,
    embedding BLOB,
    embedding_model_name TEXT,
    embedding_model_version TEXT,
    embedding_dim INTEGER,
    fecha_ultima_actualizacion TEXT,
    fecha_alta TEXT,
    fecha_cierre TEXT,
    fecha_inicio_difusion TEXT,
    fecha_fin_difusion TEXT,
    PRIMARY KEY (comunidad, codigo)
);
"""


def _crear_bd_ofertas(ruta: Path) -> None:
    """Crea un SQLite mínimo con la tabla ``ofertas`` y una fila."""
    conexion = sqlite3.connect(ruta)
    try:
        conexion.executescript(_ESQUEMA_OFERTAS)
        conexion.execute(
            "INSERT INTO ofertas (comunidad, codigo, texto_libre) "
            "VALUES ('Cantabria', 'OF-1', 'Texto de prueba');"
        )
        conexion.commit()
    finally:
        conexion.close()


def _crear_bd_cache(ruta: Path) -> None:
    """Crea la tabla de prueba de la caché con SQLite estándar."""
    conexion = sqlite3.connect(ruta)
    try:
        conexion.execute(
            "CREATE TABLE prueba ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "valor TEXT NOT NULL"
            ");"
        )
        conexion.commit()
    finally:
        conexion.close()


def _contar_valores(ruta: Path) -> int:
    """Cuenta las filas de la tabla de prueba de la caché."""
    with abrir_conexion_cache(ruta, 5000) as conexion:
        return conexion.execute("SELECT COUNT(*) FROM prueba;").fetchone()[0]


def test_cache_crea_directorio_fichero_y_pragmas(tmp_path: Path) -> None:
    """La caché crea el directorio y el fichero con WAL y sus pragmas."""
    ruta = tmp_path / "nueva" / "job_emcan_encaje.db"

    with abrir_conexion_cache(ruta, 3500) as conexion:
        assert isinstance(conexion, sqlite3.Connection)
        assert conexion.row_factory is sqlite3.Row
        assert conexion.isolation_level is None
        assert conexion.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conexion.execute("PRAGMA busy_timeout;").fetchone()[0] == 3500
        assert conexion.execute("PRAGMA foreign_keys;").fetchone()[0] != 0

    assert ruta.is_file()


def test_cache_fichero_no_valido_es_error_controlado(tmp_path: Path) -> None:
    """Un fichero que no es SQLite se traduce a un error con motivo."""
    ruta = tmp_path / "cache_rota.db"
    ruta.write_bytes(b"x" * 4096)

    with pytest.raises(ErrorAlmacenamiento) as excinfo:
        with abrir_conexion_cache(ruta, 5000):
            pytest.fail("no debería abrir un fichero que no es SQLite")

    assert excinfo.value.motivo == MOTIVO_NO_VALIDO


def test_lectura_ofertas_rechaza_escritura(tmp_path: Path) -> None:
    """La conexión de lectura no permite escribir y no inserta nada.

    El rechazo lo produce SQLite y el contexto no lo transforma: los errores
    del bloque ``with`` se propagan tal cual para que el llamador los
    distinga.
    """
    ruta = tmp_path / "job_emcan.db"
    _crear_bd_ofertas(ruta)

    with pytest.raises(sqlite3.OperationalError):
        with abrir_conexion_lectura_ofertas(ruta) as conexion:
            conexion.execute(
                "INSERT INTO ofertas (comunidad, codigo) "
                "VALUES ('Cantabria', 'OF-2');"
            )

    with abrir_conexion_lectura_ofertas(ruta) as conexion:
        total = conexion.execute(
            "SELECT COUNT(*) FROM ofertas WHERE codigo = 'OF-2';"
        ).fetchone()[0]
    assert total == 0


def test_lectura_ofertas_no_crea_fichero_inexistente(tmp_path: Path) -> None:
    """La lectura de un fichero inexistente es un error controlado sin crearlo."""
    ruta = tmp_path / "no_existe.db"

    with pytest.raises(ErrorAlmacenamiento) as excinfo:
        with abrir_conexion_lectura_ofertas(ruta):
            pytest.fail("no debería abrir un fichero inexistente")

    assert excinfo.value.motivo == MOTIVO_INEXISTENTE
    assert not ruta.exists()


def test_lectura_ofertas_sin_tabla_es_error_distinguible(tmp_path: Path) -> None:
    """Un SQLite válido sin la tabla ``ofertas`` produce un error distinguible."""
    ruta = tmp_path / "sin_ofertas.db"
    conexion = sqlite3.connect(ruta)
    try:
        conexion.execute("CREATE TABLE otra (id INTEGER PRIMARY KEY);")
        conexion.commit()
    finally:
        conexion.close()

    with pytest.raises(ErrorAlmacenamiento) as excinfo:
        with abrir_conexion_lectura_ofertas(ruta):
            pytest.fail("no debería abrir un SQLite sin la tabla ofertas")

    assert excinfo.value.motivo == MOTIVO_SIN_TABLA_OFERTAS


def test_lectura_ofertas_fichero_no_valido(tmp_path: Path) -> None:
    """Un fichero que no es SQLite produce un error controlado distinguible."""
    ruta = tmp_path / "no_sqlite.db"
    ruta.write_bytes(b"x" * 4096)

    with pytest.raises(ErrorAlmacenamiento) as excinfo:
        with abrir_conexion_lectura_ofertas(ruta):
            pytest.fail("no debería abrir un fichero que no es SQLite")

    assert excinfo.value.motivo == MOTIVO_NO_VALIDO


def test_escritura_confirmada_persiste(tmp_path: Path) -> None:
    """Una transacción confirmada deja el cambio persistido."""
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    with abrir_conexion_cache(ruta, 5000) as conexion:
        with transaccion_escritura(conexion):
            conexion.execute(
                "INSERT INTO prueba (valor) VALUES ('confirmado');"
            )

    assert _contar_valores(ruta) == 1


def test_escritura_deshecha_no_persiste(tmp_path: Path) -> None:
    """Una excepción en el bloque deshace la transacción y no deja cambios."""
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    with pytest.raises(RuntimeError):
        with abrir_conexion_cache(ruta, 5000) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(
                    "INSERT INTO prueba (valor) VALUES ('deshecho');"
                )
                raise RuntimeError("fallo simulado")

    assert _contar_valores(ruta) == 0


def test_error_del_cuerpo_se_propaga_sin_traducir(tmp_path: Path) -> None:
    """Un error del bloque ``with`` no se oculta como ErrorAlmacenamiento.

    El contexto solo traduce los fallos de apertura y configuración: un
    ``sqlite3.IntegrityError`` del SQL del llamador llega intacto para que el
    repositorio pueda distinguirlo.
    """
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    with pytest.raises(sqlite3.IntegrityError):
        with abrir_conexion_cache(ruta, 5000) as conexion:
            conexion.execute("INSERT INTO prueba (valor) VALUES (NULL);")


def test_fallo_sqlite_deshace_transaccion(tmp_path: Path) -> None:
    """Un error de SQLite se traduce y deshace la transacción completa."""
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    with pytest.raises(ErrorAlmacenamiento):
        with abrir_conexion_cache(ruta, 5000) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(
                    "INSERT INTO prueba (valor) VALUES ('a medias');"
                )
                conexion.execute(
                    "INSERT INTO tabla_inexistente (valor) VALUES ('fallo');"
                )

    assert _contar_valores(ruta) == 0


def test_escritura_embedding_abre_en_modo_escritura(tmp_path: Path) -> None:
    """La conexión de escritura del embedding actualiza las columnas del vector."""
    ruta = tmp_path / "job_emcan.db"
    _crear_bd_ofertas(ruta)

    with abrir_conexion_escritura_embedding(ruta, 2500) as conexion:
        assert conexion.row_factory is sqlite3.Row
        assert conexion.isolation_level is None
        assert conexion.execute("PRAGMA busy_timeout;").fetchone()[0] == 2500
        with transaccion_escritura(conexion):
            conexion.execute(
                "UPDATE ofertas SET embedding = ? "
                "WHERE comunidad = 'Cantabria' AND codigo = 'OF-1';",
                (b"\x00\x00\x80\x3f",),
            )

    with abrir_conexion_lectura_ofertas(ruta) as conexion:
        guardado = conexion.execute(
            "SELECT embedding FROM ofertas "
            "WHERE comunidad = 'Cantabria' AND codigo = 'OF-1';"
        ).fetchone()[0]
    assert guardado == b"\x00\x00\x80\x3f"


def test_escritura_embedding_no_crea_fichero_inexistente(tmp_path: Path) -> None:
    """La escritura del embedding no crea el fichero de ofertas si falta."""
    ruta = tmp_path / "no_existe.db"

    with pytest.raises(ErrorAlmacenamiento) as excinfo:
        with abrir_conexion_escritura_embedding(ruta, 5000):
            pytest.fail("no debería crear el fichero de ofertas")

    assert excinfo.value.motivo == MOTIVO_INEXISTENTE
    assert not ruta.exists()


def test_no_queda_conexion_abierta(tmp_path: Path) -> None:
    """Tras cada contexto se puede renombrar el fichero en Windows."""
    ruta_cache = tmp_path / "cache.db"
    ruta_ofertas = tmp_path / "job_emcan.db"
    _crear_bd_ofertas(ruta_ofertas)

    with abrir_conexion_cache(ruta_cache, 5000) as conexion:
        conexion.execute("CREATE TABLE prueba (id INTEGER PRIMARY KEY);")

    with abrir_conexion_lectura_ofertas(ruta_ofertas) as conexion:
        conexion.execute("SELECT COUNT(*) FROM ofertas;").fetchone()

    destino_cache = tmp_path / "cache_renombrada.db"
    destino_ofertas = tmp_path / "ofertas_renombradas.db"
    os.replace(ruta_cache, destino_cache)
    os.replace(ruta_ofertas, destino_ofertas)

    assert destino_cache.is_file()
    assert destino_ofertas.is_file()


def test_dos_escritores_concurrentes(tmp_path: Path) -> None:
    """Dos hilos escriben en la caché sin SQLITE_BUSY no controlado."""
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    # Deja la caché en WAL y mantiene una conexión abierta durante la prueba:
    # el cambio de journal_mode y la creación de los ficheros WAL no compiten
    # entre los hilos. Lo que prueba este caso es la escritura concurrente.
    with abrir_conexion_cache(ruta, 5000) as conexion_wal:
        conexion_wal.execute("PRAGMA journal_mode = WAL;").fetchone()

        barrera = threading.Barrier(2)
        errores: list[BaseException] = []

        def escribir(valor: str) -> None:
            try:
                with abrir_conexion_cache(ruta, 5000) as conexion:
                    barrera.wait(timeout=30)
                    with transaccion_escritura(conexion):
                        conexion.execute(
                            "INSERT INTO prueba (valor) VALUES (?);", (valor,)
                        )
            except BaseException as error:  # noqa: BLE001 - se reexpone en el test
                errores.append(error)
                # Si un hilo falla antes de la barrera, no deja al otro
                # esperando hasta el timeout.
                barrera.abort()

        hilos = [
            threading.Thread(target=escribir, args=(f"hilo-{indice}",))
            for indice in range(2)
        ]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=30)

        assert all(not hilo.is_alive() for hilo in hilos)
        assert errores == []
        assert _contar_valores(ruta) == 2


def test_sqlite_busy_agotado_es_error_controlado(tmp_path: Path) -> None:
    """Agotada la espera, un SQLITE_BUSY se traduce a un error con motivo."""
    ruta = tmp_path / "cache.db"
    _crear_bd_cache(ruta)

    with abrir_conexion_cache(ruta, 5000) as bloqueante:
        with transaccion_escritura(bloqueante):
            bloqueante.execute(
                "INSERT INTO prueba (valor) VALUES ('bloqueante');"
            )

            with pytest.raises(ErrorAlmacenamiento) as excinfo:
                with abrir_conexion_cache(ruta, 0) as segunda:
                    with transaccion_escritura(segunda):
                        segunda.execute(
                            "INSERT INTO prueba (valor) VALUES ('segunda');"
                        )

            assert excinfo.value.motivo == MOTIVO_OCUPADO


def test_no_abre_ni_modifica_sqlite_de_perfil_ni_historico(
    tmp_path: Path,
) -> None:
    """Las conexiones del encaje no tocan el SQLite de perfil ni de histórico."""
    perfil = tmp_path / "perfil.db"
    historico = tmp_path / "historico.db"
    for ruta in (perfil, historico):
        conexion = sqlite3.connect(ruta)
        try:
            conexion.execute("CREATE TABLE marca (id INTEGER PRIMARY KEY);")
            conexion.commit()
        finally:
            conexion.close()
        os.utime(ruta, ns=(1_700_000_000_000_000_000,) * 2)

    marca_perfil = perfil.stat().st_mtime_ns
    marca_historico = historico.stat().st_mtime_ns

    ruta_cache = tmp_path / "cache.db"
    ruta_ofertas = tmp_path / "job_emcan.db"
    _crear_bd_ofertas(ruta_ofertas)
    with abrir_conexion_cache(ruta_cache, 5000) as conexion:
        conexion.execute("CREATE TABLE prueba (id INTEGER PRIMARY KEY);")
    with abrir_conexion_lectura_ofertas(ruta_ofertas) as conexion:
        conexion.execute("SELECT COUNT(*) FROM ofertas;").fetchone()

    assert perfil.stat().st_mtime_ns == marca_perfil
    assert historico.stat().st_mtime_ns == marca_historico
    assert not Path(f"{perfil}-wal").exists()
    assert not Path(f"{perfil}-shm").exists()
    assert not Path(f"{historico}-wal").exists()
    assert not Path(f"{historico}-shm").exists()
