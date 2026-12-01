"""Cliente del perfil activo.

Consulta mediante ``httpx`` el endpoint ``GET /perfil/activo`` y devuelve un
valor propio con la versión activa y el contenido del perfil (las seis listas y
los ``criterios``). No se acopla a las dataclasses de ``api-perfil``: solo
consumo el contrato publicado y no modifica ni escribe en su subpaquete.

La ausencia de perfil activo (``{"version_activa": 0, "perfil": null}``) se
expone de forma explícita con un :class:`PerfilActivo` de versión cero y
contenido nulo, distinguible de un fallo de red o de un error HTTP, que se
devuelven como :class:`ErrorPerfil` controlado. Ningún registro incluye el
contenido del perfil.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Motivos y error controlado
# ---------------------------------------------------------------------------

#: Motivo: no se pudo conectar con la API.
MOTIVO_NO_DISPONIBLE = "no_disponible"
#: Motivo: se agotó el tiempo de espera de la petición.
MOTIVO_TIMEOUT = "timeout"
#: Motivo: la API respondió con un código HTTP de error.
MOTIVO_HTTP = "http"
#: Motivo: la respuesta no es un JSON válido o no tiene la forma esperada.
MOTIVO_RESPUESTA_INVALIDA = "respuesta_invalida"

_MENSAJES = {
    MOTIVO_NO_DISPONIBLE: "no se pudo conectar con la API del perfil.",
    MOTIVO_TIMEOUT: "se agotó el tiempo de espera de la API del perfil.",
    MOTIVO_HTTP: "la API del perfil respondió con un error HTTP.",
    MOTIVO_RESPUESTA_INVALIDA: "la respuesta del perfil no tiene la forma esperada.",
}

#: Campos de lista del contenido del perfil que consume el encaje.
CAMPOS_LISTA = (
    "sectores",
    "municipios",
    "provincias",
    "contrato",
    "jornada",
    "palabras_clave",
)

_RUTA_PERFIL_ACTIVO = "/perfil/activo"


class ErrorPerfil(Exception):
    """Indica un fallo controlado al consultar el perfil activo.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue un
            fallo de red, un timeout, un error HTTP y una respuesta inválida.
        mensaje: Descripción breve y estable del fallo. Nunca incluye el
            contenido del perfil.
        estado_http: Código HTTP de la respuesta cuando el motivo es
            ``http``; en otro caso, ``None``.
    """

    def __init__(
        self,
        motivo: str,
        mensaje: str | None = None,
        *,
        estado_http: int | None = None,
    ) -> None:
        self.motivo = motivo
        self.mensaje = mensaje or _MENSAJES.get(
            motivo, _MENSAJES[MOTIVO_NO_DISPONIBLE]
        )
        self.estado_http = estado_http
        detalle = (
            f" (estado {estado_http})" if estado_http is not None else ""
        )
        super().__init__(
            f"Error del perfil activo ({motivo}){detalle}: {self.mensaje}"
        )


# ---------------------------------------------------------------------------
# Valor propio del perfil
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ContenidoPerfil:
    """Contenido del perfil activo que consume el encaje.

    Las seis listas se normalizan como listas de texto y ``criterios`` como
    texto. No es la dataclass de ``api-perfil``: el cliente mantiene su propio
    valor para no acoplarse a su implementación (SUP-C-001).

    Atributos:
        sectores: Sectores de interés.
        municipios: Municipios deseados.
        provincias: Provincias deseadas.
        contrato: Tipos de contrato aceptados.
        jornada: Tipos de jornada aceptados.
        palabras_clave: Palabras clave del perfil.
        criterios: Criterios en lenguaje natural.
    """

    sectores: list[str] = field(default_factory=list)
    municipios: list[str] = field(default_factory=list)
    provincias: list[str] = field(default_factory=list)
    contrato: list[str] = field(default_factory=list)
    jornada: list[str] = field(default_factory=list)
    palabras_clave: list[str] = field(default_factory=list)
    criterios: str = ""


@dataclass(frozen=True)
class PerfilActivo:
    """Perfil activo publicado por la API.

    La ausencia de perfil activo se representa con ``version_activa`` cero y
    ``perfil`` nulo, que es un valor explícito y distinguible de un
    :class:`ErrorPerfil` (REQ-011, ALT-001).

    Atributos:
        version_activa: Versión activa del perfil, o ``0`` si no hay perfil.
        perfil: Contenido del perfil, o ``None`` si no hay perfil activo.
    """

    version_activa: int = 0
    perfil: ContenidoPerfil | None = None

    @property
    def hay_perfil(self) -> bool:
        """Indica si hay un perfil activo con contenido."""
        return self.version_activa > 0 and self.perfil is not None


# ---------------------------------------------------------------------------
# Cliente
# ---------------------------------------------------------------------------

class ClientePerfil:
    """Cliente HTTP de ``GET /perfil/activo``.

    Solo emite esa petición: no consulta el historial ni ninguna otra ruta del
    perfil. Reutiliza un ``httpx.Client`` con el timeout indicado y se cierra
    con :meth:`cerrar`.
    """

    def __init__(
        self,
        url_base: str,
        timeout: float | httpx.Timeout = 10.0,
        cliente: httpx.Client | None = None,
    ) -> None:
        """Inicializa el cliente.

        Args:
            url_base: URL base de la API, sin la ruta del endpoint.
            timeout: Espera máxima de cada petición, en segundos o como
                ``httpx.Timeout``.
            cliente: Cliente ``httpx`` inyectable para pruebas. Si no se
                proporciona, se crea uno con el timeout indicado.
        """
        self._url_base = url_base.rstrip("/")
        self._timeout = timeout
        self._cliente = cliente or httpx.Client(timeout=timeout)

    def obtener_perfil_activo(self) -> PerfilActivo:
        """Consulta ``GET /perfil/activo`` y devuelve el perfil activo.

        Returns:
            Un :class:`PerfilActivo` con la versión activa y el contenido, o
            con versión cero y contenido nulo cuando no hay perfil activo.

        Raises:
            ErrorPerfil: si falla la red, se agota el timeout, la API responde
                con un error HTTP o la respuesta no tiene la forma esperada.
        """
        url = f"{self._url_base}{_RUTA_PERFIL_ACTIVO}"
        try:
            respuesta = self._cliente.get(url)
        except httpx.TimeoutException:
            _registrar_fallo(MOTIVO_TIMEOUT)
            raise ErrorPerfil(MOTIVO_TIMEOUT) from None
        except httpx.TransportError:
            _registrar_fallo(MOTIVO_NO_DISPONIBLE)
            raise ErrorPerfil(MOTIVO_NO_DISPONIBLE) from None

        if respuesta.status_code >= 400:
            _registrar_fallo(MOTIVO_HTTP, respuesta.status_code)
            raise ErrorPerfil(
                MOTIVO_HTTP, estado_http=respuesta.status_code
            )

        datos = _leer_json(respuesta)
        return _componer_perfil_activo(datos)

    def cerrar(self) -> None:
        """Cierra el cliente HTTP."""
        self._cliente.close()


# ---------------------------------------------------------------------------
# Utilidades de parsing
# ---------------------------------------------------------------------------

def _registrar_fallo(motivo: str, estado: int | None = None) -> None:
    """Registra el fallo sin incluir el cuerpo ni el contenido del perfil."""
    if estado is None:
        _LOG.warning("Fallo al consultar el perfil activo (%s).", motivo)
    else:
        _LOG.warning(
            "Fallo al consultar el perfil activo (%s) con estado %d.",
            motivo,
            estado,
        )


def _leer_json(respuesta: httpx.Response) -> dict:
    """Convierte la respuesta en un mapa JSON; si no, error controlado."""
    try:
        datos = respuesta.json()
    except ValueError:
        raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA) from None
    if not isinstance(datos, dict):
        raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)
    return datos


def _componer_perfil_activo(datos: dict) -> PerfilActivo:
    """Valida ``{version_activa, perfil}`` y compone el valor propio."""
    version = datos.get("version_activa")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version < 0
    ):
        raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)

    perfil = datos.get("perfil")
    if version == 0:
        if perfil is not None:
            raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)
        return PerfilActivo(version_activa=0, perfil=None)

    if not isinstance(perfil, dict):
        raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)
    return PerfilActivo(
        version_activa=version, perfil=_leer_contenido(perfil)
    )


def _leer_contenido(datos: dict) -> ContenidoPerfil:
    """Valida las seis listas y los ``criterios`` del perfil."""
    listas: dict[str, list[str]] = {}
    for campo in CAMPOS_LISTA:
        valor = datos.get(campo, [])
        if not isinstance(valor, list) or not all(
            isinstance(entrada, str) for entrada in valor
        ):
            raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)
        listas[campo] = list(valor)

    criterios = datos.get("criterios", "")
    if not isinstance(criterios, str):
        raise ErrorPerfil(MOTIVO_RESPUESTA_INVALIDA)
    return ContenidoPerfil(criterios=criterios, **listas)
