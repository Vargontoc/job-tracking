"""Pruebas de integración de los endpoints de consulta del perfil (TASK-010).

Montan una aplicación FastAPI mínima con el router del perfil y un SQLite
temporal del perfil migrado con el migrador real, e inyectan el repositorio en
``app_state`` como hace el arranque de la aplicación. Cubren la consulta del
perfil activo, del historial y de una versión concreta con y sin perfil
guardado, el modelo de error común en el parámetro inválido (400) y en la
versión inexistente (404), el modo degradado (503), la ausencia de escrituras
durante la consulta, la ausencia de autenticación y la ausencia de solapes de
rutas con las otras features.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.connection import abrir_conexion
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
    """Monta la app de prueba con el repositorio disponible en ``app_state``."""
    monkeypatch.setitem(_estado(), "repositorio_perfil", repositorio)
    monkeypatch.setitem(_estado(), "perfil_disponible", True)

    app_prueba = FastAPI()
    app_prueba.include_router(router)
    with TestClient(app_prueba) as client:
        yield client


def _estado() -> dict:
    """Devuelve el ``app_state`` vigente del módulo de la aplicación.

    Se importa en cada uso para obtener el diccionario actual aunque el módulo
    se haya recargado en otra prueba.
    """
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


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]
    assert "detalles" in cuerpo


def _rutas(router) -> set[str]:
    """Caminos publicados por un router, ignorando objetos internos."""
    return {
        camino
        for camino in (getattr(ruta, "path", None) for ruta in router.routes)
        if camino is not None
    }


# ---------------------------------------------------------------------------
# Consulta con perfil guardado
# ---------------------------------------------------------------------------


class TestConsultaConPerfil:
    """Los tres endpoints devuelven el estado guardado (REQ-008..REQ-010)."""

    def test_activo_devuelve_version_y_contenido(self, cliente, repositorio):
        """``GET /perfil/activo`` devuelve la versión activa y su contenido."""
        repositorio.guardar(0, _contenido())

        respuesta = cliente.get("/perfil/activo")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 1
        perfil = cuerpo["perfil"]
        assert set(perfil) == _CAMPOS_PERFIL
        assert perfil["sectores"] == ["Técnico"]
        assert perfil["municipios"] == ["Santander"]
        assert perfil["provincias"] == ["Cantabria"]
        assert perfil["contrato"] == ["Indefinido"]
        assert perfil["jornada"] == ["Completa"]
        assert perfil["palabras_clave"] == ["Python", "remoto"]
        assert perfil["criterios"] == "Preferencia por teletrabajo"

    def test_versiones_devuelve_historial_ascendente(self, cliente, repositorio):
        """``GET /perfil/versiones`` devuelve una entrada por versión, sin contenido."""
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segundo criterio"))
        repositorio.guardar(2, _contenido(sector="Administración"))

        respuesta = cliente.get("/perfil/versiones")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 3

        versiones = cuerpo["versiones"]
        assert [entrada["version"] for entrada in versiones] == [1, 2, 3]
        assert all(
            set(entrada) == {"version", "creado_en", "activa"}
            for entrada in versiones
        )
        assert all(
            isinstance(entrada["creado_en"], str) and entrada["creado_en"]
            for entrada in versiones
        )
        assert sum(1 for entrada in versiones if entrada["activa"]) == 1
        assert versiones[-1]["activa"] is True

    def test_version_concreta_devuelve_contenido_completo(
        self, cliente, repositorio
    ):
        """``GET /perfil/versiones/{version}`` devuelve número, fecha y contenido."""
        creada = repositorio.guardar(
            0, _contenido(criterios="Preferencia por teletrabajo")
        )

        respuesta = cliente.get(f"/perfil/versiones/{creada.version}")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["version"] == creada.version
        assert cuerpo["creado_en"] == creada.creado_en
        assert set(cuerpo["perfil"]) == _CAMPOS_PERFIL
        assert cuerpo["perfil"]["criterios"] == "Preferencia por teletrabajo"


# ---------------------------------------------------------------------------
# Consulta sin perfil guardado
# ---------------------------------------------------------------------------


class TestConsultaSinPerfil:
    """La ausencia de perfil se comunica con 200 y valores explícitos."""

    def test_activo_sin_perfil(self, cliente):
        """``GET /perfil/activo`` devuelve 200 con ``perfil: null`` y versión 0."""
        respuesta = cliente.get("/perfil/activo")

        assert respuesta.status_code == 200
        assert respuesta.json() == {"version_activa": 0, "perfil": None}

    def test_versiones_sin_perfil(self, cliente):
        """``GET /perfil/versiones`` devuelve 200 con historial vacío."""
        respuesta = cliente.get("/perfil/versiones")

        assert respuesta.status_code == 200
        assert respuesta.json() == {"version_activa": 0, "versiones": []}


# ---------------------------------------------------------------------------
# Parámetro inválido y versión inexistente
# ---------------------------------------------------------------------------


class TestErroresDeConsulta:
    """El error usa el modelo común, no el ``detail`` de ``HTTPException``."""

    @pytest.mark.parametrize("version", ["abc", "0", "-1", "1.5"])
    def test_parametro_invalido_400(self, cliente, version):
        """Un parámetro no entero o menor que 1 devuelve 400 (ALT-002)."""
        respuesta = cliente.get(f"/perfil/versiones/{version}")

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")

    def test_version_inexistente_404(self, cliente):
        """Una versión válida que no existe devuelve 404 (ALT-002)."""
        respuesta = cliente.get("/perfil/versiones/99")

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "PERFIL_NO_ENCONTRADO")

    def test_respuestas_de_error_incluyen_modelo_comun(self, cliente):
        """400 y 404 exponen ``codigo``, ``mensaje`` y ``detalles``."""
        _assert_error(
            cliente.get("/perfil/versiones/abc").json(), "PARAMETRO_INVALIDO"
        )
        _assert_error(
            cliente.get("/perfil/versiones/99").json(), "PERFIL_NO_ENCONTRADO"
        )


# ---------------------------------------------------------------------------
# Solo lectura y sin autenticación
# ---------------------------------------------------------------------------


class TestSoloLecturaYSinAutenticacion:
    """Consultar no altera el estado y no exige credenciales."""

    def test_consulta_no_altera_activa_ni_historial(self, cliente, repositorio):
        """Las consultas no crean versiones ni cambian la activa (REQ-022)."""
        repositorio.guardar(0, _contenido())
        antes = repositorio.listar_historial()
        activo_antes = repositorio.leer_activo()

        assert cliente.get("/perfil/activo").status_code == 200
        assert cliente.get("/perfil/versiones").status_code == 200
        assert cliente.get("/perfil/versiones/1").status_code == 200
        assert cliente.get("/perfil/versiones/2").status_code == 404

        despues = repositorio.listar_historial()
        activo_despues = repositorio.leer_activo()

        assert despues == antes
        assert activo_despues is not None
        assert activo_antes is not None
        assert activo_despues.version == activo_antes.version
        assert activo_despues.perfil == activo_antes.perfil

    def test_sin_autenticacion(self, cliente, repositorio):
        """Ningún endpoint exige cabeceras ni devuelve 401 o 403."""
        repositorio.guardar(0, _contenido())

        for url in (
            "/perfil/activo",
            "/perfil/versiones",
            "/perfil/versiones/1",
        ):
            respuesta = cliente.get(url)
            assert respuesta.status_code == 200
            assert respuesta.status_code not in (401, 403)


# ---------------------------------------------------------------------------
# Modo degradado
# ---------------------------------------------------------------------------


class TestModoDegradado:
    """Con el perfil no disponible, los endpoints responden 503 (DEC-008)."""

    def test_perfil_no_disponible(self, monkeypatch):
        """La marca de disponibilidad en falso produce 503 en las consultas."""
        monkeypatch.setitem(_estado(), "repositorio_perfil", None)
        monkeypatch.setitem(_estado(), "perfil_disponible", False)

        app_prueba = FastAPI()
        app_prueba.include_router(router)
        with TestClient(app_prueba) as client:
            for url in (
                "/perfil/activo",
                "/perfil/versiones",
                "/perfil/versiones/1",
            ):
                respuesta = client.get(url)
                assert respuesta.status_code == 503
                _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")

    def test_repositorio_ausente(self, monkeypatch):
        """Sin repositorio en ``app_state`` también se responde 503."""
        monkeypatch.delitem(_estado(), "repositorio_perfil", raising=False)
        monkeypatch.delitem(_estado(), "perfil_disponible", raising=False)

        app_prueba = FastAPI()
        app_prueba.include_router(router)
        with TestClient(app_prueba) as client:
            respuesta = client.get("/perfil/activo")
            assert respuesta.status_code == 503
            _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")


# ---------------------------------------------------------------------------
# Rutas
# ---------------------------------------------------------------------------


def test_rutas_sin_solape_con_otras_features():
    """Las rutas del perfil no solapan con las de las otras cinco features."""
    from source.api.buscador.routes import router as buscador_router
    from source.api.historico.routes import router as historico_router
    from source.api.integridad.routes import router as integridad_router
    from source.api.listado.routes import router as listado_router
    from source.api.persistencia.routes import router as persistencia_router

    propias = _rutas(router)
    assert "/perfil/activo" in propias
    assert "/perfil/versiones" in propias
    assert "/perfil/versiones/{version}" in propias

    for otro in (
        buscador_router,
        persistencia_router,
        historico_router,
        integridad_router,
        listado_router,
    ):
        assert propias.isdisjoint(_rutas(otro))
