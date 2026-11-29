"""Verificación de integración de extremo a extremo del perfil (TASK-014).

Monto la aplicación real de ``source/api/main.py`` con ``TestClient`` y un
entorno temporal: las configuraciones de buscador, persistencia, histórico,
integridad, listado y perfil apuntan a ``tmp_path``, y el SQLite propio del
perfil se crea en ``tmp_path``. Los hilos reales de las tareas de fondo no
ejecutan trabajo (el planificador del buscador no arranca y la ingesta, la
purga, el histórico y la integridad tienen sus métodos de ejecución
sustituidos por dobles), así que no hay red real ni escrituras en
``data/pdfs`` ni en ``data/job_emcan.db``.

Se recorre el ciclo completo de versionado (arranque sin perfil, primer
guardado, guardado con cambios, guardado sin cambios, ``version_base``
ausente y obsoleto, rollback válido, rollback a la activa, rollback
inexistente, validación previa y reinicio de la aplicación), el modo
degradado con un fichero corrupto y con un esquema en versión futura, dos
escrituras concurrentes, un guardado que falla a mitad de la transacción, la
conservación exacta del UTF-8, los límites de tamaño del payload, el
aislamiento de ``data/job_emcan.db`` y la no regresión de los endpoints de
los sprints 01–06.

``TestClient`` propaga cualquier excepción no controlada de la aplicación:
como cada escenario de error comprueba un código HTTP concreto, ninguna
excepción puede escapar sin que la prueba falle.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from source.api.buscador.scheduler import Scheduler
from source.api.historico.task import TareaHistorico
from source.api.integridad.task import AccionArranque, TareaIntegridad
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.purge import TareaPurga

#: SQLite real de api-persistencia: la integración no debe tocarlo (SUP-A).
RUTA_BD_REAL = Path("data/job_emcan.db").resolve()

#: Versión de esquema que aplica el migrador del perfil (TASK-004).
VERSION_ESPERADA = 1

#: Versión de esquema inventada, superior a la última migración disponible.
VERSION_FUTURA = 99

#: Límite de payload por defecto del diseño (1 MB, NFR-005).
LIMITE_PAYLOAD = 1_048_576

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

#: Claves del resultado de validación; no es el modelo de error común (DEC-011).
_CLAVES_VALIDACION = {"valido", "errores"}

#: Fichero que no es un SQLite válido (ALT-011).
_CONTENIDO_CORRUPTO = b"esto no es un fichero SQLite valido"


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
# Ayudas de peticiones y comprobaciones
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


def _guardar(client: TestClient, version_base: int, **cambios):
    """Envía un guardado con ``version_base`` y el contenido indicado."""
    return client.post(
        "/perfil/versiones",
        json={"version_base": version_base, "perfil": _perfil(**cambios)},
    )


def _validar(client: TestClient, contenido: dict):
    """Envía un borrador a la validación previa (sin ``version_base``)."""
    return client.post("/perfil/validar", json={"perfil": contenido})


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]
    assert "detalles" in cuerpo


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


def _columnas_ofertas(ruta: Path):
    """Columnas de la tabla ``ofertas``, o ``None`` si la base no existe.

    La lectura usa ``mode=ro`` e ``immutable=1`` para no tocar la base real.
    """
    if not ruta.exists():
        return None
    conexion = sqlite3.connect(
        f"{ruta.as_uri()}?mode=ro&immutable=1", uri=True
    )
    try:
        return tuple(
            (fila[1], fila[2])
            for fila in conexion.execute("PRAGMA table_info(ofertas);")
        )
    finally:
        conexion.close()


def _rutas_de_la_app(app) -> set[str]:
    """Caminos registrados en la aplicación, ignorando objetos internos."""
    return {
        camino
        for camino in (getattr(ruta, "path", None) for ruta in app.routes)
        if camino is not None
    }


# ---------------------------------------------------------------------------
# Ciclo completo de versionado y reinicio
# ---------------------------------------------------------------------------


def test_ciclo_completo_de_versionado_y_reinicio(entorno):
    """Guardar, consultar, rollback y validar funcionan de extremo a extremo."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        # Arranque sin perfil: la ausencia se comunica con 200 (ALT-001).
        assert _activo(client) == {"version_activa": 0, "perfil": None}
        historial = client.get("/perfil/versiones")
        assert historial.status_code == 200
        assert historial.json() == {"version_activa": 0, "versiones": []}

        # Primer guardado con version_base 0: crea la versión 1 y la activa.
        primero = _guardar(client, 0)
        assert primero.status_code == 201
        cuerpo = primero.json()
        assert cuerpo["version_activa"] == 1
        assert set(cuerpo["perfil"]) == _CAMPOS_PERFIL
        assert cuerpo["perfil"] == _perfil()
        assert _activo(client) == {"version_activa": 1, "perfil": _perfil()}

        # Segundo guardado con version_base 1: crea la 2 y la activa.
        segundo = _guardar(client, 1, criterios="Segundo criterio")
        assert segundo.status_code == 201
        assert segundo.json()["version_activa"] == 2
        versiones = _versiones(client)
        assert [entrada["version"] for entrada in versiones] == [1, 2]
        assert versiones[1]["activa"] is True
        assert _activo(client)["version_activa"] == 2
        # La versión anterior sigue intacta (REQ-003, REQ-014).
        primera = client.get("/perfil/versiones/1")
        assert primera.status_code == 200
        assert primera.json()["perfil"] == _perfil()

        # Guardado con el mismo contenido que la activa: 409 y sin versión.
        igual = _guardar(client, 2, criterios="Segundo criterio")
        assert igual.status_code == 409
        _assert_error(igual.json(), "CONFLICTO_VERSION")
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2]

        # version_base ausente: 400, sin crear versión.
        sin_base = client.post(
            "/perfil/versiones",
            json={"perfil": _perfil(sectores=["Administración"])},
        )
        assert sin_base.status_code == 400
        _assert_error(sin_base.json(), "PARAMETRO_INVALIDO")
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2]

        # version_base obsoleto: 409, sin crear versión.
        obsoleto = _guardar(client, 1, sectores=["Administración"])
        assert obsoleto.status_code == 409
        _assert_error(obsoleto.json(), "CONFLICTO_VERSION")
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2]

        # Rollback a la versión 1: crea la 3 con su contenido (REQ-012).
        rollback = client.post(
            "/perfil/rollback", json={"version_base": 2, "version_objetivo": 1}
        )
        assert rollback.status_code == 201
        assert rollback.json()["version_activa"] == 3
        assert rollback.json()["perfil"] == _perfil()
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2, 3]

        # La versión 1 sigue intacta tras el rollback (REQ-003, SUP-C).
        original = client.get("/perfil/versiones/1")
        assert original.status_code == 200
        assert original.json()["version"] == 1
        assert original.json()["perfil"] == _perfil()

        # Rollback a la versión ya activa: 409, sin crear versión.
        a_la_activa = client.post(
            "/perfil/rollback", json={"version_base": 3, "version_objetivo": 3}
        )
        assert a_la_activa.status_code == 409
        _assert_error(a_la_activa.json(), "CONFLICTO_VERSION")
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2, 3]

        # Rollback a una versión inexistente: 404, sin crear versión.
        inexistente = client.post(
            "/perfil/rollback", json={"version_base": 3, "version_objetivo": 99}
        )
        assert inexistente.status_code == 404
        _assert_error(inexistente.json(), "PERFIL_NO_ENCONTRADO")
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2, 3]

        # Validación previa de un borrador inválido: 200 y sin crear versión.
        invalido = _validar(client, {})
        assert invalido.status_code == 200
        cuerpo = invalido.json()
        assert set(cuerpo) == _CLAVES_VALIDACION
        assert cuerpo["valido"] is False
        assert any(error["campo"] == "perfil" for error in cuerpo["errores"])
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2, 3]

        # Validación previa de un borrador válido: 200 y sin crear versión.
        valido = _validar(client, _perfil(sectores=["Administración"]))
        assert valido.status_code == 200
        assert valido.json() == {"valido": True, "errores": []}
        assert [entrada["version"] for entrada in _versiones(client)] == [1, 2, 3]

    # El fichero propio existe migrado a la versión esperada (DEC-001).
    conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
    try:
        version_esquema = conexion.execute(
            "SELECT MAX(version) FROM schema_version_perfil;"
        ).fetchone()[0]
    finally:
        conexion.close()
    assert version_esquema == VERSION_ESPERADA

    # Reinicio de la aplicación sobre el mismo fichero (REQ-024, NFR-006).
    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        activo = _activo(client)
        assert activo["version_activa"] == 3
        assert activo["perfil"] == _perfil()
        versiones = _versiones(client)
        assert [entrada["version"] for entrada in versiones] == [1, 2, 3]
        assert sum(1 for entrada in versiones if entrada["activa"]) == 1
        assert versiones[-1]["activa"] is True


# ---------------------------------------------------------------------------
# Modo degradado: fichero corrupto y esquema en versión futura
# ---------------------------------------------------------------------------


def test_fichero_corrupto_deja_el_perfil_en_503_sin_afectar_al_resto(
    entorno,
):
    """Un fichero que no es SQLite no aborta el arranque ni se sobrescribe."""
    ruta = Path(entorno.ruta_bd_perfil)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(_CONTENIDO_CORRUPTO)

    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        assert main_mod.app_state.get("perfil_disponible") is False
        assert main_mod.app_state.get("repositorio_perfil") is None

        for respuesta in (
            client.get("/perfil/activo"),
            client.get("/perfil/versiones"),
            client.get("/perfil/versiones/1"),
            client.post("/perfil/versiones", json={"version_base": 0}),
            client.post(
                "/perfil/rollback",
                json={"version_base": 1, "version_objetivo": 1},
            ),
            client.post("/perfil/validar", json={"perfil": _perfil()}),
        ):
            assert respuesta.status_code == 503
            _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")

        # El resto de la API sigue disponible (DEC-008, ALT-011).
        assert client.get("/health").status_code == 200
        assert client.get("/buscador/status").status_code == 200
        assert client.get("/listado/filtros").status_code == 200

    # El fichero corrupto no se sobrescribe.
    assert ruta.read_bytes() == _CONTENIDO_CORRUPTO


def test_esquema_en_version_futura_no_sobrescribe_el_fichero(entorno):
    """Un esquema por encima del esperado deja el perfil fuera sin tocarlo."""
    ruta = Path(entorno.ruta_bd_perfil)
    _crear_version_futura(ruta)

    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        assert main_mod.app_state.get("perfil_disponible") is False
        assert client.get("/perfil/activo").status_code == 503
        assert client.get("/perfil/versiones").status_code == 503
        assert client.get("/health").status_code == 200
        assert client.get("/listado/filtros").status_code == 200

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
    assert "perfil_activo" not in tablas


# ---------------------------------------------------------------------------
# Concurrencia y atomicidad de la escritura
# ---------------------------------------------------------------------------


def test_escrituras_concurrentes_sin_duplicados_ni_corrupcion(entorno):
    """Dos escrituras simultáneas dan una ``n+1`` y un 409, sin duplicados."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        assert _guardar(client, 0).status_code == 201

        # Cada hilo usa su propio cliente para entrar en un bucle de eventos
        # distinto y competir de verdad por el bloqueo de escritura de SQLite.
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


def test_fallo_a_mitad_del_guardado_no_deja_versiones_parciales(
    entorno, monkeypatch
):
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


# ---------------------------------------------------------------------------
# Encoding UTF-8 y límites de tamaño del payload
# ---------------------------------------------------------------------------


def test_utf8_se_conserva_exacto(entorno):
    """Tresviso y un criterio con tildes y eñes vuelven sin alteración."""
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

        activo = _activo(client)
        assert activo["perfil"]["municipios"] == ["Tresviso"]
        assert activo["perfil"]["criterios"] == criterios

        version = client.get("/perfil/versiones/1")
        assert version.status_code == 200
        assert version.json()["perfil"]["municipios"] == ["Tresviso"]
        assert version.json()["perfil"]["criterios"] == criterios

    # El JSON almacenado conserva los caracteres, sin escapes ASCII.
    conexion = sqlite3.connect(str(Path(entorno.ruta_bd_perfil)))
    try:
        texto = conexion.execute(
            "SELECT contenido FROM perfil_version WHERE version = 1;"
        ).fetchone()[0]
    finally:
        conexion.close()

    assert "Tresviso" in texto
    assert "A Coruña" in texto
    assert "¡eñe!" in texto
    assert "\\u00f1" not in texto
    assert "\\u00e1" not in texto


def test_payload_de_1_5_mb_rechazado_y_500_kb_aceptado(entorno):
    """La validación rechaza 1,5 MB y acepta un cuerpo de 500 KB (NFR-005)."""
    grande = b"x" * 1_572_864
    mediano = json.dumps(
        {"perfil": {"criterios": "x" * 500_000}}
    ).encode("utf-8")
    assert len(mediano) < LIMITE_PAYLOAD

    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        rechazado = client.post(
            "/perfil/validar",
            content=grande,
            headers={"Content-Type": "application/json"},
        )
        assert rechazado.status_code == 400
        cuerpo = rechazado.json()
        _assert_error(cuerpo, "PARAMETRO_INVALIDO")
        assert "1572864" in str(cuerpo["detalles"])

        aceptado = client.post(
            "/perfil/validar",
            content=mediano,
            headers={"Content-Type": "application/json"},
        )
        assert aceptado.status_code == 200
        resultado = aceptado.json()
        assert set(resultado) == _CLAVES_VALIDACION
        assert resultado["valido"] is False
        assert any(
            error["campo"] == "criterios" for error in resultado["errores"]
        )

        # Ninguna validación crea versión (REQ-013).
        assert _versiones(client) == []


# ---------------------------------------------------------------------------
# Aislamiento de la base de ofertas y no regresión
# ---------------------------------------------------------------------------


def test_bd_de_persistencia_conserva_contenido_y_columnas(entorno):
    """``data/job_emcan.db`` conserva contenido, mtime y columnas (SUP-A)."""
    antes = _huella(RUTA_BD_REAL)
    columnas_antes = _columnas_ofertas(RUTA_BD_REAL)

    main_mod = _arrancar()
    with TestClient(main_mod.app) as client:
        assert _guardar(client, 0).status_code == 201
        assert _activo(client)["version_activa"] == 1
        assert _validar(client, _perfil()).status_code == 200
        assert client.get("/perfil/versiones").status_code == 200

    assert _huella(RUTA_BD_REAL) == antes
    assert _columnas_ofertas(RUTA_BD_REAL) == columnas_antes


def test_endpoints_de_los_sprints_01_06_siguen_respondiendo(entorno):
    """Parseo, buscador, persistencia, histórico, integridad y listado."""
    main_mod = _arrancar()

    with TestClient(main_mod.app) as client:
        assert client.get("/health").json() == {"status": "healthy"}
        # ``GET /parse`` descarga PDFs reales: solo se comprueba su registro.
        assert "/parse" in _rutas_de_la_app(main_mod.app)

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

        # El perfil no escribe PDFs: el directorio temporal queda vacío.
        if entorno.pdfs_dir.exists():
            ficheros = [
                ruta
                for ruta in entorno.pdfs_dir.rglob("*")
                if ruta.is_file()
            ]
            assert ficheros == []
