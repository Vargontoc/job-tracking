"""Cliente HTTP del servicio local de inferencia y embeddings.

Habla con la URL base configurada mediante ``httpx``, sin cliente de terceros,
y expone la consulta de los modelos disponibles con su digest, la petición de
vectores por lote y la generación de texto con formato JSON. Aplica los
timeouts de conexión e inferencia configurados, reintenta los fallos
transitorios y limita la concurrencia con un semáforo global compartido por las
tareas de fondo y las peticiones síncronas.

El parsing de las respuestas es defensivo: una respuesta mal formada, sin el
campo esperado o con un número de vectores distinto del de textos produce un
error controlado. Ningún registro incluye el texto enviado ni el motivo
devuelto.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from typing import Iterator

import httpx

from source.api.encaje.config import ConfigEncaje

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Motivos y error controlado
# ---------------------------------------------------------------------------

#: Motivo: Ollama no responde o devuelve un error de servidor.
MOTIVO_NO_DISPONIBLE = "no_disponible"
#: Motivo: el modelo solicitado no está descargado en Ollama.
MOTIVO_MODELO_AUSENTE = "modelo_ausente"
#: Motivo: se agotó el timeout de conexión o de inferencia.
MOTIVO_TIMEOUT = "timeout"
#: Motivo: la respuesta no es un JSON válido o no tiene la forma esperada.
MOTIVO_RESPUESTA_INVALIDA = "respuesta_invalida"
#: Motivo: el semáforo global está ocupado y no se pidió esperar.
MOTIVO_OCUPADO = "ocupado"

_MENSAJES = {
    MOTIVO_NO_DISPONIBLE: "el servicio de inferencia no está disponible.",
    MOTIVO_MODELO_AUSENTE: "el modelo solicitado no está descargado.",
    MOTIVO_TIMEOUT: "se agotó el tiempo de espera del servicio de inferencia.",
    MOTIVO_RESPUESTA_INVALIDA: "la respuesta del servicio no tiene la forma esperada.",
    MOTIVO_OCUPADO: "el servicio de inferencia está ocupado por otra operación.",
}


class ErrorOllama(Exception):
    """Indica un fallo controlado al hablar con el servicio de inferencia.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue un
            servicio no disponible, un modelo ausente, un timeout, una
            respuesta inválida y el semáforo ocupado.
        mensaje: Descripción breve y estable del fallo. Nunca incluye el texto
            enviado, el motivo devuelto por el modelo ni la respuesta cruda.
    """

    def __init__(self, motivo: str, mensaje: str | None = None) -> None:
        self.motivo = motivo
        self.mensaje = mensaje or _MENSAJES.get(
            motivo, _MENSAJES[MOTIVO_NO_DISPONIBLE]
        )
        super().__init__(
            f"Error del servicio de inferencia ({motivo}): {self.mensaje}"
        )


# ---------------------------------------------------------------------------
# Semáforo global
# ---------------------------------------------------------------------------

#: Semáforos compartidos por límite de concurrencia, protegidos por un candado.
#: El proceso solo configura una concurrencia, de modo que todas las instancias
#: del cliente y las tareas reutilizan el mismo semáforo (DEC-005).
_SEMAFOROS: dict[int, threading.BoundedSemaphore] = {}
_SEMAFOROS_LOCK = threading.Lock()


def obtener_semaforo_global(concurrencia: int) -> threading.BoundedSemaphore:
    """Devuelve el semáforo global que limita las llamadas simultáneas.

    La primera llamada para un límite crea el semáforo y las siguientes
    devuelven la misma instancia, de modo que las tareas de fondo y las
    peticiones síncronas comparten el cupo (DEC-005).

    Args:
        concurrencia: Número máximo de llamadas simultáneas (al menos una).

    Returns:
        El ``threading.BoundedSemaphore`` compartido para ese límite.
    """
    limite = max(1, int(concurrencia))
    with _SEMAFOROS_LOCK:
        semaforo = _SEMAFOROS.get(limite)
        if semaforo is None:
            semaforo = threading.BoundedSemaphore(limite)
            _SEMAFOROS[limite] = semaforo
        return semaforo


# ---------------------------------------------------------------------------
# Cliente
# ---------------------------------------------------------------------------

class ClienteOllama:
    """Cliente HTTP de las tres operaciones que usa el encaje.

    Cada instancia usa la URL base y los modelos de la configuración, comparte
    el semáforo global de su límite de concurrencia y reutiliza un
    ``httpx.Client`` con timeout de conexión y de inferencia separados. Ante un
    fallo transitorio reintenta hasta ``ollama.reintentos`` veces; agotados los
    reintentos devuelve un :class:`ErrorOllama` controlado (DEC-005, DEC-006,
    SUP-009).
    """

    def __init__(
        self,
        config: ConfigEncaje,
        cliente: httpx.Client | None = None,
    ) -> None:
        """Inicializa el cliente.

        Args:
            config: Configuración del encaje; se usan los valores de
                ``config.ollama``.
            cliente: Cliente ``httpx`` inyectable para pruebas. Si no se
                proporciona, se crea uno con los timeouts configurados.
        """
        ollama = config.ollama
        self._url_base = ollama.url_base.rstrip("/")
        self._modelo_encaje = ollama.modelo_encaje
        self._modelo_embeddings = ollama.modelo_embeddings
        self._reintentos = max(0, int(ollama.reintentos))
        self._timeout_conexion = float(ollama.timeout_conexion_segundos)
        self._timeout_inferencia = float(ollama.timeout_inferencia_segundos)
        self._semaforo = obtener_semaforo_global(ollama.concurrencia)
        self._cliente = cliente or self._crear_cliente()

    @property
    def semaforo(self) -> threading.BoundedSemaphore:
        """Semáforo global compartido, para reutilizarlo en las tareas."""
        return self._semaforo

    # -- Operaciones -------------------------------------------------------

    def obtener_digest(
        self, modelo: str | None = None, *, esperar: bool = True
    ) -> str:
        """Devuelve el digest de un modelo consultando ``GET /api/tags``.

        Args:
            modelo: Nombre del modelo; por defecto, el de embeddings.
            esperar: Si es ``True``, espera turno en el semáforo; si es
                ``False``, un semáforo ocupado produce ``ErrorOllama`` con
                motivo ``ocupado``.

        Returns:
            El digest que Ollama publica para el modelo (DEC-016).

        Raises:
            ErrorOllama: si el modelo no está descargado (``modelo_ausente``),
                el servicio no responde o la respuesta no tiene la forma
                esperada.
        """
        nombre = (modelo or self._modelo_embeddings).strip()
        datos = self._peticion("GET", "/api/tags", esperar=esperar)
        modelos = datos.get("models")
        if not isinstance(modelos, list):
            raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
        for entrada in modelos:
            if not isinstance(entrada, dict):
                continue
            if not _coincide_modelo(nombre, entrada):
                continue
            digest = entrada.get("digest")
            if not isinstance(digest, str) or not digest.strip():
                raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
            return digest
        raise ErrorOllama(MOTIVO_MODELO_AUSENTE)

    def embeber(
        self, textos: Sequence[str], *, esperar: bool = True
    ) -> list[list[float]]:
        """Pide los vectores de un lote de textos con ``POST /api/embed``.

        Envía el lote completo en una sola petición y devuelve los vectores en
        el mismo orden que los textos recibidos (DEC-005).

        Args:
            textos: Textos a embeber.
            esperar: Si es ``True``, espera turno en el semáforo; si es
                ``False``, un semáforo ocupado produce ``ErrorOllama`` con
                motivo ``ocupado``.

        Returns:
            Un vector por texto, en el mismo orden.

        Raises:
            ErrorOllama: si el servicio falla, se agota el timeout o la
                respuesta no trae un vector por texto con valores numéricos.
        """
        lote = list(textos)
        if not lote:
            return []
        datos = self._peticion(
            "POST",
            "/api/embed",
            {"model": self._modelo_embeddings, "input": lote},
            esperar=esperar,
        )
        return _leer_vectores(datos, len(lote))

    def generar(self, prompt: str, *, esperar: bool = True) -> str:
        """Genera texto con ``POST /api/generate`` y salida JSON forzada.

        Envía ``format: "json"``, ``stream: false`` y las opciones del diseño
        (``temperature: 0.2`` y ``num_predict: 300``) y devuelve el texto
        generado (DEC-006).

        Args:
            prompt: Prompt completo construido por el ``prompt-builder``.
            esperar: Si es ``True``, espera turno en el semáforo; si es
                ``False``, un semáforo ocupado produce ``ErrorOllama`` con
                motivo ``ocupado``.

        Returns:
            El texto generado por el modelo.

        Raises:
            ErrorOllama: si el servicio falla, se agota el timeout o la
                respuesta no trae un campo ``response`` de tipo texto.
        """
        datos = self._peticion(
            "POST",
            "/api/generate",
            {
                "model": self._modelo_encaje,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {"temperature": 0.2, "num_predict": 300},
            },
            esperar=esperar,
        )
        texto = datos.get("response")
        if not isinstance(texto, str):
            raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
        return texto

    def cerrar(self) -> None:
        """Cierra el cliente HTTP si lo ha creado esta instancia."""
        self._cliente.close()

    # -- Internos ----------------------------------------------------------

    def _crear_cliente(self) -> httpx.Client:
        """Crea el cliente con timeouts separados de conexión e inferencia."""
        return httpx.Client(
            timeout=httpx.Timeout(
                connect=self._timeout_conexion,
                read=self._timeout_inferencia,
                write=self._timeout_inferencia,
                pool=self._timeout_conexion,
            )
        )

    def _peticion(
        self,
        metodo: str,
        ruta: str,
        cuerpo: dict | None = None,
        *,
        esperar: bool,
    ) -> dict:
        """Ejecuta una petición con semáforo, reintentos y parsing defensivo."""
        url = f"{self._url_base}{ruta}"
        intentos = self._reintentos + 1
        ultimo_motivo = MOTIVO_NO_DISPONIBLE
        for intento in range(1, intentos + 1):
            try:
                respuesta = self._enviar(metodo, url, cuerpo, esperar)
            except httpx.TimeoutException:
                ultimo_motivo = MOTIVO_TIMEOUT
                self._registrar_fallo(ruta, ultimo_motivo, intento, intentos)
                continue
            except httpx.TransportError:
                ultimo_motivo = MOTIVO_NO_DISPONIBLE
                self._registrar_fallo(ruta, ultimo_motivo, intento, intentos)
                continue

            if respuesta.status_code >= 500:
                ultimo_motivo = MOTIVO_NO_DISPONIBLE
                self._registrar_fallo(
                    ruta, ultimo_motivo, intento, intentos, respuesta.status_code
                )
                continue
            if respuesta.status_code == 404:
                raise ErrorOllama(MOTIVO_MODELO_AUSENTE)
            if respuesta.status_code >= 400:
                raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
            return _leer_json(respuesta)

        raise ErrorOllama(ultimo_motivo)

    def _enviar(
        self, metodo: str, url: str, cuerpo: dict | None, esperar: bool
    ) -> httpx.Response:
        """Envía la petición dentro del turno del semáforo global."""
        with self._turno(esperar):
            if cuerpo is None:
                return self._cliente.request(metodo, url)
            return self._cliente.request(metodo, url, json=cuerpo)

    @contextmanager
    def _turno(self, esperar: bool) -> Iterator[None]:
        """Adquiere el semáforo y lo libera siempre al terminar."""
        adquirido = (
            self._semaforo.acquire()
            if esperar
            else self._semaforo.acquire(blocking=False)
        )
        if not adquirido:
            raise ErrorOllama(MOTIVO_OCUPADO)
        try:
            yield
        finally:
            self._semaforo.release()

    @staticmethod
    def _registrar_fallo(
        ruta: str,
        motivo: str,
        intento: int,
        intentos: int,
        estado: int | None = None,
    ) -> None:
        """Registra el fallo con la ruta y el motivo, nunca con el cuerpo."""
        if estado is None:
            _LOG.warning(
                "Fallo de inferencia (%s) en %s, intento %d de %d.",
                motivo,
                ruta,
                intento,
                intentos,
            )
        else:
            _LOG.warning(
                "Fallo de inferencia (%s) en %s con estado %d, intento %d de %d.",
                motivo,
                ruta,
                estado,
                intento,
                intentos,
            )


# ---------------------------------------------------------------------------
# Utilidades de parsing
# ---------------------------------------------------------------------------

def _coincide_modelo(nombre: str, entrada: dict) -> bool:
    """Comprueba si una entrada de ``/api/tags`` corresponde al modelo pedido."""
    candidatos = {
        valor
        for valor in (entrada.get("name"), entrada.get("model"))
        if isinstance(valor, str) and valor
    }
    if nombre in candidatos:
        return True
    if ":" not in nombre:
        return any(candidato.split(":", 1)[0] == nombre for candidato in candidatos)
    return False


def _leer_json(respuesta: httpx.Response) -> dict:
    """Convierte la respuesta en un mapa JSON; si no, error controlado."""
    try:
        datos = respuesta.json()
    except ValueError:
        raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA) from None
    if not isinstance(datos, dict):
        raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
    return datos


def _leer_vectores(datos: dict, esperados: int) -> list[list[float]]:
    """Valida el campo ``embeddings`` y devuelve los vectores en orden."""
    vectores = datos.get("embeddings")
    if not isinstance(vectores, list) or len(vectores) != esperados:
        raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
    resultado: list[list[float]] = []
    for vector in vectores:
        if not isinstance(vector, list) or not vector:
            raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
        if not all(
            isinstance(valor, (int, float)) and not isinstance(valor, bool)
            for valor in vector
        ):
            raise ErrorOllama(MOTIVO_RESPUESTA_INVALIDA)
        resultado.append([float(valor) for valor in vector])
    return resultado
