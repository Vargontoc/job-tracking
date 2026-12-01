"""Carga de la configuración del encaje.

Lee ``config/encaje.yaml`` y expone la URL y los modelos del servicio local de
inferencia, los timeouts, los reintentos, la concurrencia, el lote de
embeddings, la ruta de la caché propia, el ``busy_timeout``, la cadencia de
sondeo, los días de reciente y los límites del motivo.

Un fichero ausente usa los valores por defecto del diseño; un YAML malformado o
un campo con tipo incorrecto produce un error controlado que identifica el
campo. La configuración no incluye ningún corte de aviso: el 7/10 pertenece a
la feature de digest.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path("config/encaje.yaml")

# Fichero SQLite de las ofertas. La caché del encaje vive en otro fichero
# (DEC-001): su ruta nunca puede apuntar a este.
RUTA_BD_OFERTAS = "data/job_emcan.db"


@dataclass
class ConfigOllama:
    """Configuración del servicio local de inferencia.

    Atributos:
        url_base: URL base de Ollama.
        modelo_encaje: Modelo que puntúa el encaje.
        modelo_embeddings: Modelo que genera los vectores.
        timeout_conexion_segundos: Espera máxima al abrir la conexión.
        timeout_inferencia_segundos: Espera máxima de la inferencia.
        reintentos: Reintentos ante fallos transitorios (admite cero).
        concurrencia: Llamadas simultáneas permitidas (al menos una).
    """

    url_base: str = "http://localhost:11434"
    modelo_encaje: str = "llama3.1:8b"
    modelo_embeddings: str = "nomic-embed-text"
    timeout_conexion_segundos: int = 30
    timeout_inferencia_segundos: int = 120
    reintentos: int = 2
    concurrencia: int = 1


@dataclass
class ConfigEmbeddings:
    """Configuración de la generación de embeddings.

    Atributos:
        lote: Ofertas por petición de embeddings (al menos una).
    """

    lote: int = 8


@dataclass
class ConfigCache:
    """Configuración de la caché propia del encaje.

    Atributos:
        ruta_bd: Fichero SQLite propio, relativa a la raíz del proyecto y
            distinta del fichero de las ofertas (DEC-001).
        busy_timeout_ms: Espera de escritura de cada conexión, en milisegundos
            (admite cero).
    """

    ruta_bd: str = "data/job_emcan_encaje.db"
    busy_timeout_ms: int = 5000


@dataclass
class ConfigSondeo:
    """Configuración del sondeo periódico de las tareas de fondo.

    Atributos:
        cadencia_segundos: Intervalo entre sondeos (al menos un segundo).
    """

    cadencia_segundos: int = 60


@dataclass
class ConfigRecalc:
    """Configuración del recálculo de encajes.

    Atributos:
        dias_reciente: Días que una oferta cerrada se considera reciente
            (admite cero).
    """

    dias_reciente: int = 7


@dataclass
class ConfigPrompt:
    """Configuración de los límites del prompt y del motivo.

    Atributos:
        max_caracteres_texto: Longitud máxima del texto de oferta del prompt.
        max_lineas_motivo: Líneas máximas del motivo.
        max_caracteres_linea_motivo: Caracteres máximos por línea del motivo.
    """

    max_caracteres_texto: int = 2000
    max_lineas_motivo: int = 2
    max_caracteres_linea_motivo: int = 200


@dataclass
class ConfigEncaje:
    """Configuración completa del encaje de ofertas contra el perfil activo.

    Atributos:
        ollama: URL, modelos, timeouts, reintentos y concurrencia.
        embeddings: Tamaño del lote de embeddings.
        cache: Ruta y ``busy_timeout`` de la caché propia.
        sondeo: Cadencia de sondeo de las tareas de fondo.
        recalc: Días que una oferta cerrada se considera reciente.
        prompt: Límites del texto del prompt y del motivo.
    """

    ollama: ConfigOllama = field(default_factory=ConfigOllama)
    embeddings: ConfigEmbeddings = field(default_factory=ConfigEmbeddings)
    cache: ConfigCache = field(default_factory=ConfigCache)
    sondeo: ConfigSondeo = field(default_factory=ConfigSondeo)
    recalc: ConfigRecalc = field(default_factory=ConfigRecalc)
    prompt: ConfigPrompt = field(default_factory=ConfigPrompt)


class ErrorConfiguracion(Exception):
    """Indica que la configuración del encaje no es válida."""


def cargar_configuracion(
    ruta: str | Path | None = None,
) -> ConfigEncaje:
    """Lee el fichero YAML de configuración del encaje.

    Si el fichero no existe, devuelve una ConfigEncaje con los valores por
    defecto del diseño. Si existe pero el YAML es malformado o está vacío,
    lanza ErrorConfiguracion. Los submapas y los campos ausentes usan sus
    valores por defecto.

    Lanza:
        ErrorConfiguracion: si el fichero no se puede leer, el YAML es
            malformado o está vacío, la raíz no es un mapa, un submapa no es
            un mapa, un campo tiene un tipo incorrecto o un entero no es
            válido.
    """
    if ruta is None:
        ruta = DEFAULT_CONFIG_PATH
    try:
        with Path(ruta).open(encoding="utf-8") as fichero:
            contenido = yaml.safe_load(fichero)
    except FileNotFoundError:
        return ConfigEncaje()
    except yaml.YAMLError as error:
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: YAML malformado en {ruta}."
        ) from error
    except OSError as error:
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: no se puede leer {ruta}."
        ) from error

    if contenido is None:
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: el fichero {ruta} está vacío."
        )
    if not isinstance(contenido, dict):
        raise ErrorConfiguracion(
            "Error de configuración del encaje: se esperaba un mapa YAML "
            f"en {ruta}."
        )

    por_defecto = ConfigEncaje()

    submapa_ollama = _obtener_submapa(contenido, "ollama", ruta)
    submapa_embeddings = _obtener_submapa(contenido, "embeddings", ruta)
    submapa_cache = _obtener_submapa(contenido, "cache", ruta)
    submapa_sondeo = _obtener_submapa(contenido, "sondeo", ruta)
    submapa_recalc = _obtener_submapa(contenido, "recalc", ruta)
    submapa_prompt = _obtener_submapa(contenido, "prompt", ruta)

    defecto = por_defecto.ollama
    ollama = ConfigOllama(
        url_base=_obtener_texto(
            submapa_ollama, "ollama", "url_base", defecto.url_base, ruta
        ),
        modelo_encaje=_obtener_texto(
            submapa_ollama, "ollama", "modelo_encaje", defecto.modelo_encaje, ruta
        ),
        modelo_embeddings=_obtener_texto(
            submapa_ollama,
            "ollama",
            "modelo_embeddings",
            defecto.modelo_embeddings,
            ruta,
        ),
        timeout_conexion_segundos=_obtener_entero(
            submapa_ollama,
            "ollama",
            "timeout_conexion_segundos",
            defecto.timeout_conexion_segundos,
            ruta,
            minimo=1,
        ),
        timeout_inferencia_segundos=_obtener_entero(
            submapa_ollama,
            "ollama",
            "timeout_inferencia_segundos",
            defecto.timeout_inferencia_segundos,
            ruta,
            minimo=1,
        ),
        reintentos=_obtener_entero(
            submapa_ollama, "ollama", "reintentos", defecto.reintentos, ruta, minimo=0
        ),
        concurrencia=_obtener_entero(
            submapa_ollama,
            "ollama",
            "concurrencia",
            defecto.concurrencia,
            ruta,
            minimo=1,
        ),
    )

    defecto = por_defecto.embeddings
    embeddings = ConfigEmbeddings(
        lote=_obtener_entero(
            submapa_embeddings, "embeddings", "lote", defecto.lote, ruta, minimo=1
        )
    )

    defecto = por_defecto.cache
    ruta_bd = _obtener_texto(
        submapa_cache, "cache", "ruta_bd", defecto.ruta_bd, ruta
    )
    _validar_ruta_cache(ruta_bd, ruta)
    cache = ConfigCache(
        ruta_bd=ruta_bd,
        busy_timeout_ms=_obtener_entero(
            submapa_cache,
            "cache",
            "busy_timeout_ms",
            defecto.busy_timeout_ms,
            ruta,
            minimo=0,
        ),
    )

    defecto = por_defecto.sondeo
    sondeo = ConfigSondeo(
        cadencia_segundos=_obtener_entero(
            submapa_sondeo,
            "sondeo",
            "cadencia_segundos",
            defecto.cadencia_segundos,
            ruta,
            minimo=1,
        )
    )

    defecto = por_defecto.recalc
    recalc = ConfigRecalc(
        dias_reciente=_obtener_entero(
            submapa_recalc,
            "recalc",
            "dias_reciente",
            defecto.dias_reciente,
            ruta,
            minimo=0,
        )
    )

    defecto = por_defecto.prompt
    prompt = ConfigPrompt(
        max_caracteres_texto=_obtener_entero(
            submapa_prompt,
            "prompt",
            "max_caracteres_texto",
            defecto.max_caracteres_texto,
            ruta,
            minimo=1,
        ),
        max_lineas_motivo=_obtener_entero(
            submapa_prompt,
            "prompt",
            "max_lineas_motivo",
            defecto.max_lineas_motivo,
            ruta,
            minimo=1,
        ),
        max_caracteres_linea_motivo=_obtener_entero(
            submapa_prompt,
            "prompt",
            "max_caracteres_linea_motivo",
            defecto.max_caracteres_linea_motivo,
            ruta,
            minimo=1,
        ),
    )

    return ConfigEncaje(
        ollama=ollama,
        embeddings=embeddings,
        cache=cache,
        sondeo=sondeo,
        recalc=recalc,
        prompt=prompt,
    )


def _obtener_submapa(
    contenido: dict, clave: str, ruta_config: str | Path
) -> dict:
    """Obtiene un submapa del contenido; un valor que no es mapa se rechaza."""
    if clave not in contenido:
        return {}
    valor = contenido[clave]
    if valor is None:
        return {}
    if not isinstance(valor, dict):
        raise ErrorConfiguracion(
            "Error de configuración del encaje: el submapa "
            f"'{clave}' debe ser un mapa en {ruta_config}."
        )
    return valor


def _obtener_texto(
    submapa: dict,
    grupo: str,
    clave: str,
    por_defecto: str,
    ruta_config: str | Path,
) -> str:
    """Obtiene un texto recortado y no vacío; un tipo incorrecto se rechaza."""
    if clave not in submapa:
        return por_defecto
    valor = submapa[clave]
    campo = f"{grupo}.{clave}"
    if not isinstance(valor, str):
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: '{campo}' debe ser una cadena "
            f"de texto, recibido {valor!r} en {ruta_config}."
        )
    texto = valor.strip()
    if not texto:
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: '{campo}' no puede quedar "
            f"vacío en {ruta_config}."
        )
    return texto


def _obtener_entero(
    submapa: dict,
    grupo: str,
    clave: str,
    por_defecto: int,
    ruta_config: str | Path,
    *,
    minimo: int,
) -> int:
    """Obtiene un entero mayor o igual que ``minimo``; si no, se rechaza."""
    if clave not in submapa:
        return por_defecto
    valor = submapa[clave]
    campo = f"{grupo}.{clave}"
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: '{campo}' debe ser un entero, "
            f"recibido {valor!r} en {ruta_config}."
        )
    if valor < minimo:
        raise ErrorConfiguracion(
            f"Error de configuración del encaje: '{campo}' debe ser >= {minimo}, "
            f"recibido {valor} en {ruta_config}."
        )
    return valor


def _es_ruta_absoluta(ruta_bd: str) -> bool:
    """Detecta una ruta absoluta de cualquier plataforma."""
    return (
        Path(ruta_bd).is_absolute()
        or ruta_bd.startswith(("/", "\\"))
        or (len(ruta_bd) > 1 and ruta_bd[1] == ":")
    )


def _validar_ruta_cache(ruta_bd: str, ruta_config: str | Path) -> None:
    """Comprueba que la caché es relativa a la raíz y distinta de las ofertas."""
    if _es_ruta_absoluta(ruta_bd):
        raise ErrorConfiguracion(
            "Error de configuración del encaje: 'cache.ruta_bd' debe ser "
            f"relativa a la raíz del proyecto, recibido {ruta_bd!r} "
            f"en {ruta_config}."
        )
    normalizada = posixpath.normpath(ruta_bd.replace("\\", "/"))
    if normalizada == RUTA_BD_OFERTAS:
        raise ErrorConfiguracion(
            "Error de configuración del encaje: 'cache.ruta_bd' debe ser "
            f"distinta del fichero de las ofertas ({RUTA_BD_OFERTAS}), "
            f"recibido {ruta_bd!r} en {ruta_config}."
        )
