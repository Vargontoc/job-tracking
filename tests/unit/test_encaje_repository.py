"""Pruebas unitarias del repositorio de la caché de encajes (TASK-006).

Comprueban sobre un SQLite temporal migrado con ``migrations.migrar_cache`` la
clave de caché de cinco campos, las cuatro reglas de invalidación por hash de
DEC-003, el histórico de la entrada evaluable tras la purga, la invalidación
forzada acotada, el hash de embedding con el digest como versión del modelo,
el control de versión del perfil, la idempotencia ante claves repetidas, el
deshacer de una escritura fallida y el aislamiento respecto del fichero de
ofertas (REQ-005, REQ-008, REQ-013, REQ-014, NFR-001, NFR-006, SUP-001,
SUP-010, DEC-001, DEC-003, DEC-010, DEC-012, DEC-015, ALT-002, ALT-003,
ALT-004, ALT-017, ALT-018).
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from source.api.encaje import connection as connection_module
from source.api.encaje.connection import (
    ErrorAlmacenamiento,
    abrir_conexion_cache,
)
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import ClaveCache, ResultadoEncaje
from source.api.encaje.repository import RepositorioEncaje

_COMUNIDAD = "Cantabria"
_CODIGO = "OF-1"
_MODELO = "llama3.1:8b"


@pytest.fixture
def ruta_cache(tmp_path: Path) -> Path:
    """Crea y migra una caché temporal propia del encaje."""
    ruta = tmp_path / "job_emcan_encaje.db"
    migrar_cache(ruta)
    return ruta


@pytest.fixture
def repositorio(ruta_cache: Path) -> RepositorioEncaje:
    """Devuelve un repositorio sobre la caché migrada."""
    return RepositorioEncaje(ruta_cache, 5000)


def _clave(
    *,
    codigo: str = _CODIGO,
    version_perfil: int = 3,
    modelo_encaje: str = _MODELO,
    version_prompt: int = 1,
) -> ClaveCache:
    """Construye una clave de caché de cinco campos."""
    return ClaveCache(
        comunidad=_COMUNIDAD,
        codigo=codigo,
        version_perfil=version_perfil,
        modelo_encaje=modelo_encaje,
        version_prompt=version_prompt,
    )


def _evaluable(
    puntuacion: int = 7,
    motivo: str = "Encaja por sector y municipio.",
    texto_hash: str = "hash-texto-v1",
) -> ResultadoEncaje:
    """Construye un resultado evaluable."""
    return ResultadoEncaje(
        evaluable=True,
        puntuacion=puntuacion,
        motivo=motivo,
        texto_hash=texto_hash,
    )


def _no_evaluable(
    motivo: str = "La oferta no tiene texto evaluable.",
    texto_hash: str = "hash-texto-compuesto-vacio",
) -> ResultadoEncaje:
    """Construye un resultado no evaluable con su hash de texto vacío."""
    return ResultadoEncaje(
        evaluable=False,
        puntuacion=None,
        motivo=motivo,
        texto_hash=texto_hash,
    )


def _filas(ruta: Path, codigo: str = _CODIGO) -> list[dict[str, object]]:
    """Devuelve las filas de ``encajes`` de una oferta."""
    with abrir_conexion_cache(ruta, 5000) as conexion:
        return [
            dict(fila)
            for fila in conexion.execute(
                "SELECT comunidad, codigo, version_perfil, modelo_encaje, "
                "version_prompt, evaluable, puntuacion, motivo, texto_hash, "
                "creado_en FROM encajes "
                "WHERE comunidad = ? AND codigo = ? "
                "ORDER BY version_perfil, version_prompt, modelo_encaje;",
                (_COMUNIDAD, codigo),
            )
        ]


def test_guardar_y_leer_la_misma_clave_devuelve_puntuacion_y_motivo(
    repositorio: RepositorioEncaje,
) -> None:
    """La misma clave de cinco campos devuelve su puntuación y su motivo."""
    clave = _clave()

    guardada = repositorio.guardar_encaje(
        clave,
        _evaluable(puntuacion=7, motivo="Encaja por sector y municipio."),
        creado_en="2026-11-30T10:00:00+00:00",
    )
    leida = repositorio.leer_encaje(clave, "hash-texto-v1", tiene_texto=True)

    assert leida is not None
    assert leida.clave == clave
    assert leida.evaluable is True
    assert leida.puntuacion == 7
    assert leida.motivo == "Encaja por sector y municipio."
    assert leida.texto_hash == "hash-texto-v1"
    assert leida.creado_en == "2026-11-30T10:00:00+00:00"
    assert guardada == leida


@pytest.mark.parametrize(
    "cambio",
    [
        {"version_perfil": 4},
        {"modelo_encaje": "otro-modelo"},
        {"version_prompt": 2},
    ],
)
def test_leer_con_otra_clave_no_devuelve_la_fila(
    repositorio: RepositorioEncaje, cambio: dict[str, object]
) -> None:
    """Cambiar cualquier campo de la clave impide recuperar la fila."""
    repositorio.guardar_encaje(_clave(), _evaluable())

    leida = repositorio.leer_encaje(
        _clave(**cambio), "hash-texto-v1", tiene_texto=True
    )

    assert leida is None


def test_versiones_de_perfil_2_y_3_conviven(
    repositorio: RepositorioEncaje,
) -> None:
    """Dos versiones del perfil conservan su propia puntuación y motivo."""
    repositorio.guardar_encaje(
        _clave(version_perfil=2),
        _evaluable(puntuacion=5, motivo="Motivo de la versión 2."),
    )
    repositorio.guardar_encaje(
        _clave(version_perfil=3),
        _evaluable(puntuacion=8, motivo="Motivo de la versión 3."),
    )

    version_2 = repositorio.leer_encaje(
        _clave(version_perfil=2), "hash-texto-v1", tiene_texto=True
    )
    version_3 = repositorio.leer_encaje(
        _clave(version_perfil=3), "hash-texto-v1", tiene_texto=True
    )

    assert version_2 is not None and version_2.puntuacion == 5
    assert version_2.motivo == "Motivo de la versión 2."
    assert version_3 is not None and version_3.puntuacion == 8
    assert version_3.motivo == "Motivo de la versión 3."


def test_hash_distinto_con_texto_borra_todas_las_entradas_de_la_oferta(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Con texto y hash distinto se borran todas las versiones de la oferta."""
    repositorio.guardar_encaje(_clave(version_perfil=2), _evaluable())
    repositorio.guardar_encaje(_clave(version_perfil=3), _evaluable())
    repositorio.guardar_encaje(
        _clave(version_perfil=3, version_prompt=2), _evaluable()
    )
    repositorio.guardar_encaje(
        _clave(codigo="OF-2"), _evaluable(texto_hash="hash-otra-oferta")
    )

    leida = repositorio.leer_encaje(
        _clave(), "hash-texto-nuevo", tiene_texto=True
    )

    assert leida is None
    assert _filas(ruta_cache, _CODIGO) == []
    assert len(_filas(ruta_cache, "OF-2")) == 1


def test_sin_texto_con_entrada_evaluable_devuelve_historico_sin_tocarla(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Una oferta purgada con entrada evaluable la sirve como histórico."""
    clave = _clave()
    repositorio.guardar_encaje(
        clave,
        _evaluable(
            puntuacion=9,
            motivo="Motivo histórico que debe sobrevivir.",
            texto_hash="hash-texto-con-el-que-se-puntuo",
        ),
    )

    leida = repositorio.leer_encaje(
        clave, "hash-del-texto-vacio", tiene_texto=False
    )
    filas = _filas(ruta_cache)

    assert leida is not None
    assert leida.evaluable is True
    assert leida.puntuacion == 9
    assert leida.motivo == "Motivo histórico que debe sobrevivir."
    assert leida.texto_hash == "hash-texto-con-el-que-se-puntuo"
    assert len(filas) == 1
    assert filas[0]["evaluable"] == 1
    assert filas[0]["texto_hash"] == "hash-texto-con-el-que-se-puntuo"


def test_sin_texto_con_entrada_evaluable_no_inserta_una_no_evaluable(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Leer el histórico no añade ni sustituye una entrada no evaluable."""
    clave = _clave()
    repositorio.guardar_encaje(clave, _evaluable())

    repositorio.leer_encaje(clave, "hash-del-texto-vacio", tiene_texto=False)

    filas = _filas(ruta_cache)
    assert len(filas) == 1
    assert filas[0]["evaluable"] == 1
    assert filas[0]["puntuacion"] == 7


def test_sin_texto_sin_entrada_evaluable_permite_cachear_la_no_evaluable(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Sin texto y sin entrada evaluable la caché se comporta vacía."""
    clave = _clave()

    assert repositorio.leer_encaje(
        clave, "hash-del-texto-vacio", tiene_texto=False
    ) is None

    repositorio.guardar_encaje(clave, _no_evaluable())

    filas = _filas(ruta_cache)
    assert len(filas) == 1
    assert filas[0]["evaluable"] == 0
    assert filas[0]["puntuacion"] is None
    assert filas[0]["texto_hash"] == "hash-texto-compuesto-vacio"

    # Sigue sin haber una entrada evaluable: no se sirve como histórico.
    assert repositorio.leer_encaje(
        clave, "hash-del-texto-vacio", tiene_texto=False
    ) is None


def test_vuelta_a_texto_invalida_con_hash_distinto_y_reutiliza_con_igual(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Regla 4: al recuperar texto, cambia el hash o se reutiliza la entrada."""
    clave = _clave()
    repositorio.guardar_encaje(
        clave, _evaluable(texto_hash="hash-texto-v1")
    )
    assert repositorio.leer_encaje(
        clave, "hash-del-texto-vacio", tiene_texto=False
    ) is not None

    # Vuelve a tener texto con otro contenido: se invalida y se borra.
    assert repositorio.leer_encaje(
        clave, "hash-texto-v2", tiene_texto=True
    ) is None
    assert _filas(ruta_cache) == []

    # Se puntúa el texto nuevo y se reutiliza mientras no cambie.
    repositorio.guardar_encaje(
        clave, _evaluable(puntuacion=8, texto_hash="hash-texto-v2")
    )
    reutilizada = repositorio.leer_encaje(
        clave, "hash-texto-v2", tiene_texto=True
    )
    otra_vez = repositorio.leer_encaje(
        clave, "hash-texto-v2", tiene_texto=True
    )

    assert reutilizada is not None and reutilizada.puntuacion == 8
    assert otra_vez == reutilizada
    assert len(_filas(ruta_cache)) == 1


def test_invalidacion_forzada_deja_intactas_las_versiones_anteriores(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """``forzar`` borra solo la clave activa, no las versiones anteriores."""
    anterior = _clave(version_perfil=2)
    activa = _clave(version_perfil=3)
    otro_prompt = _clave(version_perfil=3, version_prompt=2)
    repositorio.guardar_encaje(anterior, _evaluable(puntuacion=4))
    repositorio.guardar_encaje(activa, _evaluable(puntuacion=7))
    repositorio.guardar_encaje(otro_prompt, _evaluable(puntuacion=6))

    borradas = repositorio.invalidar_forzado(activa)

    assert borradas == 1
    assert repositorio.leer_encaje(
        anterior, "hash-texto-v1", tiene_texto=True
    ) is not None
    assert repositorio.leer_encaje(
        otro_prompt, "hash-texto-v1", tiene_texto=True
    ) is not None
    assert repositorio.leer_encaje(
        activa, "hash-texto-v1", tiene_texto=True
    ) is None

    restantes = _filas(ruta_cache)
    assert {(fila["version_perfil"], fila["version_prompt"]) for fila in restantes} == {
        (2, 1),
        (3, 2),
    }


def test_guardado_repetido_reemplaza_la_misma_clave(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """``INSERT OR REPLACE`` deja una sola fila con el último resultado (ALT-017)."""
    clave = _clave()

    repositorio.guardar_encaje(clave, _evaluable(puntuacion=3, motivo="Primero."))
    repositorio.guardar_encaje(clave, _evaluable(puntuacion=9, motivo="Segundo."))

    filas = _filas(ruta_cache)
    leida = repositorio.leer_encaje(clave, "hash-texto-v1", tiene_texto=True)

    assert len(filas) == 1
    assert leida is not None
    assert leida.puntuacion == 9
    assert leida.motivo == "Segundo."


def test_motivo_y_texto_hash_nunca_se_guardan_nulos(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Ni la entrada evaluable ni la no evaluable guardan campos nulos."""
    repositorio.guardar_encaje(_clave(), _evaluable())
    repositorio.guardar_encaje(
        _clave(codigo="OF-2"), _no_evaluable()
    )

    for fila in _filas(ruta_cache) + _filas(ruta_cache, "OF-2"):
        assert fila["motivo"] is not None
        assert fila["motivo"] != ""
        assert fila["texto_hash"] is not None
        assert fila["texto_hash"] != ""


def test_entrada_no_evaluable_se_guarda_con_puntuacion_nula_y_hash(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Una entrada no evaluable guarda puntuación nula y un hash presente."""
    clave = _clave()

    guardada = repositorio.guardar_encaje(
        clave,
        _no_evaluable(
            motivo="No hay texto evaluable.",
            texto_hash="hash-texto-compuesto-vacio",
        ),
    )

    fila = _filas(ruta_cache)[0]
    assert guardada.evaluable is False
    assert guardada.puntuacion is None
    assert fila["evaluable"] == 0
    assert fila["puntuacion"] is None
    assert fila["motivo"] == "No hay texto evaluable."
    assert fila["texto_hash"] == "hash-texto-compuesto-vacio"


def test_hash_embedding_usa_el_digest_como_version_del_modelo(
    repositorio: RepositorioEncaje,
) -> None:
    """El digest forma la clave y un digest nuevo no pisa el anterior."""
    assert repositorio.leer_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-1"
    ) is None

    generado = repositorio.guardar_hash_embedding(
        _COMUNIDAD,
        _CODIGO,
        "nomic-embed-text",
        "digest-1",
        "hash-texto-v1",
        generado_en="2026-11-30T10:00:00+00:00",
    )
    assert generado == "2026-11-30T10:00:00+00:00"
    assert repositorio.leer_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-1"
    ) == "hash-texto-v1"

    repositorio.guardar_hash_embedding(
        _COMUNIDAD,
        _CODIGO,
        "nomic-embed-text",
        "digest-2",
        "hash-texto-v2",
    )

    assert repositorio.leer_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-1"
    ) == "hash-texto-v1"
    assert repositorio.leer_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-2"
    ) == "hash-texto-v2"


def test_control_perfil_devuelve_y_actualiza_solo_la_fila_uno(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """``control_perfil`` conserva los campos no indicados y usa solo ``id = 1``."""
    assert repositorio.leer_control_perfil() is None

    creado = repositorio.actualizar_control_perfil(
        ultima_version_perfil=3, recalc_pendiente=False
    )
    assert creado.ultima_version_perfil == 3
    assert creado.recalc_pendiente is False

    pendiente = repositorio.actualizar_control_perfil(recalc_pendiente=True)
    assert pendiente.ultima_version_perfil == 3
    assert pendiente.recalc_pendiente is True

    avanzado = repositorio.actualizar_control_perfil(ultima_version_perfil=4)
    assert avanzado.ultima_version_perfil == 4
    assert avanzado.recalc_pendiente is True

    leido = repositorio.leer_control_perfil()
    assert leido == avanzado
    with abrir_conexion_cache(ruta_cache, 5000) as conexion:
        total = conexion.execute("SELECT COUNT(*) FROM control_perfil;").fetchone()[
            0
        ]
    assert total == 1
    assert leido is not None and leido.actualizado_en


def test_dos_guardados_concurrentes_de_la_misma_clave_no_duplican(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Dos hilos guardan la misma clave sin duplicados ni error (ALT-017)."""
    clave = _clave()
    barrera = threading.Barrier(2)
    errores: list[BaseException] = []

    with abrir_conexion_cache(ruta_cache, 5000) as conexion_wal:
        conexion_wal.execute("PRAGMA journal_mode = WAL;").fetchone()

        def guardar(indice: int) -> None:
            try:
                barrera.wait(timeout=30)
                repositorio.guardar_encaje(
                    clave,
                    _evaluable(
                        puntuacion=7, motivo=f"Motivo del hilo {indice}."
                    ),
                )
            except BaseException as error:  # noqa: BLE001 - se reexpone en el test
                errores.append(error)
                barrera.abort()

        hilos = [
            threading.Thread(target=guardar, args=(indice,))
            for indice in range(2)
        ]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=30)

        assert all(not hilo.is_alive() for hilo in hilos)
        assert errores == []
        assert len(_filas(ruta_cache)) == 1
        assert repositorio.leer_encaje(
            clave, "hash-texto-v1", tiene_texto=True
        ) is not None


def test_fallo_de_escritura_simulado_deshace_la_transaccion(
    repositorio: RepositorioEncaje, ruta_cache: Path
) -> None:
    """Un fallo de SQLite al guardar no deja el encaje a medias (ALT-014)."""
    with abrir_conexion_cache(ruta_cache, 5000) as conexion:
        conexion.execute(
            "CREATE TRIGGER fallo_encaje BEFORE INSERT ON encajes "
            "WHEN NEW.codigo = 'OF-FALLO' "
            "BEGIN SELECT RAISE(ABORT, 'fallo simulado'); END;"
        )

    repositorio.guardar_encaje(_clave(), _evaluable())

    with pytest.raises(ErrorAlmacenamiento):
        repositorio.guardar_encaje(_clave(codigo="OF-FALLO"), _evaluable())

    assert len(_filas(ruta_cache, _CODIGO)) == 1
    assert _filas(ruta_cache, "OF-FALLO") == []


def test_motivo_sobrevive_a_vaciar_texto_libre_y_contacto(
    repositorio: RepositorioEncaje, tmp_path: Path
) -> None:
    """La purga del fichero de ofertas no elimina el motivo de la caché."""
    ruta_ofertas = tmp_path / "job_emcan.db"
    conexion = sqlite3.connect(ruta_ofertas)
    try:
        conexion.execute(
            "CREATE TABLE ofertas ("
            "comunidad TEXT NOT NULL, codigo TEXT NOT NULL, "
            "texto_libre TEXT, contacto TEXT, "
            "PRIMARY KEY (comunidad, codigo));"
        )
        conexion.execute(
            "INSERT INTO ofertas (comunidad, codigo, texto_libre, contacto) "
            "VALUES (?, ?, 'Texto completo de la oferta', 'persona@example.com');",
            (_COMUNIDAD, _CODIGO),
        )
        conexion.commit()
    finally:
        conexion.close()

    clave = _clave()
    repositorio.guardar_encaje(
        clave,
        _evaluable(
            puntuacion=8,
            motivo="Motivo que no depende del texto.",
            texto_hash="hash-texto-v1",
        ),
    )

    conexion = sqlite3.connect(ruta_ofertas)
    try:
        conexion.execute(
            "UPDATE ofertas SET texto_libre = NULL, contacto = NULL "
            "WHERE comunidad = ? AND codigo = ?;",
            (_COMUNIDAD, _CODIGO),
        )
        conexion.commit()
        fila = conexion.execute(
            "SELECT texto_libre, contacto FROM ofertas "
            "WHERE comunidad = ? AND codigo = ?;",
            (_COMUNIDAD, _CODIGO),
        ).fetchone()
    finally:
        conexion.close()

    leida = repositorio.leer_encaje(
        clave, "hash-del-texto-vacio", tiene_texto=False
    )

    assert fila == (None, None)
    assert leida is not None
    assert leida.puntuacion == 8
    assert leida.motivo == "Motivo que no depende del texto."


def test_repositorio_no_abre_ni_escribe_el_fichero_de_ofertas(
    repositorio: RepositorioEncaje,
    ruta_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """El repositorio solo abre la caché propia, nunca ``job_emcan.db``."""
    abiertas: list[str] = []
    original = connection_module.sqlite3.connect

    def espia(database: str, *args: object, **kwargs: object) -> object:
        abiertas.append(database)
        return original(database, *args, **kwargs)

    monkeypatch.setattr(connection_module.sqlite3, "connect", espia)

    clave = _clave()
    repositorio.guardar_encaje(clave, _evaluable())
    repositorio.leer_encaje(clave, "hash-texto-v1", tiene_texto=True)
    repositorio.leer_encaje(clave, "hash-del-texto-vacio", tiene_texto=False)
    repositorio.guardar_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-1", "hash-texto-v1"
    )
    repositorio.leer_hash_embedding(
        _COMUNIDAD, _CODIGO, "nomic-embed-text", "digest-1"
    )
    repositorio.actualizar_control_perfil(ultima_version_perfil=3)
    repositorio.leer_control_perfil()

    assert abiertas
    assert all(registro == str(ruta_cache) for registro in abiertas)
    assert all(Path(registro).name != "job_emcan.db" for registro in abiertas)
