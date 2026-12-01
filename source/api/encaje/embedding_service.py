"""Servicio de generación de embeddings de ofertas.

Compone el texto a embeber con el orden y el formato del diseño, lo normaliza,
lo trunca al límite configurado y calcula su hash sobre el texto ya truncado.
Consulta el hash almacenado para omitir las ofertas sin cambios, pide los
vectores en lotes, comprueba que su dimensión es la del modelo configurado y los
persiste mediante el adaptador de escritura acotada, con el nombre del modelo y
el digest de ``/api/tags`` como versión (DEC-002, DEC-005, DEC-016, ALT-007).

El digest forma parte de la clave de ``embedding_texto_hash``
(``version_modelo``), así que se consulta una vez por ejecución con
``GET /api/tags``; ese intercambio de metadatos no pide ningún vector. Una
oferta cuyo hash ya está almacenado se omite sin volver a pedir su embedding.

Solo procesa ofertas con texto y nunca las que están sin ficha. No registra el
texto ni el vector en el log: solo cuentas y códigos de error de la oferta.
"""

from __future__ import annotations

import hashlib
import logging
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.connection import ErrorAlmacenamiento
from source.api.encaje.models import ERROR_ALMACENAMIENTO, FalloOferta
from source.api.encaje.ollama_client import ClienteOllama, ErrorOllama
from source.api.encaje.prompt_builder import truncar_texto
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import (
    AdaptadorEscrituraEmbedding,
    ErrorEscrituraEmbedding,
)

_LOG = logging.getLogger(__name__)

#: Dimensión que debe devolver el modelo de embeddings configurado (768).
DIMENSION_EMBEDDINGS = 768

#: Código de fallo: el vector no tiene la dimensión esperada.
MOTIVO_DIMENSION_INVALIDA = "DIMENSION_INVALIDA"
#: Código de fallo: el cliente devolvió un número de vectores distinto del lote.
MOTIVO_RESPUESTA_INVALIDA = "RESPUESTA_INVALIDA"


# ---------------------------------------------------------------------------
# Resumen de una ejecución
# ---------------------------------------------------------------------------

@dataclass
class ResumenEmbeddings:
    """Resumen de una pasada del servicio de embeddings.

    Alimenta el progreso de la tarea de fondo (TASK-014): cuántas ofertas se
    consideraron candidatas, cuántas se omitieron por hash, cuántas se
    embebieron con éxito y cuáles fallaron.

    Atributos:
        procesadas: Ofertas candidatas evaluadas, con texto y no ``sin_ficha``.
        exitos: Ofertas cuyo vector se ha escrito y cuyo hash se ha actualizado.
        fallos: Ofertas que no se han podido embeber.
        omitidas: Ofertas omitidas porque el hash almacenado ya coincidía.
        ofertas_fallidas: Detalle de cada fallo, sin texto ni vector.
    """

    procesadas: int = 0
    exitos: int = 0
    fallos: int = 0
    omitidas: int = 0
    ofertas_fallidas: list[FalloOferta] = field(default_factory=list)

    def registrar_fallo(self, comunidad: str, codigo: str, error: str) -> None:
        """Anota una oferta fallida y aumenta el contador de fallos.

        Args:
            comunidad: Comunidad de la oferta.
            codigo: Código de la oferta.
            error: Código estable del error, nunca el texto de la oferta.
        """
        self.fallos += 1
        self.ofertas_fallidas.append(
            FalloOferta(comunidad=comunidad, codigo=codigo, error=error)
        )


# ---------------------------------------------------------------------------
# Servicio
# ---------------------------------------------------------------------------

class ServicioEmbeddings:
    """Genera y persiste los embeddings de las ofertas que lo necesitan.

    Compone el texto a partir de la ocupación, el municipio, la provincia y el
    texto libre de la oferta, lo normaliza, lo trunca y calcula su hash. Antes
    de pedir vectores consulta el hash almacenado para la versión del modelo;
    solo pide a Ollama los que faltan y los envía en lotes de
    ``embeddings.lote``. Cada vector se valida (dimensión 768) y se escribe
    mediante el adaptador de escritura acotada, seguido del hash del texto.

    Args:
        config: Configuración del encaje; se usan el modelo de embeddings, el
            tamaño del lote y el límite de caracteres del prompt.
        cliente: Cliente de Ollama para el digest y los vectores.
        escritura: Adaptador del ``UPDATE`` acotado del embedding.
        repositorio: Repositorio de la caché para leer y guardar el hash del
            texto embebido por versión del modelo.
    """

    def __init__(
        self,
        config: ConfigEncaje,
        cliente: ClienteOllama,
        escritura: AdaptadorEscrituraEmbedding,
        repositorio: RepositorioEncaje,
    ) -> None:
        self._modelo = config.ollama.modelo_embeddings
        self._lote = max(1, int(config.embeddings.lote))
        self._max_caracteres_texto = int(
            config.prompt.max_caracteres_texto
        )
        self._cliente = cliente
        self._escritura = escritura
        self._repositorio = repositorio

    # -- Composición y hash ---------------------------------------------------

    def componer_texto(self, oferta: object) -> str:
        """Compone el texto a embeber con el orden y el formato del diseño.

        El formato es exactamente ``Ocupación: {ocupacion}. Municipio:
        {municipio}. Provincia: {provincia}. Texto: {texto_libre}``. Un campo
        ausente o nulo se compone como texto vacío.

        Args:
            oferta: Oferta con ``ocupacion``, ``municipio``, ``provincia`` y
                ``texto_libre``; se admite un objeto con atributos o un mapa.

        Returns:
            El texto compuesto, sin normalizar ni truncar.
        """
        return (
            f"Ocupación: {_texto(_campo(oferta, 'ocupacion'))}. "
            f"Municipio: {_texto(_campo(oferta, 'municipio'))}. "
            f"Provincia: {_texto(_campo(oferta, 'provincia'))}. "
            f"Texto: {_texto(_campo(oferta, 'texto_libre'))}"
        )

    def normalizar_texto(self, texto: str) -> str:
        """Elimina los caracteres de control y los espacios superfluos.

        Los caracteres de control se sustituyen por un espacio y las series de
        espacios, tabuladores y saltos de línea se reducen a un único espacio.
        Las tildes, eñes y el resto de caracteres no de control se conservan.

        Args:
            texto: Texto a normalizar.

        Returns:
            El texto recortado y con espacios simples entre palabras.
        """
        sin_control = "".join(
            " " if unicodedata.category(caracter) == "Cc" else caracter
            for caracter in _texto(texto)
        )
        return " ".join(sin_control.split())

    def preparar_texto(self, oferta: object) -> str:
        """Compone, normaliza y trunca el texto de una oferta.

        El truncado se hace por el final a ``prompt.max_caracteres_texto`` con
        la marca interna de ``prompt_builder``, que cuenta dentro del límite
        (ALT-007).

        Args:
            oferta: Oferta con sus campos de composición.

        Returns:
            El texto listo para enviarse al modelo y para calcular su hash.
        """
        return truncar_texto(
            self.normalizar_texto(self.componer_texto(oferta)),
            self._max_caracteres_texto,
        )

    def hash_texto(self, texto: str) -> str:
        """Calcula un hash estable del texto ya truncado.

        El truncado forma parte de la clave de invalidación: dos textos que
        solo difieren a partir del límite producen el mismo hash (ALT-007).

        Args:
            texto: Texto a resumir; se trunca antes de calcular el hash.

        Returns:
            El hash SHA-256 en hexadecimal.
        """
        recortado = truncar_texto(
            _texto(texto), self._max_caracteres_texto
        )
        return hashlib.sha256(recortado.encode("utf-8")).hexdigest()

    # -- Procesamiento --------------------------------------------------------

    def procesar(self, ofertas: Iterable[object]) -> ResumenEmbeddings:
        """Genera y persiste los embeddings que falten de un conjunto de ofertas.

        Filtra las ofertas sin texto y las que están en ``sin_ficha``. Para las
        candidatas consulta el hash almacenado con el digest del modelo; las
        que ya coinciden se omiten y las demás se agrupan en lotes de
        ``embeddings.lote`` para una única petición a Ollama. Un vector con
        dimensión distinta de 768 se marca como fallido y no se escribe. Un
        fallo de Ollama, de escritura o del hash se anota como fallo de la
        oferta y la tarea podrá reintentarla en el siguiente ciclo.

        Args:
            ofertas: Ofertas a considerar, normalmente las que devuelve el
                adaptador de lectura.

        Returns:
            El resumen con las procesadas, los éxitos, las omitidas y los
            fallos de la pasada.
        """
        resumen = ResumenEmbeddings()
        candidatas = [oferta for oferta in ofertas if _es_candidata(oferta)]
        resumen.procesadas = len(candidatas)
        if not candidatas:
            return resumen

        modelo = self._modelo
        try:
            digest = self._cliente.obtener_digest(modelo)
        except ErrorOllama as error:
            for oferta in candidatas:
                _registrar_fallo(resumen, oferta, error.motivo)
            _LOG.warning(
                "No se pudo obtener el digest del modelo de embeddings (%s).",
                error.motivo,
            )
            return resumen

        pendientes: list[tuple[object, str, str]] = []
        for oferta in candidatas:
            texto = self.preparar_texto(oferta)
            hash_texto = self.hash_texto(texto)
            comunidad = _texto(_campo(oferta, "comunidad"))
            codigo = _texto(_campo(oferta, "codigo"))
            try:
                almacenado = self._repositorio.leer_hash_embedding(
                    comunidad, codigo, modelo, digest
                )
            except ErrorAlmacenamiento:
                _registrar_fallo(resumen, oferta, ERROR_ALMACENAMIENTO)
                continue
            if almacenado == hash_texto:
                resumen.omitidas += 1
                continue
            pendientes.append((oferta, texto, hash_texto))

        for inicio in range(0, len(pendientes), self._lote):
            self._procesar_lote(
                pendientes[inicio : inicio + self._lote],
                modelo,
                digest,
                resumen,
            )

        _LOG.info(
            "Embeddings: %d candidatas, %d exitos, %d fallos, %d omitidas.",
            resumen.procesadas,
            resumen.exitos,
            resumen.fallos,
            resumen.omitidas,
        )
        return resumen

    def _procesar_lote(
        self,
        lote: Sequence[tuple[object, str, str]],
        modelo: str,
        digest: str,
        resumen: ResumenEmbeddings,
    ) -> None:
        """Pide y persiste un lote de textos, anotando sus fallos."""
        textos = [texto for _, texto, _ in lote]
        try:
            vectores = self._cliente.embeber(textos)
        except ErrorOllama as error:
            for oferta, _, _ in lote:
                _registrar_fallo(resumen, oferta, error.motivo)
            _LOG.warning(
                "Fallo al pedir embeddings (%s); se reintentará en el "
                "siguiente ciclo.",
                error.motivo,
            )
            return

        if len(vectores) != len(lote):
            for oferta, _, _ in lote:
                _registrar_fallo(resumen, oferta, MOTIVO_RESPUESTA_INVALIDA)
            return

        for (oferta, _, hash_texto), vector in zip(lote, vectores):
            if len(vector) != DIMENSION_EMBEDDINGS:
                _registrar_fallo(resumen, oferta, MOTIVO_DIMENSION_INVALIDA)
                continue

            comunidad = _texto(_campo(oferta, "comunidad"))
            codigo = _texto(_campo(oferta, "codigo"))
            try:
                self._escritura.escribir_embedding(
                    comunidad=comunidad,
                    codigo=codigo,
                    vector=vector,
                    modelo=modelo,
                    digest=digest,
                    dimension=DIMENSION_EMBEDDINGS,
                )
                self._repositorio.guardar_hash_embedding(
                    comunidad, codigo, modelo, digest, hash_texto
                )
            except (ErrorEscrituraEmbedding, ErrorAlmacenamiento) as error:
                _registrar_fallo(resumen, oferta, error.motivo)
                continue

            resumen.exitos += 1


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _campo(fuente: object, nombre: str, por_defecto: object = None) -> object:
    """Lee un campo de un mapa o de un objeto con atributos."""
    if isinstance(fuente, Mapping):
        return fuente.get(nombre, por_defecto)
    return getattr(fuente, nombre, por_defecto)


def _texto(valor: object) -> str:
    """Convierte un valor en texto; ``None`` se compone como texto vacío."""
    return "" if valor is None else str(valor)


def _es_candidata(oferta: object) -> bool:
    """Indica si la oferta se puede embeber: tiene texto y no es ``sin_ficha``."""
    if _texto(_campo(oferta, "estado")).strip().lower() == "sin_ficha":
        return False
    return bool(_texto(_campo(oferta, "texto_libre")).strip())


def _registrar_fallo(
    resumen: ResumenEmbeddings, oferta: object, error: str
) -> None:
    """Anota un fallo de una oferta sin volcar su texto ni su vector."""
    resumen.registrar_fallo(
        comunidad=_texto(_campo(oferta, "comunidad")),
        codigo=_texto(_campo(oferta, "codigo")),
        error=str(error),
    )
