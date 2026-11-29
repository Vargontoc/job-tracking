"""Pruebas de integración del endpoint de rollback del perfil (TASK-012).

Montan una aplicación FastAPI mínima con el router del perfil y un SQLite
temporal del perfil migrado con el migrador real, e inyectan el repositorio y la
configuración en ``app_state`` como hace el arranque de la aplicación. Cubren el
rollback válido con copia del contenido, la inmutabilidad de la versión
objetivo, los errores del cuerpo (JSON mal formado, campos ausentes, valores no
enteros o booleanos y ``version_objetivo`` menor que 1), el conflicto con la
versión activa o con un ``version_base`` obsoleto, la versión inexistente, el
fallo de almacenamiento y el modo degradado.
"""

from __future__ import annotations

from dataclasses import asdict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.connection import ErrorAlmacenamiento, abrir_conexion
from source.api.perfil.migrations import migrar
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import RepositorioPerfil
from source.api.perfil.routes import router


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


def _contenido(criterios: str = "Preferencia por teletrabajo") -> ContenidoPerfil:
    """Construye un contenido completo y válido del perfil."""
    return ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python", "remoto"],
        criterios=criterios,
    )


def _sembrar_versiones(
    repositorio: RepositorioPerfil, total: int = 5
) -> list[ContenidoPerfil]:
    """Guarda ``total`` versiones y devuelve sus contenidos en orden."""
    contenidos = [
        _contenido(criterios=f"Versión {numero}")
        for numero in range(1, total + 1)
    ]
    for base, contenido in enumerate(contenidos):
        repositorio.guardar(base, contenido)
    return contenidos


def _cuerpo(version_base: int = 5, version_objetivo: int = 3) -> dict:
    """Arma el cuerpo del rollback con sus dos únicos campos."""
    return {
        "version_base": version_base,
        "version_objetivo": version_objetivo,
    }


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]


# ---------------------------------------------------------------------------
# Rollback válido
# ---------------------------------------------------------------------------


class TestRollbackValido:
    """Un rollback válido copia el contenido y activa la versión siguiente."""

    def test_rollback_copia_el_contenido_y_activa_la_siguiente(
        self, cliente, repositorio
    ):
        """Con la activa 5 y objetivo 3 se crea la 6 con ese contenido (REQ-012)."""
        contenidos = _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=3)
        )

        assert respuesta.status_code == 201
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 6
        assert cuerpo["perfil"] == asdict(contenidos[2])

    def test_la_version_objetivo_permanece_intacta(self, cliente, repositorio):
        """La versión 3 conserva su número y su contenido (REQ-003, SUP-C)."""
        contenidos = _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=3)
        )
        assert respuesta.status_code == 201

        original = cliente.get("/perfil/versiones/3").json()
        assert original["version"] == 3
        assert original["perfil"] == asdict(contenidos[2])

    def test_el_historial_conserva_las_anteriores(self, cliente, repositorio):
        """El historial gana la versión 6 y mantiene las anteriores (REQ-012)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=3)
        )
        assert respuesta.status_code == 201

        historial = cliente.get("/perfil/versiones").json()
        assert historial["version_activa"] == 6
        assert [entrada["version"] for entrada in historial["versiones"]] == [
            1, 2, 3, 4, 5, 6,
        ]
        assert sum(1 for entrada in historial["versiones"] if entrada["activa"]) == 1
        assert historial["versiones"][-1]["activa"] is True

    def test_rollback_a_la_primera_version(self, cliente, repositorio):
        """El rollback a la versión 1 devuelve su contenido (prueba manual)."""
        contenidos = _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=1)
        )

        assert respuesta.status_code == 201
        cuerpo = respuesta.json()
        assert cuerpo["version_activa"] == 6
        assert cuerpo["perfil"] == asdict(contenidos[0])


# ---------------------------------------------------------------------------
# Errores del cuerpo
# ---------------------------------------------------------------------------


class TestErroresDelCuerpo:
    """El cuerpo inválido devuelve 400 con el modelo común y no crea versión."""

    def test_sin_version_base(self, cliente, repositorio):
        """Un cuerpo sin ``version_base`` devuelve 400 (ALT-007, DEC-004)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json={"version_objetivo": 3}
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert len(repositorio.listar_historial()) == 5

    def test_sin_version_objetivo(self, cliente, repositorio):
        """Un cuerpo sin ``version_objetivo`` devuelve 400 (ALT-007, DEC-004)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post("/perfil/rollback", json={"version_base": 5})

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert len(repositorio.listar_historial()) == 5

    @pytest.mark.parametrize("version_base", ["5", 1.5, True, None])
    def test_version_base_no_entera(self, cliente, repositorio, version_base):
        """Un ``version_base`` no entero devuelve 400 (DEC-004)."""
        _sembrar_versiones(repositorio)
        cuerpo = _cuerpo()
        cuerpo["version_base"] = version_base

        respuesta = cliente.post("/perfil/rollback", json=cuerpo)

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert len(repositorio.listar_historial()) == 5

    @pytest.mark.parametrize("version_objetivo", ["3", 1.5, True, None, 0, -1])
    def test_version_objetivo_invalida(
        self, cliente, repositorio, version_objetivo
    ):
        """Un objetivo no entero o menor que 1 devuelve 400 (DEC-004)."""
        _sembrar_versiones(repositorio)
        cuerpo = _cuerpo()
        cuerpo["version_objetivo"] = version_objetivo

        respuesta = cliente.post("/perfil/rollback", json=cuerpo)

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert len(repositorio.listar_historial()) == 5

    def test_json_mal_formado(self, cliente, repositorio):
        """Un cuerpo que no es JSON devuelve 400 sin crear versión (DEC-004)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback",
            content=b'{"version_base": 5, "version_objetivo":',
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert len(repositorio.listar_historial()) == 5


# ---------------------------------------------------------------------------
# Conflictos y versión inexistente
# ---------------------------------------------------------------------------


class TestConflictos:
    """El objetivo ya activo y el ``version_base`` obsoleto devuelven 409."""

    def test_rollback_a_la_version_activa(self, cliente, repositorio):
        """El objetivo que ya es la activa devuelve 409 (REQ-026, ALT-008)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=5)
        )

        assert respuesta.status_code == 409
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "CONFLICTO_VERSION")
        assert "ya es la activa" in cuerpo["mensaje"]
        assert len(repositorio.listar_historial()) == 5

    def test_version_base_obsoleta(self, cliente, repositorio):
        """Con la activa 5 y ``version_base: 4`` se responde 409 (ALT-006)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=4, version_objetivo=3)
        )

        assert respuesta.status_code == 409
        _assert_error(respuesta.json(), "CONFLICTO_VERSION")
        assert len(repositorio.listar_historial()) == 5


class TestVersionInexistente:
    """El objetivo que no existe devuelve 404 sin crear versión."""

    def test_version_objetivo_inexistente(self, cliente, repositorio):
        """El rollback a la versión 99 devuelve 404 (ALT-002)."""
        _sembrar_versiones(repositorio)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=99)
        )

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "PERFIL_NO_ENCONTRADO")
        assert len(repositorio.listar_historial()) == 5

    def test_sin_ningun_perfil(self, cliente, repositorio):
        """Sin versiones guardadas, el rollback devuelve 404."""
        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=0, version_objetivo=1)
        )

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "PERFIL_NO_ENCONTRADO")
        assert repositorio.listar_historial() == []


# ---------------------------------------------------------------------------
# Fallo de almacenamiento y modo degradado
# ---------------------------------------------------------------------------


class TestFalloDeAlmacenamiento:
    """Un fallo de escritura responde 500 y deja intacta la versión activa."""

    def test_fallo_simulado(self, cliente, repositorio, monkeypatch):
        """El fallo del repositorio devuelve 500 sin cambiar la activa (ALT-010)."""
        contenidos = _sembrar_versiones(repositorio)

        def _fallo(version_base, version_objetivo):
            raise ErrorAlmacenamiento("fallo de disco simulado")

        monkeypatch.setattr(repositorio, "rollback", _fallo)

        respuesta = cliente.post(
            "/perfil/rollback", json=_cuerpo(version_base=5, version_objetivo=3)
        )

        assert respuesta.status_code == 500
        _assert_error(respuesta.json(), "ERROR_ALMACENAMIENTO")

        activo = repositorio.leer_activo()
        assert activo is not None
        assert activo.version == 5
        assert activo.perfil == contenidos[4]
        assert len(repositorio.listar_historial()) == 5


class TestModoDegradado:
    """Con el perfil no disponible, el rollback responde 503 (DEC-008)."""

    def test_perfil_no_disponible(self, monkeypatch):
        """La marca de disponibilidad en falso produce 503."""
        monkeypatch.setitem(_estado(), "repositorio_perfil", None)
        monkeypatch.setitem(_estado(), "perfil_disponible", False)
        monkeypatch.setitem(_estado(), "config_perfil", None)

        app_prueba = FastAPI()
        app_prueba.include_router(router)
        with TestClient(app_prueba) as client:
            respuesta = client.post("/perfil/rollback", json=_cuerpo())

        assert respuesta.status_code == 503
        _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")
