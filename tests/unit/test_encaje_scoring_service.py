"""Pruebas unitarias del servicio de puntuación del encaje (TASK-012).

Comprueban el parseo defensivo de la respuesta, la validación de una
``puntuacion`` entera de 0 a 10 con un único reintento, la normalización del
motivo (dos líneas de 200 caracteres y texto de respaldo), el trato de la
oferta no evaluable sin invocar al modelo, la conservación del histórico tras
la purga, el guardado de la entrada no evaluable con el hash del texto vacío y
la ausencia de texto o motivo en los logs (REQ-004, REQ-006, REQ-009, REQ-015,
NFR-005, NFR-007, DEC-003, ALT-002, ALT-006, ALT-018).

Las pruebas de caché usan el repositorio real sobre una caché temporal migrada;
el resto usa un cliente de Ollama simulado.
"""

from __future__ import annotations

import hashlib
import json
import logging

import pytest

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import (
    RESPUESTA_MODELO_INVALIDA,
    ClaveCache,
    ResultadoEncaje,
)
from source.api.encaje.prompt_builder import VERSION_PROMPT
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.scoring_service import (
    MOTIVO_NO_EVALUABLE,
    MOTIVO_RESPALDO,
    ErrorPuntuacion,
    ServicioPuntuacion,
)

_COMUNIDAD = "Cantabria"
_CODIGO = "062026003633"
_TEXTO = "Se busca peón para almacén con carretilla elevadora."
_CONTACTO = "Ana Pérez - 600 123 123 - ana@example.test"
_MODELO = ConfigEncaje().ollama.modelo_encaje


# ---------------------------------------------------------------------------
# Dobles de prueba y ayudas
# ---------------------------------------------------------------------------

class ClienteFalso:
    """Cliente de Ollama simulado que devuelve respuestas preparadas."""

    def __init__(self, *respuestas: object) -> None:
        self.respuestas = list(respuestas)
        self.prompts: list[str] = []
        self.esperas: list[bool] = []

    def generar(self, prompt: str, *, esperar: bool = True) -> str:
        """Devuelve la siguiente respuesta o lanza la excepción preparada."""
        self.prompts.append(prompt)
        self.esperas.append(esperar)
        if not self.respuestas:
            raise AssertionError(
                "El servicio pidió más respuestas de las preparadas."
            )
        respuesta = self.respuestas.pop(0)
        if isinstance(respuesta, Exception):
            raise respuesta
        return respuesta


def _respuesta(
    puntuacion: object = 7,
    motivo: object = "Coincide con el sector.\nEstá cerca de casa.",
) -> str:
    """Compone una respuesta JSON del modelo con los valores indicados."""
    return json.dumps(
        {"puntuacion": puntuacion, "motivo": motivo}, ensure_ascii=False
    )


def _perfil(version: int = 3) -> dict:
    """Perfil de prueba con las seis listas y los criterios."""
    return {
        "version_perfil": version,
        "sectores": ["Logística"],
        "municipios": ["Torrelavega"],
        "provincias": ["Cantabria"],
        "contrato": ["Indefinido"],
        "jornada": ["Completa"],
        "palabras_clave": ["carretilla"],
        "criterios": "Busco un puesto estable cerca de casa.",
    }


def _oferta(
    codigo: str = _CODIGO,
    *,
    estado: str = "vigente",
    texto: str | None = _TEXTO,
    contacto: str | None = _CONTACTO,
) -> dict:
    """Oferta de prueba con sus campos de composición."""
    return {
        "comunidad": _COMUNIDAD,
        "codigo": codigo,
        "estado": estado,
        "ocupacion": "Peón de almacén",
        "municipio": "Torrelavega",
        "provincia": "Cantabria",
        "texto_libre": texto,
        "contacto": contacto,
    }


def _servicio(
    cliente: ClienteFalso,
    *,
    repositorio: RepositorioEncaje | None = None,
) -> ServicioPuntuacion:
    """Construye el servicio con la configuración por defecto."""
    return ServicioPuntuacion(ConfigEncaje(), cliente, repositorio)


def _clave(codigo: str = _CODIGO, version: int = 3) -> ClaveCache:
    """Clave de caché de la oferta y el perfil de prueba."""
    return ClaveCache(
        comunidad=_COMUNIDAD,
        codigo=codigo,
        version_perfil=version,
        modelo_encaje=_MODELO,
        version_prompt=VERSION_PROMPT,
    )


def _repositorio(tmp_path) -> RepositorioEncaje:
    """Crea y migra una caché temporal y devuelve su repositorio."""
    ruta = tmp_path / "job_emcan_encaje.db"
    migrar_cache(ruta, 5000)
    return RepositorioEncaje(ruta, 5000)


# ---------------------------------------------------------------------------
# Respuestas válidas
# ---------------------------------------------------------------------------

def test_puntuacion_valida_conserva_el_motivo_de_dos_lineas() -> None:
    """Una respuesta de 7 con dos líneas devuelve el motivo intacto."""
    motivo = "Coincide con el sector.\nEstá cerca de casa."
    cliente = ClienteFalso(_respuesta(7, motivo))
    servicio = _servicio(cliente)

    resultado = servicio.puntuar(_perfil(), _oferta())

    assert resultado.evaluable is True
    assert resultado.puntuacion == 7
    assert resultado.motivo == motivo
    assert len(cliente.prompts) == 1
    # El prompt lleva el texto de la oferta, pero nunca el contacto (REQ-015).
    assert _TEXTO in cliente.prompts[0]
    assert _CONTACTO not in cliente.prompts[0]


@pytest.mark.parametrize("puntuacion", [0, 10])
def test_acepta_los_extremos_de_la_escala(puntuacion: int) -> None:
    """Los valores 0 y 10 son válidos (SUP-007)."""
    servicio = _servicio(ClienteFalso(_respuesta(puntuacion, "Motivo.")))

    resultado = servicio.puntuar(_perfil(), _oferta())

    assert resultado.puntuacion == puntuacion


def test_puntuar_propaga_el_modo_sin_espera() -> None:
    """El modo sin espera del semáforo llega al cliente de Ollama (ALT-015)."""
    cliente = ClienteFalso(_respuesta(7, "Motivo."))
    servicio = _servicio(cliente)

    servicio.puntuar(_perfil(), _oferta(), esperar=False)

    assert cliente.esperas == [False]


# ---------------------------------------------------------------------------
# Puntuación inválida y reintento único
# ---------------------------------------------------------------------------

def test_puntuacion_fuera_de_rango_reintenta_y_acepta_la_segunda() -> None:
    """Un 11 provoca un reintento y se devuelve el resultado de la segunda."""
    cliente = ClienteFalso(
        _respuesta(11, "Fuera de rango."),
        _respuesta(6, "Segunda respuesta válida."),
    )
    servicio = _servicio(cliente)

    resultado = servicio.puntuar(_perfil(), _oferta())

    assert resultado.puntuacion == 6
    assert resultado.motivo == "Segunda respuesta válida."
    assert len(cliente.prompts) == 2


def test_puntuacion_invalida_dos_veces_no_guarda_nada(tmp_path) -> None:
    """Un 11 repetido devuelve RESPUESTA_MODELO_INVALIDA y no cachea."""
    repositorio = _repositorio(tmp_path)
    cliente = ClienteFalso(_respuesta(11), _respuesta(11))
    servicio = _servicio(cliente, repositorio=repositorio)
    oferta = _oferta()

    with pytest.raises(ErrorPuntuacion) as error:
        servicio.puntuar(_perfil(), oferta)

    assert error.value.codigo == RESPUESTA_MODELO_INVALIDA
    assert len(cliente.prompts) == 2
    assert (
        repositorio.leer_encaje(
            _clave(), servicio.texto_hash(oferta), tiene_texto=True
        )
        is None
    )


@pytest.mark.parametrize(
    "invalida",
    [
        _respuesta(7.5),
        '{"puntuacion": NaN, "motivo": "No es un entero."}',
        '{"motivo": "Sin puntuación."}',
    ],
)
def test_puntuacion_fraccionada_nan_o_ausente_reintenta(
    invalida: str,
) -> None:
    """Un fraccionado, NaN o una puntuación ausente siguen el mismo camino."""
    cliente = ClienteFalso(invalida, _respuesta(4, "Válida tras reintentar."))
    servicio = _servicio(cliente)

    resultado = servicio.puntuar(_perfil(), _oferta())

    assert resultado.puntuacion == 4
    assert len(cliente.prompts) == 2


def test_json_mal_formado_produce_error_controlado() -> None:
    """Un JSON mal formado no escapa como excepción sin controlar."""
    cliente = ClienteFalso("esto no es JSON", "{tampoco}")
    servicio = _servicio(cliente)

    with pytest.raises(ErrorPuntuacion) as error:
        servicio.puntuar(_perfil(), _oferta())

    assert error.value.codigo == RESPUESTA_MODELO_INVALIDA
    assert len(cliente.prompts) == 2


# ---------------------------------------------------------------------------
# Normalización del motivo
# ---------------------------------------------------------------------------

def test_motivo_de_tres_lineas_se_recorta_a_dos() -> None:
    """Se conservan las dos primeras líneas y no se produce error."""
    cliente = ClienteFalso(
        _respuesta(7, "Primera línea.\nSegunda línea.\nTercera línea.")
    )

    resultado = _servicio(cliente).puntuar(_perfil(), _oferta())

    assert resultado.motivo == "Primera línea.\nSegunda línea."
    assert resultado.motivo.count("\n") == 1


def test_linea_de_motivo_de_mas_de_200_caracteres_se_trunca() -> None:
    """Cada línea se recorta al límite de 200 caracteres."""
    linea_larga = "a" * 250
    cliente = ClienteFalso(_respuesta(7, f"{linea_larga}\nOtra línea."))

    resultado = _servicio(cliente).puntuar(_perfil(), _oferta())

    primera, segunda = resultado.motivo.split("\n")
    assert primera == "a" * 200
    assert segunda == "Otra línea."


@pytest.mark.parametrize("motivo_vacio", ["", "   ", "\n\n", " \n\t "])
def test_motivo_vacio_usa_el_texto_de_respaldo(motivo_vacio: str) -> None:
    """Un motivo vacío o solo con espacios nunca es None ni vacío."""
    cliente = ClienteFalso(_respuesta(5, motivo_vacio))

    resultado = _servicio(cliente).puntuar(_perfil(), _oferta())

    assert resultado.motivo == MOTIVO_RESPALDO
    assert resultado.motivo


def test_motivo_no_reproduce_el_contacto_ni_el_texto_completo() -> None:
    """El motivo no incluye el contacto ni el texto literal de la oferta."""
    texto = "Se busca peón para almacén con carretilla elevadora."
    contacto = "600 123 123"
    cliente = ClienteFalso(_respuesta(7, f"{contacto}\n{texto}"))

    resultado = _servicio(cliente).puntuar(
        _perfil(), _oferta(texto=texto, contacto=contacto)
    )

    assert contacto not in resultado.motivo
    assert texto not in resultado.motivo


# ---------------------------------------------------------------------------
# Oferta no evaluable e histórico
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "oferta",
    [
        _oferta(texto=""),
        _oferta(texto=None),
        _oferta(estado="sin_ficha"),
    ],
)
def test_oferta_no_evaluable_no_invoca_al_modelo(oferta: dict) -> None:
    """Sin texto o en sin_ficha se declara no evaluable sin llamar a Ollama."""
    cliente = ClienteFalso()
    servicio = _servicio(cliente)

    resultado = servicio.puntuar(_perfil(), oferta)

    assert resultado.evaluable is False
    assert resultado.puntuacion is None
    assert resultado.motivo == MOTIVO_NO_EVALUABLE
    assert resultado.texto_hash == hashlib.sha256(b"").hexdigest()
    assert cliente.prompts == []


def test_entrada_evaluable_historica_no_se_sobrescribe(tmp_path) -> None:
    """Con una entrada evaluable en caché se devuelve tal cual, sin Ollama."""
    repositorio = _repositorio(tmp_path)
    repositorio.guardar_encaje(
        _clave(),
        ResultadoEncaje(
            evaluable=True,
            puntuacion=8,
            motivo="Encaje histórico.\nSe conserva tras la purga.",
            texto_hash="hash-del-texto-puntuado",
        ),
    )
    cliente = ClienteFalso()
    servicio = _servicio(cliente, repositorio=repositorio)

    resultado = servicio.puntuar(_perfil(), _oferta(texto=""))

    assert resultado.evaluable is True
    assert resultado.puntuacion == 8
    assert resultado.motivo == "Encaje histórico.\nSe conserva tras la purga."
    assert resultado.texto_hash == "hash-del-texto-puntuado"
    assert cliente.prompts == []

    entrada = repositorio.leer_encaje(
        _clave(), "hash-del-texto-puntuado", tiene_texto=False
    )
    assert entrada is not None
    assert entrada.evaluable is True
    assert entrada.puntuacion == 8


@pytest.mark.parametrize(
    "oferta",
    [
        _oferta(texto=""),
        _oferta(estado="sin_ficha"),
    ],
)
def test_sin_entrada_evaluable_cachea_la_no_evaluable(
    tmp_path, oferta: dict
) -> None:
    """Sin histórico se guarda la entrada no evaluable con el hash vacío."""
    repositorio = _repositorio(tmp_path)
    servicio = _servicio(ClienteFalso(), repositorio=repositorio)

    resultado = servicio.puntuar(_perfil(), oferta)

    assert resultado.evaluable is False
    assert resultado.texto_hash == hashlib.sha256(b"").hexdigest()

    entrada = repositorio.leer_encaje(
        _clave(), resultado.texto_hash, tiene_texto=True
    )
    assert entrada is not None
    assert entrada.evaluable is False
    assert entrada.puntuacion is None
    assert entrada.motivo == MOTIVO_NO_EVALUABLE


# ---------------------------------------------------------------------------
# Privacidad en los logs
# ---------------------------------------------------------------------------

def test_los_logs_no_contienen_texto_ni_motivo(caplog) -> None:
    """Ni el texto de la oferta ni el motivo ni el contacto llegan al log."""
    motivo = "MOTIVO_PRIVADO_QUE_NO_DEBE_REGISTRARSE"
    cliente = ClienteFalso(_respuesta(7, motivo))
    servicio = _servicio(cliente)

    with caplog.at_level(logging.DEBUG):
        resultado = servicio.puntuar(_perfil(), _oferta())

    assert resultado.motivo == motivo
    assert motivo not in caplog.text
    assert _TEXTO not in caplog.text
    assert _CONTACTO not in caplog.text


def test_los_logs_del_error_no_contienen_texto_ni_motivo(caplog) -> None:
    """El aviso de respuesta inválida no vuelca datos de la oferta."""
    cliente = ClienteFalso(_respuesta(11), _respuesta(11))
    servicio = _servicio(cliente)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ErrorPuntuacion):
            servicio.puntuar(_perfil(), _oferta())

    assert _TEXTO not in caplog.text
    assert _CONTACTO not in caplog.text
