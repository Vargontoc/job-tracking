"""Pruebas de integración del endpoint de validación previa (TASK-013).

Montan una aplicación FastAPI mínima con el router del perfil y un SQLite
temporal del perfil migrado con el migrador real, e inyectan el repositorio y la
configuración en ``app_state`` como hace el arranque de la aplicación. Cubren el
borrador válido, el error de longitud, el contenido vacío, la forma de la
respuesta (``{valido, errores}`` y no el modelo común), la ausencia de efectos
sobre las versiones, los errores de transporte (JSON mal formado, tipos
incorrectos, payload demasiado grande) y el modo degradado (DEC-011).
"""

from __future__ import annotations

from dataclasses import asdict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.connection import abrir_conexion
from source.api.perfil.migrations import migrar
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import RepositorioPerfil
from source.api.perfil.routes import router

#: Claves del resultado de validación; no es el modelo de error común (DEC-011).
_CLAVES_VALIDACION = {"valido", "errores"}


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


def _datos(contenido: ContenidoPerfil | None = None) -> dict:
    """Arma el cuerpo de validación: solo el objeto ``perfil``, sin ``version_base``."""
    perfil = _contenido() if contenido is None else contenido
    return {"perfil": asdict(perfil)}


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]


# ---------------------------------------------------------------------------
# Resultado de la validación (200 con {valido, errores})
# ---------------------------------------------------------------------------


class TestBorradorValido:
    """Un borrador que cumple las reglas devuelve 200 con ``valido: true``."""

    def test_borrador_valido(self, cliente):
        """200 con ``valido: true`` y la lista de errores vacía (REQ-013)."""
        respuesta = cliente.post("/perfil/validar", json=_datos())

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert set(cuerpo) == _CLAVES_VALIDACION
        assert cuerpo["valido"] is True
        assert cuerpo["errores"] == []

    def test_borrador_minimo_valido(self, cliente):
        """Un solo campo estructurado no vacío basta para ser válido (REQ-017)."""
        respuesta = cliente.post(
            "/perfil/validar", json={"perfil": {"sectores": ["Técnico"]}}
        )

        assert respuesta.status_code == 200
        assert respuesta.json() == {"valido": True, "errores": []}


class TestBorradorInvalido:
    """Un borrador que incumple una regla devuelve 200 con ``valido: false``."""

    def test_error_de_longitud(self, cliente, monkeypatch):
        """Una entrada demasiado larga devuelve 200 y el campo (REQ-019)."""
        monkeypatch.setitem(
            _estado(),
            "config_perfil",
            ConfigPerfil(longitud_maxima_elemento=10),
        )
        contenido = ContenidoPerfil(sectores=["x" * 11])

        respuesta = cliente.post(
            "/perfil/validar", json=_datos(contenido)
        )

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert set(cuerpo) == _CLAVES_VALIDACION
        assert cuerpo["valido"] is False
        assert any(error["campo"] == "sectores" for error in cuerpo["errores"])
        assert all(set(error) == {"campo", "mensaje"} for error in cuerpo["errores"])

    def test_todos_los_campos_vacios(self, cliente):
        """Todas las listas y ``criterios`` vacíos devuelven 200 con el error."""
        respuesta = cliente.post("/perfil/validar", json={"perfil": {}})

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["valido"] is False
        assert any(error["campo"] == "perfil" for error in cuerpo["errores"])

    def test_varias_reglas_devuelven_todos_los_errores(
        self, cliente, monkeypatch
    ):
        """Los errores se acumulan, no se devuelve solo el primero (ALT-004)."""
        monkeypatch.setitem(
            _estado(),
            "config_perfil",
            ConfigPerfil(longitud_maxima_criterios=5),
        )
        contenido = ContenidoPerfil(sectores=["x" * 300], criterios="Demasiado")

        respuesta = cliente.post("/perfil/validar", json=_datos(contenido))

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["valido"] is False
        campos = {error["campo"] for error in cuerpo["errores"]}
        assert {"sectores", "criterios"} <= campos


# ---------------------------------------------------------------------------
# Forma de la respuesta y ausencia de efectos
# ---------------------------------------------------------------------------


def test_respuesta_no_usa_el_modelo_de_error_comun(cliente):
    """La validación expone ``valido`` y ``errores``, no ``codigo``/``mensaje``."""
    respuesta = cliente.post("/perfil/validar", json={"perfil": {}})

    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert set(cuerpo) == _CLAVES_VALIDACION
    assert "codigo" not in cuerpo
    assert "detalles" not in cuerpo


def test_validacion_no_crea_ni_cambia_versiones(cliente, repositorio):
    """Ninguna validación crea versión ni cambia la activa (REQ-013)."""
    assert repositorio.listar_historial() == []
    cliente.post("/perfil/validar", json=_datos())
    cliente.post("/perfil/validar", json={"perfil": {}})
    assert repositorio.listar_historial() == []

    repositorio.guardar(0, _contenido(criterios="Activo original"))

    valida = cliente.post(
        "/perfil/validar",
        json=_datos(_contenido(criterios="Otro criterio distinto")),
    )
    invalida = cliente.post("/perfil/validar", json={"perfil": {}})

    assert valida.status_code == 200
    assert invalida.status_code == 200

    historial = repositorio.listar_historial()
    assert [entrada.version for entrada in historial] == [1]
    activo = repositorio.leer_activo()
    assert activo is not None
    assert activo.version == 1
    assert activo.perfil.criterios == "Activo original"


# ---------------------------------------------------------------------------
# Errores de transporte (400 con el modelo común)
# ---------------------------------------------------------------------------


class TestErroresDeTransporte:
    """El cuerpo mal formado devuelve 400 con el modelo común (DEC-011)."""

    def test_json_mal_formado(self, cliente, repositorio):
        """Un cuerpo que no es JSON devuelve 400 sin crear versión."""
        respuesta = cliente.post(
            "/perfil/validar",
            content=b'{"perfil":',
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    @pytest.mark.parametrize(
        "contenido",
        [
            b'["no", "es", "un", "objeto"]',
            b'{"perfil": "texto"}',
            b'{"perfil": {"sectores": "T\\u00e9cnico"}}',
            b'{"perfil": {"palabras_clave": [1, 2]}}',
            b'{"perfil": {"criterios": ["lista", "donde", "se", "espera", "texto"]}}',
        ],
    )
    def test_tipos_incorrectos(self, cliente, repositorio, contenido):
        """Un tipo incorrecto devuelve 400 con el modelo común (DEC-011)."""
        respuesta = cliente.post(
            "/perfil/validar",
            content=contenido,
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")
        assert repositorio.listar_historial() == []

    def test_payload_por_encima_del_limite(self, cliente, repositorio, monkeypatch):
        """Un payload excesivo se rechaza antes de parsear (REQ-027, ALT-003)."""
        monkeypatch.setitem(
            _estado(),
            "config_perfil",
            ConfigPerfil(tamano_maximo_payload_bytes=1024),
        )

        respuesta = cliente.post(
            "/perfil/validar",
            content=b"x" * 2048,
            headers={"Content-Type": "application/json"},
        )

        assert respuesta.status_code == 400
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "PARAMETRO_INVALIDO")
        assert "2048" in str(cuerpo["detalles"])
        assert repositorio.listar_historial() == []


# ---------------------------------------------------------------------------
# Modo degradado
# ---------------------------------------------------------------------------


class TestModoDegradado:
    """Con el perfil no disponible, la validación responde 503 (DEC-008)."""

    def test_perfil_no_disponible(self, monkeypatch):
        """La marca de disponibilidad en falso produce 503."""
        monkeypatch.setitem(_estado(), "repositorio_perfil", None)
        monkeypatch.setitem(_estado(), "perfil_disponible", False)
        monkeypatch.setitem(_estado(), "config_perfil", None)

        app_prueba = FastAPI()
        app_prueba.include_router(router)
        with TestClient(app_prueba) as client:
            respuesta = client.post("/perfil/validar", json=_datos())

        assert respuesta.status_code == 503
        _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")
