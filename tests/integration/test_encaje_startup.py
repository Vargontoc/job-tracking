"""Pruebas de integración del arranque y apagado del encaje (TASK-017).

Montan la aplicación real con ``TestClient`` y un entorno temporal (config de
prueba, caché del encaje y SQLite de ofertas en ``tmp_path``) para comprobar
que al arrancar se crea y migra la caché propia del encaje en modo ``wal``, que
el router ``/encaje`` queda registrado y responde, que las dos tareas de fondo
están activas y que las tareas ``en_curso`` se reconcilian como
``interrumpida``; que una caché corrupta o en versión futura y una
configuración malformada registran el error y dejan solo el encaje no
disponible, sin abortar el arranque ni sobrescribir el fichero; que con la
feature no disponible ``GET /health`` sigue ``healthy`` y ``/encaje`` responde
``503`` con el modelo de error común; que el apagado detiene las dos tareas del
encaje antes de cerrar las conexiones SQLite; y que la integración no altera
los endpoints de los sprints 01–07, los paquetes ajenos ni
``data/job_emcan.db``.

Los ciclos de las tareas de fondo se sustituyen por dobles sin trabajo, de modo
que no hay red real ni escrituras en ``data/``; el planificador del buscador y
las tareas de ingesta, purga, histórico e integridad también quedan aislados.
"""

import hashlib
import importlib
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from source.api.buscador.scheduler import Scheduler
from source.api.encaje.embeddings_task import TareaEmbeddings
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.recalc_task import TareaRecalcEncajes
from source.api.encaje.repository import RepositorioEncaje
from source.api.historico.task import TareaHistorico
from source.api.integridad.task import AccionArranque, TareaIntegridad
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.purge import TareaPurga

#: Raíz del repositorio, independiente del directorio de trabajo del test.
BASE_PROYECTO = Path(__file__).resolve().parents[2]

#: SQLite real de api-persistencia: el arranque no debe tocarlo (SUP-002).
RUTA_BD_REAL = BASE_PROYECTO / "data" / "job_emcan.db"

#: Versión de esquema que aplica el migrador de la caché del encaje.
VERSION_ESPERADA = 1

#: Versión de esquema inventada, superior a la última migración disponible.
VERSION_FUTURA = 99

#: Paquetes de los sprints 01–07 que la feature no debe modificar (SUP-001).
_DIRECTORIOS_PROTEGIDOS = (
    "source/api/buscador",
    "source/api/persistencia",
    "source/api/historico",
    "source/api/integridad",
    "source/api/listado",
    "source/api/perfil",
)
_FICHEROS_PROTEGIDOS = (
    "source/api/parser.py",
    "source/api/downloader.py",
    "source/api/assembler.py",
)


# ---------------------------------------------------------------------------
# Entorno temporal
# ---------------------------------------------------------------------------


@dataclass
class Entorno:
    """Rutas del entorno de prueba dentro de ``tmp_path``."""

    tmp_path: Path
    ruta_bd: str
    ruta_bd_historico: str
    ruta_bd_perfil: str
    ruta_bd_encaje: str
    pdfs_dir: Path
    seen_codes_path: str
    config_persistencia_path: Path
    config_historico_path: Path
    config_integridad_path: Path
    config_listado_path: Path
    config_perfil_path: Path
    config_encaje_path: Path


def _crear_entorno(tmp_path: Path) -> Entorno:
    """Crea configuraciones y datos temporales para el arranque de la app."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    pdfs_dir = data_dir / "pdfs"

    ruta_bd = str(data_dir / "persistencia.db")
    ruta_bd_historico = str(data_dir / "historico.db")
    ruta_bd_perfil = str(data_dir / "perfil.db")
    ruta_bd_encaje = str(data_dir / "job_emcan_encaje.db")

    seen_codes_path = data_dir / "seen_codes.json"
    seen_codes_path.write_text("[]", encoding="utf-8")

    config_persistencia = config_dir / "persistencia.yaml"
    config_persistencia.write_text(
        "base_de_datos:\n"
        f"  ruta: {ruta_bd}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "ingesta:\n"
        "  cadencia_segundos: 3600\n"
        "purga:\n"
        "  dias_retencion: 7\n"
        "  frecuencia_segundos: 86400\n",
        encoding="utf-8",
    )

    config_historico = config_dir / "historico.yaml"
    config_historico.write_text(
        "zona_horaria: Europe/Madrid\n"
        "hora_ejecucion: 2\n"
        "ausencias_consecutivas: 2\n"
        "umbral_caida_pct: 30\n"
        "recuento_minimo: 70\n"
        "rutas:\n"
        f"  sqlite_historico: {ruta_bd_historico}\n"
        f"  sqlite_persistencia: {ruta_bd}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "persistencia:\n"
        "  url_base: http://localhost:19999\n"
        "pdf:\n"
        "  comunidad: Cantabria\n"
        "  identificador: cantabria\n",
        encoding="utf-8",
    )

    config_integridad = config_dir / "integridad.yaml"
    config_integridad.write_text(
        "zona_horaria: Europe/Madrid\n"
        "hora_ejecucion: 2\n"
        "margen_catchup: 60\n"
        "dias_retencion: 30\n"
        "tolerancia_absoluta: 1\n"
        "tolerancia_relativa_pct: 5\n"
        "umbral_cordura: 70\n"
        "rutas:\n"
        f"  base_pdfs: {pdfs_dir}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "comunidades:\n"
        "  - identificador: cantabria\n"
        "    url_pdf: http://localhost:19999/cantabria.pdf\n",
        encoding="utf-8",
    )

    config_listado = config_dir / "listado.yaml"
    config_listado.write_text(
        f"ruta_bd: {ruta_bd}\n"
        "tamano_pagina_por_defecto: 20\n"
        "tamano_pagina_maximo: 100\n",
        encoding="utf-8",
    )

    # Sin comillas: la ruta de Windows conserva sus separadores como literal.
    config_perfil = config_dir / "perfil.yaml"
    config_perfil.write_text(
        "perfil:\n"
        f"  ruta_bd: {ruta_bd_perfil}\n"
        "  busy_timeout_ms: 5000\n"
        "validacion:\n"
        "  longitud_maxima_elemento: 200\n"
        "  maximo_elementos_por_lista: 100\n"
        "  longitud_maxima_criterios: 5000\n"
        "  tamano_maximo_payload_bytes: 1048576\n",
        encoding="utf-8",
    )

    # La ruta de la caché es relativa a la raíz del proyecto (DEC-001): el test
    # sitúa el directorio de trabajo en ``tmp_path``, así que no toca ``data/``.
    config_encaje = config_dir / "encaje.yaml"
    config_encaje.write_text(
        "ollama:\n"
        "  url_base: http://localhost:19999\n"
        "cache:\n"
        "  ruta_bd: data/job_emcan_encaje.db\n"
        "  busy_timeout_ms: 5000\n"
        "sondeo:\n"
        "  cadencia_segundos: 3600\n"
        "recalc:\n"
        "  dias_reciente: 7\n",
        encoding="utf-8",
    )

    return Entorno(
        tmp_path=tmp_path,
        ruta_bd=ruta_bd,
        ruta_bd_historico=ruta_bd_historico,
        ruta_bd_perfil=ruta_bd_perfil,
        ruta_bd_encaje=ruta_bd_encaje,
        pdfs_dir=pdfs_dir,
        seen_codes_path=str(seen_codes_path),
        config_persistencia_path=config_persistencia,
        config_historico_path=config_historico,
        config_integridad_path=config_integridad,
        config_listado_path=config_listado,
        config_perfil_path=config_perfil,
        config_encaje_path=config_encaje,
    )


async def _ciclo_sin_trabajo(_self) -> None:
    """Doble del ciclo periódico: no escanea ofertas ni llama a nadie."""
    return None


def _parchear(monkeypatch, entorno: Entorno) -> None:
    """Aísla las tareas de fondo y apunta la configuración a ``tmp_path``."""
    from source.api.buscador.models import ConfigBuscador

    config_buscador = ConfigBuscador(
        ruta_seen_codes=entorno.seen_codes_path,
    )
    monkeypatch.setattr(
        "source.api.buscador.config.cargar_configuracion",
        lambda: config_buscador,
    )

    monkeypatch.setattr(
        "source.api.persistencia.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_persistencia_path),
    )
    monkeypatch.setattr(
        "source.api.historico.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_historico_path),
    )
    monkeypatch.setattr(
        "source.api.integridad.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_integridad_path),
    )
    monkeypatch.setattr(
        "source.api.listado.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_listado_path),
    )
    monkeypatch.setattr(
        "source.api.perfil.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_perfil_path),
    )
    monkeypatch.setattr(
        "source.api.encaje.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_encaje_path),
    )

    # La caché del encaje se resuelve relativa a la raíz del proyecto: el test
    # la sitúa en ``tmp_path`` sin escribir en ``data/``.
    monkeypatch.chdir(entorno.tmp_path)

    # Evitar que el planificador del buscador arranque un hilo real.
    monkeypatch.setattr(Scheduler, "iniciar", lambda self: None)

    # Los hilos de las tareas existentes siguen vivos, pero no ejecutan trabajo
    # real: ni peticiones HTTP ni escrituras en sus bases de datos.
    monkeypatch.setattr(TareaIngesta, "_ejecutar_ciclo", lambda self: None)
    monkeypatch.setattr(
        TareaPurga, "_ejecutar_purga_si_posible", lambda self: None
    )
    monkeypatch.setattr(
        TareaHistorico, "ejecutar_cierre_diario", lambda self: None
    )
    monkeypatch.setattr(
        TareaHistorico,
        "_esperar_hora_configurada",
        lambda self: self._evento_parada.wait(timeout=0.05),
    )
    monkeypatch.setattr(
        TareaIntegridad,
        "_decidir_arranque",
        lambda self, ahora, hay_meta_hoy: AccionArranque.ESPERAR_NORMAL,
    )
    monkeypatch.setattr(TareaIntegridad, "_ejecutar_dia", lambda self: None)

    # Las dos tareas del encaje no ejecutan ciclos reales: ni Ollama, ni
    # ``GET /perfil/activo``, ni escrituras en el SQLite de ofertas.
    monkeypatch.setattr(TareaEmbeddings, "ejecutar_ciclo", _ciclo_sin_trabajo)
    monkeypatch.setattr(
        TareaRecalcEncajes, "ejecutar_ciclo", _ciclo_sin_trabajo
    )


@pytest.fixture
def app_encaje(tmp_path, monkeypatch):
    """Devuelve (client, main_mod, entorno) con la aplicación arrancada."""
    entorno = _crear_entorno(tmp_path)
    _parchear(monkeypatch, entorno)

    import source.api.main as main_mod

    main_mod = importlib.reload(main_mod)
    with TestClient(main_mod.app) as client:
        yield client, main_mod, entorno


# ---------------------------------------------------------------------------
# Arranque: caché propia, estado, router y tareas del encaje
# ---------------------------------------------------------------------------


class TestArranqueEncaje:
    """El encaje queda integrado en el ciclo de vida (REQ-012, DEC-001)."""

    def test_cache_creada_migrada_y_en_wal(self, app_encaje):
        """La caché del encaje existe, está en ``wal`` y con su esquema."""
        client, main_mod, entorno = app_encaje

        ruta = Path(entorno.ruta_bd_encaje)
        assert ruta.exists()

        conexion = sqlite3.connect(str(ruta))
        try:
            modo = conexion.execute("PRAGMA journal_mode;").fetchone()[0]
            version = conexion.execute(
                "SELECT MAX(version) FROM schema_version;"
            ).fetchone()[0]
            tablas = {
                fila[0]
                for fila in conexion.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                )
            }
        finally:
            conexion.close()

        assert str(modo).lower() == "wal"
        assert version == VERSION_ESPERADA
        assert {
            "schema_version",
            "encajes",
            "embedding_texto_hash",
            "tareas",
            "tareas_fallos",
            "control_perfil",
        } <= tablas

    def test_estado_del_encaje_en_app_state(self, app_encaje):
        """La configuración, los servicios y la disponibilidad están al día."""
        client, main_mod, entorno = app_encaje

        config = main_mod.app_state.get("config_encaje")
        assert config is not None
        assert config.cache.ruta_bd == "data/job_emcan_encaje.db"
        assert config.cache.busy_timeout_ms == 5000

        assert main_mod.app_state.get("repositorio_encaje") is not None
        assert main_mod.app_state.get("servicio_embeddings") is not None
        assert main_mod.app_state.get("servicio_puntuacion") is not None
        assert main_mod.app_state.get("cliente_ollama") is not None
        assert main_mod.app_state.get("cliente_perfil") is not None
        assert main_mod.app_state.get("tarea_embeddings") is not None
        assert main_mod.app_state.get("tarea_recalc") is not None
        assert main_mod.app_state.get("encaje_disponible") is True

    def test_router_del_encaje_registrado_y_responde(self, app_encaje):
        """El router del encaje existe con su prefijo y su sonda responde."""
        client, main_mod, entorno = app_encaje

        assert hasattr(main_mod, "encaje_router")
        assert main_mod.encaje_router.prefix == "/encaje"
        assert ("/encaje", "GET") in _rutas(main_mod.encaje_router)

        # FastAPI 0.163 incluye los routers como envoltorios diferidos:
        # ``app.routes`` no aplana sus rutas y el envoltorio no expone ``path``,
        # así que la comparación directa de conjuntos no ve lo incluido. La
        # resolución pública del nombre comprueba que la sonda está registrada
        # en la aplicación con su camino exacto.
        assert main_mod.app.url_path_for("estado_encaje") == "/encaje"

        respuesta = client.get("/encaje")
        assert respuesta.status_code == 200
        assert respuesta.json() == {"disponible": True}

    def test_rutas_del_encaje_no_solapan(self, app_encaje):
        """Ninguna ruta del encaje coincide con otra de la API."""
        client, main_mod, entorno = app_encaje

        encaje = _rutas(main_mod.encaje_router)
        for router in (
            main_mod.buscador_router,
            main_mod.persistencia_router,
            main_mod.historico_router,
            main_mod.integridad_router,
            main_mod.listado_router,
            main_mod.perfil_router,
        ):
            assert encaje.isdisjoint(_rutas(router))

    def test_las_dos_tareas_estan_activas(self, app_encaje):
        """Embeddings y recálculo arrancan junto al resto de tareas."""
        client, main_mod, entorno = app_encaje

        tarea_embeddings = main_mod.app_state.get("tarea_embeddings")
        tarea_recalc = main_mod.app_state.get("tarea_recalc")

        assert tarea_embeddings.activa is True
        assert tarea_recalc.activa is True
        assert main_mod.app_state.get("tarea_integridad") is not None

    def test_tareas_en_curso_quedan_interrumpidas(
        self, tmp_path, monkeypatch
    ):
        """Al arrancar, las tareas ``en_curso`` se marcan ``interrumpida``."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)

        ruta = Path(entorno.ruta_bd_encaje)
        migrar_cache(ruta, 5000)
        repositorio = RepositorioEncaje(ruta, 5000)
        id_tarea = repositorio.crear_tarea("recalc", 4)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200

            estado = repositorio.consultar_tarea(id_tarea)
            assert estado is not None
            assert estado.estado == "interrumpida"
            assert estado.finalizada_en is not None


# ---------------------------------------------------------------------------
# Modo degradado
# ---------------------------------------------------------------------------


class TestModoDegradado:
    """Un fallo de inicialización deja solo el encaje fuera (DEC-008)."""

    def test_cache_corrupta_registra_error_y_no_aborta(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un fichero que no es SQLite deja el encaje no disponible."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        ruta = Path(entorno.ruta_bd_encaje)
        contenido_corrupto = b"esto no es un fichero SQLite valido"
        ruta.write_bytes(contenido_corrupto)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("encaje_disponible") is False
                assert main_mod.app_state.get("repositorio_encaje") is None

                # El resto de la API sigue disponible (ALT-012).
                assert client.get("/buscador/status").status_code == 200
                assert client.get("/listado/filtros").status_code == 200
                assert client.get("/perfil/activo").status_code == 200

        # El fichero corrupto no se sobrescribe.
        assert ruta.read_bytes() == contenido_corrupto
        assert any(
            "encaje" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_version_futura_registra_error_y_no_sobrescribe(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un esquema en versión futura deja el encaje fuera sin tocarlo."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        ruta = Path(entorno.ruta_bd_encaje)
        _crear_version_futura(ruta)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("encaje_disponible") is False
                assert main_mod.app_state.get("repositorio_encaje") is None
                assert client.get("/listado/filtros").status_code == 200

        conexion = sqlite3.connect(str(ruta))
        try:
            version = conexion.execute(
                "SELECT MAX(version) FROM schema_version;"
            ).fetchone()[0]
            tablas = {
                fila[0]
                for fila in conexion.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                )
            }
        finally:
            conexion.close()

        assert version == VERSION_FUTURA
        assert "encajes" not in tablas
        assert any(
            "encaje" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_config_malformada_registra_error_y_no_bloquea(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un YAML malformado se registra y el resto de la API arranca."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        rota = tmp_path / "encaje_roto.yaml"
        rota.write_text("cache: [sin_cerrar\n", encoding="utf-8")
        monkeypatch.setattr(
            "source.api.encaje.config.DEFAULT_CONFIG_PATH", rota
        )

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("config_encaje") is None
                assert main_mod.app_state.get("repositorio_encaje") is None
                assert main_mod.app_state.get("encaje_disponible") is False
                # Sin configuración válida no se abre ni se crea la caché.
                assert not Path(entorno.ruta_bd_encaje).exists()
                assert client.get("/buscador/status").status_code == 200

        assert any(
            "encaje" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_config_ausente_usa_valores_por_defecto(
        self, tmp_path, monkeypatch
    ):
        """Sin fichero de configuración se aplican los valores por defecto."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        monkeypatch.setattr(
            "source.api.encaje.config.DEFAULT_CONFIG_PATH",
            tmp_path / "no_existe.yaml",
        )

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            config = main_mod.app_state.get("config_encaje")
            assert config is not None
            assert config.cache.ruta_bd == "data/job_emcan_encaje.db"
            assert config.cache.busy_timeout_ms == 5000
            assert config.sondeo.cadencia_segundos == 60
            assert main_mod.app_state.get("encaje_disponible") is True
            assert (tmp_path / "data" / "job_emcan_encaje.db").exists()

    def test_no_disponible_health_healthy_y_encaje_503(
        self, tmp_path, monkeypatch
    ):
        """Con la feature no disponible ``/health`` sigue y ``/encaje`` da 503."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        ruta = Path(entorno.ruta_bd_encaje)
        ruta.write_bytes(b"cache corrupta")

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").json() == {"status": "healthy"}

            respuesta = client.get("/encaje")
            assert respuesta.status_code == 503
            cuerpo = respuesta.json()
            assert cuerpo["codigo"] == "SERVICIO_NO_DISPONIBLE"
            assert cuerpo["mensaje"]
            assert cuerpo["detalles"] is None


# ---------------------------------------------------------------------------
# Apagado ordenado
# ---------------------------------------------------------------------------


class TestApagado:
    """El apagado detiene las tareas del encaje antes de cerrar conexiones."""

    def test_apagado_detiene_las_dos_tareas(self, tmp_path, monkeypatch):
        """Al salir del ``lifespan`` las tareas quedan detenidas."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)

        ciclos = {"embeddings": 0, "recalc": 0}

        async def ciclo_embeddings(self):
            ciclos["embeddings"] += 1
            return None

        async def ciclo_recalc(self):
            ciclos["recalc"] += 1
            return None

        monkeypatch.setattr(
            TareaEmbeddings, "ejecutar_ciclo", ciclo_embeddings
        )
        monkeypatch.setattr(
            TareaRecalcEncajes, "ejecutar_ciclo", ciclo_recalc
        )

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            tarea_embeddings = main_mod.app_state.get("tarea_embeddings")
            tarea_recalc = main_mod.app_state.get("tarea_recalc")

        assert tarea_embeddings.activa is False
        assert tarea_recalc.activa is False
        # Como mucho, el ciclo inicial de arranque; el apagado no inicia otro.
        assert ciclos["embeddings"] <= 1
        assert ciclos["recalc"] <= 1

    def test_parada_antes_del_cierre_de_conexiones(
        self, tmp_path, monkeypatch
    ):
        """Las tareas se paran antes de cerrar las conexiones SQLite."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)

        orden: list[str] = []
        original_embeddings = TareaEmbeddings.detener
        original_recalc = TareaRecalcEncajes.detener

        async def detener_embeddings(self):
            orden.append("embeddings")
            await original_embeddings(self)

        async def detener_recalc(self):
            orden.append("recalc")
            await original_recalc(self)

        monkeypatch.setattr(
            TareaEmbeddings, "detener", detener_embeddings
        )
        monkeypatch.setattr(TareaRecalcEncajes, "detener", detener_recalc)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            for clave, nombre in (
                ("conexion_historico", "historico"),
                ("conexion_persistencia", "persistencia"),
            ):
                real = main_mod.app_state.get(clave)
                if real is not None:
                    main_mod.app_state[clave] = _ConexionEspia(
                        real, orden, nombre
                    )

        assert "embeddings" in orden
        assert "recalc" in orden
        for nombre in ("historico", "persistencia"):
            if nombre in orden:
                assert orden.index("embeddings") < orden.index(nombre)
                assert orden.index("recalc") < orden.index(nombre)


# ---------------------------------------------------------------------------
# No regresión y aislamiento
# ---------------------------------------------------------------------------


class TestNoRegresion:
    """Los endpoints existentes responden y no hay escrituras no deseadas."""

    def test_endpoints_de_los_sprints_01_07_responden(self, app_encaje):
        """Parseo, buscador, persistencia, histórico, integridad, listado y perfil."""
        client, main_mod, entorno = app_encaje

        assert client.get("/health").status_code == 200
        # ``GET /parse`` descarga PDFs reales: solo se comprueba su registro.
        assert any(
            getattr(ruta, "path", None) == "/parse"
            for ruta in main_mod.app.routes
        )
        assert client.get("/buscador/status").status_code == 200
        assert (
            client.get("/persistencia/ofertas/vigentes").status_code == 200
        )
        assert (
            client.get(
                "/historico/resumen",
                params={"desde": "2026-11-01", "hasta": "2026-11-02"},
            ).status_code
            == 200
        )
        assert client.get("/integridad/ultimo").status_code == 200
        assert client.get("/integridad/pdfs").status_code == 200
        assert client.get("/listado").status_code == 200
        assert client.get("/listado/filtros").status_code == 200
        assert client.get("/perfil/activo").status_code == 200

    def test_no_escribe_en_data_pdfs(self, app_encaje):
        """El arranque no crea PDFs ni bases en ``data/pdfs``."""
        client, main_mod, entorno = app_encaje

        if entorno.pdfs_dir.exists():
            ficheros = [
                ruta
                for ruta in entorno.pdfs_dir.rglob("*")
                if ruta.is_file()
            ]
            assert ficheros == []

    def test_no_modifica_paquetes_previos(self, tmp_path, monkeypatch):
        """La integración no altera los paquetes de los sprints 01–07."""
        antes = _huella_codigo()

        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/listado/filtros").status_code == 200

        assert _huella_codigo() == antes

    def test_bd_real_conserva_contenido_y_mtime(self, tmp_path, monkeypatch):
        """El arranque no altera ``data/job_emcan.db`` (SUP-002)."""
        antes = _huella(RUTA_BD_REAL)

        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/listado/filtros").status_code == 200

        assert _huella(RUTA_BD_REAL) == antes


# ---------------------------------------------------------------------------
# Ayudas
# ---------------------------------------------------------------------------


class _ConexionEspia:
    """Envuelve una conexión SQLite para anotar el momento de su cierre."""

    def __init__(self, real, orden: list[str], nombre: str) -> None:
        self._real = real
        self._orden = orden
        self._nombre = nombre

    def close(self) -> None:
        self._orden.append(self._nombre)
        self._real.close()


def _crear_version_futura(ruta: Path) -> None:
    """Crea un SQLite con la tabla de versión propia en una versión futura."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(
            "CREATE TABLE schema_version ("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conexion.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (VERSION_FUTURA, "2026-12-01T10:00:00Z"),
        )
        conexion.commit()
    finally:
        conexion.close()


def _rutas(router) -> set[tuple[str, str]]:
    """Pares (camino, método) de las rutas propias de un router.

    No aplana routers incluidos: en FastAPI 0.163 ``include_router`` guarda un
    envoltorio diferido sin ``path`` y la aplicación resuelve esas rutas al
    enrutar. Para comprobar una ruta incluida se usa ``app.url_path_for``.
    """
    pares: set[tuple[str, str]] = set()
    for ruta in router.routes:
        camino = getattr(ruta, "path", None)
        if camino is None:
            continue
        for metodo in getattr(ruta, "methods", set()):
            pares.add((camino, metodo))
    return pares


def _huella(ruta: Path):
    """Tamaño, SHA-256 y mtime del fichero, o ``None`` si no existe."""
    if not ruta.exists():
        return None
    contenido = ruta.read_bytes()
    return (
        len(contenido),
        hashlib.sha256(contenido).hexdigest(),
        ruta.stat().st_mtime_ns,
    )


def _huella_codigo() -> dict[str, tuple[int, int]]:
    """Tamaño y mtime de los ``.py`` de los paquetes protegidos."""
    huellas: dict[str, tuple[int, int]] = {}
    for directorio in _DIRECTORIOS_PROTEGIDOS:
        for ruta in (BASE_PROYECTO / directorio).rglob("*.py"):
            if "__pycache__" in ruta.parts:
                continue
            info = ruta.stat()
            huellas[str(ruta)] = (info.st_size, info.st_mtime_ns)
    for fichero in _FICHEROS_PROTEGIDOS:
        ruta = BASE_PROYECTO / fichero
        if ruta.exists():
            info = ruta.stat()
            huellas[str(ruta)] = (info.st_size, info.st_mtime_ns)
    return huellas
