"""Pruebas unitarias de la tarea de recálculo de encajes (TASK-015).

Comprueban, con un SQLite temporal de ofertas, una caché propia migrada y un
cliente de perfil y de Ollama simulados, que un cambio de la versión activa del
perfil recalcula las ofertas ``vigente`` con texto y las ``cerrada`` recientes;
que una cerrada de más de siete días no se recalcula y una reciente con
``interesada = false`` sí; que los encajes de versiones anteriores siguen
disponibles; que una oferta purgada con entrada evaluable no se recalcula ni se
sobrescribe; que ``forzar`` ignora solo la versión activa; que sin cambio o sin
perfil no se encola nada; que con fallos no avanza la versión y deja el
recálculo pendiente, y sin fallos sí avanza; que un cambio de versión a mitad
termina con la versión inicial y el siguiente ciclo detecta la nueva; que una
petición manual con otra en curso devuelve el identificador en curso; que una
tarea interrumpida se reanuda por las pendientes; que un fallo de Ollama deja
la oferta pendiente y no detiene a las demás; que registra estado y ofertas
fallidas; y que comparte el semáforo global (REQ-007, REQ-008, REQ-010,
REQ-012, REQ-013, NFR-002, NFR-006, SUP-005, DEC-005, DEC-015, ALT-008,
ALT-009, ALT-010, ALT-018).

No hay red real ni se toca ``data/``: cada prueba monta sus ficheros temporales.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import pytest

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import (
    ClaveCache,
    FalloOferta,
    ResultadoEncaje,
    TIPO_TAREA_RECALC,
)
from source.api.encaje.ollama_client import ErrorOllama, obtener_semaforo_global
from source.api.encaje.perfil_client import (
    ContenidoPerfil,
    ErrorPerfil,
    PerfilActivo,
)
from source.api.encaje.prompt_builder import VERSION_PROMPT
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas, OfertaLeida
from source.api.encaje.recalc_task import (
    ResultadoLanzamiento,
    TareaRecalcEncajes,
)
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.scoring_service import ServicioPuntuacion

_COMUNIDAD = "Cantabria"
_TEXTO = "Se busca peón para almacén con carretilla elevadora."
_PUNTUACION = 7
_MOTIVO = "Coincide con el sector y la ubicación."


# ---------------------------------------------------------------------------
# Dobles del cliente de Ollama y del perfil activo
# ---------------------------------------------------------------------------

class OllamaFalso:
    """Cliente de generación simulado, sin red.

    ``fallar_en`` contiene los números de llamada a ``generar`` (1-based) que
    deben fallar con un error controlado. ``pausa`` bloquea la generación
    hasta que la prueba lo libere, para observar una tarea en curso.
    ``al_generar`` permite cambiar el perfil a mitad del recálculo.
    """

    def __init__(
        self,
        concurrencia: int = 1,
        puntuacion: int = _PUNTUACION,
        motivo: str = _MOTIVO,
    ) -> None:
        self.semaforo = obtener_semaforo_global(concurrencia)
        self.puntuacion = puntuacion
        self.motivo = motivo
        self.generar_llamadas = 0
        self.fallar_en: set[int] = set()
        self.pausa: threading.Event | None = None
        self.al_generar: Callable[[], None] | None = None
        self.en_generar = False

    def generar(self, prompt: str, *, esperar: bool = True) -> str:
        """Devuelve un JSON válido o falla si la llamada está marcada."""
        del prompt, esperar
        with self.semaforo:
            self.generar_llamadas += 1
            self.en_generar = True
            try:
                if self.al_generar is not None:
                    self.al_generar()
                if self.pausa is not None:
                    self.pausa.wait(timeout=10.0)
                if self.generar_llamadas in self.fallar_en:
                    raise ErrorOllama("timeout")
                return json.dumps(
                    {
                        "puntuacion": self.puntuacion,
                        "motivo": self.motivo,
                    }
                )
            finally:
                self.en_generar = False


_CONTENIDO = ContenidoPerfil(
    sectores=["Logística"],
    municipios=["Torrelavega"],
    provincias=["Cantabria"],
    contrato=["Indefinido"],
    jornada=["Completa"],
    palabras_clave=["carretilla"],
    criterios="Busco un puesto estable cerca de casa.",
)


class PerfilFalso:
    """Cliente de perfil simulado con versión y contenido conmutables."""

    def __init__(self, version: int = 2) -> None:
        self.version = version
        self.llamadas = 0
        self.error: ErrorPerfil | None = None

    def obtener_perfil_activo(self) -> PerfilActivo:
        """Devuelve el perfil activo, su ausencia o un error controlado."""
        self.llamadas += 1
        if self.error is not None:
            raise self.error
        if self.version <= 0:
            return PerfilActivo()
        return PerfilActivo(version_activa=self.version, perfil=_CONTENIDO)


class AdaptadorConPurga(AdaptadorLecturaOfertas):
    """Adaptador que simula una oferta purgada después del escaneo.

    El escaneo devuelve la oferta tal y como era antes de la purga, pero la
    relectura por clave ya ve la oferta sin texto. Sirve para ejercitar el
    camino defensivo de conservación del histórico (ALT-018).
    """

    def __init__(
        self, ruta_bd: str | Path, oferta_escaneada: OfertaLeida
    ) -> None:
        super().__init__(str(ruta_bd))
        self._oferta_escaneada = oferta_escaneada

    def escanear_vigentes_con_texto(self) -> list[OfertaLeida]:
        """Devuelve la oferta escaneada antes de la purga."""
        return [self._oferta_escaneada]

    def escanear_cerradas_recientes(self, dias: int) -> list[OfertaLeida]:
        """No hay cerradas recientes en este escenario."""
        del dias
        return []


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


def _escribir_texto(ruta: Path, codigo: str, texto: str | None) -> None:
    """Cambia el texto de una oferta, como haría api-persistencia."""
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


def _encaje(
    ruta_cache: Path,
    codigo: str,
    version: int,
    modelo: str,
) -> dict | None:
    """Devuelve la fila de encaje de una oferta y una versión de perfil."""
    conexion = sqlite3.connect(str(ruta_cache))
    try:
        conexion.row_factory = sqlite3.Row
        fila = conexion.execute(
            "SELECT evaluable, puntuacion, motivo, texto_hash FROM encajes "
            "WHERE comunidad = ? AND codigo = ? AND version_perfil = ? "
            "AND modelo_encaje = ? AND version_prompt = ?;",
            (_COMUNIDAD, codigo, version, modelo, VERSION_PROMPT),
        ).fetchone()
    finally:
        conexion.close()
    return dict(fila) if fila is not None else None


def _clave(config: ConfigEncaje, codigo: str, version: int) -> ClaveCache:
    """Compone la clave de caché de una oferta y una versión del perfil."""
    return ClaveCache(
        comunidad=_COMUNIDAD,
        codigo=codigo,
        version_perfil=version,
        modelo_encaje=config.ollama.modelo_encaje,
        version_prompt=VERSION_PROMPT,
    )


# ---------------------------------------------------------------------------
# Entorno de prueba
# ---------------------------------------------------------------------------

@dataclass
class Entorno:
    """Piezas de un escenario con SQLite de ofertas y caché temporales."""

    config: ConfigEncaje
    cliente: OllamaFalso
    perfil: PerfilFalso
    adaptador: AdaptadorLecturaOfertas
    repositorio: RepositorioEncaje
    servicio: ServicioPuntuacion
    tarea: TareaRecalcEncajes
    ruta_ofertas: Path
    ruta_cache: Path


def _entorno(
    tmp_path: Path,
    ofertas: list[dict[str, object]],
    *,
    version_activa: int = 2,
    ultima_version: int | None = None,
    pendiente: bool = False,
    cadencia: int = 3600,
) -> Entorno:
    """Monta el SQLite de ofertas, la caché migrada y la tarea con dobles."""
    ruta_ofertas = _crear_bd_ofertas(tmp_path / "job_emcan.db", ofertas)
    ruta_cache = tmp_path / "job_emcan_encaje.db"
    migrar_cache(ruta_cache)

    config = ConfigEncaje()
    config.sondeo.cadencia_segundos = cadencia

    repositorio = RepositorioEncaje(
        ruta_cache, config.cache.busy_timeout_ms
    )
    if ultima_version is not None or pendiente:
        repositorio.actualizar_control_perfil(
            ultima_version_perfil=ultima_version,
            recalc_pendiente=pendiente,
        )

    cliente = OllamaFalso(concurrencia=config.ollama.concurrencia)
    perfil = PerfilFalso(version_activa)
    adaptador = AdaptadorLecturaOfertas(ruta_ofertas)
    servicio = ServicioPuntuacion(config, cliente)
    tarea = TareaRecalcEncajes(
        config, adaptador, perfil, servicio, repositorio
    )
    return Entorno(
        config=config,
        cliente=cliente,
        perfil=perfil,
        adaptador=adaptador,
        repositorio=repositorio,
        servicio=servicio,
        tarea=tarea,
        ruta_ofertas=ruta_ofertas,
        ruta_cache=ruta_cache,
    )


def _control(repositorio: RepositorioEncaje):
    """Devuelve el control de la versión del perfil, que debe existir."""
    control = repositorio.leer_control_perfil()
    assert control is not None
    return control


async def _lanzar_y_esperar(
    tarea: TareaRecalcEncajes, forzar: bool = False
) -> ResultadoLanzamiento:
    """Lanza un recálculo manual y espera a que termine en segundo plano."""
    resultado = await tarea.lanzar(forzar=forzar)
    limite = time.monotonic() + 10.0
    while tarea.recalculando:
        assert time.monotonic() < limite, "el recálculo no terminó"
        await asyncio.sleep(0.01)
    return resultado


# ---------------------------------------------------------------------------
# Sondeo, conjunto de recálculo e histórico por versión
# ---------------------------------------------------------------------------

class TestSondeoYConjunto:
    """El sondeo detecta la versión y recalcula solo el conjunto aplicable."""

    def test_version_2_a_4_recalcula_vigentes_y_cerradas_recientes(
        self, tmp_path: Path
    ) -> None:
        reciente = (date.today() - timedelta(days=2)).isoformat()
        antigua = (date.today() - timedelta(days=8)).isoformat()
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "VIGENTE"},
                {
                    "codigo": "CERRADA-RECIENTE",
                    "estado": "cerrada",
                    "fecha_cierre": reciente,
                },
                {
                    "codigo": "CERRADA-ANTIGUA",
                    "estado": "cerrada",
                    "fecha_cierre": antigua,
                },
            ],
            version_activa=2,
            ultima_version=1,
        )

        primera = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert primera is not None
        assert entorno.cliente.generar_llamadas == 2
        assert _control(entorno.repositorio).ultima_version_perfil == 2
        assert _encaje(
            entorno.ruta_cache,
            "CERRADA-ANTIGUA",
            2,
            entorno.config.ollama.modelo_encaje,
        ) is None

        entorno.cliente.generar_llamadas = 0
        entorno.perfil.version = 4
        segunda = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert segunda is not None
        assert entorno.cliente.generar_llamadas == 2
        for codigo in ("VIGENTE", "CERRADA-RECIENTE"):
            fila = _encaje(
                entorno.ruta_cache,
                codigo,
                4,
                entorno.config.ollama.modelo_encaje,
            )
            assert fila is not None
            assert fila["puntuacion"] == _PUNTUACION
        assert _encaje(
            entorno.ruta_cache,
            "CERRADA-ANTIGUA",
            4,
            entorno.config.ollama.modelo_encaje,
        ) is None
        assert _control(entorno.repositorio).ultima_version_perfil == 4

    def test_cerrada_reciente_con_interesada_false_se_recalcula(
        self, tmp_path: Path
    ) -> None:
        reciente = (date.today() - timedelta(days=3)).isoformat()
        entorno = _entorno(
            tmp_path,
            [
                {
                    "codigo": "CERRADA-NO-INTERESA",
                    "estado": "cerrada",
                    "fecha_cierre": reciente,
                    "interesada": 0,
                }
            ],
            version_activa=4,
            ultima_version=2,
        )

        asyncio.run(entorno.tarea.ejecutar_ciclo())

        fila = _encaje(
            entorno.ruta_cache,
            "CERRADA-NO-INTERESA",
            4,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila is not None
        assert fila["puntuacion"] == _PUNTUACION

    def test_encajes_de_la_version_2_siguen_disponibles(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}],
            version_activa=2,
            ultima_version=1,
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        entorno.perfil.version = 4
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        fila_v2 = _encaje(
            entorno.ruta_cache,
            "OF-1",
            2,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v2 is not None
        assert fila_v2["puntuacion"] == _PUNTUACION
        assert fila_v2["motivo"] == _MOTIVO
        assert fila_v2["evaluable"] == 1

    def test_sin_cambio_de_version_no_encola(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}],
            version_activa=4,
            ultima_version=4,
        )

        assert asyncio.run(entorno.tarea.ejecutar_ciclo()) is None
        assert _contar(entorno.ruta_cache, "tareas") == 0
        assert entorno.cliente.generar_llamadas == 0

    def test_sin_perfil_activo_no_encola(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}],
            version_activa=0,
            ultima_version=2,
        )

        assert asyncio.run(entorno.tarea.ejecutar_ciclo()) is None
        resultado = asyncio.run(entorno.tarea.lanzar())

        assert resultado == ResultadoLanzamiento()
        assert resultado.sin_perfil
        assert _contar(entorno.ruta_cache, "tareas") == 0
        assert entorno.cliente.generar_llamadas == 0


# ---------------------------------------------------------------------------
# Forzar y oferta purgada con histórico
# ---------------------------------------------------------------------------

class TestForzarYHistorico:
    """El recálculo forzado respeta las versiones anteriores y la purga."""

    def test_forzar_ignora_la_version_activa_y_conserva_las_anteriores(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
            version_activa=4,
            ultima_version=1,
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())
        entorno.repositorio.guardar_encaje(
            _clave(entorno.config, "OF-1", 2),
            ResultadoEncaje(
                evaluable=True,
                puntuacion=5,
                motivo="Motivo de la versión 2.",
                texto_hash="hash-de-la-version-2",
            ),
        )

        entorno.cliente.generar_llamadas = 0
        entorno.cliente.puntuacion = 9
        entorno.cliente.motivo = "Motivo forzado."
        resultado = asyncio.run(
            _lanzar_y_esperar(entorno.tarea, forzar=True)
        )

        assert resultado.lanzada
        assert entorno.cliente.generar_llamadas == 2
        fila_v4 = _encaje(
            entorno.ruta_cache,
            "OF-1",
            4,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v4 is not None
        assert fila_v4["puntuacion"] == 9
        fila_v2 = _encaje(
            entorno.ruta_cache,
            "OF-1",
            2,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v2 is not None
        assert fila_v2["puntuacion"] == 5
        assert _control(entorno.repositorio).ultima_version_perfil == 4

    def test_oferta_purgada_con_evaluable_no_se_recalcula_ni_sobrescribe(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "PURGADA"}, {"codigo": "OTRA"}],
            version_activa=2,
            ultima_version=1,
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())
        fila_v2 = _encaje(
            entorno.ruta_cache,
            "PURGADA",
            2,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v2 is not None

        # La oferta se purga: pierde el texto pero conserva la caché.
        _escribir_texto(entorno.ruta_ofertas, "PURGADA", None)
        entorno.cliente.generar_llamadas = 0
        entorno.perfil.version = 4
        asyncio.run(entorno.tarea.ejecutar_ciclo())

        # Solo se recalcula la oferta que conserva texto.
        assert entorno.cliente.generar_llamadas == 1
        assert _encaje(
            entorno.ruta_cache,
            "PURGADA",
            4,
            entorno.config.ollama.modelo_encaje,
        ) is None
        fila_v2_despues = _encaje(
            entorno.ruta_cache,
            "PURGADA",
            2,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v2_despues == fila_v2
        assert fila_v2_despues["evaluable"] == 1

        historico = entorno.repositorio.leer_encaje(
            _clave(entorno.config, "PURGADA", 2),
            "hash-irrelevante",
            tiene_texto=False,
        )
        assert historico is not None
        assert historico.evaluable
        assert historico.puntuacion == fila_v2["puntuacion"]
        assert historico.motivo == fila_v2["motivo"]

    def test_oferta_purgada_tras_el_escaneo_conserva_el_historico(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "PURGADA"}],
            version_activa=4,
            ultima_version=1,
        )
        asyncio.run(entorno.tarea.ejecutar_ciclo())
        oferta_escaneada = entorno.adaptador.leer_oferta(
            _COMUNIDAD, "PURGADA"
        )
        assert oferta_escaneada is not None
        fila_v4 = _encaje(
            entorno.ruta_cache,
            "PURGADA",
            4,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila_v4 is not None

        # La oferta se purga entre el escaneo y la relectura de la tarea.
        _escribir_texto(entorno.ruta_ofertas, "PURGADA", None)
        entorno.repositorio.actualizar_control_perfil(recalc_pendiente=True)
        entorno.cliente.generar_llamadas = 0
        tarea = TareaRecalcEncajes(
            entorno.config,
            AdaptadorConPurga(entorno.ruta_ofertas, oferta_escaneada),
            entorno.perfil,
            entorno.servicio,
            entorno.repositorio,
        )

        id_tarea = asyncio.run(tarea.ejecutar_ciclo())

        assert id_tarea is not None
        # No se recalcula ni se sobrescribe la entrada evaluable histórica.
        assert entorno.cliente.generar_llamadas == 0
        assert _encaje(
            entorno.ruta_cache,
            "PURGADA",
            4,
            entorno.config.ollama.modelo_encaje,
        ) == fila_v4
        assert _control(entorno.repositorio).recalc_pendiente is False


# ---------------------------------------------------------------------------
# Control de versión, fallos y reanudación
# ---------------------------------------------------------------------------

class TestControlYFallos:
    """El control avanza solo sin fallos y los fallos se reintentan."""

    def test_sin_fallos_avanza_la_version_y_deja_pendiente_0(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
            version_activa=4,
            ultima_version=2,
            pendiente=True,
        )

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 4
        assert control.recalc_pendiente is False
        estado = entorno.repositorio.consultar_tarea(id_tarea)
        assert estado is not None
        assert estado.tipo == TIPO_TAREA_RECALC
        assert estado.estado == "completada"
        assert (
            estado.total,
            estado.procesadas,
            estado.exitos,
            estado.fallos,
        ) == (2, 2, 2, 0)

    def test_con_fallos_no_avanza_y_el_siguiente_ciclo_reintenta(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
            version_activa=4,
            ultima_version=2,
        )
        entorno.cliente.fallar_en = {1}

        primera = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert primera is not None
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 2
        assert control.recalc_pendiente is True
        estado = entorno.repositorio.consultar_tarea(primera)
        assert estado is not None
        assert estado.estado == "fallida"
        assert (
            estado.procesadas,
            estado.exitos,
            estado.fallos,
        ) == (2, 1, 1)
        assert estado.ofertas_fallidas == [
            FalloOferta(
                comunidad=_COMUNIDAD,
                codigo="OF-1",
                error="timeout",
            )
        ]

        entorno.cliente.fallar_en = set()
        entorno.cliente.generar_llamadas = 0
        segunda = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert segunda is not None
        # Solo se reintenta la oferta pendiente; la otra se reutiliza.
        assert entorno.cliente.generar_llamadas == 1
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 4
        assert control.recalc_pendiente is False
        estado = entorno.repositorio.consultar_tarea(segunda)
        assert estado is not None
        assert estado.estado == "completada"
        assert (
            estado.procesadas,
            estado.exitos,
            estado.fallos,
        ) == (2, 2, 0)

    def test_fallo_de_ollama_continua_con_las_demas(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "OF-1"},
                {"codigo": "OF-2"},
                {"codigo": "OF-3"},
            ],
            version_activa=4,
            ultima_version=2,
        )
        entorno.cliente.fallar_en = {2}

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        assert _encaje(
            entorno.ruta_cache,
            "OF-1",
            4,
            entorno.config.ollama.modelo_encaje,
        ) is not None
        assert _encaje(
            entorno.ruta_cache,
            "OF-2",
            4,
            entorno.config.ollama.modelo_encaje,
        ) is None
        assert _encaje(
            entorno.ruta_cache,
            "OF-3",
            4,
            entorno.config.ollama.modelo_encaje,
        ) is not None
        estado = entorno.repositorio.consultar_tarea(id_tarea)
        assert estado is not None
        assert estado.estado == "fallida"
        assert estado.fallos == 1
        assert [fallo.codigo for fallo in estado.ofertas_fallidas] == ["OF-2"]
        assert _control(entorno.repositorio).recalc_pendiente is True

    def test_tarea_interrumpida_se_reanuda_por_las_pendientes(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [
                {"codigo": "OF-1"},
                {"codigo": "OF-2"},
                {"codigo": "OF-3"},
            ],
            version_activa=4,
            ultima_version=4,
            pendiente=True,
        )
        oferta_1 = entorno.adaptador.leer_oferta(_COMUNIDAD, "OF-1")
        assert oferta_1 is not None
        entorno.repositorio.guardar_encaje(
            _clave(entorno.config, "OF-1", 4),
            ResultadoEncaje(
                evaluable=True,
                puntuacion=8,
                motivo="Ya estaba hecho antes de la interrupción.",
                texto_hash=entorno.servicio.texto_hash(oferta_1),
            ),
        )
        entorno.cliente.generar_llamadas = 0

        id_tarea = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert id_tarea is not None
        assert entorno.cliente.generar_llamadas == 2
        fila = _encaje(
            entorno.ruta_cache,
            "OF-1",
            4,
            entorno.config.ollama.modelo_encaje,
        )
        assert fila is not None
        assert fila["puntuacion"] == 8
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 4
        assert control.recalc_pendiente is False

    def test_cambio_de_version_a_mitad_termina_con_la_inicial(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
            version_activa=2,
            ultima_version=1,
        )

        def cambiar_version() -> None:
            entorno.perfil.version = 3

        entorno.cliente.al_generar = cambiar_version

        primera = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert primera is not None
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 2
        assert control.recalc_pendiente is False
        assert _encaje(
            entorno.ruta_cache,
            "OF-1",
            2,
            entorno.config.ollama.modelo_encaje,
        ) is not None
        assert _encaje(
            entorno.ruta_cache,
            "OF-1",
            3,
            entorno.config.ollama.modelo_encaje,
        ) is None

        entorno.cliente.al_generar = None
        segunda = asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert segunda is not None
        control = _control(entorno.repositorio)
        assert control.ultima_version_perfil == 3
        assert _encaje(
            entorno.ruta_cache,
            "OF-1",
            3,
            entorno.config.ollama.modelo_encaje,
        ) is not None


# ---------------------------------------------------------------------------
# Lanzamiento manual, semáforo compartido y parada
# ---------------------------------------------------------------------------

class TestManualSemaforoYParada:
    """La exclusión mutua, el semáforo global y la parada son correctos."""

    def test_peticion_manual_con_tarea_en_curso_devuelve_el_id_en_curso(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}, {"codigo": "OF-2"}],
            version_activa=2,
            ultima_version=1,
        )
        entorno.cliente.pausa = threading.Event()

        async def escenario() -> ResultadoLanzamiento:
            primero = await entorno.tarea.lanzar()
            assert primero.lanzada

            limite = time.monotonic() + 5.0
            while not entorno.cliente.en_generar:
                assert time.monotonic() < limite, "la generación no llegó"
                await asyncio.sleep(0.01)

            segundo = await entorno.tarea.lanzar()

            entorno.cliente.pausa.set()
            limite = time.monotonic() + 10.0
            while entorno.tarea.recalculando:
                assert time.monotonic() < limite, "el recálculo no terminó"
                await asyncio.sleep(0.01)

            assert segundo.id_tarea == primero.id_tarea
            assert segundo.en_curso is True
            assert segundo.version_perfil == 2
            return primero

        primero = asyncio.run(escenario())

        assert primero.id_tarea is not None
        assert _control(entorno.repositorio).ultima_version_perfil == 2
        estado = entorno.repositorio.consultar_tarea(primero.id_tarea)
        assert estado is not None
        assert estado.estado == "completada"

    def test_comparte_el_semaforo_global_de_ollama(
        self, tmp_path: Path
    ) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}],
            version_activa=2,
            ultima_version=1,
        )
        semaforo = obtener_semaforo_global(
            entorno.config.ollama.concurrencia
        )

        assert entorno.cliente.semaforo is semaforo
        otro_cliente = OllamaFalso(
            concurrencia=entorno.config.ollama.concurrencia
        )
        assert otro_cliente.semaforo is semaforo

    def test_no_registra_texto_ni_motivo(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1", "texto": "TEXTO_SECRETO_DE_PRUEBA"}],
            version_activa=2,
            ultima_version=1,
        )
        entorno.cliente.motivo = "MOTIVO_SECRETO_DE_PRUEBA"

        asyncio.run(entorno.tarea.ejecutar_ciclo())

        assert "TEXTO_SECRETO_DE_PRUEBA" not in caplog.text
        assert "MOTIVO_SECRETO_DE_PRUEBA" not in caplog.text

    def test_parada_limpia_sin_nuevos_ciclos(self, tmp_path: Path) -> None:
        entorno = _entorno(
            tmp_path,
            [{"codigo": "OF-1"}],
            version_activa=2,
            ultima_version=1,
            cadencia=3600,
        )

        async def escenario() -> None:
            await entorno.tarea.iniciar()
            limite = time.monotonic() + 5.0
            while (
                entorno.tarea.ultimo_id_tarea is None
                or entorno.tarea.recalculando
            ):
                assert time.monotonic() < limite, "el primer ciclo no terminó"
                await asyncio.sleep(0.01)

            llamadas = entorno.cliente.generar_llamadas
            await entorno.tarea.detener()
            await asyncio.sleep(0.05)

            assert not entorno.tarea.activa
            assert entorno.tarea.id_tarea_en_curso is None
            assert entorno.cliente.generar_llamadas == llamadas

        asyncio.run(escenario())

        assert _contar(entorno.ruta_cache, "tareas") == 1
        assert entorno.tarea.ultimo_id_tarea is not None
        assert _control(entorno.repositorio).ultima_version_perfil == 2
