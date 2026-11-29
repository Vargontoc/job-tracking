"""Pruebas de integración del endpoint de guardado del perfil (TASK-011).

Montan una aplicación FastAPI mínima con el router del perfil y un SQLite
temporal del perfil migrado con el migrador real, e inyectan el repositorio y la
configuración en ``app_state`` como hace el arranque de la aplicación. Cubren el
primer guardado, el guardado sobre una versión activa, la inmutabilidad de la
versión anterior, los errores del cuerpo (JSON mal formado, ``version_base``
ausente o no entero, payload demasiado grande), los conflictos de versión y de
contenido sin cambios, los errores de validación de contenido, el fallo de
almacenamiento, el modo degradado y el aislamiento del SQLite de ofertas.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.connection import ErrorAlmacenamiento, abrir_conexion
from source.api.perfil.migrations import migrar
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import RepositorioPerfil
from source.api.perfil.routes import router

#: Campos del contenido que exige el diseño (SUP-D).
_CAMPOS_PERFIL = {
    "sectores",
    "municipios",
    "provincias",
    "contrato",
    "jornada",
    "palabras_clave",
    "criterios",
}


# ---------------------------------------------------------------------------
# Fixtures y utilidades
# ---------------------------------------------------------------------------


@pytest.fixture
def repositorio(tmp_path) -> RepositorioPerfil:
    """Crea un SQLite temporal del perfil migrado con el migrador real."""
    ruta = tmp_path / "job_emcan_perfil.db"
    conexion = abrir_conexion(ruta)
    try:
        migrar(conexion)
    finally:
        conexion.close()
    return RepositorioPerfil(ruta, busy_timeout_ms=5000)


@pytest.fixture
def cliente(repositorio, monkeypatch) -> TestClient:
    """Monta la app de prueba con el repositorio y la configuración inyectados."""
    monkeypatch.setitem(_estado(), "repositorio_perfil", repositorio)
    monkeypatch.setitem(_estado(), "perfil_disponible", True)
    monkeypatch.setitem(_estado(), "config_perfil", ConfigPerfil())

    app_prueba = FastAPI()
    app_prueba.include_router(router)
    with TestClient(app_prueba) as client:
        yield client


def _estado() -> dict:
    """Devuelve el ``app_state`` vigente del módulo de la aplicación."""
    from source.api.main import app_state

    return app_state


def _contenido(
    sector: str = "Técnico", criterios: str = "Preferencia por teletrabajo"
) -> ContenidoPerfil:
    """Construye un contenido completo y válido del perfil."""
    return ContenidoPerfil(
        sectores=[sector],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python", "remoto"],
        criterios=criterios,
    )


def _datos(
    version_base: int = 0, contenido: ContenidoPerfil | None = None
) -> dict:
    """Arma el cuerpo de guardado con ``version_base`` y el objeto ``perfil``."""
    perfil = _contenido() if contenido is None else contenido
    return {"version_base": version_base, "perfil": asdict(perfil)}


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]


# ---------------------------------------------------------------------------
# Guardado válido
# ---------------------------------------------------------------------------


class TestGuardadoValido:
    """Un guardado válido crea y activa la versión siguiente (REQ-011)."""

    def test_primer_guardado_crea_version_1(self, cliente, repositorio):
        """Con ``version_base: 0`` y sin perfil se crea la versión 1 (ALT-009)."""
        respuesta = cliente.post("/perfil/versiones", json=_datos(version_base=0))

        assert respuesta.status_code == 201
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 1
        assert set(cuerpo["perfil"]) == _CAMPOS_PERFIL
        assert cuerpo["perfil"] == asdict(_contenido())

        historial = repositorio.listar_historial()
        assert [entrada.version for entrada in historial] == [1]
        assert historial[0].activa is True

    def test_guardado_sobre_version_activa_crea_la_siguiente(
        self, cliente, repositorio
    ):
        """Con la activa 2 y ``version_base: 2`` se crea la 3 (REQ-011)."""
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segundo criterio"))

        contenido = _contenido(sector="Administración")
        respuesta = cliente.post(
            "/perfil/versiones",
            json=_datos(version_base=2, contenido=contenido),
        )

        assert respuesta.status_code == 201
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 3
        assert cuerpo["perfil"]["sectores"] == ["Administración"]

    def test_normaliza_las_listas_al_guardar(self, cliente):
        """Las listas se recortan y deduplican antes de persistir (REQ-018)."""
        contenido = ContenidoPerfil(
            sectores=["Técnico", "tecnico", "  "],
            palabras_clave=["Pymes", "PYMES"],
        )

        respuesta = cliente.post(
            "/perfil/versiones", json=_datos(version_base=0, contenido=contenido)
        )

        assert respuesta.status_code == 201
        perfil = respuesta.json()["perfil"]
        assert perfil["sectores"] == ["Técnico"]
        assert perfil["palabras_clave"] == ["Pymes"]

    def test_version_anterior_permanece_intacta(self, cliente, repositorio):
        """La versión anterior sigue en el historial sin cambios (REQ-014)."""
        primera = _contenido(criterios="Primer criterio")
        repositorio.guardar(0, primera)

        respuesta = cliente.post(
            "/perfil/versiones",
            json=_datos(version_base=1, contenido=_contenido(criterios="Otro")),
        )
        assert respuesta.status_code == 201

        anterior = cliente.get("/perfil/versiones/1").json()
        assert anterior["perfil"] == asdict(primera)

        versiones = cliente.get("/perfil/versiones").json()["versiones"]
        assert [entrada["version"] for entrada in versiones] == [1, 2]
        assert sum(1 for entrada in versiones if entrada["activa"]) == 1


# ---------------------------------------------------------------------------
# Errores del cuerpo
# ---------------------------------------------------------------------------


class TestErroresDelCuerpo:
    """El cuerpo inválido devuelve 400 con el modelo común y no crea versión."""

    def test_sin_version_base(self, cliente, repositorio):
        """Un cuerpo sin ``version_base`` devuelve 400 (ALT-007)."""
        respuesta = cliente.post(
            "/perfil/versiones", json={"perfil": asdict(_contenido())}
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    @pytest.mark.parametrize("version_base", ["0", 1.5, True, None])
    def test_version_base_no_entero(self, cliente, repositorio, version_base):
        """Un ``version_base`` no entero devuelve 400 (ALT-007)."""
        cuerpo = _datos()
        cuerpo["version_base"] = version_base

        respuesta = cliente.post("/perfil/versiones", json=cuerpo)

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    def test_json_mal_formado(self, cliente, repositorio):
        """Un cuerpo que no es JSON devuelve 400 sin crear versión (DEC-004)."""
        respuesta = cliente.post(
            "/perfil/versiones",
            content=b'{"version_base": 0, "perfil":',
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    def test_tipo_incorrecto_en_perfil(self, cliente, repositorio):
        """Una lista donde se espera texto devuelve 400 sin crear versión."""
        cuerpo = _datos()
        cuerpo["perfil"]["sectores"] = "Técnico"

        respuesta = cliente.post("/perfil/versiones", json=cuerpo)

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    def test_payload_por_encima_del_limite(self, cliente, repositorio, monkeypatch):
        """Un payload por encima del límite se rechaza antes de parsear (ALT-003)."""
        monkeypatch.setitem(
            _estado(),
            "config_perfil",
            ConfigPerfil(tamano_maximo_payload_bytes=1024),
        )

        respuesta = cliente.post(
            "/perfil/versiones",
            content=b"x" * 2048,
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "PARAMETRO_INVALIDO")
        assert "2048" in str(cuerpo["detalles"])
        assert repositorio.listar_historial() == []


# ---------------------------------------------------------------------------
# Conflictos
# ---------------------------------------------------------------------------


class TestConflictos:
    """El conflicto de versión y el contenido sin cambios devuelven 409."""

    def test_version_base_obsoleta(self, cliente, repositorio):
        """Con la activa 4 y ``version_base: 3`` se responde 409 (ALT-006)."""
        for base in range(4):
            repositorio.guardar(base, _contenido(criterios=f"Versión {base + 1}"))

        respuesta = cliente.post("/perfil/versiones", json=_datos(version_base=3))

        assert respuesta.status_code == 409
        _assert_error(respuesta.json(), "CONFLICTO_VERSION")

        historial = repositorio.listar_historial()
        assert len(historial) == 4
        assert [entrada.version for entrada in historial] == [1, 2, 3, 4]
        assert historial[-1].activa is True

    def test_primer_guardado_con_base_distinta_de_cero(self, cliente, repositorio):
        """Sin perfil, una base distinta de 0 devuelve 409 (ALT-009)."""
        respuesta = cliente.post("/perfil/versiones", json=_datos(version_base=1))

        assert respuesta.status_code == 409
        _assert_error(respuesta.json(), "CONFLICTO_VERSION")
        assert repositorio.listar_historial() == []

    def test_contenido_sin_cambios(self, cliente, repositorio):
        """Un contenido idéntico al activo devuelve 409 (ALT-005, REQ-015)."""
        repositorio.guardar(0, _contenido())

        respuesta = cliente.post("/perfil/versiones", json=_datos(version_base=1))

        assert respuesta.status_code == 409
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "CONFLICTO_VERSION")
        assert "ya contiene esos valores" in cuerpo["mensaje"]
        assert len(repositorio.listar_historial()) == 1

    def test_sin_cambios_ignora_mayusculas_y_tildes(self, cliente, repositorio):
        """Solo cambiar mayúsculas o tildes no crea versión (DEC-006, DEC-007)."""
        repositorio.guardar(0, _contenido(sector="Técnico"))

        respuesta = cliente.post(
            "/perfil/versiones",
            json=_datos(version_base=1, contenido=_contenido(sector="TECNICO")),
        )

        assert respuesta.status_code == 409
        _assert_error(respuesta.json(), "CONFLICTO_VERSION")
        assert len(repositorio.listar_historial()) == 1


# ---------------------------------------------------------------------------
# Errores de validación de contenido
# ---------------------------------------------------------------------------


class TestValidacionDeContenido:
    """El borrador inválido devuelve 400 con la lista de errores (ALT-004)."""

    def test_contenido_vacio(self, cliente, repositorio):
        """Todas las listas y ``criterios`` vacíos devuelven 400 (REQ-017)."""
        respuesta = cliente.post(
            "/perfil/versiones",
            json={"version_base": 0, "perfil": {}},
        )

        assert respuesta.status_code == 400
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "VALIDACION_ERROR")
        assert any(error["campo"] == "perfil" for error in cuerpo["detalles"])
        assert repositorio.listar_historial() == []

    def test_entrada_por_encima_del_limite(self, cliente, repositorio, monkeypatch):
        """Una entrada demasiado larga devuelve 400 con su campo (REQ-019)."""
        monkeypatch.setitem(
            _estado(),
            "config_perfil",
            ConfigPerfil(longitud_maxima_elemento=10),
        )
        contenido = ContenidoPerfil(sectores=["x" * 11])

        respuesta = cliente.post(
            "/perfil/versiones", json=_datos(version_base=0, contenido=contenido)
        )

        assert respuesta.status_code == 400
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "VALIDACION_ERROR")
        assert any(error["campo"] == "sectores" for error in cuerpo["detalles"])
        assert repositorio.listar_historial() == []


# ---------------------------------------------------------------------------
# Fallo de almacenamiento y modo degradado
# ---------------------------------------------------------------------------


class TestFalloDeAlmacenamiento:
    """Un fallo de escritura responde 500 y deja intacta la versión activa."""

    def test_fallo_simulado(self, cliente, repositorio, monkeypatch):
        """El fallo del repositorio devuelve 500 sin cambiar la activa (ALT-010)."""
        repositorio.guardar(0, _contenido(criterios="Activo original"))

        def _fallo(version_base, contenido):
            raise ErrorAlmacenamiento("fallo de disco simulado")

        monkeypatch.setattr(repositorio, "guardar", _fallo)

        respuesta = cliente.post(
            "/perfil/versiones",
            json=_datos(version_base=1, contenido=_contenido(criterios="Nuevo")),
        )

        assert respuesta.status_code == 500
        _assert_error(respuesta.json(), "ERROR_ALMACENAMIENTO")

        activo = repositorio.leer_activo()
        assert activo is not None
        assert activo.version == 1
        assert activo.perfil.criterios == "Activo original"
        assert len(repositorio.listar_historial()) == 1


class TestModoDegradado:
    """Con el perfil no disponible, el guardado responde 503 (DEC-008)."""

    def test_perfil_no_disponible(self, monkeypatch):
        """La marca de disponibilidad en falso produce 503."""
        monkeypatch.setitem(_estado(), "repositorio_perfil", None)
        monkeypatch.setitem(_estado(), "perfil_disponible", False)
        monkeypatch.setitem(_estado(), "config_perfil", None)

        app_prueba = FastAPI()
        app_prueba.include_router(router)
        with TestClient(app_prueba) as client:
            respuesta = client.post("/perfil/versiones", json=_datos())

        assert respuesta.status_code == 503
        _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")


# ---------------------------------------------------------------------------
# Aislamiento del SQLite de ofertas
# ---------------------------------------------------------------------------


def test_guardado_no_altera_la_base_de_ofertas(cliente):
    """El guardado no toca ``data/job_emcan.db`` ni lo crea (REQ-023, SUP-A)."""
    ruta_ofertas = Path("data/job_emcan.db")
    existia = ruta_ofertas.exists()
    antes = ruta_ofertas.stat().st_mtime_ns if existia else None

    respuesta = cliente.post("/perfil/versiones", json=_datos(version_base=0))

    assert respuesta.status_code == 201
    assert ruta_ofertas.exists() == existia
    if existia:
        assert ruta_ofertas.stat().st_mtime_ns == antes
