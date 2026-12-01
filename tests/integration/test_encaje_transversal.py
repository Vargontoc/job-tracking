"""Verificación transversal del encaje (TASK-023).

Comprueba, con la aplicación real montada sobre ``TestClient`` y un entorno
temporal en ``tmp_path``, las garantías transversales de ``api-encaje``:

- **Aislamiento**: la feature crea un único SQLite nuevo (su caché propia) y en
  ``data/job_emcan.db`` solo modifica las cinco columnas del embedding; conserva
  el número de filas, los centinelas de las columnas ajenas, el esquema y la
  ``schema_version`` de ``api-persistencia`` y no altera el código de las
  features previas.
- **Referencias a Ollama**: replicando el criterio del test de contrato
  (``tests/contract/test_modelfile.py``, TASK-022) se comprueba de forma estática
  que no queda ninguna referencia a ``ollama``, ``api/generate`` o ``api/chat``
  fuera de ``source/api/encaje/`` salvo el punto de integración de ``main.py``,
  y que ``pyproject.toml`` no declara un cliente de Ollama.
- **Privacidad**: los logs de una puntuación no contienen ``texto_libre``,
  ``contacto`` ni el motivo, y el motivo devuelto no reproduce nombres,
  teléfonos, correos ni direcciones de la oferta.
- **Codificación**: tildes, eñes y Unicode válidos se conservan íntegros en la
  caché y en la respuesta.
- **Integridad**: la clave de cinco campos permite que convivan entradas con
  distinto ``version_perfil``, ``modelo_encaje`` o ``version_prompt``; una
  entrada evaluable sobrevive a la purga del texto sin sobrescribirse; el
  digest del modelo se guarda como ``embedding_model_version`` y como
  ``version_modelo``; dos instancias sobre la misma caché no la corrompen.
- **Rendimiento y límites**: 100 ofertas se recalculan en menos de 10 minutos,
  un encaje cacheado responde en menos de 200 ms, un texto superior al límite
  se trunca sin error en el embedding y en el prompt, y un fallo de escritura
  simulado no deja ni la caché ni el fichero de ofertas a medias.

No hay red real ni escrituras en ``data/``: el directorio de trabajo y todas
las rutas de configuración apuntan a ``tmp_path``, y las dos tareas de fondo del
encaje se ejecutan a demanda con su ciclo real.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from source.api.buscador.scheduler import Scheduler
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.connection import ErrorAlmacenamiento
from source.api.encaje.embedding_service import (
    DIMENSION_EMBEDDINGS,
    ServicioEmbeddings,
)
from source.api.encaje.embeddings_task import TareaEmbeddings
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import ClaveCache, ResultadoEncaje
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.perfil_client import ClientePerfil
from source.api.encaje.prompt_builder import MARCA_TRUNCADO
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.recalc_task import TareaRecalcEncajes
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import (
    AdaptadorEscrituraEmbedding,
    ErrorEscrituraEmbedding,
)
from source.api.historico.task import TareaHistorico
from source.api.integridad.task import AccionArranque, TareaIntegridad
from source.api.persistencia.connection import (
    abrir_conexion as abrir_conexion_ofertas,
)
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.migrations import migrar as migrar_ofertas
from source.api.persistencia.purge import TareaPurga

#: Raíz del repositorio, independiente del directorio de trabajo del test.
BASE_PROYECTO = Path(__file__).resolve().parents[2]

#: Código de la API y subpaquete del encaje, para las comprobaciones estáticas.
CODIGO_API = BASE_PROYECTO / "source" / "api"
CARPETA_ENCAJE = CODIGO_API / "encaje"

#: SQLite real de api-persistencia: la prueba no debe tocarlo (SUP-002).
RUTA_BD_REAL = BASE_PROYECTO / "data" / "job_emcan.db"

#: Directorio real de PDFs: la prueba no debe escribir en él.
DIR_PDFS_REAL = BASE_PROYECTO / "data" / "pdfs"

#: Versión de esquema que aplica el migrador de la caché del encaje.
VERSION_ESPERADA = 1

COMUNIDAD = "Cantabria"
MODELO_ENCAJE = "llama3.1:8b"
MODELO_EMBEDDINGS = "nomic-embed-text"
DIGEST = "sha256:modelo-embeddings-v1"
DIM = DIMENSION_EMBEDDINGS

#: Límite de NFR-001 y de NFR-002, en segundos.
LIMITE_ENCAJE_CACHEADO_SEGUNDOS = 0.2
LIMITE_RECALCULO_SEGUNDOS = 600.0

#: Número de ofertas del escenario de rendimiento (NFR-002).
OFERTAS_RENDIMIENTO = 100

#: Prefijos centinela para comprobar que no se filtran a los logs (NFR-005).
TEXTO_SENTINELA = "SECRETO-TEXTO"
CONTACTO_SENTINELA = "SECRETO-CONTACTO"

#: Datos personales de la oferta que el motivo no debe reproducir (REQ-015).
NOMBRE = "Ana Pérez"
TELEFONO = "600 123 123"
CORREO = "ana.perez@example.com"
DIRECCION = "Calle Mayor 1, Santander"
TEXTO_CON_DATOS = (
    f"Nombre: {NOMBRE}. Teléfono: {TELEFONO}. Correo: {CORREO}. "
    f"Dirección: {DIRECCION}."
)
CONTACTO_CON_DATOS = (
    f"{NOMBRE} | {TELEFONO} | {CORREO} | {DIRECCION}"
)

#: Motivo por defecto del modelo simulado.
MOTIVO_MODELO = "Coincide con el sector y la ubicación."
RESPUESTA_SIETE = json.dumps(
    {"puntuacion": 7, "motivo": MOTIVO_MODELO}, ensure_ascii=False
)

#: Contenido del perfil activo simulado.
PERFIL_CONTENIDO = {
    "sectores": ["Logística", "Mantenimiento"],
    "municipios": ["Torrelavega"],
    "provincias": ["Cantabria"],
    "contrato": ["Indefinido"],
    "jornada": ["Completa"],
    "palabras_clave": ["carretilla", "mantenimiento"],
    "criterios": "Busco un puesto estable cerca de casa.",
}

_HOST_OLLAMA = "ollama.prueba"
_HOST_PERFIL = "perfil.prueba"

_COLUMNAS_EMBEDDING = (
    "embedding",
    "embedding_model_name",
    "embedding_model_version",
    "embedding_dim",
    "fecha_ultima_actualizacion",
)

_COLUMNAS_OFERTA = (
    "comunidad",
    "provincia",
    "codigo",
    "ocupacion",
    "municipio",
    "sector",
    "nivel",
    "contrato",
    "fecha_inicio_difusion",
    "fecha_fin_difusion",
    "estado",
    "texto_libre",
    "contacto",
    "interesada",
    "fecha_alta",
    "fecha_cierre",
    "fecha_ultima_actualizacion",
)

_COLUMNAS_ANTES_EMBEDDING = _COLUMNAS_OFERTA[:13]
_COLUMNAS_DESPUES_EMBEDDING = _COLUMNAS_OFERTA[13:]

_SQL_INSERTAR_OFERTA = (
    "INSERT INTO ofertas ("
    + ", ".join(_COLUMNAS_ANTES_EMBEDDING)
    + ", embedding, embedding_model_name, embedding_model_version, "
    "embedding_dim, "
    + ", ".join(_COLUMNAS_DESPUES_EMBEDDING)
    + ") VALUES ("
    + ", ".join("?" for _ in _COLUMNAS_ANTES_EMBEDDING)
    + ", NULL, NULL, NULL, NULL, "
    + ", ".join("?" for _ in _COLUMNAS_DESPUES_EMBEDDING)
    + ");"
)

#: Paquetes y ficheros de las features previas que la feature no modifica
#: (SUP-001, SUP-C-002).
_DIRECTORIOS_PROTEGIDOS = (
    "source/api/buscador",
    "source/api/persistencia",
    "source/api/historico",
    "source/api/integridad",
    "source/api/listado",
    "source/api/perfil",
)
_FICHEROS_PROTEGIDOS = ("source/api/parser.py",)

#: Criterio estático del test de contrato (TASK-022): el único fichero fuera de
#: ``source/api/encaje/`` que puede nombrar al cliente de Ollama es ``main.py``,
#: y solo a través de su módulo, su clase, su variable y el mensaje de log con
#: el que lo cierra. No se debilita: cualquier otra aparición de ``ollama``,
#: ``api/generate`` o ``api/chat`` hace fallar la comprobación.
FICHEROS_COM_REFERENCIA_AL_CLIENTE = ("source/api/main.py",)
REFERENCIA_AL_CLIENTE_OLLAMA = re.compile(
    r"source\.api\.encaje\.ollama_client|cliente_?ollama|cliente de ollama"
)

#: Funciones originales de los ciclos, capturadas antes de sustituirlas por
#: dobles: se ejecutan a demanda dentro del bucle de eventos de la aplicación.
_CICLO_EMBEDDINGS = TareaEmbeddings.ejecutar_ciclo
_CICLO_RECALC = TareaRecalcEncajes.ejecutar_ciclo


# ---------------------------------------------------------------------------
# Servidores simulados
# ---------------------------------------------------------------------------


@dataclass
class EstadoOllama:
    """Estado del Ollama simulado, mutable desde cada prueba."""

    digest: str = DIGEST
    modelo_disponible: bool = True
    caido: bool = False
    respuesta: str = RESPUESTA_SIETE
    respuestas: list[str] = field(default_factory=list)
    llamadas_tags: int = 0
    llamadas_embed: int = 0
    llamadas_generar: int = 0
    prompts: list[str] = field(default_factory=list)
    textos_embed: list[str] = field(default_factory=list)
    candado: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class EstadoPerfil:
    """Estado del ``GET /perfil/activo`` simulado."""

    version: int = 3
    llamadas: int = 0
    candado: threading.Lock = field(default_factory=threading.Lock)


def _vector(indice: int) -> list[float]:
    """Vector determinista de la dimensión del modelo de embeddings."""
    return [round(0.01 + indice * 0.001, 6)] * DIM


def _atender_ollama(
    estado: EstadoOllama, peticion: httpx.Request
) -> httpx.Response:
    """Atiende las tres rutas del servicio de inferencia simulado."""
    if estado.caido:
        raise httpx.ConnectError("Ollama simulado caído", request=peticion)

    ruta = peticion.url.path
    if ruta == "/api/tags":
        with estado.candado:
            estado.llamadas_tags += 1
            disponible = estado.modelo_disponible
            digest = estado.digest
        modelos = (
            [
                {
                    "name": MODELO_EMBEDDINGS,
                    "model": MODELO_EMBEDDINGS,
                    "digest": digest,
                }
            ]
            if disponible
            else []
        )
        return httpx.Response(200, json={"models": modelos})

    if ruta == "/api/embed":
        cuerpo = json.loads(peticion.content or b"{}")
        textos = list(cuerpo.get("input") or [])
        with estado.candado:
            estado.llamadas_embed += 1
            estado.textos_embed.extend(textos)
        vectores = [_vector(indice) for indice in range(len(textos))]
        return httpx.Response(200, json={"embeddings": vectores})

    if ruta == "/api/generate":
        cuerpo = json.loads(peticion.content or b"{}")
        with estado.candado:
            estado.llamadas_generar += 1
            estado.prompts.append(str(cuerpo.get("prompt", "")))
            texto = (
                estado.respuestas.pop(0)
                if estado.respuestas
                else estado.respuesta
            )
        return httpx.Response(200, json={"response": texto})

    return httpx.Response(404)


def _atender_perfil(
    estado: EstadoPerfil, peticion: httpx.Request
) -> httpx.Response:
    """Atiende el ``GET /perfil/activo`` simulado."""
    if peticion.url.path != "/perfil/activo":
        return httpx.Response(404)
    with estado.candado:
        estado.llamadas += 1
        version = estado.version
    if version < 1:
        return httpx.Response(200, json={"version_activa": 0, "perfil": None})
    return httpx.Response(
        200,
        json={"version_activa": version, "perfil": dict(PERFIL_CONTENIDO)},
    )


def _manejador(estado_ollama: EstadoOllama, estado_perfil: EstadoPerfil):
    """Devuelve el manejador de ``httpx.MockTransport`` compartido."""

    def manejar(peticion: httpx.Request) -> httpx.Response:
        host = peticion.url.host
        if host == _HOST_OLLAMA:
            return _atender_ollama(estado_ollama, peticion)
        if host == _HOST_PERFIL:
            return _atender_perfil(estado_perfil, peticion)
        raise AssertionError(f"Petición HTTP no esperada: {peticion.url}")

    return manejar


def _fabrica_ollama(transporte: httpx.BaseTransport):
    """Devuelve la factoría que sustituye a ``ClienteOllama`` en ``main``."""

    def fabricar(config):
        return ClienteOllama(
            config, cliente=httpx.Client(transport=transporte)
        )

    return fabricar


def _fabrica_perfil(transporte: httpx.BaseTransport):
    """Devuelve la factoría que sustituye a ``ClientePerfil`` en ``main``."""

    def fabricar(url_base, *args, **kwargs):
        return ClientePerfil(
            f"http://{_HOST_PERFIL}",
            cliente=httpx.Client(transport=transporte),
        )

    return fabricar


# ---------------------------------------------------------------------------
# Entorno temporal
# ---------------------------------------------------------------------------


@dataclass
class Entorno:
    """Rutas del entorno de prueba dentro de ``tmp_path``."""

    tmp_path: Path
    ruta_ofertas: Path
    ruta_cache: Path
    ruta_historico: Path
    ruta_perfil: Path
    pdfs_dir: Path
    seen_codes_path: str
    config_persistencia_path: Path
    config_historico_path: Path
    config_integridad_path: Path
    config_listado_path: Path
    config_perfil_path: Path
    config_encaje_path: Path


@dataclass
class Aplicacion:
    """Aplicación arrancada junto con su entorno y sus dobles."""

    cliente: TestClient
    main: object
    entorno: Entorno
    ollama: EstadoOllama
    perfil: EstadoPerfil
    transporte: httpx.MockTransport
    extra: object = None


def _contenido_config_encaje(*, concurrencia: int = 1) -> str:
    """Contenido de ``config/encaje.yaml`` con el Ollama simulado."""
    return (
        "ollama:\n"
        f"  url_base: http://{_HOST_OLLAMA}\n"
        f"  modelo_encaje: {MODELO_ENCAJE}\n"
        f"  modelo_embeddings: {MODELO_EMBEDDINGS}\n"
        "  timeout_conexion_segundos: 5\n"
        "  timeout_inferencia_segundos: 30\n"
        "  reintentos: 0\n"
        f"  concurrencia: {concurrencia}\n"
        "embeddings:\n"
        "  lote: 8\n"
        "cache:\n"
        "  ruta_bd: data/job_emcan_encaje.db\n"
        "  busy_timeout_ms: 5000\n"
        "sondeo:\n"
        "  cadencia_segundos: 3600\n"
        "recalc:\n"
        "  dias_reciente: 7\n"
        "prompt:\n"
        "  max_caracteres_texto: 2000\n"
        "  max_lineas_motivo: 2\n"
        "  max_caracteres_linea_motivo: 200\n"
    )


def _crear_entorno(tmp_path: Path, *, concurrencia: int = 1) -> Entorno:
    """Crea las configuraciones y los directorios temporales de las features."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    pdfs_dir = data_dir / "pdfs"

    ruta_ofertas = data_dir / "job_emcan.db"
    ruta_cache = data_dir / "job_emcan_encaje.db"
    ruta_historico = data_dir / "historico.db"
    ruta_perfil = data_dir / "perfil.db"

    seen_codes = data_dir / "seen_codes.json"
    seen_codes.write_text("[]", encoding="utf-8")

    config_persistencia = config_dir / "persistencia.yaml"
    config_persistencia.write_text(
        "base_de_datos:\n"
        f"  ruta: {ruta_ofertas.as_posix()}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "ingesta:\n"
        "  cadencia_segundos: 3600\n"
        "purga:\n"
        "  dias_retencion: 7\n"
        "  frecuencia_segundos: 86400\n",
        encoding="utf-8",
    )

    config_historico = config_dir / "historico.yaml"
    config_historico.write_text(
        "zona_horaria: Europe/Madrid\n"
        "hora_ejecucion: 2\n"
        "ausencias_consecutivas: 2\n"
        "umbral_caida_pct: 30\n"
        "recuento_minimo: 70\n"
        "rutas:\n"
        f"  sqlite_historico: {ruta_historico.as_posix()}\n"
        f"  sqlite_persistencia: {ruta_ofertas.as_posix()}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "persistencia:\n"
        "  url_base: http://localhost:19999\n"
        "pdf:\n"
        "  comunidad: Cantabria\n"
        "  identificador: cantabria\n",
        encoding="utf-8",
    )

    config_integridad = config_dir / "integridad.yaml"
    config_integridad.write_text(
        "zona_horaria: Europe/Madrid\n"
        "hora_ejecucion: 2\n"
        "margen_catchup: 60\n"
        "dias_retencion: 30\n"
        "tolerancia_absoluta: 1\n"
        "tolerancia_relativa_pct: 5\n"
        "umbral_cordura: 70\n"
        "rutas:\n"
        f"  base_pdfs: {pdfs_dir.as_posix()}\n"
        "buscador:\n"
        "  url_base: http://localhost:19999\n"
        "comunidades:\n"
        "  - identificador: cantabria\n"
        "    url_pdf: http://localhost:19999/cantabria.pdf\n",
        encoding="utf-8",
    )

    config_listado = config_dir / "listado.yaml"
    config_listado.write_text(
        f"ruta_bd: {ruta_ofertas.as_posix()}\n"
        "tamano_pagina_por_defecto: 20\n"
        "tamano_pagina_maximo: 100\n",
        encoding="utf-8",
    )

    config_perfil = config_dir / "perfil.yaml"
    config_perfil.write_text(
        "perfil:\n"
        f"  ruta_bd: {ruta_perfil.as_posix()}\n"
        "  busy_timeout_ms: 5000\n"
        "validacion:\n"
        "  longitud_maxima_elemento: 200\n"
        "  maximo_elementos_por_lista: 100\n"
        "  longitud_maxima_criterios: 5000\n"
        "  tamano_maximo_payload_bytes: 1048576\n",
        encoding="utf-8",
    )

    # La ruta de la caché es relativa a la raíz del proyecto (DEC-001); el test
    # sitúa el directorio de trabajo en ``tmp_path``, así que no toca ``data/``.
    config_encaje = config_dir / "encaje.yaml"
    config_encaje.write_text(
        _contenido_config_encaje(concurrencia=concurrencia),
        encoding="utf-8",
    )

    return Entorno(
        tmp_path=tmp_path,
        ruta_ofertas=ruta_ofertas,
        ruta_cache=ruta_cache,
        ruta_historico=ruta_historico,
        ruta_perfil=ruta_perfil,
        pdfs_dir=pdfs_dir,
        seen_codes_path=str(seen_codes),
        config_persistencia_path=config_persistencia,
        config_historico_path=config_historico,
        config_integridad_path=config_integridad,
        config_listado_path=config_listado,
        config_perfil_path=config_perfil,
        config_encaje_path=config_encaje,
    )


def _oferta(
    codigo: str,
    *,
    estado: str = "vigente",
    texto: str | None = None,
    contacto: str | None = None,
    fecha_cierre: str | None = None,
    ocupacion: str = "Oficial de mantenimiento",
    municipio: str = "Torrelavega",
    interesada: int = 0,
) -> dict:
    """Compone una fila de ``ofertas`` con valores centinela reconocibles."""
    if texto is None:
        texto = (
            f"{TEXTO_SENTINELA}-{codigo} Se busca {ocupacion.lower()} "
            f"en {municipio} con contrato indefinido."
        )
    if contacto is None:
        contacto = f"{CONTACTO_SENTINELA}-{codigo} persona@example.com"
    return {
        "comunidad": COMUNIDAD,
        "provincia": "Cantabria",
        "codigo": codigo,
        "ocupacion": ocupacion,
        "municipio": municipio,
        "sector": "Mantenimiento",
        "nivel": "Oficial",
        "contrato": "Indefinido",
        "fecha_inicio_difusion": "2026-11-01",
        "fecha_fin_difusion": "2026-12-31",
        "estado": estado,
        "texto_libre": texto,
        "contacto": contacto,
        "interesada": interesada,
        "fecha_alta": "2026-11-01T09:00:00+00:00",
        "fecha_cierre": fecha_cierre,
        "fecha_ultima_actualizacion": "2026-11-01T09:00:00+00:00",
    }


def _ofertas_base() -> list[dict]:
    """Ofertas del escenario base: dos vigentes, una sin ficha y una cerrada."""
    cierre_reciente = (date.today() - timedelta(days=2)).isoformat()
    return [
        _oferta("OF-001"),
        _oferta("OF-002", texto=None),
        _oferta("OF-003", estado="sin_ficha"),
        _oferta("OF-004", estado="cerrada", fecha_cierre=cierre_reciente),
    ]


def _valores_oferta(oferta: dict) -> tuple:
    """Devuelve los valores de una oferta en el orden de la INSERT."""
    return tuple(oferta[columna] for columna in _COLUMNAS_OFERTA)


def _sembrar_ofertas(ruta: Path, ofertas: list[dict]) -> None:
    """Crea el SQLite de ofertas con su esquema real y siembra las filas."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    conexion = abrir_conexion_ofertas(ruta)
    try:
        migrar_ofertas(conexion)
        for oferta in ofertas:
            conexion.execute(_SQL_INSERTAR_OFERTA, _valores_oferta(oferta))
    finally:
        conexion.close()


async def _ciclo_sin_trabajo(_self) -> None:
    """Doble del ciclo periódico: no escanea ofertas ni llama a nadie."""
    return None


def _parchear(monkeypatch, entorno: Entorno) -> None:
    """Aísla las tareas de fondo y apunta la configuración a ``tmp_path``."""
    from source.api.buscador.models import ConfigBuscador

    config_buscador = ConfigBuscador(ruta_seen_codes=entorno.seen_codes_path)
    monkeypatch.setattr(
        "source.api.buscador.config.cargar_configuracion",
        lambda: config_buscador,
    )
    monkeypatch.setattr(
        "source.api.persistencia.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_persistencia_path),
    )
    monkeypatch.setattr(
        "source.api.historico.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_historico_path),
    )
    monkeypatch.setattr(
        "source.api.integridad.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_integridad_path),
    )
    monkeypatch.setattr(
        "source.api.listado.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_listado_path),
    )
    monkeypatch.setattr(
        "source.api.perfil.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_perfil_path),
    )
    monkeypatch.setattr(
        "source.api.encaje.config.DEFAULT_CONFIG_PATH",
        Path(entorno.config_encaje_path),
    )

    # La caché y la base de ofertas quedan en ``tmp_path``, no en ``data/``.
    monkeypatch.chdir(entorno.tmp_path)

    # Evitar que el planificador del buscador arranque un hilo real.
    monkeypatch.setattr(Scheduler, "iniciar", lambda self: None)

    # Los hilos de las tareas existentes siguen vivos, pero no ejecutan trabajo
    # real: ni peticiones HTTP ni escrituras en sus bases de datos.
    monkeypatch.setattr(TareaIngesta, "_ejecutar_ciclo", lambda self: None)
    monkeypatch.setattr(
        TareaPurga, "_ejecutar_purga_si_posible", lambda self: None
    )
    monkeypatch.setattr(
        TareaHistorico, "ejecutar_cierre_diario", lambda self: None
    )
    monkeypatch.setattr(
        TareaHistorico,
        "_esperar_hora_configurada",
        lambda self: self._evento_parada.wait(timeout=0.05),
    )
    monkeypatch.setattr(
        TareaIntegridad,
        "_decidir_arranque",
        lambda self, ahora, hay_meta_hoy: AccionArranque.ESPERAR_NORMAL,
    )
    monkeypatch.setattr(TareaIntegridad, "_ejecutar_dia", lambda self: None)

    # Las dos tareas del encaje no ejecutan ciclos periódicos: cada prueba
    # lanza el ciclo real a demanda en el bucle de eventos de la aplicación.
    monkeypatch.setattr(TareaEmbeddings, "ejecutar_ciclo", _ciclo_sin_trabajo)
    monkeypatch.setattr(
        TareaRecalcEncajes, "ejecutar_ciclo", _ciclo_sin_trabajo
    )


@contextlib.contextmanager
def _aplicacion(
    tmp_path: Path,
    monkeypatch,
    *,
    ofertas: list[dict] | None = None,
    preparar=None,
    concurrencia: int = 1,
):
    """Arranca la aplicación real con el entorno temporal y los dobles."""
    entorno = _crear_entorno(tmp_path, concurrencia=concurrencia)
    estado_ollama = EstadoOllama()
    estado_perfil = EstadoPerfil()
    transporte = httpx.MockTransport(
        _manejador(estado_ollama, estado_perfil)
    )
    if ofertas is not None:
        _sembrar_ofertas(entorno.ruta_ofertas, ofertas)

    _parchear(monkeypatch, entorno)
    extra = (
        preparar(entorno, estado_ollama, transporte)
        if preparar is not None
        else None
    )

    import source.api.main as main_mod

    main_mod = importlib.reload(main_mod)
    monkeypatch.setattr(main_mod, "ClienteOllama", _fabrica_ollama(transporte))
    monkeypatch.setattr(main_mod, "ClientePerfil", _fabrica_perfil(transporte))

    with TestClient(main_mod.app) as cliente:
        yield Aplicacion(
            cliente=cliente,
            main=main_mod,
            entorno=entorno,
            ollama=estado_ollama,
            perfil=estado_perfil,
            transporte=transporte,
            extra=extra,
        )


# ---------------------------------------------------------------------------
# Ejecución de los ciclos reales y ayudas de consulta
# ---------------------------------------------------------------------------


def _ciclo_embeddings(app: Aplicacion) -> str | None:
    """Ejecuta el ciclo real de embeddings en el bucle de la aplicación."""
    tarea = app.main.app_state["tarea_embeddings"]
    return app.cliente.portal.call(_CICLO_EMBEDDINGS, tarea)


def _ciclo_recalc(app: Aplicacion) -> str | None:
    """Ejecuta el sondeo real de recálculo en el bucle de la aplicación."""
    tarea = app.main.app_state["tarea_recalc"]
    return app.cliente.portal.call(_CICLO_RECALC, tarea)


def _repositorio(app: Aplicacion) -> RepositorioEncaje:
    """Devuelve el repositorio de la caché de la aplicación."""
    return app.main.app_state["repositorio_encaje"]


def _consultar(ruta: Path, sentencia: str, parametros: tuple = ()) -> list:
    """Ejecuta una consulta de solo lectura sobre un SQLite del entorno."""
    conexion = sqlite3.connect(str(ruta), timeout=10)
    try:
        return conexion.execute(sentencia, parametros).fetchall()
    finally:
        conexion.close()


def _version_cache(ruta: Path) -> int:
    """Versión del esquema de la caché del encaje."""
    filas = _consultar(ruta, "SELECT MAX(version) FROM schema_version;")
    return int(filas[0][0])


def _tablas(ruta: Path) -> set[str]:
    """Nombres de las tablas de un SQLite."""
    filas = _consultar(
        ruta, "SELECT name FROM sqlite_master WHERE type = 'table';"
    )
    return {fila[0] for fila in filas}


def _integrity(ruta: Path) -> str:
    """Resultado de ``PRAGMA integrity_check``."""
    return str(_consultar(ruta, "PRAGMA integrity_check;")[0][0])


def _fila_oferta(ruta: Path, codigo: str) -> dict:
    """Devuelve la fila de una oferta como diccionario."""
    conexion = sqlite3.connect(str(ruta), timeout=10)
    conexion.row_factory = sqlite3.Row
    try:
        fila = conexion.execute(
            "SELECT * FROM ofertas WHERE comunidad = ? AND codigo = ?;",
            (COMUNIDAD, codigo),
        ).fetchone()
        datos = dict(fila) if fila is not None else None
    finally:
        conexion.close()
    assert datos is not None, f"la oferta {codigo} no existe"
    return datos


def _foto_ofertas(ruta: Path) -> dict:
    """Foto del esquema, la versión y las filas del SQLite de ofertas."""
    conexion = sqlite3.connect(str(ruta), timeout=10)
    conexion.row_factory = sqlite3.Row
    try:
        filas = {
            (fila["comunidad"], fila["codigo"]): dict(fila)
            for fila in conexion.execute("SELECT * FROM ofertas;").fetchall()
        }
        versiones = [
            tuple(fila)
            for fila in conexion.execute(
                "SELECT version, applied_at FROM schema_version "
                "ORDER BY version;"
            ).fetchall()
        ]
        tablas = {
            fila["name"]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            ).fetchall()
        }
    finally:
        conexion.close()
    return {
        "tablas": tablas,
        "schema_version": versiones,
        "filas": filas,
    }


def _contar_ofertas(ruta: Path) -> int:
    """Número de filas de la tabla ``ofertas``."""
    return int(_consultar(ruta, "SELECT COUNT(*) FROM ofertas;")[0][0])


def _contar_encajes(ruta: Path) -> int:
    """Número total de entradas de la tabla ``encajes``."""
    return int(_consultar(ruta, "SELECT COUNT(*) FROM encajes;")[0][0])


def _contar_encajes_de(
    ruta: Path, codigo: str, version: int | None = None
) -> int:
    """Número de entradas de caché de una oferta, opcionalmente de una versión."""
    if version is None:
        filas = _consultar(
            ruta,
            "SELECT COUNT(*) FROM encajes "
            "WHERE comunidad = ? AND codigo = ?;",
            (COMUNIDAD, codigo),
        )
    else:
        filas = _consultar(
            ruta,
            "SELECT COUNT(*) FROM encajes "
            "WHERE comunidad = ? AND codigo = ? AND version_perfil = ?;",
            (COMUNIDAD, codigo, version),
        )
    return int(filas[0][0])


def _fila_encaje(ruta: Path, codigo: str, version: int) -> dict:
    """Fila completa de la caché de una oferta y una versión del perfil."""
    conexion = sqlite3.connect(str(ruta), timeout=10)
    conexion.row_factory = sqlite3.Row
    try:
        fila = conexion.execute(
            "SELECT * FROM encajes WHERE comunidad = ? AND codigo = ? "
            "AND version_perfil = ? AND modelo_encaje = ? "
            "AND version_prompt = 1;",
            (COMUNIDAD, codigo, version, MODELO_ENCAJE),
        ).fetchone()
        datos = dict(fila) if fila is not None else None
    finally:
        conexion.close()
    assert datos is not None, f"no hay encaje de {codigo} en la versión {version}"
    return datos


def _purgar_oferta(ruta: Path, codigo: str) -> None:
    """Vacía ``texto_libre`` y ``contacto`` de una oferta, como la purga."""
    conexion = sqlite3.connect(str(ruta), timeout=10)
    try:
        conexion.execute("PRAGMA busy_timeout = 5000;")
        conexion.execute(
            "UPDATE ofertas SET texto_libre = NULL, contacto = NULL "
            "WHERE comunidad = ? AND codigo = ?;",
            (COMUNIDAD, codigo),
        )
        conexion.commit()
    finally:
        conexion.close()


def _huella(ruta: Path):
    """Tamaño, SHA-256 y mtime del fichero, o ``None`` si no existe."""
    if not ruta.exists():
        return None
    contenido = ruta.read_bytes()
    return (
        len(contenido),
        hashlib.sha256(contenido).hexdigest(),
        ruta.stat().st_mtime_ns,
    )


def _ficheros(directorio: Path) -> set[str]:
    """Rutas de los ficheros de un directorio, si existe."""
    if not directorio.exists():
        return set()
    return {
        str(ruta) for ruta in directorio.rglob("*") if ruta.is_file()
    }


def _huella_fuentes() -> dict[str, str]:
    """SHA-256 de cada fuente de las features previas (SUP-001)."""
    rutas: list[Path] = []
    for directorio in _DIRECTORIOS_PROTEGIDOS:
        rutas.extend(sorted((BASE_PROYECTO / directorio).rglob("*.py")))
    rutas.extend(BASE_PROYECTO / ruta for ruta in _FICHEROS_PROTEGIDOS)
    return {
        ruta.relative_to(BASE_PROYECTO).as_posix(): hashlib.sha256(
            ruta.read_bytes()
        ).hexdigest()
        for ruta in rutas
    }


def _mensajes_log(caplog) -> str:
    """Concatena los mensajes capturados por ``caplog``."""
    return "\n".join(registro.getMessage() for registro in caplog.records)


# ---------------------------------------------------------------------------
# Aislamiento (SUP-001, SUP-002, DEC-001, DEC-002)
# ---------------------------------------------------------------------------


def test_aislamiento_del_fichero_de_ofertas_y_de_las_features_previas(
    tmp_path, monkeypatch
):
    """Filas, centinelas, esquema y fuentes previas quedan intactos."""
    huella_bd_antes = _huella(RUTA_BD_REAL)
    pdfs_antes = _ficheros(DIR_PDFS_REAL)
    fuentes_antes = _huella_fuentes()

    with _aplicacion(
        tmp_path, monkeypatch, ofertas=_ofertas_base()
    ) as app:
        ruta = app.entorno.ruta_ofertas
        antes = _foto_ofertas(ruta)

        assert _ciclo_embeddings(app) is not None
        assert (
            app.cliente.post(f"/encaje/{COMUNIDAD}/OF-001").status_code
            == 200
        )

        despues = _foto_ofertas(ruta)

        # El número de filas y el esquema no cambian (SUP-002).
        assert len(despues["filas"]) == len(antes["filas"])
        assert _contar_ofertas(ruta) == len(antes["filas"])
        assert despues["tablas"] == antes["tablas"]
        # La ``schema_version`` de api-persistencia conserva contenido y versión.
        assert despues["schema_version"] == antes["schema_version"]

        # Los centinelas de las columnas ajenas al embedding siguen intactos.
        for clave, fila_antes in antes["filas"].items():
            fila_despues = despues["filas"][clave]
            for columna, valor in fila_antes.items():
                if columna in _COLUMNAS_EMBEDDING:
                    continue
                assert fila_despues[columna] == valor, (
                    f"{clave} cambió en {columna}"
                )

        # Solo se han escrito las cinco columnas del embedding (DEC-002).
        escrita = despues["filas"][(COMUNIDAD, "OF-001")]
        assert escrita["embedding"] is not None
        assert escrita["embedding_model_name"] == MODELO_EMBEDDINGS
        assert escrita["embedding_model_version"] == DIGEST
        assert escrita["embedding_dim"] == DIM

        # La caché propia se crea dentro de ``tmp_path`` (DEC-001).
        assert app.entorno.ruta_cache.exists()
        assert app.entorno.ruta_cache.is_relative_to(tmp_path)
        assert _version_cache(app.entorno.ruta_cache) == VERSION_ESPERADA
        assert "ofertas" not in _tablas(app.entorno.ruta_cache)

    # Fuera de ``tmp_path`` no se toca nada: ni la base real ni las fuentes.
    assert _huella(RUTA_BD_REAL) == huella_bd_antes
    assert _ficheros(DIR_PDFS_REAL) == pdfs_antes
    assert _huella_fuentes() == fuentes_antes


def test_la_cache_propia_es_el_unico_sqlite_que_crea_la_feature(
    tmp_path, monkeypatch
):
    """La feature solo crea ``job_emcan_encaje.db``; no añade otro SQLite."""
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    ruta_ofertas = data_dir / "job_emcan.db"
    _sembrar_ofertas(ruta_ofertas, [_oferta("ISO-001")])

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "encaje.yaml"
    config_path.write_text(_contenido_config_encaje(), encoding="utf-8")
    config = cargar_configuracion(config_path)

    estado = EstadoOllama()
    transporte = httpx.MockTransport(
        _manejador(estado, EstadoPerfil())
    )
    cliente = ClienteOllama(
        config, cliente=httpx.Client(transport=transporte)
    )
    try:
        antes = {ruta.name for ruta in data_dir.glob("*.db")}
        assert antes == {"job_emcan.db"}

        version = migrar_cache(
            config.cache.ruta_bd, config.cache.busy_timeout_ms
        )
        assert version == VERSION_ESPERADA

        repositorio = RepositorioEncaje(
            config.cache.ruta_bd, config.cache.busy_timeout_ms
        )
        servicio = ServicioEmbeddings(
            config,
            cliente,
            AdaptadorEscrituraEmbedding(
                ruta_ofertas, config.cache.busy_timeout_ms
            ),
            repositorio,
        )
        ofertas = AdaptadorLecturaOfertas(
            ruta_ofertas
        ).escanear_vigentes_con_texto()
        resumen = servicio.procesar(ofertas)
        assert resumen.exitos == 1
    finally:
        cliente.cerrar()

    despues = {ruta.name for ruta in data_dir.glob("*.db")}
    assert despues - antes == {"job_emcan_encaje.db"}
    assert _version_cache(tmp_path / "data" / "job_emcan_encaje.db") == (
        VERSION_ESPERADA
    )
    assert _integrity(ruta_ofertas) == "ok"


# ---------------------------------------------------------------------------
# Referencias a Ollama (SUP-013, DEC-006)
# ---------------------------------------------------------------------------


def test_ninguna_referencia_a_ollama_fuera_del_subpaquete():
    """Réplica estática del test de contrato ajustado en TASK-022."""
    ficheros = sorted(
        fichero
        for fichero in CODIGO_API.rglob("*.py")
        if CARPETA_ENCAJE not in fichero.parents
    )
    rutas_cubiertas = {
        fichero.relative_to(BASE_PROYECTO).as_posix()
        for fichero in ficheros
    }
    for obligatorio in (
        "source/api/parser.py",
        "source/api/downloader.py",
        "source/api/assembler.py",
        "source/api/main.py",
    ):
        assert obligatorio in rutas_cubiertas

    for fichero in ficheros:
        relativa = fichero.relative_to(BASE_PROYECTO).as_posix()
        texto = fichero.read_text(encoding="utf-8").lower()
        # La única referencia admitida es la del punto de integración de la
        # aplicación: el módulo del cliente, su clase y su variable.
        filtrado = REFERENCIA_AL_CLIENTE_OLLAMA.sub(" ", texto)
        if filtrado != texto:
            assert relativa in FICHEROS_COM_REFERENCIA_AL_CLIENTE, (
                f"{relativa} referencia al cliente de Ollama del encaje y no es "
                "el punto de integración de la aplicación"
            )
        assert "ollama" not in filtrado, relativa
        assert "api/generate" not in filtrado, relativa
        assert "api/chat" not in filtrado, relativa

    pyproject = (BASE_PROYECTO / "pyproject.toml").read_text(
        encoding="utf-8"
    ).lower()
    assert "ollama" not in pyproject


# ---------------------------------------------------------------------------
# Privacidad (REQ-015, NFR-005, SUP-015)
# ---------------------------------------------------------------------------


def test_los_logs_de_una_puntuacion_no_contienen_datos_privados(
    tmp_path, monkeypatch, caplog
):
    """Ni texto, ni contacto, ni motivo aparecen en los logs de una puntuación."""
    with caplog.at_level(logging.DEBUG):
        with _aplicacion(
            tmp_path, monkeypatch, ofertas=_ofertas_base()
        ) as app:
            assert _ciclo_embeddings(app) is not None
            assert (
                app.cliente.post(f"/encaje/{COMUNIDAD}/OF-001").status_code
                == 200
            )
            assert (
                app.cliente.get(f"/encaje/{COMUNIDAD}/OF-001").status_code
                == 200
            )

    assert caplog.records
    mensajes = _mensajes_log(caplog)
    assert TEXTO_SENTINELA not in mensajes
    assert CONTACTO_SENTINELA not in mensajes
    assert MOTIVO_MODELO not in mensajes
    assert "texto_libre" not in mensajes
    assert "contacto" not in mensajes


def test_el_motivo_no_reproduce_datos_personales_de_la_oferta(
    tmp_path, monkeypatch
):
    """Un motivo que imita el texto no devuelve nombre, teléfono, correo ni dirección."""
    ofertas = [
        _oferta(
            "PRIV-001",
            texto=TEXTO_CON_DATOS,
            contacto=CONTACTO_CON_DATOS,
        )
    ]
    with _aplicacion(tmp_path, monkeypatch, ofertas=ofertas) as app:
        # El modelo simulado devuelve como motivo el texto literal de la oferta:
        # el servicio lo sustituye antes de responder y de cachear (REQ-015).
        app.ollama.respuesta = json.dumps(
            {"puntuacion": 8, "motivo": TEXTO_CON_DATOS},
            ensure_ascii=False,
        )

        respuesta = app.cliente.post(f"/encaje/{COMUNIDAD}/PRIV-001")
        assert respuesta.status_code == 200
        motivo = respuesta.json()["motivo"]
        assert isinstance(motivo, str) and motivo

        for dato in (NOMBRE, TELEFONO, CORREO, DIRECCION):
            assert dato not in motivo, dato
        assert CONTACTO_CON_DATOS not in motivo

        # El prompt no recibe el campo ``contacto`` (REQ-015, NFR-005).
        prompt = app.ollama.prompts[-1]
        assert CONTACTO_CON_DATOS not in prompt

        # El motivo cacheado tampoco reproduce los datos personales.
        cacheado = _fila_encaje(
            app.entorno.ruta_cache, "PRIV-001", 3
        )
        for dato in (NOMBRE, TELEFONO, CORREO, DIRECCION):
            assert dato not in cacheado["motivo"], dato


# ---------------------------------------------------------------------------
# Codificación (SUP-015)
# ---------------------------------------------------------------------------


def test_utf8_se_conserva_integro_en_la_cache_y_en_la_respuesta(
    tmp_path, monkeypatch
):
    """Tildes, eñes y Unicode válidos vuelven exactos desde la caché y la API."""
    texto = (
        "Programación en A Coruña. ¡Eñe! 日本語 — jornada completa."
    )
    motivo = "Diseño y programación en A Coruña; ¡eñe! 日本語"
    ofertas = [
        _oferta(
            "UTF-001",
            texto=texto,
            ocupacion="Programación y diseño",
            municipio="A Coruña",
        )
    ]
    with _aplicacion(tmp_path, monkeypatch, ofertas=ofertas) as app:
        app.ollama.respuesta = json.dumps(
            {"puntuacion": 9, "motivo": motivo}, ensure_ascii=False
        )

        assert _ciclo_embeddings(app) is not None
        assert "Programación" in app.ollama.textos_embed[0]
        assert "A Coruña" in app.ollama.textos_embed[0]
        assert "¡Eñe!" in app.ollama.textos_embed[0]
        assert "日本語" in app.ollama.textos_embed[0]

        respuesta = app.cliente.post(f"/encaje/{COMUNIDAD}/UTF-001")
        assert respuesta.status_code == 200
        assert respuesta.json()["motivo"] == motivo

        cacheado = _fila_encaje(app.entorno.ruta_cache, "UTF-001", 3)
        assert cacheado["motivo"] == motivo
        assert "programación" in cacheado["motivo"]
        assert "A Coruña" in cacheado["motivo"]
        assert "¡eñe!" in cacheado["motivo"]
        assert "日本語" in cacheado["motivo"]


# ---------------------------------------------------------------------------
# Integridad (DEC-003, DEC-016, ALT-018)
# ---------------------------------------------------------------------------


def _clave(
    *,
    codigo: str = "OF-001",
    version_perfil: int = 3,
    modelo_encaje: str = MODELO_ENCAJE,
    version_prompt: int = 1,
) -> ClaveCache:
    """Compone una clave de caché de cinco campos."""
    return ClaveCache(
        comunidad=COMUNIDAD,
        codigo=codigo,
        version_perfil=version_perfil,
        modelo_encaje=modelo_encaje,
        version_prompt=version_prompt,
    )


def test_claves_con_distinta_version_modelo_y_prompt_coexisten(tmp_path):
    """Las entradas de la clave de cinco campos no se pisan entre sí."""
    ruta = tmp_path / "data" / "job_emcan_encaje.db"
    migrar_cache(ruta, 5000)
    repositorio = RepositorioEncaje(ruta, 5000)

    variantes = [
        (_clave(version_perfil=3), 7, "motivo-actual"),
        (_clave(version_perfil=2), 5, "motivo-anterior"),
        (_clave(modelo_encaje="otro-modelo:8b"), 6, "motivo-otro-modelo"),
        (_clave(version_prompt=2), 4, "motivo-prompt-2"),
    ]
    for clave, puntuacion, motivo in variantes:
        repositorio.guardar_encaje(
            clave,
            ResultadoEncaje(
                evaluable=True,
                puntuacion=puntuacion,
                motivo=motivo,
                texto_hash="hash-comun",
            ),
        )

    assert _contar_encajes(ruta) == len(variantes)
    for clave, puntuacion, motivo in variantes:
        entrada = repositorio.leer_encaje(
            clave, "hash-comun", tiene_texto=True
        )
        assert entrada is not None
        assert entrada.puntuacion == puntuacion
        assert entrada.motivo == motivo

    # El hash del texto y el motivo nunca se guardan nulos.
    filas = _consultar(
        ruta,
        "SELECT COUNT(*) FROM encajes "
        "WHERE texto_hash IS NULL OR motivo IS NULL;",
    )
    assert int(filas[0][0]) == 0


def test_historico_sobrevive_a_la_purga_sin_sobrescribirse(
    tmp_path, monkeypatch
):
    """Una entrada evaluable se sirve tras purgar el texto y no se sobrescribe."""
    with _aplicacion(
        tmp_path, monkeypatch, ofertas=_ofertas_base()
    ) as app:
        inicial = app.cliente.post(f"/encaje/{COMUNIDAD}/OF-001")
        assert inicial.status_code == 200
        creado = inicial.json()
        fila_antes = _fila_encaje(app.entorno.ruta_cache, "OF-001", 3)
        llamadas = app.ollama.llamadas_generar
        assert fila_antes["evaluable"] == 1

        _purgar_oferta(app.entorno.ruta_ofertas, "OF-001")

        consulta = app.cliente.get(f"/encaje/{COMUNIDAD}/OF-001")
        assert consulta.status_code == 200
        assert consulta.json()["puntuacion"] == creado["puntuacion"]
        assert consulta.json()["motivo"] == creado["motivo"]
        assert consulta.json()["evaluable"] is True

        calculo = app.cliente.post(f"/encaje/{COMUNIDAD}/OF-001")
        assert calculo.status_code == 200
        assert calculo.json()["puntuacion"] == creado["puntuacion"]
        assert calculo.json()["motivo"] == creado["motivo"]
        assert app.ollama.llamadas_generar == llamadas

        # La entrada conserva su contenido y sigue siendo evaluable.
        assert _fila_encaje(app.entorno.ruta_cache, "OF-001", 3) == fila_antes
        assert _contar_encajes_de(
            app.entorno.ruta_cache, "OF-001"
        ) == 1

        # La oferta purgada no se lista como pendiente.
        codigos = {
            pendiente["codigo"]
            for pendiente in app.cliente.get(
                "/encaje/pendientes"
            ).json()["pendientes"]
        }
        assert "OF-001" not in codigos


def test_el_digest_se_guarda_como_version_del_embedding(
    tmp_path, monkeypatch
):
    """El digest de /api/tags es la versión del embedding y del hash de texto."""
    with _aplicacion(
        tmp_path, monkeypatch, ofertas=_ofertas_base()
    ) as app:
        assert _ciclo_embeddings(app) is not None

        fila = _fila_oferta(app.entorno.ruta_ofertas, "OF-001")
        assert fila["embedding_model_name"] == MODELO_EMBEDDINGS
        assert fila["embedding_model_version"] == DIGEST
        assert fila["embedding_dim"] == DIM

        repositorio = _repositorio(app)
        assert repositorio.leer_hash_embedding(
            COMUNIDAD, "OF-001", MODELO_EMBEDDINGS, DIGEST
        ) is not None

        filas = _consultar(
            app.entorno.ruta_cache,
            "SELECT version_modelo FROM embedding_texto_hash "
            "WHERE comunidad = ? AND codigo = ? AND modelo = ?;",
            (COMUNIDAD, "OF-001", MODELO_EMBEDDINGS),
        )
        assert filas == [(DIGEST,)]


# ---------------------------------------------------------------------------
# Rendimiento y límites (NFR-001, NFR-002, ALT-007)
# ---------------------------------------------------------------------------


def test_recalculo_de_100_ofertas_bajo_10_minutos(tmp_path, monkeypatch):
    """100 ofertas se recalculan por debajo de NFR-002 con el modelo simulado.

    El simulado mide el coste de orquestación (prompt, validación, caché y
    registro). El criterio de NFR-002 para el modelo 8B local queda documentado
    en la ficha: con una inferencia de hasta ~5 s por oferta, las 100
    puntuaciones caben en el mismo margen; esta prueba vigila que la
    orquestación no consuma ese presupuesto.
    """
    ofertas = [
        _oferta(f"PERF-{numero:03d}")
        for numero in range(1, OFERTAS_RENDIMIENTO + 1)
    ]
    with _aplicacion(tmp_path, monkeypatch, ofertas=ofertas) as app:
        inicio = time.perf_counter()
        id_tarea = _ciclo_recalc(app)
        duracion = time.perf_counter() - inicio

        assert id_tarea is not None
        assert duracion < LIMITE_RECALCULO_SEGUNDOS
        estado = _repositorio(app).consultar_tarea(id_tarea)
        assert estado.estado == "completada"
        assert estado.exitos == OFERTAS_RENDIMIENTO
        assert _contar_encajes(app.entorno.ruta_cache) == OFERTAS_RENDIMIENTO
        assert _integrity(app.entorno.ruta_cache) == "ok"


def test_encaje_cacheado_responde_en_menos_de_200_ms(tmp_path, monkeypatch):
    """Un encaje cacheado se devuelve por debajo de NFR-001."""
    with _aplicacion(
        tmp_path, monkeypatch, ofertas=_ofertas_base()
    ) as app:
        assert (
            app.cliente.post(f"/encaje/{COMUNIDAD}/OF-001").status_code
            == 200
        )
        tiempos = []
        for _ in range(3):
            inicio = time.perf_counter()
            respuesta = app.cliente.get(f"/encaje/{COMUNIDAD}/OF-001")
            tiempos.append(time.perf_counter() - inicio)
            assert respuesta.status_code == 200
        assert max(tiempos) < LIMITE_ENCAJE_CACHEADO_SEGUNDOS


def test_texto_superior_al_limite_se_trunca_sin_error(tmp_path, monkeypatch):
    """Un texto enorme se embebe y se puntúa con el truncado de ALT-007."""
    texto_largo = "Anuncio de empleo muy largo. " * 400
    ofertas = [_oferta("LARGO-001", texto=texto_largo)]
    with _aplicacion(tmp_path, monkeypatch, ofertas=ofertas) as app:
        assert _ciclo_embeddings(app) is not None

        textos = app.ollama.textos_embed
        assert len(textos) == 1
        assert len(textos[0]) <= 2000
        assert textos[0].endswith(MARCA_TRUNCADO)
        assert (
            _fila_oferta(app.entorno.ruta_ofertas, "LARGO-001")["embedding"]
            is not None
        )

        calculo = app.cliente.post(f"/encaje/{COMUNIDAD}/LARGO-001")
        assert calculo.status_code == 200
        assert calculo.json()["puntuacion"] == 7

        prompt = app.ollama.prompts[-1]
        assert MARCA_TRUNCADO in prompt
        assert len(prompt) < len(texto_largo)


# ---------------------------------------------------------------------------
# Concurrencia y fallos (ALT-013, ALT-014)
# ---------------------------------------------------------------------------


def test_dos_instancias_sobre_la_misma_cache_no_la_corrompen(tmp_path):
    """Dos repositorios concurrentes no duplican ni corrompen la caché."""
    ruta = tmp_path / "data" / "job_emcan_encaje.db"
    migrar_cache(ruta, 5000)
    repositorios = (
        RepositorioEncaje(ruta, 5000),
        RepositorioEncaje(ruta, 5000),
    )
    errores: list[BaseException] = []

    def escribir(indice: int) -> None:
        try:
            for numero in range(10):
                repositorios[indice].guardar_encaje(
                    _clave(
                        codigo=f"T-{indice}-{numero:02d}",
                        version_perfil=9,
                    ),
                    ResultadoEncaje(
                        evaluable=True,
                        puntuacion=7,
                        motivo=MOTIVO_MODELO,
                        texto_hash="hash",
                    ),
                )
        except BaseException as error:  # pragma: no cover - salvaguarda
            errores.append(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(escribir, (0, 1)))

    assert errores == []
    assert _contar_encajes(ruta) == 20
    assert _integrity(ruta) == "ok"


def test_fallo_de_escritura_no_deja_ningun_fichero_a_medias(tmp_path):
    """Un fallo de disco simulado deshace la caché y el embedding (ALT-014)."""
    ruta_ofertas = tmp_path / "data" / "job_emcan.db"
    _sembrar_ofertas(ruta_ofertas, [_oferta("FALLO-001")])
    ruta_cache = tmp_path / "data" / "job_emcan_encaje.db"
    migrar_cache(ruta_cache, 5000)
    repositorio = RepositorioEncaje(ruta_cache, 5000)

    # La escritura del embedding falla: la fila conserva sus valores previos.
    conexion = sqlite3.connect(str(ruta_ofertas))
    try:
        conexion.execute(
            "CREATE TRIGGER fallo_embedding BEFORE UPDATE ON ofertas "
            "BEGIN SELECT RAISE(ABORT, 'disco lleno simulado'); END;"
        )
        conexion.commit()
    finally:
        conexion.close()

    fila_antes = _fila_oferta(ruta_ofertas, "FALLO-001")
    adaptador = AdaptadorEscrituraEmbedding(ruta_ofertas, 5000)
    with pytest.raises(ErrorEscrituraEmbedding):
        adaptador.escribir_embedding(
            comunidad=COMUNIDAD,
            codigo="FALLO-001",
            vector=_vector(1),
            modelo=MODELO_EMBEDDINGS,
            digest=DIGEST,
            dimension=DIM,
        )
    fila_despues = _fila_oferta(ruta_ofertas, "FALLO-001")
    assert fila_despues == fila_antes
    assert fila_despues["embedding"] is None

    conexion = sqlite3.connect(str(ruta_ofertas))
    try:
        conexion.execute("DROP TRIGGER fallo_embedding;")
        conexion.commit()
    finally:
        conexion.close()

    # El guardado del encaje falla: la caché no deja ninguna fila a medias.
    conexion = sqlite3.connect(str(ruta_cache))
    try:
        conexion.execute(
            "CREATE TRIGGER fallo_encaje BEFORE INSERT ON encajes "
            "BEGIN SELECT RAISE(ABORT, 'disco lleno simulado'); END;"
        )
        conexion.commit()
    finally:
        conexion.close()

    with pytest.raises(ErrorAlmacenamiento):
        repositorio.guardar_encaje(
            _clave(codigo="FALLO-001"),
            ResultadoEncaje(
                evaluable=True,
                puntuacion=7,
                motivo=MOTIVO_MODELO,
                texto_hash="hash",
            ),
        )

    assert _contar_encajes(ruta_cache) == 0
    assert _integrity(ruta_cache) == "ok"
    assert _integrity(ruta_ofertas) == "ok"
    assert _version_cache(ruta_cache) == VERSION_ESPERADA
