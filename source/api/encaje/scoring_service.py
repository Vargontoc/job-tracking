"""Servicio de puntuación del encaje.

Construye el prompt con el ``prompt-builder``, invoca la generación de texto del
cliente de Ollama y valida la respuesta: ``puntuacion`` debe ser un entero de 0
a 10 y, si no lo es, se reintenta la petición una sola vez. Si la segunda
respuesta también es inválida se devuelve un :class:`ErrorPuntuacion` con el
código ``RESPUESTA_MODELO_INVALIDA`` sin almacenar nada en la caché (NFR-007,
ALT-006).

El ``motivo`` se normaliza a como máximo dos líneas de 200 caracteres: se
conservan las dos primeras y se trunca cada una; si queda vacío se aplica un
texto de respaldo. Un motivo desbordado no es una respuesta inválida ni produce
``500`` (REQ-006, ALT-006). Como defensa adicional, el motivo no reproduce el
contenido literal de ``contacto`` ni el texto libre completo de la oferta.

Una oferta sin texto o en estado ``sin_ficha`` se declara no evaluable sin
invocar al modelo y con el hash del texto compuesto vacío, para que la entrada
se invalide cuando la oferta gane texto. Si se inyecta el repositorio de la
caché, el servicio consulta la entrada de esa clave: una entrada evaluable
histórica se devuelve tal cual, sin borrarla ni sobrescribirla, y solo cuando no
existe se guarda la entrada no evaluable (ALT-002, ALT-018, DEC-003).

El servicio no decide sobre el histórico tras la purga más allá de esa consulta:
no borra ni modifica entradas evaluables. Tampoco registra en el log el texto de
la oferta ni el motivo devuelto (REQ-015, NFR-005).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.models import (
    RESPUESTA_MODELO_INVALIDA,
    ClaveCache,
    ResultadoEncaje,
)
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.prompt_builder import (
    VERSION_PROMPT,
    construir_prompt,
    truncar_texto,
)
from source.api.encaje.repository import RepositorioEncaje

_LOG = logging.getLogger(__name__)

#: Motivo informativo cuando la oferta no tiene texto evaluable (ALT-002).
MOTIVO_NO_EVALUABLE = (
    "La oferta no tiene texto evaluable; no se puede calcular su encaje."
)

#: Texto de respaldo cuando el modelo devuelve un motivo vacío (ALT-006).
MOTIVO_RESPALDO = "No se pudo generar un motivo detallado para este encaje."

#: Sustituciones defensivas para no reproducir datos de la oferta (REQ-006).
_ETIQUETA_TEXTO_OMITIDO = "[texto de la oferta omitido]"
_ETIQUETA_CONTACTO_OMITIDO = "[dato de contacto omitido]"

#: Longitud mínima de un dato de la oferta para sustituirlo en el motivo.
_LONGITUD_MINIMA_DATO = 4


class ErrorPuntuacion(Exception):
    """Indica que el modelo no devolvió una puntuación válida.

    Atributos:
        codigo: Código del modelo de error común; por defecto,
            ``RESPUESTA_MODELO_INVALIDA``.
        mensaje: Descripción breve y estable del fallo, nunca con el texto de
            la oferta ni con el motivo devuelto.
    """

    def __init__(
        self,
        codigo: str = RESPUESTA_MODELO_INVALIDA,
        mensaje: str | None = None,
    ) -> None:
        self.codigo = codigo or RESPUESTA_MODELO_INVALIDA
        self.mensaje = mensaje or (
            "El modelo no devolvió una puntuación válida tras reintentar."
        )
        super().__init__(f"Error de puntuación ({self.codigo}): {self.mensaje}")


class ServicioPuntuacion:
    """Puntúa el encaje de una oferta contra un perfil y normaliza el motivo.

    Args:
        config: Configuración del encaje; se usan el modelo de puntuación y los
            límites del texto y del motivo.
        cliente: Cliente de Ollama que genera la respuesta del modelo.
        repositorio: Repositorio opcional de la caché. Si se inyecta, el
            servicio consulta la entrada de la clave antes de declarar una
            oferta no evaluable y guarda esa entrada cuando no hay histórico.
    """

    def __init__(
        self,
        config: ConfigEncaje,
        cliente: ClienteOllama,
        repositorio: RepositorioEncaje | None = None,
    ) -> None:
        self._modelo = config.ollama.modelo_encaje
        self._max_caracteres_texto = int(
            config.prompt.max_caracteres_texto
        )
        self._max_lineas_motivo = max(1, int(config.prompt.max_lineas_motivo))
        self._max_caracteres_linea_motivo = max(
            1, int(config.prompt.max_caracteres_linea_motivo)
        )
        self._cliente = cliente
        self._repositorio = repositorio

    # -- Consultas públicas ---------------------------------------------------

    def es_evaluable(self, oferta: object) -> bool:
        """Indica si la oferta tiene texto evaluable.

        Una oferta en estado ``sin_ficha`` o con ``texto_libre`` vacío no es
        evaluable (REQ-001, REQ-009).

        Args:
            oferta: Oferta con ``estado`` y ``texto_libre``; se admite un
                objeto con atributos o un mapa.

        Returns:
            ``True`` si tiene texto y no está en ``sin_ficha``.
        """
        if _texto(_campo(oferta, "estado")).strip().lower() == "sin_ficha":
            return False
        return bool(_texto(_campo(oferta, "texto_libre")).strip())

    def texto_hash(self, oferta: object) -> str:
        """Devuelve el hash del texto que se incluye en el prompt.

        El texto se trunca al límite configurado, de modo que el truncado forma
        parte de la clave de invalidación (ALT-007). Una oferta no evaluable
        produce el hash del texto compuesto vacío, para que la entrada se
        invalide cuando gane texto (ALT-002).

        Args:
            oferta: Oferta con ``texto_libre`` y ``estado``.

        Returns:
            El hash SHA-256 en hexadecimal, nunca vacío.
        """
        if not self.es_evaluable(oferta):
            texto = ""
        else:
            texto = truncar_texto(
                _texto(_campo(oferta, "texto_libre")).strip(),
                self._max_caracteres_texto,
            )
        return hashlib.sha256(texto.encode("utf-8")).hexdigest()

    # -- Puntuación -----------------------------------------------------------

    def puntuar(
        self,
        perfil: object,
        oferta: object,
        *,
        esperar: bool = True,
    ) -> ResultadoEncaje:
        """Puntúa el encaje de una oferta contra un perfil.

        Construye el prompt, pide la generación al modelo y valida la respuesta
        con un único reintento. Para una oferta no evaluable devuelve el
        resultado informativo sin invocar al modelo.

        Args:
            perfil: Perfil con ``version_perfil``, las seis listas y los
                ``criterios`` que consume el ``prompt-builder``.
            oferta: Oferta con sus campos de composición y ``texto_libre``.
            esperar: Si es ``True``, la llamada al modelo espera turno en el
                semáforo global; con ``False``, un semáforo ocupado produce
                ``ErrorOllama`` con motivo ``ocupado`` (ALT-015).

        Returns:
            El resultado evaluable con su puntuación y su motivo, o el
            resultado no evaluable con el hash del texto compuesto vacío.

        Lanza:
            ErrorPuntuacion: si la puntuación sigue siendo inválida tras el
                reintento; su ``codigo`` es ``RESPUESTA_MODELO_INVALIDA`` y no
                se ha guardado nada.
            ErrorOllama: si el servicio de inferencia falla, no responde o se
                agota el tiempo de espera.
            ErrorPrompt: si el perfil no aporta una versión válida.
        """
        hash_texto = self.texto_hash(oferta)
        if not self.es_evaluable(oferta):
            return self._resultado_no_evaluable(perfil, oferta, hash_texto)

        prompt = construir_prompt(
            perfil, oferta, self._max_caracteres_texto
        )
        respuesta = self._pedir_respuesta(prompt, esperar=esperar)
        if respuesta is None:
            respuesta = self._pedir_respuesta(prompt, esperar=esperar)
        if respuesta is None:
            _LOG.warning(
                "El modelo devolvió una puntuación inválida tras un reintento; "
                "no se guarda el encaje."
            )
            raise ErrorPuntuacion(RESPUESTA_MODELO_INVALIDA)

        puntuacion, motivo = respuesta
        motivo = self._limpiar_motivo(motivo, oferta)
        _LOG.debug(
            "Encaje puntuado para la oferta %s/%s.",
            _texto(_campo(oferta, "comunidad")),
            _texto(_campo(oferta, "codigo")),
        )
        return ResultadoEncaje(
            evaluable=True,
            puntuacion=puntuacion,
            motivo=motivo,
            texto_hash=hash_texto,
        )

    def normalizar_motivo(self, motivo: str) -> str:
        """Recorta el motivo a las líneas y caracteres permitidos.

        Conserva las primeras líneas, trunca cada una al límite configurado y,
        si el resultado queda vacío, devuelve el texto de respaldo. Nunca
        devuelve ``None`` ni una cadena vacía (REQ-006, ALT-006).

        Args:
            motivo: Motivo devuelto por el modelo.

        Returns:
            El motivo normalizado, con líneas separadas por ``\\n``.
        """
        lineas = [
            linea.strip()[: self._max_caracteres_linea_motivo].rstrip()
            for linea in _texto(motivo).splitlines()
        ]
        while lineas and not lineas[-1]:
            lineas.pop()
        recortado = "\n".join(lineas[: self._max_lineas_motivo]).strip()
        return recortado or MOTIVO_RESPALDO

    # -- Internos -------------------------------------------------------------

    def _pedir_respuesta(
        self, prompt: str, *, esperar: bool
    ) -> tuple[int, str] | None:
        """Pide una respuesta al modelo y la valida, sin lanzar por formato."""
        if esperar:
            texto = self._cliente.generar(prompt)
        else:
            texto = self._cliente.generar(prompt, esperar=False)
        return _leer_respuesta(texto)

    def _limpiar_motivo(self, motivo: str, oferta: object) -> str:
        """Normaliza el motivo y evita reproducir datos de la oferta."""
        texto = self.normalizar_motivo(motivo)
        texto = _sustituir(
            texto,
            _texto(_campo(oferta, "texto_libre")),
            _ETIQUETA_TEXTO_OMITIDO,
        )
        texto = _sustituir(
            texto,
            _texto(_campo(oferta, "contacto")),
            _ETIQUETA_CONTACTO_OMITIDO,
        )
        # La sustitución puede alargar una línea: se vuelve a normalizar.
        return self.normalizar_motivo(texto)

    def _resultado_no_evaluable(
        self,
        perfil: object,
        oferta: object,
        texto_hash: str,
    ) -> ResultadoEncaje:
        """Devuelve el resultado no evaluable, conservando el histórico."""
        resultado = ResultadoEncaje(
            evaluable=False,
            puntuacion=None,
            motivo=MOTIVO_NO_EVALUABLE,
            texto_hash=texto_hash,
        )
        if self._repositorio is None:
            return resultado

        clave = _clave_cache(perfil, oferta, self._modelo)
        if clave is None:
            return resultado

        entrada = self._repositorio.leer_encaje(
            clave, texto_hash, tiene_texto=False
        )
        if entrada is not None:
            return ResultadoEncaje(
                evaluable=entrada.evaluable,
                puntuacion=entrada.puntuacion,
                motivo=entrada.motivo,
                texto_hash=entrada.texto_hash,
            )

        self._repositorio.guardar_encaje(clave, resultado)
        return resultado


# ---------------------------------------------------------------------------
# Utilidades de parsing y de datos
# ---------------------------------------------------------------------------

def _leer_respuesta(texto: object) -> tuple[int, str] | None:
    """Parsea la respuesta del modelo; ``None`` si la puntuación no es válida.

    Un JSON mal formado, una respuesta que no es un mapa, una puntuación
    ausente, fraccionada, ``NaN``, de tipo texto, booleana o fuera del rango
    0–10 se considera inválida (NFR-007, ALT-006).
    """
    if not isinstance(texto, str):
        return None
    try:
        datos = json.loads(texto)
    except (TypeError, ValueError):
        return None
    if not isinstance(datos, dict):
        return None

    puntuacion = datos.get("puntuacion")
    if isinstance(puntuacion, bool) or not isinstance(puntuacion, int):
        return None
    if not 0 <= puntuacion <= 10:
        return None

    motivo = datos.get("motivo")
    if not isinstance(motivo, str):
        motivo = ""
    return puntuacion, motivo


def _clave_cache(
    perfil: object,
    oferta: object,
    modelo_encaje: str,
) -> ClaveCache | None:
    """Compone la clave de caché o ``None`` si faltan datos para formarla."""
    version_perfil = _campo(perfil, "version_perfil")
    if (
        isinstance(version_perfil, bool)
        or not isinstance(version_perfil, int)
        or version_perfil < 1
    ):
        return None
    comunidad = _texto(_campo(oferta, "comunidad")).strip()
    codigo = _texto(_campo(oferta, "codigo")).strip()
    if not comunidad or not codigo:
        return None
    return ClaveCache(
        comunidad=comunidad,
        codigo=codigo,
        version_perfil=version_perfil,
        modelo_encaje=modelo_encaje,
        version_prompt=VERSION_PROMPT,
    )


def _sustituir(texto: str, valor: str, reemplazo: str) -> str:
    """Sustituye un dato de la oferta si es suficientemente identificable."""
    dato = _texto(valor).strip()
    if len(dato) < _LONGITUD_MINIMA_DATO or dato not in texto:
        return texto
    return texto.replace(dato, reemplazo)


def _campo(fuente: object, nombre: str, por_defecto: object = None) -> object:
    """Lee un campo de un mapa o de un objeto con atributos."""
    if isinstance(fuente, Mapping):
        return fuente.get(nombre, por_defecto)
    return getattr(fuente, nombre, por_defecto)


def _texto(valor: object) -> str:
    """Convierte un valor en texto; ``None`` se trata como texto vacío."""
    return "" if valor is None else str(valor)
