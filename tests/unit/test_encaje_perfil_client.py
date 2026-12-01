"""Pruebas unitarias del cliente del perfil activo (TASK-013).

Comprueban, con ``httpx.MockTransport`` y sin red, que con un perfil activo el
cliente devuelve la versión y las seis listas y los ``criterios``, que con
``{"version_activa": 0, "perfil": null}`` expone la ausencia de perfil de forma
explícita y distinguible, que un error HTTP o de red produce ``ErrorPerfil``
controlado y distinguible de la ausencia, que solo se emite
``GET /perfil/activo``, que no se escribe bajo ``source/api/perfil/`` y que los
logs no contienen el contenido del perfil (REQ-011, REQ-012, SUP-C-001,
ALT-001, DEC-011).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

import httpx
import pytest

from source.api.encaje.perfil_client import (
    MOTIVO_HTTP,
    MOTIVO_NO_DISPONIBLE,
    MOTIVO_RESPUESTA_INVALIDA,
    MOTIVO_TIMEOUT,
    ClientePerfil,
    ErrorPerfil,
    PerfilActivo,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PAQUETE_PERFIL = _REPO_ROOT / "source" / "api" / "perfil"
_LOGGER = "source.api.encaje.perfil_client"

_CONTENIDO = {
    "sectores": ["Logística", "Almacén"],
    "municipios": ["Torrelavega", "Santander"],
    "provincias": ["Cantabria"],
    "contrato": ["Indefinido"],
    "jornada": ["Completa"],
    "palabras_clave": ["carretilla", "inventario"],
    "criterios": "Busco un puesto estable cerca de casa.",
}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _cliente(
    responder: Callable[[httpx.Request], httpx.Response],
) -> tuple[ClientePerfil, list[httpx.Request]]:
    """Devuelve el cliente y la lista de peticiones emitidas."""
    peticiones: list[httpx.Request] = []

    def _handler(solicitud: httpx.Request) -> httpx.Response:
        peticiones.append(solicitud)
        return responder(solicitud)

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    return ClientePerfil("http://localhost:8000", cliente=http), peticiones


def _respuesta(cuerpo: object, estado: int = 200) -> httpx.Response:
    """Respuesta JSON con el cuerpo y el estado indicados."""
    return httpx.Response(estado, json=cuerpo)


def _error_http(estado: int) -> Callable[[httpx.Request], httpx.Response]:
    """Respondedor que devuelve un error HTTP con el estado indicado."""

    def _responder(solicitud: httpx.Request) -> httpx.Response:
        return _respuesta({"codigo": "ERROR", "mensaje": "fallo"}, estado)

    return _responder


def _error_red(solicitud: httpx.Request) -> httpx.Response:
    """Respondedor que simula un fallo de conexión."""
    raise httpx.ConnectError("sin conexión", request=solicitud)


def _timeout(solicitud: httpx.Request) -> httpx.Response:
    """Respondedor que simula un timeout de lectura."""
    raise httpx.ReadTimeout("agotado", request=solicitud)


def _estado_paquete_perfil() -> dict[Path, tuple[int, int]]:
    """Fotografía de los ficheros ``.py`` de ``source/api/perfil/``."""
    return {
        ruta: (ruta.stat().st_mtime_ns, ruta.stat().st_size)
        for ruta in _PAQUETE_PERFIL.rglob("*.py")
    }


# ---------------------------------------------------------------------------
# Caso feliz y ausencia de perfil
# ---------------------------------------------------------------------------

def test_con_perfil_devuelve_version_y_contenido() -> None:
    """Con ``{"version_activa": 3, "perfil": {...}}`` devuelve versión y seis
    listas más ``criterios`` (SUP-C-001)."""
    cliente, peticiones = _cliente(
        lambda solicitud: _respuesta(
            {"version_activa": 3, "perfil": _CONTENIDO}
        )
    )

    perfil = cliente.obtener_perfil_activo()

    assert isinstance(perfil, PerfilActivo)
    assert perfil.version_activa == 3
    assert perfil.hay_perfil is True
    assert perfil.perfil is not None
    assert perfil.perfil.sectores == _CONTENIDO["sectores"]
    assert perfil.perfil.municipios == _CONTENIDO["municipios"]
    assert perfil.perfil.provincias == _CONTENIDO["provincias"]
    assert perfil.perfil.contrato == _CONTENIDO["contrato"]
    assert perfil.perfil.jornada == _CONTENIDO["jornada"]
    assert perfil.perfil.palabras_clave == _CONTENIDO["palabras_clave"]
    assert perfil.perfil.criterios == _CONTENIDO["criterios"]
    assert len(peticiones) == 1


def test_sin_perfil_expone_ausencia_distinguible_de_un_error() -> None:
    """Con ``{"version_activa": 0, "perfil": null}`` no hay error: devuelve la
    ausencia explícita (REQ-011, ALT-001)."""
    cliente, _ = _cliente(
        lambda solicitud: _respuesta(
            {"version_activa": 0, "perfil": None}
        )
    )

    # La ausencia es un valor y no una excepción: no se confunde con un fallo.
    perfil = cliente.obtener_perfil_activo()

    assert isinstance(perfil, PerfilActivo)
    assert perfil.version_activa == 0
    assert perfil.perfil is None
    assert perfil.hay_perfil is False


# ---------------------------------------------------------------------------
# Errores HTTP y de red
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("estado", [404, 500])
def test_error_http_produce_error_perfil_controlado(estado: int) -> None:
    """Un 404 o un 500 se devuelven como ``ErrorPerfil`` con motivo ``http``,
    distinguible de la ausencia de perfil (REQ-012)."""
    cliente, _ = _cliente(_error_http(estado))

    with pytest.raises(ErrorPerfil) as capturado:
        cliente.obtener_perfil_activo()

    assert capturado.value.motivo == MOTIVO_HTTP
    assert capturado.value.estado_http == estado


def test_error_de_red_produce_error_perfil_controlado() -> None:
    """Un fallo de conexión es ``ErrorPerfil`` y no se confunde con la
    ausencia de perfil (REQ-012)."""
    cliente, _ = _cliente(_error_red)

    with pytest.raises(ErrorPerfil) as capturado:
        cliente.obtener_perfil_activo()

    assert capturado.value.motivo == MOTIVO_NO_DISPONIBLE
    assert capturado.value.estado_http is None


def test_timeout_produce_error_perfil_controlado() -> None:
    """Un timeout es ``ErrorPerfil`` controlado, no la ausencia de perfil."""
    cliente, _ = _cliente(_timeout)

    with pytest.raises(ErrorPerfil) as capturado:
        cliente.obtener_perfil_activo()

    assert capturado.value.motivo == MOTIVO_TIMEOUT


@pytest.mark.parametrize(
    "cuerpo",
    [
        {"version_activa": "3", "perfil": _CONTENIDO},
        {"version_activa": 3, "perfil": None},
        {"version_activa": 3, "perfil": {"sectores": "no es una lista"}},
        {"version_activa": -1, "perfil": _CONTENIDO},
        [],
    ],
)
def test_respuesta_mal_formada_produce_error_controlado(cuerpo: object) -> None:
    """Un cuerpo con tipos o combinaciones inesperadas es ``ErrorPerfil``
    ``respuesta_invalida`` y no se confunde con la ausencia de perfil."""
    cliente, _ = _cliente(lambda solicitud: _respuesta(cuerpo))

    with pytest.raises(ErrorPerfil) as capturado:
        cliente.obtener_perfil_activo()

    assert capturado.value.motivo == MOTIVO_RESPUESTA_INVALIDA


def test_json_mal_formado_produce_error_controlado() -> None:
    """Un cuerpo que no es JSON es ``ErrorPerfil`` ``respuesta_invalida``."""
    cliente, _ = _cliente(
        lambda solicitud: httpx.Response(200, text="no es json")
    )

    with pytest.raises(ErrorPerfil) as capturado:
        cliente.obtener_perfil_activo()

    assert capturado.value.motivo == MOTIVO_RESPUESTA_INVALIDA


# ---------------------------------------------------------------------------
# Alcance, escritura y privacidad
# ---------------------------------------------------------------------------

def test_solo_emite_get_perfil_activo() -> None:
    """Todas las peticiones son ``GET /perfil/activo``; ningún otro endpoint."""
    respuestas = iter(
        [
            _respuesta({"version_activa": 3, "perfil": _CONTENIDO}),
            _respuesta({"version_activa": 0, "perfil": None}),
        ]
    )
    cliente, peticiones = _cliente(lambda solicitud: next(respuestas))

    cliente.obtener_perfil_activo()
    cliente.obtener_perfil_activo()

    assert len(peticiones) == 2
    for solicitud in peticiones:
        assert solicitud.method == "GET"
        assert solicitud.url.path == "/perfil/activo"
        assert solicitud.content == b""


def test_no_escribe_bajo_source_api_perfil() -> None:
    """Consultar el perfil no modifica ningún fichero de ``source/api/perfil/``
    (SUP-C-001)."""
    antes = _estado_paquete_perfil()
    assert antes, "Debe haber módulos .py en source/api/perfil/"

    cliente, _ = _cliente(
        lambda solicitud: _respuesta(
            {"version_activa": 3, "perfil": _CONTENIDO}
        )
    )
    cliente.obtener_perfil_activo()

    despues = _estado_paquete_perfil()
    assert despues == antes


def test_los_logs_no_contienen_el_contenido_del_perfil(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ni el éxito ni el error HTTP registran el contenido del perfil."""
    marca = "MARCA_SECRETA_DEL_PERFIL"
    contenido = {**_CONTENIDO, "criterios": marca}
    caplog.set_level(logging.DEBUG, logger=_LOGGER)

    cliente, _ = _cliente(
        lambda solicitud: _respuesta(
            {"version_activa": 3, "perfil": contenido}
        )
    )
    cliente.obtener_perfil_activo()

    cliente_error, _ = _cliente(
        lambda solicitud: _respuesta(
            {"version_activa": 3, "perfil": contenido}, 500
        )
    )
    with pytest.raises(ErrorPerfil):
        cliente_error.obtener_perfil_activo()

    assert marca not in caplog.text
    for valor in _CONTENIDO["sectores"] + _CONTENIDO["municipios"]:
        assert valor not in caplog.text
