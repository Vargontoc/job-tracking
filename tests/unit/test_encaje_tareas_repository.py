"""Pruebas unitarias del registro de tareas del repositorio de la caché.

Comprueban sobre un SQLite temporal migrado con ``migrations.migrar_cache`` la
creación de una tarea con identificador único y no vacío, la consulta de su
tipo, estado y progreso, la actualización del progreso, el registro de ofertas
fallidas, la consulta de un identificador inexistente, la reconciliación de las
tareas huérfanas en una sola transacción, la conservación de las tareas
terminadas, el registro en el log sin textos ni motivos, la ausencia de una
cola persistente de pendientes y el aislamiento respecto del fichero de ofertas
(REQ-010, REQ-013, REQ-015, NFR-003, SUP-001, SUP-012, DEC-010, DEC-014,
ALT-010).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from source.api.encaje import connection as connection_module
from source.api.encaje.connection import abrir_conexion_cache
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import (
    ESTADO_TAREA_CANCELADA,
    ESTADO_TAREA_COMPLETADA,
    ESTADO_TAREA_EN_CURSO,
    ESTADO_TAREA_FALLIDA,
    ESTADO_TAREA_INTERRUMPIDA,
    TIPO_TAREA_EMBEDDINGS,
)
from source.api.encaje.repository import RepositorioEncaje

_COMUNIDAD = "Cantabria"
_LOGGER = "source.api.encaje.repository"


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


def _tablas(ruta: Path) -> set[str]:
    """Devuelve los nombres de las tablas del esquema de la caché."""
    with abrir_conexion_cache(ruta, 5000) as conexion:
        return {
            fila["name"]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            )
        }


def _crear_terminada(
    repositorio: RepositorioEncaje,
    estado: str,
) -> tuple[str, str]:
    """Crea una tarea y la finaliza con el estado indicado.

    Returns:
        El identificador de la tarea y su ``finalizada_en``.
    """
    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 10)
    repositorio.finalizar_tarea(identificador, estado)
    tarea = repositorio.consultar_tarea(identificador)
    assert tarea is not None
    assert tarea.finalizada_en is not None
    return identificador, tarea.finalizada_en


def test_crear_tarea_devuelve_identificador_unico_y_consultable(
    repositorio: RepositorioEncaje,
) -> None:
    """La tarea creada tiene identificador no vacío y estado inicial."""
    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 5)

    tarea = repositorio.consultar_tarea(identificador)

    assert isinstance(identificador, str)
    assert identificador.strip()
    assert identificador.startswith("tarea-")
    assert tarea is not None
    assert tarea.id == identificador
    assert tarea.tipo == TIPO_TAREA_EMBEDDINGS
    assert tarea.estado == ESTADO_TAREA_EN_CURSO
    assert tarea.total == 5
    assert tarea.procesadas == 0
    assert tarea.exitos == 0
    assert tarea.fallos == 0
    assert tarea.ofertas_fallidas == []
    assert tarea.creado_en
    assert tarea.finalizada_en is None


def test_dos_tareas_consecutivas_tienen_identificadores_distintos(
    repositorio: RepositorioEncaje,
) -> None:
    """Dos tareas creadas seguidas no comparten identificador (SUP-012)."""
    primera = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 1)
    segunda = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 1)

    assert primera != segunda
    assert repositorio.consultar_tarea(primera) is not None
    assert repositorio.consultar_tarea(segunda) is not None


def test_actualizar_progreso_se_refleja_en_la_consulta(
    repositorio: RepositorioEncaje,
) -> None:
    """El progreso actualizado se lee en la consulta posterior (REQ-013)."""
    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 50)

    repositorio.actualizar_progreso(
        identificador, procesadas=30, exitos=28, fallos=2
    )

    tarea = repositorio.consultar_tarea(identificador)

    assert tarea is not None
    assert tarea.total == 50
    assert tarea.procesadas == 30
    assert tarea.exitos == 28
    assert tarea.fallos == 2
    assert tarea.estado == ESTADO_TAREA_EN_CURSO


def test_registrar_fallo_aparece_en_ofertas_fallidas(
    repositorio: RepositorioEncaje,
) -> None:
    """El fallo queda con su comunidad, su código y su error (REQ-013)."""
    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 3)

    repositorio.registrar_fallo(
        identificador,
        _COMUNIDAD,
        "OF-1",
        "RESPUESTA_MODELO_INVALIDA",
    )
    repositorio.registrar_fallo(
        identificador,
        _COMUNIDAD,
        "OF-2",
        "OLLAMA_NO_DISPONIBLE",
    )

    tarea = repositorio.consultar_tarea(identificador)

    assert tarea is not None
    assert [
        (fallo.comunidad, fallo.codigo, fallo.error)
        for fallo in tarea.ofertas_fallidas
    ] == [
        (_COMUNIDAD, "OF-1", "RESPUESTA_MODELO_INVALIDA"),
        (_COMUNIDAD, "OF-2", "OLLAMA_NO_DISPONIBLE"),
    ]


def test_consultar_tarea_inexistente_devuelve_none(
    repositorio: RepositorioEncaje,
) -> None:
    """Un identificador desconocido no lanza y devuelve ``None``."""
    assert repositorio.consultar_tarea("tarea-inexistente") is None


def test_reconciliacion_marca_todas_las_en_curso_como_interrumpida(
    repositorio: RepositorioEncaje,
) -> None:
    """Todas las tareas ``en_curso`` quedan ``interrumpida`` (DEC-014)."""
    primera = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 10)
    segunda = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 20)

    reconciliadas = repositorio.reconciliar_tareas_huerfanas()

    assert reconciliadas == 2
    for identificador in (primera, segunda):
        tarea = repositorio.consultar_tarea(identificador)
        assert tarea is not None
        assert tarea.estado == ESTADO_TAREA_INTERRUMPIDA
        assert tarea.finalizada_en is not None


def test_reconciliacion_deja_intactas_las_tareas_terminadas(
    repositorio: RepositorioEncaje,
) -> None:
    """Las tareas ya terminadas conservan su estado y su finalización."""
    estados = (
        ESTADO_TAREA_COMPLETADA,
        ESTADO_TAREA_FALLIDA,
        ESTADO_TAREA_CANCELADA,
        ESTADO_TAREA_INTERRUMPIDA,
    )
    terminadas = {
        estado: _crear_terminada(repositorio, estado) for estado in estados
    }
    en_curso = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 1)

    reconciliadas = repositorio.reconciliar_tareas_huerfanas()

    assert reconciliadas == 1
    for estado, (identificador, finalizada_en) in terminadas.items():
        tarea = repositorio.consultar_tarea(identificador)
        assert tarea is not None
        assert tarea.estado == estado
        assert tarea.finalizada_en == finalizada_en
    interrumpida = repositorio.consultar_tarea(en_curso)
    assert interrumpida is not None
    assert interrumpida.estado == ESTADO_TAREA_INTERRUMPIDA


def test_reconciliacion_registra_en_el_log_sin_texto_ni_motivos(
    repositorio: RepositorioEncaje,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """La reconciliación deja constancia en el log sin volcar contenido."""
    repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 1)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        reconciliadas = repositorio.reconciliar_tareas_huerfanas()

    mensajes = [
        registro.getMessage()
        for registro in caplog.records
        if registro.name == _LOGGER
    ]

    assert reconciliadas == 1
    assert any("reconcili" in mensaje.lower() for mensaje in mensajes)
    for mensaje in mensajes:
        assert "texto" not in mensaje.lower()
        assert "motivo" not in mensaje.lower()


def test_esquema_sin_tabla_de_cola_de_pendientes(
    repositorio: RepositorioEncaje,
    ruta_cache: Path,
) -> None:
    """El esquema no tiene ninguna tabla de cola de pendientes (DEC-010)."""
    tablas = _tablas(ruta_cache)

    assert tablas == {
        "schema_version",
        "encajes",
        "embedding_texto_hash",
        "tareas",
        "tareas_fallos",
        "control_perfil",
    }
    for nombre in tablas:
        assert "cola" not in nombre.lower()
        assert "pendiente" not in nombre.lower()
        assert "queue" not in nombre.lower()


def test_registro_de_tareas_no_abre_ni_escribe_el_fichero_de_ofertas(
    repositorio: RepositorioEncaje,
    ruta_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """El registro solo abre la caché propia, nunca ``job_emcan.db``."""
    abiertas: list[str] = []
    original = connection_module.sqlite3.connect

    def espia(database: str, *args: object, **kwargs: object) -> object:
        abiertas.append(database)
        return original(database, *args, **kwargs)

    monkeypatch.setattr(connection_module.sqlite3, "connect", espia)

    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 2)
    repositorio.actualizar_progreso(identificador, 1, 1, 0)
    repositorio.registrar_fallo(
        identificador, _COMUNIDAD, "OF-1", "OLLAMA_NO_DISPONIBLE"
    )
    repositorio.consultar_tarea(identificador)
    repositorio.finalizar_tarea(identificador, ESTADO_TAREA_COMPLETADA)
    repositorio.reconciliar_tareas_huerfanas()

    assert abiertas
    assert all(registro == str(ruta_cache) for registro in abiertas)
    assert all(Path(registro).name != "job_emcan.db" for registro in abiertas)


def test_crear_tarea_rechaza_tipo_no_valido(
    repositorio: RepositorioEncaje,
    ruta_cache: Path,
) -> None:
    """Un tipo fuera de ``embeddings``/``recalc`` no crea la tarea."""
    with pytest.raises(ValueError):
        repositorio.crear_tarea("desconocido", 1)

    with abrir_conexion_cache(ruta_cache, 5000) as conexion:
        total = conexion.execute("SELECT COUNT(*) FROM tareas;").fetchone()[0]
    assert total == 0


def test_finalizar_tarea_rechaza_estado_no_valido(
    repositorio: RepositorioEncaje,
) -> None:
    """Un estado fuera de los cinco válidos no finaliza la tarea."""
    identificador = repositorio.crear_tarea(TIPO_TAREA_EMBEDDINGS, 1)

    with pytest.raises(ValueError):
        repositorio.finalizar_tarea(identificador, "desconocido")

    tarea = repositorio.consultar_tarea(identificador)
    assert tarea is not None
    assert tarea.estado == ESTADO_TAREA_EN_CURSO
    assert tarea.finalizada_en is None
