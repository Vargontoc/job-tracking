"""Pruebas unitarias del cliente de Ollama (TASK-009).

Comprueban, con ``httpx.MockTransport`` y sin red, que el cliente pide el
digest del modelo a ``/api/tags`` y distingue el modelo ausente, envía el lote
de textos a ``/api/embed`` en una sola petición y devuelve los vectores en
orden, y llama a ``/api/generate`` con ``format``, ``stream``, ``temperature`` y
``num_predict`` del diseño. Verifican también los timeouts y reintentos, el
semáforo global de concurrencia, el parsing defensivo de las respuestas, que
los logs no contienen el texto ni el motivo y que no se usa ningún cliente de
Ollama de terceros ni se referencia Ollama fuera del subpaquete del encaje.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import tomllib
from pathlib import Path
from typing import Callable

import httpx
import pytest

from source.api.encaje import ollama_client
from source.api.encaje.config import ConfigEncaje, ConfigOllama
from source.api.encaje.ollama_client import (
    MOTIVO_MODELO_AUSENTE,
    MOTIVO_NO_DISPONIBLE,
    MOTIVO_OCUPADO,
    MOTIVO_RESPUESTA_INVALIDA,
    MOTIVO_TIMEOUT,
    ClienteOllama,
    ErrorOllama,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_SOURCE_API = _REPO_ROOT / "source" / "api"
_PAQUETE_ENCAJE = _SOURCE_API / "encaje"

_MODELO_ENCAJE = "llama3.1:8b"
_MODELO_EMBEDDINGS = "nomic-embed-text"
_DIGEST = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"

_LOGGER = "source.api.encaje.ollama_client"

#: Importación del paquete de terceros ``ollama``: ``import ollama``,
#: ``import ollama.cliente`` o ``from ollama import ...`` (SUP-013).
_IMPORT_OLLAMA = re.compile(r"(?m)^\s*(?:import|from)\s+ollama(?:\.|\s|$)")

#: Cadenas de los endpoints de inferencia prohibidas fuera del encaje.
_ENDPOINTS_INFERENCIA = ("api/generate", "api/chat")

#: Invocación del binario o CLI ``ollama`` desde una orden del sistema.
_CLI_OLLAMA = re.compile(
    r"(?i)(?:subprocess\.(?:run|call|check_call|check_output|popen)|"
    r"os\.(?:system|popen)|shutil\.which)"
    r"\s*\(\s*(?:\[\s*)?(?:f)?['\"]ollama(?:\.exe)?['\"]"
)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _config(
    *,
    reintentos: int = 2,
    concurrencia: int = 1,
) -> ConfigEncaje:
    """Configuración del encaje con los valores del diseño y los de la prueba."""
    return ConfigEncaje(
        ollama=ConfigOllama(
            modelo_encaje=_MODELO_ENCAJE,
            modelo_embeddings=_MODELO_EMBEDDINGS,
            reintentos=reintentos,
            concurrencia=concurrencia,
        )
    )


def _cliente(
    config: ConfigEncaje,
    responder: Callable[[httpx.Request], httpx.Response],
) -> tuple[ClienteOllama, list[httpx.Request]]:
    """Devuelve el cliente de Ollama y la lista de peticiones realizadas."""
    peticiones: list[httpx.Request] = []

    def _handler(solicitud: httpx.Request) -> httpx.Response:
        peticiones.append(solicitud)
        return responder(solicitud)

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    return ClienteOllama(config, cliente=http), peticiones


def _tags(*modelos: tuple[str, str]) -> httpx.Response:
    """Respuesta de ``GET /api/tags`` con los pares (nombre, digest) dados."""
    return httpx.Response(
        200,
        json={
            "models": [
                {"name": nombre, "model": nombre, "digest": digest}
                for nombre, digest in modelos
            ]
        },
    )


def _error(motivo: str) -> Callable[[httpx.Request], httpx.Response]:
    """Respondedor que lanza el error de transporte indicado."""

    def _responder(solicitud: httpx.Request) -> httpx.Response:
        if motivo == MOTIVO_TIMEOUT:
            raise httpx.ReadTimeout("agotado", request=solicitud)
        raise httpx.ConnectError("sin conexión", request=solicitud)

    return _responder


def _infracciones_sup013(texto: str) -> list[str]:
    """Referencias prohibidas por SUP-013 presentes en el texto.

    Detecta el paquete de terceros ``ollama``, las cadenas de endpoint
    ``api/generate`` y ``api/chat`` y la invocación del binario ``ollama``.
    No considera infracción los identificadores propios (``ClienteOllama``,
    ``config.ollama``) ni las importaciones de ``source.api.encaje.*``.
    """
    infracciones: list[str] = []
    if _IMPORT_OLLAMA.search(texto):
        infracciones.append("import del paquete ollama")
    minusculas = texto.lower()
    for endpoint in _ENDPOINTS_INFERENCIA:
        if endpoint in minusculas:
            infracciones.append(endpoint)
    if _CLI_OLLAMA.search(texto):
        infracciones.append("invocación del binario ollama")
    return infracciones


# ---------------------------------------------------------------------------
# GET /api/tags
# ---------------------------------------------------------------------------

def test_obtener_digest_devuelve_el_digest_del_modelo_configurado() -> None:
    """La consulta a /api/tags devuelve el digest del modelo de embeddings."""
    cliente, peticiones = _cliente(
        _config(),
        lambda solicitud: _tags(
            ("llama3.1:8b", "sha256:otros"),
            (_MODELO_EMBEDDINGS, _DIGEST),
        ),
    )

    digest = cliente.obtener_digest(_MODELO_EMBEDDINGS)

    assert digest == _DIGEST
    assert len(peticiones) == 1
    assert peticiones[0].method == "GET"
    assert peticiones[0].url.path == "/api/tags"
    assert str(peticiones[0].url).startswith("http://localhost:11434")


def test_obtener_digest_por_defecto_usa_el_modelo_de_embeddings() -> None:
    """Sin modelo explícito, la consulta usa el modelo de embeddings."""
    cliente, _ = _cliente(
        _config(),
        lambda solicitud: _tags((_MODELO_EMBEDDINGS, _DIGEST)),
    )

    assert cliente.obtener_digest() == _DIGEST


def test_obtener_digest_detecta_el_modelo_ausente() -> None:
    """Un modelo que no aparece en /api/tags produce un error distinguible."""
    cliente, _ = _cliente(
        _config(),
        lambda solicitud: _tags(("llama3.1:8b", "sha256:otros")),
    )

    with pytest.raises(ErrorOllama) as capturado:
        cliente.obtener_digest(_MODELO_EMBEDDINGS)

    assert capturado.value.motivo == MOTIVO_MODELO_AUSENTE


# ---------------------------------------------------------------------------
# POST /api/embed
# ---------------------------------------------------------------------------

def test_embeber_envia_el_lote_en_una_peticion_y_respeta_el_orden() -> None:
    """El lote de ocho textos viaja en una petición y los vectores en orden."""
    textos = [f"texto {indice}" for indice in range(8)]
    esperado = [[float(indice), 0.5, -0.25] for indice in range(8)]

    cliente, peticiones = _cliente(
        _config(),
        lambda solicitud: httpx.Response(200, json={"embeddings": esperado}),
    )

    vectores = cliente.embeber(textos)

    assert vectores == esperado
    assert len(peticiones) == 1
    assert peticiones[0].method == "POST"
    assert peticiones[0].url.path == "/api/embed"
    cuerpo = json.loads(peticiones[0].content)
    assert cuerpo["model"] == _MODELO_EMBEDDINGS
    assert cuerpo["input"] == textos


def test_embeber_un_numero_de_vectores_distinto_es_un_error_controlado() -> None:
    """Un vector por cada texto: si faltan o sobran, error controlado."""
    cliente, _ = _cliente(
        _config(),
        lambda solicitud: httpx.Response(200, json={"embeddings": [[1.0]]}),
    )

    with pytest.raises(ErrorOllama) as capturado:
        cliente.embeber(["uno", "dos"])

    assert capturado.value.motivo == MOTIVO_RESPUESTA_INVALIDA


def test_embeber_sin_textos_no_hace_ninguna_peticion() -> None:
    """Un lote vacío no llama a Ollama."""
    cliente, peticiones = _cliente(
        _config(),
        lambda solicitud: httpx.Response(200, json={"embeddings": []}),
    )

    assert cliente.embeber([]) == []
    assert peticiones == []


# ---------------------------------------------------------------------------
# POST /api/generate
# ---------------------------------------------------------------------------

def test_generar_envia_los_parametros_del_diseno() -> None:
    """La generación envía format json, sin stream y las opciones del diseño."""
    respuesta = '{"puntuacion": 7, "motivo": "Encaja por el sector"}'
    cliente, peticiones = _cliente(
        _config(),
        lambda solicitud: httpx.Response(200, json={"response": respuesta}),
    )

    texto = cliente.generar("prompt completo")

    assert texto == respuesta
    assert len(peticiones) == 1
    assert peticiones[0].method == "POST"
    assert peticiones[0].url.path == "/api/generate"
    cuerpo = json.loads(peticiones[0].content)
    assert cuerpo["model"] == _MODELO_ENCAJE
    assert cuerpo["prompt"] == "prompt completo"
    assert cuerpo["format"] == "json"
    assert cuerpo["stream"] is False
    assert cuerpo["options"] == {"temperature": 0.2, "num_predict": 300}


@pytest.mark.parametrize(
    "cuerpo",
    [
        {"done": True},
        {"response": 5},
        {"response": None},
        {"response": ["texto"]},
    ],
)
def test_generar_sin_response_o_con_tipo_inesperado_es_error_controlado(
    cuerpo: dict,
) -> None:
    """Un ``response`` ausente o que no es texto produce error controlado."""
    cliente, _ = _cliente(
        _config(),
        lambda solicitud: httpx.Response(200, json=cuerpo),
    )

    with pytest.raises(ErrorOllama) as capturado:
        cliente.generar("prompt")

    assert capturado.value.motivo == MOTIVO_RESPUESTA_INVALIDA


def test_generar_con_json_mal_formado_es_error_controlado() -> None:
    """Un cuerpo que no es JSON válido produce error controlado."""
    cliente, _ = _cliente(
        _config(),
        lambda solicitud: httpx.Response(
            200,
            content=b"{esto no es json",
            headers={"content-type": "application/json"},
        ),
    )

    with pytest.raises(ErrorOllama) as capturado:
        cliente.generar("prompt")

    assert capturado.value.motivo == MOTIVO_RESPUESTA_INVALIDA


# ---------------------------------------------------------------------------
# Timeouts y reintentos
# ---------------------------------------------------------------------------

def test_un_timeout_produce_un_error_controlado() -> None:
    """Un timeout de inferencia se traduce en ErrorOllama con motivo timeout."""
    cliente, _ = _cliente(_config(reintentos=0), _error(MOTIVO_TIMEOUT))

    with pytest.raises(ErrorOllama) as capturado:
        cliente.generar("prompt")

    assert capturado.value.motivo == MOTIVO_TIMEOUT


def test_agotar_los_reintentos_devuelve_un_error_controlado() -> None:
    """Con dos reintentos, tres fallos agotan los intentos y se controla."""
    cliente, peticiones = _cliente(
        _config(reintentos=2),
        _error(MOTIVO_NO_DISPONIBLE),
    )

    with pytest.raises(ErrorOllama) as capturado:
        cliente.generar("prompt")

    assert capturado.value.motivo == MOTIVO_NO_DISPONIBLE
    assert len(peticiones) == 3


def test_un_fallo_transitorio_seguido_de_exito_consume_un_reintento() -> None:
    """Si el segundo intento responde bien, se devuelve el resultado."""
    intentos = {"total": 0}

    def _responder(solicitud: httpx.Request) -> httpx.Response:
        intentos["total"] += 1
        if intentos["total"] == 1:
            raise httpx.ConnectError("sin conexión", request=solicitud)
        return httpx.Response(200, json={"embeddings": [[1.0, 2.0]]})

    cliente, peticiones = _cliente(_config(reintentos=2), _responder)

    assert cliente.embeber(["texto"]) == [[1.0, 2.0]]
    assert len(peticiones) == 2


# ---------------------------------------------------------------------------
# Semáforo global
# ---------------------------------------------------------------------------

def test_con_concurrencia_uno_dos_llamadas_no_coinciden() -> None:
    """Con un permiso, la segunda llamada espera a que termine la primera."""
    primera_entrada = threading.Event()
    segunda_entrada = threading.Event()
    liberar = threading.Event()
    llamadas = {"total": 0}
    candado = threading.Lock()

    def _responder(solicitud: httpx.Request) -> httpx.Response:
        with candado:
            llamadas["total"] += 1
            numero = llamadas["total"]
        if numero == 1:
            primera_entrada.set()
            liberar.wait(2)
        else:
            segunda_entrada.set()
        return httpx.Response(200, json={"embeddings": [[1.0]]})

    cliente, _ = _cliente(_config(concurrencia=1), _responder)
    resultados: list[list[list[float]]] = []
    hilos = [
        threading.Thread(target=lambda: resultados.append(cliente.embeber(["x"])))
        for _ in range(2)
    ]
    try:
        hilos[0].start()
        assert primera_entrada.wait(2)
        hilos[1].start()
        time.sleep(0.2)
        assert not segunda_entrada.is_set()
    finally:
        liberar.set()
        for hilo in hilos:
            hilo.join(5)

    assert len(resultados) == 2


def test_con_concurrencia_dos_permite_dos_llamadas_simultaneas() -> None:
    """Con dos permisos, las dos llamadas entran a la vez."""
    ambas_entrada = threading.Event()
    estado = {"activas": 0}
    candado = threading.Lock()

    def _responder(solicitud: httpx.Request) -> httpx.Response:
        with candado:
            estado["activas"] += 1
            if estado["activas"] == 2:
                ambas_entrada.set()
        assert ambas_entrada.wait(2)
        return httpx.Response(200, json={"embeddings": [[1.0]]})

    cliente, _ = _cliente(_config(concurrencia=2), _responder)
    hilos = [
        threading.Thread(target=lambda: cliente.embeber(["x"])) for _ in range(2)
    ]
    for hilo in hilos:
        hilo.start()
    try:
        assert ambas_entrada.wait(3)
    finally:
        for hilo in hilos:
            hilo.join(5)

    assert not any(hilo.is_alive() for hilo in hilos)


def test_sin_esperar_con_el_semaforo_ocupado_devuelve_ocupado() -> None:
    """Si no se pide esperar y no hay permisos, el error es ``ocupado``."""
    cliente, peticiones = _cliente(
        _config(concurrencia=3),
        lambda solicitud: httpx.Response(200, json={"response": "{}"}),
    )
    for _ in range(3):
        cliente.semaforo.acquire()
    try:
        with pytest.raises(ErrorOllama) as capturado:
            cliente.generar("prompt", esperar=False)
    finally:
        for _ in range(3):
            cliente.semaforo.release()

    assert capturado.value.motivo == MOTIVO_OCUPADO
    assert peticiones == []


# ---------------------------------------------------------------------------
# Privacidad del log
# ---------------------------------------------------------------------------

def test_ningun_log_contiene_el_texto_enviado_ni_el_motivo_devuelto(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """El texto del prompt y el motivo del modelo nunca acaban en el log."""
    texto_secreto = "TEXTO_DE_LA_OFERTA_QUE_NO_DEBE_APARECER"
    motivo_secreto = "MOTIVO_DEVUELTO_POR_EL_MODELO"
    cliente, _ = _cliente(
        _config(reintentos=0),
        _error(MOTIVO_TIMEOUT),
    )

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        with pytest.raises(ErrorOllama):
            cliente.generar(texto_secreto)

        cliente_exito, _ = _cliente(
            _config(),
            lambda solicitud: httpx.Response(
                200,
                json={
                    "response": (
                        '{"puntuacion": 7, "motivo": "'
                        + motivo_secreto
                        + '"}'
                    )
                },
            ),
        )
        cliente_exito.generar(texto_secreto)

    assert caplog.records
    for registro in caplog.records:
        mensaje = registro.getMessage()
        assert texto_secreto not in mensaje
        assert motivo_secreto not in mensaje


# ---------------------------------------------------------------------------
# Sin cliente de terceros ni referencias fuera del subpaquete
# ---------------------------------------------------------------------------

def test_pyproject_no_declara_ninguna_dependencia_con_ollama() -> None:
    """pyproject.toml no añade un cliente de Ollama de terceros (SUP-013)."""
    with _PYPROJECT.open("rb") as fichero:
        datos = tomllib.load(fichero)

    dependencias = datos["project"]["dependencies"]
    assert all("ollama" not in dependencia.lower() for dependencia in dependencias)


def test_el_modulo_no_importa_ningun_cliente_de_ollama_de_terceros() -> None:
    """El cliente se implementa con httpx y no importa un paquete ollama."""
    fuente = Path(ollama_client.__file__).read_text(encoding="utf-8")

    assert re.search(r"(?m)^\s*(?:import|from)\s+ollama\b", fuente) is None
    assert re.search(r"(?m)^\s*import\s+httpx\b", fuente) is not None


def test_no_hay_referencias_a_ollama_fuera_del_subpaquete_del_encaje() -> None:
    """Fuera de ``source/api/encaje`` no se usa el paquete ni la API de Ollama.

    SUP-013 permite invocar Ollama solo desde ``source/api/encaje``. Fuera de
    ese subpaquete se prohíbe el paquete de terceros ``ollama``, las cadenas de
    endpoint ``api/generate`` y ``api/chat`` y la llamada al binario ``ollama``.
    Los identificadores propios (``ClienteOllama``, ``config.ollama``) y las
    importaciones de ``source.api.encaje.*``, como la de TASK-017 en
    ``source/api/main.py``, no son infracción.
    """
    infractores: list[str] = []
    for ruta in _SOURCE_API.rglob("*.py"):
        if _PAQUETE_ENCAJE in ruta.parents:
            continue
        contenido = ruta.read_text(encoding="utf-8")
        for infraccion in _infracciones_sup013(contenido):
            infractores.append(f"{ruta.relative_to(_REPO_ROOT)}: {infraccion}")

    assert infractores == []


def test_la_comprobacion_detecta_las_referencias_prohibidas() -> None:
    """La detección marca el paquete, los endpoints y el CLI, y no lo propio."""
    assert _infracciones_sup013("import ollama\n") != []
    assert _infracciones_sup013("from ollama import Client\n") != []
    assert _infracciones_sup013(
        'url = "http://localhost:11434/api/generate"\n'
    ) != []
    assert _infracciones_sup013(
        'url = "http://localhost:11434/api/chat"\n'
    ) != []
    assert _infracciones_sup013('subprocess.run(["ollama", "list"])\n') != []

    # El cliente propio y su importación desde el subpaquete no son infracción.
    assert _infracciones_sup013(
        "from source.api.encaje.ollama_client import ClienteOllama\n"
        "cliente = ClienteOllama(config)\n"
        "print(config.ollama.url_base)\n"
    ) == []


def test_main_importa_el_cliente_del_encaje_sin_disparar_sup013() -> None:
    """TASK-017 importa ``ClienteOllama`` desde el encaje y no es infracción."""
    contenido = (_SOURCE_API / "main.py").read_text(encoding="utf-8")

    assert "ClienteOllama" in contenido
    assert _infracciones_sup013(contenido) == []
