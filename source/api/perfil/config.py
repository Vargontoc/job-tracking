"""Carga de la configuración del perfil de búsqueda.

Lee ``config/perfil.yaml`` y expone la ruta del fichero SQLite propio del
perfil, el tiempo de espera de escritura y los límites de validación. Un
fichero ausente usa los valores por defecto del diseño; un YAML malformado,
una raíz que no es un mapa o un campo con tipo incorrecto produce un error
controlado que identifica el campo.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_CONFIG_PATH = Path("config/perfil.yaml")


@dataclass
class ConfigPerfil:
    """Configuración del perfil de búsqueda único y versionado.

    Atributos:
        ruta_bd: Ruta al fichero SQLite propio del perfil, relativa a la raíz
            del proyecto y distinta de la del SQLite de api-persistencia
            (DEC-001).
        busy_timeout_ms: Espera de escritura de cada conexión, en milisegundos
            (DEC-009).
        longitud_maxima_elemento: Longitud máxima de cada entrada de lista.
        maximo_elementos_por_lista: Número máximo de elementos por lista.
        longitud_maxima_criterios: Longitud máxima del texto de ``criterios``.
        tamano_maximo_payload_bytes: Tamaño máximo del payload en bytes.
    """

    ruta_bd: str = "data/job_emcan_perfil.db"
    busy_timeout_ms: int = 5000
    longitud_maxima_elemento: int = 200
    maximo_elementos_por_lista: int = 100
    longitud_maxima_criterios: int = 5000
    tamano_maximo_payload_bytes: int = 1048576


class ErrorConfiguracion(Exception):
    """Indica que la configuración del perfil no es válida."""


def cargar_configuracion(
    ruta: str | Path | None = None,
) -> ConfigPerfil:
    """Lee el fichero YAML de configuración del perfil.

    Si el fichero no existe, devuelve una ConfigPerfil con valores por defecto.
    Si el fichero existe pero el YAML es malformado o está vacío, lanza
    ErrorConfiguracion. Los submapas ausentes usan sus valores por defecto y los
    campos ausentes toman su valor por defecto.

    Lanza:
        ErrorConfiguracion: si el fichero no se puede leer, el YAML es
            malformado o está vacío, la raíz no es un mapa, un submapa no es un
            mapa, un campo tiene un tipo incorrecto o un límite no es válido.
    """
    if ruta is None:
        ruta = DEFAULT_CONFIG_PATH
    try:
        with Path(ruta).open(encoding="utf-8") as fichero:
            contenido = yaml.safe_load(fichero)
    except FileNotFoundError:
        return ConfigPerfil()
    except yaml.YAMLError as error:
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: YAML malformado en {ruta}."
        ) from error
    except OSError as error:
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: no se puede leer {ruta}."
        ) from error

    if contenido is None:
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: el fichero {ruta} está vacío."
        )
    if not isinstance(contenido, dict):
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: se esperaba un mapa YAML en {ruta}."
        )

    submapa_perfil = _obtener_submapa(contenido, "perfil", ruta)
    submapa_validacion = _obtener_submapa(contenido, "validacion", ruta)

    ruta_bd = _obtener_texto(
        submapa_perfil, "ruta_bd", "data/job_emcan_perfil.db", ruta
    )
    busy_timeout_ms = _obtener_entero(
        submapa_perfil, "busy_timeout_ms", 5000, ruta, minimo=0
    )
    longitud_maxima_elemento = _obtener_entero(
        submapa_validacion, "longitud_maxima_elemento", 200, ruta, minimo=1
    )
    maximo_elementos_por_lista = _obtener_entero(
        submapa_validacion, "maximo_elementos_por_lista", 100, ruta, minimo=1
    )
    longitud_maxima_criterios = _obtener_entero(
        submapa_validacion, "longitud_maxima_criterios", 5000, ruta, minimo=1
    )
    tamano_maximo_payload_bytes = _obtener_entero(
        submapa_validacion, "tamano_maximo_payload_bytes", 1048576, ruta, minimo=1
    )

    return ConfigPerfil(
        ruta_bd=ruta_bd,
        busy_timeout_ms=busy_timeout_ms,
        longitud_maxima_elemento=longitud_maxima_elemento,
        maximo_elementos_por_lista=maximo_elementos_por_lista,
        longitud_maxima_criterios=longitud_maxima_criterios,
        tamano_maximo_payload_bytes=tamano_maximo_payload_bytes,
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
            f"Error de configuración del perfil: '{clave}' debe ser un mapa "
            f"en {ruta_config}."
        )
    return valor


def _obtener_texto(
    submapa: dict, clave: str, por_defecto: str, ruta_config: str | Path
) -> str:
    """Obtiene un valor de texto; un tipo incorrecto se rechaza."""
    if clave not in submapa:
        return por_defecto
    valor = submapa[clave]
    if not isinstance(valor, str):
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: '{clave}' debe ser una cadena "
            f"de texto, recibido {valor!r} en {ruta_config}."
        )
    return valor


def _obtener_entero(
    submapa: dict,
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
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: '{clave}' debe ser un entero, "
            f"recibido {valor!r} en {ruta_config}."
        )
    if valor < minimo:
        raise ErrorConfiguracion(
            f"Error de configuración del perfil: '{clave}' debe ser >= {minimo}, "
            f"recibido {valor} en {ruta_config}."
        )
    return valor
