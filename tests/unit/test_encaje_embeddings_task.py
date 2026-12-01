"""Pruebas unitarias de la tarea de fondo de embeddings (TASK-014).

Comprueban que un ciclo embebe las ofertas ``vigente`` con texto y las
``cerrada`` recientes sin embedding, que omite ``sin_ficha`` y los textos
vacíos, que el segundo ciclo no infiere ni escribe, que una pasada interrumpida
se reanuda sin regenerar lo ya hecho, que funciona sin perfil activo, que un
cambio de texto o del digest del modelo re-embebe, que no invoca
``/api/generate``, que registra el progreso consultable, que se detiene sin
iniciar nuevos ciclos y que no bloquea la lectura ni la escritura del fichero
de ofertas (REQ-001, REQ-003, REQ-013, NFR-003, SUP-004, DEC-004, DEC-016,
ALT-010).

Cada prueba monta un SQLite temporal que reproduce el esquema de
``api-persistencia``, una caché propia migrada y un cliente de Ollama simulado;
no hay red real.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pytest

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.embedding_service import (
    DIMENSION_EMBEDDINGS,
    ServicioEmbeddings,
)
from source.api.encaje.embeddings_task import TareaEmbeddings
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.ollama_client import ErrorOllama
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding

_COMUNIDAD = "Cantabria"
_DIGEST = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
_DIGEST_NUEVO = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
_TEXTO = "Se busca peón para almacén con carretilla elevadora."


# ---------------------------------------------------------------------------
# Doble del cliente de Ollama
# ---------------------------------------------------------------------------

class OllamaFalso:
    """Cliente simulado que registra digest, lotes y generaciones.

    ``fallar_en`` contiene los números de petición de ``embeber`` (1-based) que
    deben fallar con un error controlado, para simular una pasada
    interrumpida. ``pausa`` bloquea la petición de embeddings hasta que la
    prueba lo libere, para comprobar que el ciclo no ocupa el bucle de eventos.
    """

    def __init__(
        self,
        digest: str = _DIGEST,
        dimension: int = DIMENSION_EMBEDDINGS,
        valor: float = 0.25,
    ) -> None:
        self.digest = digest
        self.dimension = dimension
        self.valor = valor
        self.digest_llamadas = 0
        self.peticiones = 0
        self.lotes: list[list[str]] = []
        self.generar_llamadas = 0
        self.fallar_en: set[int] = set()
        self.pausa: threading.Event | None = None
        self.en_embeber = False

    def obtener_digest(self, modelo: str | None = None) -> str:
        """Devuelve el digest configurado, contando la consulta de metadatos."""
        self.digest_llamadas += 1
        return self.digest

    def embeber(
        self, textos: list[str], *, esperar: bool = True
    ) -> list[list[float]]:
        """Devuelve un vector por texto, o falla si la petición está marcada."""
        del esperar
        self.peticiones += 1
        self.en_embeber = True
        try:
            if self.pausa is not None:
                self.pausa.wait(timeout=10.0)
            if self.peticiones in self.fallar_en:
                raise ErrorOllama("timeout")
            self.lotes.append(list(textos))
            return [[self.valor] * self.dimension for _ in textos]
        finally:
            self.en_embeber = False

    def generar(self, prompt: str, *, esperar: bool = True) -> str:
        """Registra la llamada: la tarea de embeddings no debe generarla."""
        del prompt, esperar
        self.generar_llamadas += 1
        raise AssertionError("La tarea de embeddings no debe generar texto.")


# ---------------------------------------------------------------------------
# Esquema y datos de ofertas
# ---------------------------------------------------------------------------

_SCHEMA_OFERTAS = """\
CREATE TABLE ofertas (
    comunidad TEXT NOT NULL,
    provincia TEXT,
    codigo TEXT NOT NULL,
    ocupacion TEXT,
    municipio TEXT,
    sector TEXT DEFAULT '',
    nivel TEXT DEFAULT '',
    contrato TEXT DEFAULT '',
    fecha_inicio_difusion TEXT,
    fecha_fin_difusion TEXT,
    estado TEXT NOT NULL,
    texto_libre TEXT,
    contacto TEXT,
    embedding BLOB,
    embedding_model_name TEXT,
    embedding_model_version TEXT,
    embedding_dim INTEGER,
    interesada INTEGER DEFAULT 0,
    fecha_alta TEXT NOT NULL,
    fecha_cierre TEXT,
    fecha_ultima_actualizacion TEXT NOT NULL,
    PRIMARY KEY (comunidad, codigo)
);
"""

_SQL_INSERT = """\
INSERT INTO ofertas
    (comunidad, provincia, codigo, ocupacion, municipio, sector, nivel,
     contrato, fecha_inicio_difusion, fecha_fin_difusion, estado, texto_libre,
     contacto, embedding, embedding_model_name, embedding_model_version,
     embedding_dim, interesada, fecha_alta, fecha_cierre,
     fecha_ultima_actualizacion)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _insertar_oferta(
    conexion: sqlite3.Connection,
    codigo: str,
    *,
    estado: str = "vigente",
    texto: str | None = _TEXTO,
    ocupacion: str | None = None,
    fecha_cierre: str | None = None,
    interesada: int = 0,
) -> None:
    """Inserta una oferta con los valores indicados y el resto por defecto."""
    conexion.execute(
        _SQL_INSERT,
        (
            _COMUNIDAD,
            "Cantabria",
            codigo,
            ocupacion or f"Puesto {codigo}",
            "Torrelavega",
            "",
            "",
            "",
            "2026-01-01",
            "2026-12-31",
            estado,
            texto,
            "contacto@example.test",
            None,
            None,
            None,
            None,
            interesada,
            "2026-01-02T03:04:05+00:00",
            fecha_cierre,
            "2026-01-02T03:04:05+00:00",
        ),
    )


def _crear_bd_ofertas(
    ruta: Path, ofertas: list[dict[str, object]] | None = None
) -> Path:
    """Crea un SQLite de ofertas con la tabla y las filas indicadas."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.executescript(_SCHEMA_OFERTAS)
        for oferta in ofertas or []:
            _insertar_oferta(conexion, **oferta)
        conexion.commit()
    finally:
        conexion.close()
    return ruta


def _fila(ruta: Path, codigo: str) -> dict:
    """Devuelve una oferta como diccionario de columnas a valores."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.row_factory = sqlite3.Row
        fila = conexion.execute(
            "SELECT * FROM ofertas WHERE comunidad = ? AND codigo = ?;",
            (_COMUNIDAD, codigo),
        ).fetchone()
    finally:
        conexion.close()
    assert fila is not None
    return dict(fila)


def _embebidas(ruta: Path) -> dict[str, str | None]:
    """Devuelve, por código, la versión del modelo del embedding escrito."""
    conexion = sqlite3.connect(str(ruta))
    try:
        filas = conexion.execute(
            "SELECT codigo, embedding, embedding_model_version FROM ofertas "
            "ORDER BY codigo;"
        ).fetchall()
    finally:
        conexion.close()
    return {
        codigo: version
        for codigo, embedding, version in filas
        if embedding is not None
    }


def _escribir_texto(ruta: Path, codigo: str, texto: str) -> None:
    """Actualiza el texto libre de una oferta, como haría api-persistencia."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(
            "UPDATE ofertas SET texto_libre = ? "
            "WHERE comunidad = ? AND codigo = ?;",
            (texto, _COMUNIDAD, codigo),
        )
        conexion.commit()
    finally:
        conexion.close()


def _contar(ruta_cache: Path, tabla: str) -> int:
    """Cuenta las filas de una tabla de la caché propia."""
    conexion = sqlite3.connect(str(ruta_cache))
    try:
        valor = conexion.execute(f"SELECT COUNT(*) FROM {tabla};").fetchone()[0]
    finally:
        conexion.close()
    return int(valor)


# ---------------------------------------------------------------------------
# Entorno de prueba
# ---------------------------------------------------------------------------

@dataclass
class Entorno:
    """Piezas de un escenario con SQLite de ofertas y caché temporales."""

    config: ConfigEncaje
    cliente: OllamaFalso
    repositorio: RepositorioEncaje
    tarea: TareaEmbeddings
    ruta_ofertas: Path
    ruta_cache: Path


def _entorno(
    tmp_path: Path,
    ofertas: list[dict[str, object]],
    *,
    digest: str = _DIGEST,
    lote: int | None = None,
    cadencia: int | None = None,
) -> Entorno:
    """Monta el SQLite de ofertas, la caché migrada y la tarea con dobles."""
    ruta_ofertas = _crear_bd_ofertas(tmp_path / "job_emcan.db", ofertas)
    ruta_cache = tmp_path / "job_emcan_encaje.db"
    migrar_cache(ruta_cache)

    config = ConfigEncaje()
    if lote is not None:
        config.embeddings.lote = lote
    if cadencia is not None:
        config.sondeo.cadencia_segundos = cadencia

    cliente = OllamaFalso(digest=digest)
    repositorio = RepositorioEncaje(ruta_cache, config.cache.busy_timeout_ms)
    servicio = ServicioEmbeddings(
        config,
        cliente,
        AdaptadorEscrituraEmbedding(
            ruta_ofertas, config.cache.busy_timeout_ms
        ),
        repositorio,
    )
    tarea = TareaEmbeddings(
        config,
        AdaptadorLecturaOfertas(ruta_ofertas),
        servicio,
        repositorio,
    )
    return Entorno(
        config=config,
        cliente=cliente,
        repositorio=repositorio,
        tarea=tarea,
        ruta_ofertas=ruta_ofertas,
        ruta_cache=ruta_cache,
    )


def _cincuenta_vigentes() -> list[dict[str, object]]:
    """Cincuenta ofertas vigentes con texto y sin embedding."""
    return [{"codigo": f"OF-{numero:03d}"} for numero in range(50)]


# ---------------------------------------------------------------------------
# Cobertura completa de un ciclo
# ---------------------------------------------------------------------------

class TestCicloCompleto:
    """Un ciclo embebe las candidatas y registra el resultado."""

    def test_cincuenta_vigentes_se_embeben_y_la_tarea_queda_completada(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(tmp_path, _cincuenta_vigentes())

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        embebidas = _embebidas(entorno.ruta_ofertas)
        assert len(embebidas) == 50
        assert set(embebidas.values()) == {_DIGEST}
        # Lotes de 8: 6 lotes de 8 y uno de 2 (DEC-005).
        assert [len(lote) for lote in entorno.cliente.lotes] == [8] * 6 + [2]

        estado = entorno.repositorio.consultar_tarea(id_tarea)
        assert estado is not None
        assert estado.tipo == "embeddings"
        assert estado.estado == "completada"
        assert (estado.total, estado.procesadas, estado.exitos, estado.fallos) == (
            50,
            50,
            50,
            0,
        )
        assert estado.finalizada_en is not None
        assert estado.ofertas_fallidas == []

    def test_sin_ficha_y_texto_vacio_se_omiten(self, tmp_path: Path) -> None:
        reciente = (date.today() - timedelta(days=2)).isoformat()
        antigua = (date.today() - timedelta(days=8)).isoformat()
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "VIGENTE"},
                {"codigo": "SIN-FICHA", "estado": "sin_ficha"},
                {"codigo": "SIN-TEXTO", "texto": None},
                {"codigo": "BLANCOS", "texto": "   "},
                {"codigo": "CERRADA-RECIENTE", "estado": "cerrada",
                 "fecha_cierre": reciente},
                {"codigo": "CERRADA-ANTIGUA", "estado": "cerrada",
                 "fecha_cierre": antigua},
            ],
        )

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        assert set(_embebidas(entorno.ruta_ofertas)) == {
            "VIGENTE",
            "CERRADA-RECIENTE",
        }
        estado = entorno.repositorio.consultar_tarea(id_tarea)
        assert estado is not None
        assert estado.total == 2
        assert estado.exitos == 2

    def test_segundo_ciclo_no_infiera_ni_escriba(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}, {"codigo": "OF-3"}],
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())
        peticiones = entorno.cliente.peticiones
        modificacion = entorno.ruta_ofertas.stat().st_mtime_ns

        segundo = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert segundo is None
        assert entorno.cliente.peticiones == peticiones
        assert entorno.ruta_ofertas.stat().st_mtime_ns == modificacion
        # Sin trabajo no se crea una tarea nueva.
        assert _contar(entorno.ruta_cache, "tareas") == 1

    def test_sin_fichero_de_ofertas_no_lanza_ni_registra(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(tmp_path, [])
        entorno.ruta_ofertas.unlink()

        assert asyncio.run(entorno.tarea.ejecutar_ciclo()) is None
        assert _contar(entorno.ruta_cache, "tareas") == 0


# ---------------------------------------------------------------------------
# Reanudación, idempotencia y cambios de texto y de digest
# ---------------------------------------------------------------------------

class TestReanudacionYCambios:
    """La tarea reanuda pendientes y re-embebe solo lo que cambió."""

    def test_tarea_interrumpida_se_reanuda_sin_regenerar_lo_procesado(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "OF-1", "ocupacion": "Puesto uno"},
                {"codigo": "OF-2", "ocupacion": "Puesto dos"},
                {"codigo": "OF-3", "ocupacion": "Puesto tres"},
            ],
            lote=1,
        )
        # La segunda petición falla: OF-1 se embebe y OF-2 queda pendiente.
        entorno.cliente.fallar_en = {2}

        primera = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert primera is not None
        estado = entorno.repositorio.consultar_tarea(primera)
        assert estado is not None
        assert estado.estado == "fallida"
        assert (estado.exitos, estado.fallos) == (2, 1)
        assert [fallo.codigo for fallo in estado.ofertas_fallidas] == ["OF-2"]
        assert set(_embebidas(entorno.ruta_ofertas)) == {"OF-1", "OF-3"}

        entorno.cliente.fallar_en = set()
        peticiones = entorno.cliente.peticiones
        segunda = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert segunda is not None
        # Solo se vuelve a pedir la oferta pendiente, no las ya procesadas.
        assert entorno.cliente.peticiones == peticiones + 1
        assert "Puesto dos" in entorno.cliente.lotes[-1][0]
        assert set(_embebidas(entorno.ruta_ofertas)) == {
            "OF-1",
            "OF-2",
            "OF-3",
        }
        estado_segunda = entorno.repositorio.consultar_tarea(segunda)
        assert estado_segunda is not None
        assert estado_segunda.estado == "completada"
        assert (estado_segunda.exitos, estado_segunda.fallos) == (1, 0)

    def test_texto_cambiado_reeembe_solo_esa_oferta(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "OF-1", "ocupacion": "Puesto uno"},
                {"codigo": "OF-2", "ocupacion": "Puesto dos"},
            ],
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        _escribir_texto(
            entorno.ruta_ofertas, "OF-2", "Nuevo texto del anuncio actualizado."
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert len(entorno.cliente.lotes) == 2
        assert len(entorno.cliente.lotes[-1]) == 1
        assert "Puesto dos" in entorno.cliente.lotes[-1][0]
        assert "Nuevo texto del anuncio actualizado." in entorno.cliente.lotes[-1][0]
        assert set(_embebidas(entorno.ruta_ofertas)) == {"OF-1", "OF-2"}

    def test_cambio_de_digest_reeembe_con_la_nueva_version(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())
        assert set(_embebidas(entorno.ruta_ofertas).values()) == {_DIGEST}

        entorno.cliente.digest = _DIGEST_NUEVO
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert len(entorno.cliente.lotes) == 2
        assert set(_embebidas(entorno.ruta_ofertas).values()) == {_DIGEST_NUEVO}
        # Las dos versiones del hash conviven en la caché (DEC-016).
        assert _contar(entorno.ruta_cache, "embedding_texto_hash") == 4

    def test_sin_perfil_activo_sigue_generando_embeddings(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(tmp_path, [{"codigo": "OF-1"}])

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        assert set(_embebidas(entorno.ruta_ofertas)) == {"OF-1"}
        # No hay perfil en juego ni se calcula ningún encaje.
        assert entorno.cliente.generar_llamadas == 0


# ---------------------------------------------------------------------------
# Sin encajes y privacidad
# ---------------------------------------------------------------------------

class TestSinEncajes:
    """La tarea solo genera embeddings y no registra datos de la oferta."""

    def test_no_invoca_generate_ni_calcula_encajes(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1", "texto": "TEXTO_SECRETO_DE_PRUEBA"}],
        )

        asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert entorno.cliente.generar_llamadas == 0
        assert _contar(entorno.ruta_cache, "encajes") == 0

    def test_logs_sin_texto(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        entorno = _entorno(
            tmp_path, [{"codigo": "OF-1", "texto": "TEXTO_SECRETO_DE_PRUEBA"}]
        )

        asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert "TEXTO_SECRETO_DE_PRUEBA" not in caplog.text
        assert "0.25" not in caplog.text


# ---------------------------------------------------------------------------
# Registro de progreso y parada
# ---------------------------------------------------------------------------

class TestRegistroYParada:
    """El progreso es consultable y la parada no inicia nuevos ciclos."""

    def test_registra_progreso_y_ofertas_fallidas(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "OF-1", "ocupacion": "Puesto uno"},
                {"codigo": "OF-2", "ocupacion": "Puesto dos"},
            ],
            lote=1,
        )
        entorno.cliente.fallar_en = {1}

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        estado = entorno.repositorio.consultar_tarea(id_tarea)
        assert estado is not None
        assert estado.estado == "fallida"
        assert estado.total == 2
        assert (estado.procesadas, estado.exitos, estado.fallos) == (2, 1, 1)
        assert len(estado.ofertas_fallidas) == 1
        fallo = estado.ofertas_fallidas[0]
        assert (fallo.comunidad, fallo.codigo, fallo.error) == (
            _COMUNIDAD,
            "OF-1",
            "timeout",
        )

    def test_parada_limpia_sin_nuevos_ciclos(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path, [{"codigo": "OF-1"}], cadencia=3600
        )

        async def escenario() -> None:
            await entorno.tarea.iniciar()
            limite = time.monotonic() + 5.0
            while entorno.tarea.ultimo_id_tarea is None:
                assert time.monotonic() < limite, "el primer ciclo no terminó"
                await asyncio.sleep(0.01)

            peticiones = entorno.cliente.peticiones
            await entorno.tarea.detener()
            await asyncio.sleep(0.05)

            assert not entorno.tarea.activa
            assert entorno.cliente.peticiones == peticiones

        asyncio.run(escenario())

        # La parada no deja ciclos pendientes ni crea una segunda tarea.
        assert _contar(entorno.ruta_cache, "tareas") == 1
        assert entorno.tarea.ultimo_id_tarea is not None

    def test_no_bloquea_la_lectura_ni_la_escritura_de_ofertas(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": f"OF-{numero}"} for numero in range(5)],
        )
        entorno.cliente.pausa = threading.Event()

        async def escenario() -> str | None:
            ciclo = asyncio.create_task(entorno.tarea.ejecutar_ciclo())
            limite = time.monotonic() + 5.0
            while not entorno.cliente.en_embeber:
                assert time.monotonic() < limite, "la petición no llegó"
                await asyncio.sleep(0.01)

            # Con la petición de embeddings bloqueada, el bucle sigue libre:
            # otra operación lee y escribe el fichero de ofertas sin esperar.
            conexion = sqlite3.connect(str(entorno.ruta_ofertas), timeout=2.0)
            try:
                conexion.execute(
                    "UPDATE ofertas SET interesada = 1 "
                    "WHERE codigo = 'OF-0';"
                )
                conexion.commit()
                total = conexion.execute(
                    "SELECT COUNT(*) FROM ofertas;"
                ).fetchone()[0]
            finally:
                conexion.close()
            assert total == 5

            entorno.cliente.pausa.set()
            return await asyncio.wait_for(ciclo, timeout=10.0)

        id_tarea = asyncio.run(escenario())

        assert id_tarea is not None
        assert len(_embebidas(entorno.ruta_ofertas)) == 5
        assert _fila(entorno.ruta_ofertas, "OF-0")["interesada"] == 1
