"""Pruebas de integración del arranque del perfil en la aplicación (TASK-009).

Montan la aplicación real con ``TestClient`` y un entorno temporal (config de
prueba y SQLite en ``tmp_path``) para comprobar que al arrancar se crea y migra
el fichero SQLite propio del perfil en modo ``wal``, que el router del perfil
queda registrado, que su estado compartido está en ``app_state`` y que no se
crea ninguna versión por defecto; que un fichero corrupto o en versión de
esquema futura registra el error y deja el perfil no disponible sin abortar el
arranque ni sobrescribir el fichero; que una configuración ausente o malformada
se comporta igual; y que la integración no altera los endpoints de los sprints
01–06, los paquetes ajenos ni ``data/job_emcan.db``.

Los hilos reales de las tareas de fondo no ejecutan trabajo: el planificador del
buscador no arranca y la ingesta, la purga, el histórico y la integridad tienen
sus métodos de ejecución sustituidos por dobles, de modo que no hay red real ni
escrituras en ``data/``.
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
from source.api.historico.task import TareaHistorico
from source.api.integridad.task import AccionArranque, TareaIntegridad
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.purge import TareaPurga

#: SQLite real de api-persistencia: el arranque no debe tocarlo (SUP-A).
RUTA_BD_REAL = Path("data/job_emcan.db").resolve()

#: Versión de esquema que aplica el migrador del perfil (TASK-004).
VERSION_ESPERADA = 1

#: Versión de esquema inventada, superior a la última migración disponible.
VERSION_FUTURA = 99

#: Paquetes de los sprints 01–06 que la feature no debe modificar (SUP-A).
_DIRECTORIOS_PROTEGIDOS = (
    "source/api/buscador",
    "source/api/persistencia",
    "source/api/historico",
    "source/api/integridad",
    "source/api/listado",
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
    pdfs_dir: Path
    seen_codes_path: str
    config_persistencia_path: Path
    config_historico_path: Path
    config_integridad_path: Path
    config_listado_path: Path
    config_perfil_path: Path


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

    return Entorno(
        tmp_path=tmp_path,
        ruta_bd=ruta_bd,
        ruta_bd_historico=ruta_bd_historico,
        ruta_bd_perfil=ruta_bd_perfil,
        pdfs_dir=pdfs_dir,
        seen_codes_path=str(seen_codes_path),
        config_persistencia_path=config_persistencia,
        config_historico_path=config_historico,
        config_integridad_path=config_integridad,
        config_listado_path=config_listado,
        config_perfil_path=config_perfil,
    )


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


@pytest.fixture
def app_perfil(tmp_path, monkeypatch):
    """Devuelve (client, main_mod, entorno) con la aplicación arrancada."""
    entorno = _crear_entorno(tmp_path)
    _parchear(monkeypatch, entorno)

    import source.api.main as main_mod

    main_mod = importlib.reload(main_mod)
    with TestClient(main_mod.app) as client:
        yield client, main_mod, entorno


# ---------------------------------------------------------------------------
# Arranque: fichero propio, estado y router del perfil
# ---------------------------------------------------------------------------


class TestArranquePerfil:
    """El perfil queda integrado en el ciclo de vida (REQ-024, DEC-001)."""

    def test_fichero_del_perfil_creado_y_migrado(self, app_perfil):
        """El SQLite propio existe, está en ``wal`` y con su esquema migrado."""
        client, main_mod, entorno = app_perfil

        ruta = Path(entorno.ruta_bd_perfil)
        assert ruta.exists()

        conexion = sqlite3.connect(str(ruta))
        try:
            modo = conexion.execute("PRAGMA journal_mode;").fetchone()[0]
            version = conexion.execute(
                "SELECT MAX(version) FROM schema_version_perfil;"
            ).fetchone()[0]
            applied_at = conexion.execute(
                "SELECT applied_at FROM schema_version_perfil "
                "WHERE version = ?;",
                (VERSION_ESPERADA,),
            ).fetchone()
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
        assert applied_at is not None
        assert {
            "schema_version_perfil",
            "perfil_version",
            "perfil_activo",
        } <= tablas

    def test_arranque_no_crea_version_por_defecto(self, app_perfil):
        """Arrancar sin perfil guardado no crea ninguna versión (REQ-020)."""
        client, main_mod, entorno = app_perfil

        conexion = sqlite3.connect(str(entorno.ruta_bd_perfil))
        try:
            versiones = conexion.execute(
                "SELECT COUNT(*) FROM perfil_version;"
            ).fetchone()[0]
            activos = conexion.execute(
                "SELECT COUNT(*) FROM perfil_activo;"
            ).fetchone()[0]
        finally:
            conexion.close()

        assert versiones == 0
        assert activos == 0

    def test_estado_del_perfil_en_app_state(self, app_perfil):
        """La configuración, el repositorio y la disponibilidad están al día."""
        client, main_mod, entorno = app_perfil

        config = main_mod.app_state.get("config_perfil")
        assert config is not None
        assert config.ruta_bd == entorno.ruta_bd_perfil
        assert config.busy_timeout_ms == 5000
        assert config.longitud_maxima_elemento == 200
        assert config.maximo_elementos_por_lista == 100
        assert config.longitud_maxima_criterios == 5000
        assert config.tamano_maximo_payload_bytes == 1048576

        repositorio = main_mod.app_state.get("repositorio_perfil")
        assert repositorio is not None
        assert main_mod.app_state.get("perfil_disponible") is True

    def test_router_del_perfil_registrado(self, app_perfil):
        """El router del perfil existe con su prefijo y está en la aplicación."""
        client, main_mod, entorno = app_perfil

        assert hasattr(main_mod, "perfil_router")
        assert main_mod.perfil_router.prefix == "/perfil"

        # Hoy el router solo publica el prefijo: sus endpoints llegan después.
        # La comprobación garantiza que lo que publique quede registrado.
        rutas_router = _rutas(main_mod.perfil_router)
        assert rutas_router <= _rutas(main_mod.app)

    def test_rutas_del_perfil_no_solapan(self, app_perfil):
        """Ninguna ruta del perfil coincide con otra de la API."""
        client, main_mod, entorno = app_perfil

        perfil = _rutas(main_mod.perfil_router)
        for router in (
            main_mod.buscador_router,
            main_mod.persistencia_router,
            main_mod.historico_router,
            main_mod.integridad_router,
            main_mod.listado_router,
        ):
            assert perfil.isdisjoint(_rutas(router))


# ---------------------------------------------------------------------------
# Modo degradado
# ---------------------------------------------------------------------------


class TestModoDegradado:
    """Un fallo de inicialización deja solo el perfil fuera (DEC-008)."""

    def test_fichero_corrupto_registra_error_y_no_aborta(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un fichero que no es SQLite deja el perfil no disponible."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        ruta = Path(entorno.ruta_bd_perfil)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        contenido_corrupto = b"esto no es un fichero SQLite valido"
        ruta.write_bytes(contenido_corrupto)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("perfil_disponible") is False
                assert main_mod.app_state.get("repositorio_perfil") is None
                # El resto de la API sigue disponible (ALT-011).
                assert client.get("/buscador/status").status_code == 200
                assert (
                    client.get("/listado/filtros").status_code == 200
                )

        # El fichero corrupto no se sobrescribe.
        assert ruta.read_bytes() == contenido_corrupto
        assert any(
            "perfil" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_version_futura_registra_error_y_no_sobrescribe(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un esquema en versión futura deja el perfil fuera sin tocarlo."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        ruta = Path(entorno.ruta_bd_perfil)
        _crear_version_futura(ruta)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("perfil_disponible") is False
                assert main_mod.app_state.get("repositorio_perfil") is None
                assert (
                    client.get("/listado/filtros").status_code == 200
                )

        conexion = sqlite3.connect(str(ruta))
        try:
            version = conexion.execute(
                "SELECT MAX(version) FROM schema_version_perfil;"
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
        assert "perfil_version" not in tablas
        assert any(
            "perfil" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_config_malformada_registra_error_y_no_bloquea(
        self, tmp_path, monkeypatch, caplog
    ):
        """Un YAML malformado se registra y el resto de la API arranca."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        rota = tmp_path / "perfil_roto.yaml"
        rota.write_text("perfil: [sin_cerrar\n", encoding="utf-8")
        monkeypatch.setattr(
            "source.api.perfil.config.DEFAULT_CONFIG_PATH", rota
        )

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with caplog.at_level(logging.ERROR):
            with TestClient(main_mod.app) as client:
                assert client.get("/health").status_code == 200
                assert main_mod.app_state.get("config_perfil") is None
                assert main_mod.app_state.get("repositorio_perfil") is None
                assert main_mod.app_state.get("perfil_disponible") is False
                # Sin configuración no se abre ni se crea el fichero propio.
                assert not Path(entorno.ruta_bd_perfil).exists()
                # El resto de tareas arranca igual.
                assert client.get("/buscador/status").status_code == 200
                assert (
                    main_mod.app_state.get("tarea_integridad") is not None
                )

        assert any(
            "perfil" in registro.getMessage().lower()
            for registro in caplog.records
        )

    def test_config_ausente_usa_valores_por_defecto(
        self, tmp_path, monkeypatch
    ):
        """Sin fichero de configuración se aplican los valores por defecto."""
        entorno = _crear_entorno(tmp_path)
        _parchear(monkeypatch, entorno)
        monkeypatch.setattr(
            "source.api.perfil.config.DEFAULT_CONFIG_PATH",
            tmp_path / "no_existe.yaml",
        )
        # La ruta por defecto es relativa a la raíz del proyecto: se sitúa el
        # directorio de trabajo en ``tmp_path`` para no escribir en ``data/``.
        monkeypatch.chdir(tmp_path)

        import source.api.main as main_mod

        main_mod = importlib.reload(main_mod)
        with TestClient(main_mod.app) as client:
            assert client.get("/health").status_code == 200
            config = main_mod.app_state.get("config_perfil")
            assert config is not None
            assert config.ruta_bd == "data/job_emcan_perfil.db"
            assert config.busy_timeout_ms == 5000
            assert config.longitud_maxima_elemento == 200
            assert config.maximo_elementos_por_lista == 100
            assert config.longitud_maxima_criterios == 5000
            assert config.tamano_maximo_payload_bytes == 1048576
            assert main_mod.app_state.get("perfil_disponible") is True
            assert (tmp_path / "data" / "job_emcan_perfil.db").exists()


# ---------------------------------------------------------------------------
# No regresión y aislamiento
# ---------------------------------------------------------------------------


class TestNoRegresion:
    """Los endpoints existentes responden y no hay escrituras no deseadas."""

    def test_endpoints_de_los_sprints_01_06_responden(self, app_perfil):
        """Parseo, buscador, persistencia, histórico, integridad y listado."""
        client, main_mod, entorno = app_perfil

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

    def test_no_escribe_en_data_pdfs(self, app_perfil):
        """El arranque no crea PDFs ni bases en ``data/pdfs``."""
        client, main_mod, entorno = app_perfil

        if entorno.pdfs_dir.exists():
            ficheros = [
                ruta
                for ruta in entorno.pdfs_dir.rglob("*")
                if ruta.is_file()
            ]
            assert ficheros == []

    def test_no_modifica_paquetes_previos(self, tmp_path, monkeypatch):
        """La integración no altera los paquetes de los sprints 01–06."""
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
        """El arranque no altera ``data/job_emcan.db`` (SUP-A, NFR-003)."""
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


def _crear_version_futura(ruta: Path) -> None:
    """Crea un SQLite con la tabla de versión propia en una versión futura."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(
            "CREATE TABLE schema_version_perfil ("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conexion.execute(
            "INSERT INTO schema_version_perfil (version, applied_at) "
            "VALUES (?, ?)",
            (VERSION_FUTURA, "2026-11-28T10:00:00Z"),
        )
        conexion.commit()
    finally:
        conexion.close()


def _rutas(router) -> set[tuple[str, str]]:
    """Pares (camino, método) de un router, ignorando objetos internos."""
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
        for ruta in Path(directorio).rglob("*.py"):
            if "__pycache__" in ruta.parts:
                continue
            info = ruta.stat()
            huellas[str(ruta)] = (info.st_size, info.st_mtime_ns)
    for fichero in _FICHEROS_PROTEGIDOS:
        ruta = Path(fichero)
        if ruta.exists():
            info = ruta.stat()
            huellas[str(ruta)] = (info.st_size, info.st_mtime_ns)
    return huellas
