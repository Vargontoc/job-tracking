"""Verificación transversal del perfil (TASK-017).

Monta la aplicación real de ``source/api/main.py`` con ``TestClient`` y un
entorno temporal: las configuraciones de buscador, persistencia, histórico,
integridad, listado y perfil apuntan a ``tmp_path``, y el SQLite propio del
perfil se crea en ``tmp_path``. Los hilos reales de las tareas de fondo no
ejecutan trabajo (el planificador del buscador no arranca y la ingesta, la
purga, el histórico y la integridad tienen sus métodos de ejecución
sustituidos por dobles), así que no hay red real ni escrituras en
``data/pdfs`` ni en ``data/job_emcan.db``.

Cubre las garantías transversales de la feature:

- Rendimiento: con 100 versiones, las tres consultas del perfil responden en
  menos de 500 ms (NFR-001, design «Rendimiento»).
- Aislamiento: la feature solo modifica su propio SQLite, no toca
  ``data/job_emcan.db`` ni su ``schema_version`` y no altera las fuentes de
  las features previas (SUP-A, REQ-022, REQ-023).
- Codificación: «Tresviso» y un criterio con tildes y eñes se guardan y se
  devuelven exactamente iguales, y el JSON almacenado no usa escapes ASCII
  (NFR-004, DEC-002).
- Integridad: ``AUTOINCREMENT`` no reutiliza números, las claves foráneas
  están activas y ``perfil_activo`` solo admite una fila (DEC-001, DEC-003,
  DEC-010).
- Estabilidad: un historial largo se conserva, un fallo de escritura no deja
  versiones parciales y dos escritores concurrentes no duplican ni corrompen
  (NFR-002, NFR-006, ALT-010, ALT-012).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from source.api.buscador.scheduler import Scheduler
from source.api.historico.task import TareaHistorico
from source.api.integridad.task import AccionArranque, TareaIntegridad
from source.api.perfil.connection import abrir_conexion
from source.api.perfil.models import ContenidoPerfil
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.purge import TareaPurga

#: SQLite real de api-persistencia: la feature no debe tocarlo (SUP-A).
RUTA_BD_REAL = Path("data/job_emcan.db").resolve()

#: Límite de respuesta exigido por NFR-001 para cada consulta.
LIMITE_RESPUESTA_SEGUNDOS = 0.5

#: Número de versiones con el que se mide el rendimiento (NFR-001).
VERSIONES_RENDIMIENTO = 100

#: Campos del contenido del perfil que fija el diseño (SUP-D).
_CAMPOS_PERFIL = {
    "sectores",
    "municipios",
    "provincias",
    "contrato",
    "jornada",
    "palabras_clave",
    "criterios",
}

#: Paquetes de los sprints 01–06 que la feature no debe modificar (SUP-A).
_DIRECTORIOS_PROTEGIDOS = (
    "source/api/buscador",
    "source/api/persistencia",
    "source/api/historico",
    "source/api/integridad",
    "source/api/listado",
)

#: Ficheros de los sprints previos que la feature no debe modificar (SUP-A).
_FICHEROS_PROTEGIDOS = ("source/api/parser.py",)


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
    """Crea configuraciones y datos temporales para montar la app real."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    pdfs_dir = data_dir / "pdfs"

    ruta_bd = str(data_dir / "persistencia.db")
    ruta_bd_historico = str(data_dir / "historico.db")
    # Mismo nombre que el fichero real, pero dentro de ``tmp_path`` (DEC-001).
    ruta_bd_perfil = str(data_dir / "job_emcan_perfil.db")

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


def _parchear(monkeypatch: pytest.MonkeyPatch, entorno: Entorno) -> None:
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


def _arrancar():
    """Recarga ``source.api.main`` y devuelve el módulo con el ``lifespan``."""
    import source.api.main as main_mod

    return importlib.reload(main_mod)


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    """Prepara el entorno temporal y los parches de las tareas de fondo."""
    datos = _crear_entorno(tmp_path)
    _parchear(monkeypatch, datos)
    return datos


# ---------------------------------------------------------------------------
# Ayudas de peticiones, contenido y medición
# ---------------------------------------------------------------------------


def _perfil(**cambios) -> dict:
    """Construye un contenido completo y válido del perfil."""
    contenido = {
        "sectores": ["Técnico"],
        "municipios": ["Santander"],
        "provincias": ["Cantabria"],
        "contrato": ["Indefinido"],
        "jornada": ["Completa"],
        "palabras_clave": ["Python", "remoto"],
        "criterios": "Preferencia por teletrabajo",
    }
    contenido.update(cambios)
    return contenido


def _contenido(criterios: str) -> ContenidoPerfil:
    """Construye el contenido de una versión sembrada directamente."""
    return ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python", "remoto"],
        criterios=criterios,
    )


def _guardar(client: TestClient, version_base: int, **cambios):
    """Envía un guardado con ``version_base`` y el contenido indicado."""
    return client.post(
        "/perfil/versiones",
        json={"version_base": version_base, "perfil": _perfil(**cambios)},
    )


def _versiones(client: TestClient) -> list[dict]:
    """Devuelve las entradas del historial desde ``GET /perfil/versiones``."""
    respuesta = client.get("/perfil/versiones")
    assert respuesta.status_code == 200
    return respuesta.json()["versiones"]


def _activo(client: TestClient) -> dict:
    """Devuelve el cuerpo de ``GET /perfil/activo``."""
    respuesta = client.get("/perfil/activo")
    assert respuesta.status_code == 200
    return respuesta.json()


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]


def _sembrar_versiones(repositorio, cantidad: int) -> int:
    """Inserta ``cantidad`` versiones por el repositorio y devuelve la activa."""
    activo = repositorio.leer_activo()
    base = 0 if activo is None else activo.version
    for indice in range(cantidad):
        creada = repositorio.guardar(
            base, _contenido(f"Borrador transversal {indice}")
        )
        base = creada.version
    return base


def _medir(client: TestClient, ruta: str) -> float:
    """Calienta la ruta y devuelve el tiempo de una petición con éxito."""
    assert client.get(ruta).status_code == 200  # calentamiento
    assert client.get(ruta).status_code == 200  # segundo calentamiento

    inicio = time.perf_counter()
    respuesta = client.get(ruta)
    duracion = time.perf_counter() - inicio
    assert respuesta.status_code == 200
    return duracion


# ---------------------------------------------------------------------------
# Ayudas de aislamiento y huellas
# ---------------------------------------------------------------------------


def _huella(ruta: Path):
    """Tamaño, SHA-256 y ``st_mtime_ns`` del fichero, o ``None`` si no existe."""
    if not ruta.exists():
        return None
    contenido = ruta.read_bytes()
    return (
        len(contenido),
        hashlib.sha256(contenido).hexdigest(),
        ruta.stat().st_mtime_ns,
    )


def _instantanea_sqlite(directorio: Path) -> dict[str, tuple[int, str, int]]:
    """Huella de cada fichero ``*.db`` del directorio, indexada por nombre."""
    instantanea: dict[str, tuple[int, str, int]] = {}
    for ruta in sorted(directorio.glob("*.db")):
        contenido = ruta.read_bytes()
        instantanea[ruta.name] = (
            len(contenido),
            hashlib.sha256(contenido).hexdigest(),
            ruta.stat().st_mtime_ns,
        )
    return instantanea


def _contar_ofertas(ruta: Path) -> int | None:
    """Número de filas de ``ofertas`` en modo lectura inmutable, o ``None``."""
    if not ruta.exists():
        return None
    try:
        conexion = sqlite3.connect(
            f"{ruta.as_uri()}?mode=ro&immutable=1", uri=True
        )
        try:
            return int(
                conexion.execute("SELECT COUNT(*) FROM ofertas").fetchone()[0]
            )
        finally:
            conexion.close()
    except sqlite3.Error:
        return None


def _leer_schema_version(
    ruta: Path,
) -> tuple[tuple[int, str], ...] | None:
    """Contenido de ``schema_version`` en lectura inmutable, o ``None``."""
    if not ruta.exists():
        return None
    try:
        conexion = sqlite3.connect(
            f"{ruta.as_uri()}?mode=ro&immutable=1", uri=True
        )
        try:
            filas = conexion.execute(
                "SELECT version, applied_at FROM schema_version "
                "ORDER BY version"
            ).fetchall()
        finally:
            conexion.close()
    except sqlite3.Error:
        return None
    return tuple((int(fila[0]), fila[1]) for fila in filas)


def _estado_persistencia(
    ruta: Path,
) -> tuple[int, tuple[tuple[int, str], ...]] | None:
    """Filas de ``ofertas`` y contenido de ``schema_version`` de persistencia."""
    if not ruta.exists():
        return None
    try:
        conexion = sqlite3.connect(str(ruta))
        try:
            ofertas = int(
                conexion.execute("SELECT COUNT(*) FROM ofertas").fetchone()[0]
            )
            filas = conexion.execute(
                "SELECT version, applied_at FROM schema_version "
                "ORDER BY version"
            ).fetchall()
        finally:
            conexion.close()
    except sqlite3.Error:
        return None
    return ofertas, tuple((int(fila[0]), fila[1]) for fila in filas)


def _huella_fuentes() -> dict[str, str]:
    """SHA-256 de cada fuente de las features previas (SUP-A)."""
    rutas: list[Path] = []
    for directorio in _DIRECTORIOS_PROTEGIDOS:
        rutas.extend(sorted(Path(directorio).rglob("*.py")))
    rutas.extend(Path(ruta) for ruta in _FICHEROS_PROTEGIDOS)
    return {
        str(ruta).replace("\\", "/"): hashlib.sha256(
            ruta.read_bytes()
        ).hexdigest()
        for ruta in rutas
    }


def _codigo_del_perfil() -> str:
    """Texto de todos los módulos del paquete ``source/api/perfil/``."""
    rutas = sorted(Path("source/api/perfil").rglob("*.py"))
    return "\n".join(ruta.read_text(encoding="utf-8") for ruta in rutas)


# ---------------------------------------------------------------------------
# Rendimiento con 100 versiones (NFR-001)
# ---------------------------------------------------------------------------


def test_consultas_del_perfil_con_100_versiones_bajo_500_ms(entorno):
    """Las tres consultas responden en menos de 500 ms con 100 versiones."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        repositorio = main_mod.app_state.get("repositorio_perfil")
        assert repositorio is not None

        version_activa = _sembrar_versiones(
            repositorio, VERSIONES_RENDIMIENTO
        )
        assert version_activa == VERSIONES_RENDIMIENTO

        activo = _medir(client, "/perfil/activo")
        historial = _medir(client, "/perfil/versiones")
        concreta = _medir(client, "/perfil/versiones/50")

        for nombre, duracion in (
            ("GET /perfil/activo", activo),
            ("GET /perfil/versiones", historial),
            ("GET /perfil/versiones/50", concreta),
        ):
            assert duracion < LIMITE_RESPUESTA_SEGUNDOS, (
                f"{nombre} tardó {duracion * 1000:.1f} ms con "
                f"{VERSIONES_RENDIMIENTO} versiones; NFR-001 exige menos de "
                f"{LIMITE_RESPUESTA_SEGUNDOS * 1000:.0f} ms."
            )

        assert _activo(client)["version_activa"] == VERSIONES_RENDIMIENTO
        assert len(_versiones(client)) == VERSIONES_RENDIMIENTO
        assert client.get("/perfil/versiones/50").json()["version"] == 50


# ---------------------------------------------------------------------------
# Aislamiento respecto de las features previas (SUP-A, REQ-022, REQ-023)
# ---------------------------------------------------------------------------


def test_aislamiento_respecto_de_persistencia_y_features_previas(entorno):
    """La feature solo modifica su SQLite y no toca la base de ofertas."""
    huella_antes = _huella(RUTA_BD_REAL)
    ofertas_antes = _contar_ofertas(RUTA_BD_REAL)
    esquema_antes = _leer_schema_version(RUTA_BD_REAL)
    fuentes_antes = _huella_fuentes()

    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        directorio_datos = Path(entorno.ruta_bd).parent
        instantanea_antes = _instantanea_sqlite(directorio_datos)
        persistencia_antes = _estado_persistencia(Path(entorno.ruta_bd))

        # Ciclo de uso del perfil sobre su fichero propio.
        assert _guardar(client, 0).status_code == 201
        assert (
            _guardar(client, 1, criterios="Segundo criterio").status_code == 201
        )
        assert _activo(client)["version_activa"] == 2
        assert client.get("/perfil/versiones").status_code == 200
        assert client.get("/perfil/versiones/1").status_code == 200
        rollback = client.post(
            "/perfil/rollback",
            json={"version_base": 2, "version_objetivo": 1},
        )
        assert rollback.status_code == 201
        validacion = client.post(
            "/perfil/validar", json={"perfil": _perfil()}
        )
        assert validacion.status_code == 200

        instantanea_despues = _instantanea_sqlite(directorio_datos)
        persistencia_despues = _estado_persistencia(Path(entorno.ruta_bd))

    # La base real de ofertas conserva huella, mtime, filas y schema_version.
    assert _huella(RUTA_BD_REAL) == huella_antes
    assert _contar_ofertas(RUTA_BD_REAL) == ofertas_antes
    assert _leer_schema_version(RUTA_BD_REAL) == esquema_antes
    # Las fuentes de los sprints 01–06 no cambian.
    assert _huella_fuentes() == fuentes_antes

    # Solo el SQLite propio del perfil cambia entre las dos instantáneas.
    nombre_perfil = Path(entorno.ruta_bd_perfil).name
    assert set(instantanea_despues) == set(instantanea_antes)
    for nombre, huella in instantanea_antes.items():
        if nombre == nombre_perfil:
            assert instantanea_despues[nombre] != huella
        else:
            assert instantanea_despues[nombre] == huella

    # La persistencia del proceso conserva sus ofertas y su schema_version.
    assert persistencia_antes is not None
    assert persistencia_antes == persistencia_despues
    assert persistencia_antes[0] == 0
    assert len(persistencia_antes[1]) >= 1

    # El código del perfil no referencia la ruta ni la tabla de persistencia.
    codigo = _codigo_del_perfil()
    assert "job_emcan.db" not in codigo
    assert "ofertas" not in codigo.lower()


# ---------------------------------------------------------------------------
# Codificación UTF-8 (NFR-004, DEC-002)
# ---------------------------------------------------------------------------


def test_utf8_se_conserva_exacto_en_respuestas_y_almacenamiento(entorno):
    """«Tresviso» y un criterio con tildes y eñes vuelven sin alteración."""
    criterios = (
        "Preferencia por teletrabajo en A Coruña; año 2026, "
        "¡eñe! Programación y diseño."
    )
    contenido = _perfil(municipios=["Tresviso"], criterios=criterios)

    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        respuesta = client.post(
            "/perfil/versiones",
            json={"version_base": 0, "perfil": contenido},
        )
        assert respuesta.status_code == 201

        assert _activo(client)["perfil"]["municipios"] == ["Tresviso"]
        assert _activo(client)["perfil"]["criterios"] == criterios

        version = client.get("/perfil/versiones/1")
        assert version.status_code == 200
        assert version.json()["perfil"]["municipios"] == ["Tresviso"]
        assert version.json()["perfil"]["criterios"] == criterios

    # El JSON almacenado es válido, con las claves esperadas y sin escapes.
    conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
    try:
        texto = conexion.execute(
            "SELECT contenido FROM perfil_version WHERE version = 1"
        ).fetchone()[0]
    finally:
        conexion.close()

    datos = json.loads(texto)
    assert set(datos) == _CAMPOS_PERFIL
    assert datos["municipios"] == ["Tresviso"]
    assert datos["criterios"] == criterios
    assert "Tresviso" in texto
    assert "A Coruña" in texto
    assert "¡eñe!" in texto
    assert "\\u00f1" not in texto
    assert "\\u00e1" not in texto
    assert "\\u00f3" not in texto


# ---------------------------------------------------------------------------
# Integridad del esquema (DEC-001, DEC-003, DEC-010)
# ---------------------------------------------------------------------------


def test_autoincrement_no_reutiliza_el_numero_borrado(entorno):
    """Borrar la versión de número mayor no permite reutilizar su número."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        assert _guardar(client, 0).status_code == 201
        assert (
            _guardar(client, 1, criterios="Segunda versión").status_code == 201
        )

        # Desactivar la versión 2 y borrarla: el puntero deja de referenciarla.
        conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
        try:
            conexion.execute("PRAGMA foreign_keys = ON")
            sql_tabla = conexion.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'table' AND name = 'perfil_version'"
            ).fetchone()[0]
            assert "AUTOINCREMENT" in sql_tabla.upper()

            conexion.execute(
                "UPDATE perfil_activo SET version = 1 WHERE id = 1"
            )
            conexion.execute("DELETE FROM perfil_version WHERE version = 2")
            conexion.commit()
        finally:
            conexion.close()

        # La siguiente versión insertada es la 3, no la 2 reutilizada.
        tercera = _guardar(client, 1, criterios="Tercera versión")
        assert tercera.status_code == 201
        assert tercera.json()["version_activa"] == 3

        numeros = [entrada["version"] for entrada in _versiones(client)]
        assert numeros == [1, 3]
        assert _activo(client)["version_activa"] == 3


def test_integridad_foreign_keys_y_puntero_unico(entorno):
    """Claves foráneas activas, FK a versión inexistente y una sola fila."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        # Sin perfil guardado no hay puntero: una versión inexistente se rechaza.
        conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
        try:
            conexion.execute("PRAGMA foreign_keys = ON")
            assert (
                conexion.execute("PRAGMA foreign_keys").fetchone()[0] != 0
            )
            with pytest.raises(sqlite3.IntegrityError):
                conexion.execute(
                    "INSERT INTO perfil_activo (id, version) VALUES (1, 999)"
                )
            conexion.rollback()
        finally:
            conexion.close()

        assert _guardar(client, 0).status_code == 201

        # Ya existe la fila id = 1: una segunda con id distinto se rechaza.
        conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
        try:
            conexion.execute("PRAGMA foreign_keys = ON")
            with pytest.raises(sqlite3.IntegrityError):
                conexion.execute(
                    "INSERT INTO perfil_activo (id, version) VALUES (2, 1)"
                )
            conexion.rollback()
            filas = conexion.execute(
                "SELECT COUNT(*) FROM perfil_activo"
            ).fetchone()[0]
        finally:
            conexion.close()
        assert filas == 1

        # Las conexiones del propio perfil activan las claves foráneas.
        conexion_perfil = abrir_conexion(Path(entorno.ruta_bd_perfil), 5000)
        try:
            assert (
                conexion_perfil.execute("PRAGMA foreign_keys").fetchone()[0]
                != 0
            )
        finally:
            conexion_perfil.close()


# ---------------------------------------------------------------------------
# Estabilidad del historial y de la escritura (NFR-002, NFR-006, ALT-010, ALT-012)
# ---------------------------------------------------------------------------


def test_historial_de_veinte_versiones_tras_diez_guardados_adicionales(
    entorno,
):
    """Con 10 versiones, 10 guardados más conservan las 20 (NFR-006)."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        base = 0
        for indice in range(10):
            respuesta = _guardar(
                client, base, criterios=f"Criterio de estabilidad {indice}"
            )
            assert respuesta.status_code == 201
            base = respuesta.json()["version_activa"]

        assert len(_versiones(client)) == 10

        for indice in range(10, 20):
            respuesta = _guardar(
                client, base, criterios=f"Criterio de estabilidad {indice}"
            )
            assert respuesta.status_code == 201
            base = respuesta.json()["version_activa"]

        versiones = _versiones(client)
        assert [entrada["version"] for entrada in versiones] == list(
            range(1, 21)
        )
        assert sum(1 for entrada in versiones if entrada["activa"]) == 1
        assert versiones[-1]["activa"] is True
        assert _activo(client)["version_activa"] == 20


def test_fallo_de_escritura_no_deja_version_parcial(entorno, monkeypatch):
    """Un fallo al activar la versión deshace la transacción (NFR-002)."""
    import source.api.perfil.repository as repository_mod

    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        assert _guardar(client, 0).status_code == 201
        activo_antes = _activo(client)
        historial_antes = _versiones(client)

        def _activar_que_falla(conexion, version):
            """Simula un fallo de disco después de insertar la versión."""
            raise sqlite3.OperationalError("disco lleno simulado")

        monkeypatch.setattr(repository_mod, "_activar", _activar_que_falla)
        respuesta = _guardar(client, 1, criterios="Cambio que no cuaja")

        assert respuesta.status_code == 500
        _assert_error(respuesta.json(), "ERROR_ALMACENAMIENTO")

        # La activa sigue intacta y no queda ninguna versión parcial.
        assert [entrada["version"] for entrada in _versiones(client)] == [
            entrada["version"] for entrada in historial_antes
        ]
        assert _activo(client) == activo_antes


def test_escritores_concurrentes_sin_duplicados_ni_corrupcion(entorno):
    """Dos escrituras simultáneas dan una ``n+1`` y un 409, sin duplicados."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        assert _guardar(client, 0).status_code == 201

        # Cada hilo usa su propio cliente para competir de verdad por el
        # bloqueo de escritura de SQLite (ALT-012).
        cliente_a = TestClient(main_mod.app)
        cliente_b = TestClient(main_mod.app)
        resultados: list[tuple[int, dict]] = []
        errores: list[BaseException] = []
        barrera = threading.Barrier(2)

        def escribir(cliente_t: TestClient, cambios: dict) -> None:
            """Espera a la barrera y envía un guardado con ``version_base`` 1."""
            try:
                barrera.wait(timeout=10)
                respuesta = cliente_t.post(
                    "/perfil/versiones",
                    json={
                        "version_base": 1,
                        "perfil": _perfil(**cambios),
                    },
                )
                resultados.append((respuesta.status_code, respuesta.json()))
            except BaseException as error:  # noqa: BLE001
                errores.append(error)

        hilos = [
            threading.Thread(
                target=escribir,
                args=(cliente_a, {"sectores": ["Administración"]}),
            ),
            threading.Thread(
                target=escribir,
                args=(cliente_b, {"sectores": ["Hostelería"]}),
            ),
        ]
        try:
            for hilo in hilos:
                hilo.start()
            for hilo in hilos:
                hilo.join(timeout=60)
            assert not any(hilo.is_alive() for hilo in hilos)
        finally:
            cliente_a.close()
            cliente_b.close()

        assert errores == []
        assert len(resultados) == 2

        codigos = [estado for estado, _ in resultados]
        assert 201 in codigos
        assert set(codigos) <= {201, 409}
        for estado, cuerpo in resultados:
            if estado == 201:
                assert cuerpo["version_activa"] in (2, 3)
                assert set(cuerpo["perfil"]) == _CAMPOS_PERFIL
            else:
                _assert_error(cuerpo, "CONFLICTO_VERSION")

        # La invariante: versiones contiguas, una sola activa y sin corrupción.
        versiones = _versiones(client)
        numeros = [entrada["version"] for entrada in versiones]
        assert numeros in ([1, 2], [1, 2, 3])
        assert numeros == list(range(1, len(numeros) + 1))
        assert sum(1 for entrada in versiones if entrada["activa"]) == 1
        assert versiones[-1]["activa"] is True
        activo = _activo(client)
        assert activo["version_activa"] == numeros[-1]
        assert activo["perfil"] is not None
