"""Aplicación FastAPI para el parseo de ofertas de difusión."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

# Configurar logging para que los mensajes info/debug se muestren en consola
# con formato legible. Sin esto, solo WARNING+ se imprimen (handler por defecto).
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

import httpx
from fastapi import FastAPI, HTTPException

from source.api.assembler import ensamblar_respuesta
from source.api.buscador.config import cargar_configuracion, ErrorConfiguracion as ErrorConfiguracionBuscador
from source.api.buscador.coordinator import CoordinadorPasada
from source.api.buscador.rate_limiter import LimitadorPeticiones
from source.api.buscador.routes import router as buscador_router
from source.api.buscador.scheduler import Scheduler
from source.api.config import cargar_comunidades, ErrorConfiguracion as ErrorConfiguracionPDF
from source.api.downloader import ErrorDescarga, descargar_pdf
from source.api.models import ResultadoPorComunidad
from source.api.parser import extraer_ofertas_desde_pdf

# Persistencia (TASK-013)
from source.api.persistencia.config import (
    cargar_configuracion as cargar_configuracion_persistencia,
    ErrorConfiguracion as ErrorConfiguracionPersistencia,
)
from source.api.persistencia.connection import abrir_conexion
from source.api.persistencia.migrations import migrar, ErrorMigracion
from source.api.persistencia.importer import importar_codigos_vistos
from source.api.persistencia.repository import RepositorioOfertas
from source.api.persistencia.client import ClienteBuscador
from source.api.persistencia.ingestion import TareaIngesta
from source.api.persistencia.purge import TareaPurga
from source.api.persistencia.routes import router as persistencia_router

# Histórico (TASK-016)
from source.api.historico.config import (
    cargar_configuracion as cargar_configuracion_historico,
    ErrorConfiguracion as ErrorConfiguracionHistorico,
)
from source.api.historico.connection import (
    abrir_conexion as abrir_conexion_historico,
)
from source.api.historico.migrations import (
    migrar as migrar_historico,
    ErrorMigracion as ErrorMigracionHistorico,
)
from source.api.historico.presencia_repository import RepositorioPresencia
from source.api.historico.abstenciones_repository import RepositorioAbstenciones
from source.api.historico.ejecucion_repository import RepositorioEjecucion
from source.api.historico.buscador_client import ClienteEstadoBuscador
from source.api.historico.persistencia_client import ClientePersistencia
from source.api.historico.read_adapter import AdaptadorLecturaHistorica
from source.api.historico.pdf_adapter import AdaptadorListadoPDF
from source.api.historico.task import TareaHistorico
from source.api.historico.routes import router as historico_router

# Integridad (TASK-014)
from source.api.integridad.avisos import AlmacenAvisos
from source.api.integridad.buscador_client import (
    ClienteEstadoBuscador as ClienteEstadoBuscadorIntegridad,
)
from source.api.integridad.comparador import ComparadorRecuentos
from source.api.integridad.config import (
    cargar_configuracion as cargar_configuracion_integridad,
    ErrorConfiguracionIntegridad,
)
from source.api.integridad.downloader_adapter import AdaptadorDescarga
from source.api.integridad.ejecuciones import IndiceEjecuciones
from source.api.integridad.parser_adapter import AdaptadorParseo
from source.api.integridad.pdf_store import AlmacenPDFs
from source.api.integridad.purger import purgar
from source.api.integridad.routes import router as integridad_router
from source.api.integridad.task import TareaIntegridad

# Listado (TASK-010)
from source.api.listado.config import (
    cargar_configuracion as cargar_configuracion_listado,
    ErrorConfiguracion as ErrorConfiguracionListado,
)
from source.api.listado.read_adapter import AdaptadorLecturaListado
from source.api.listado.repository import RepositorioListado
from source.api.listado.routes import router as listado_router

# Perfil (TASK-009)
from source.api.perfil.config import (
    cargar_configuracion as cargar_configuracion_perfil,
    ErrorConfiguracion as ErrorConfiguracionPerfil,
)
from source.api.perfil.connection import (
    abrir_conexion as abrir_conexion_perfil,
    ErrorAlmacenamiento as ErrorAlmacenamientoPerfil,
)
from source.api.perfil.migrations import (
    migrar as migrar_perfil,
    ErrorMigracion as ErrorMigracionPerfil,
)
from source.api.perfil.repository import RepositorioPerfil
from source.api.perfil.routes import router as perfil_router

# Encaje (TASK-017)
from source.api.encaje.config import (
    cargar_configuracion as cargar_configuracion_encaje,
    ErrorConfiguracion as ErrorConfiguracionEncaje,
    RUTA_BD_OFERTAS,
)
from source.api.encaje.connection import (
    ErrorAlmacenamiento as ErrorAlmacenamientoEncaje,
)
from source.api.encaje.embedding_service import ServicioEmbeddings
from source.api.encaje.embeddings_task import TareaEmbeddings
from source.api.encaje.migrations import (
    migrar_cache as migrar_cache_encaje,
    ErrorMigracion as ErrorMigracionEncaje,
)
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.perfil_client import ClientePerfil
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.recalc_task import TareaRecalcEncajes
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.routes import (
    EncajeNoDisponible,
    respuesta_no_disponible,
    router as encaje_router,
)
from source.api.encaje.scoring_service import ServicioPuntuacion
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding

logger = logging.getLogger(__name__)

#: URL base de la propia API para consultar ``GET /perfil/activo`` (TASK-013).
URL_BASE_API = "http://localhost:8000"


# Estado global de la aplicación (compartido entre endpoints)
app_state: dict = {}


def _marcar_encaje_no_disponible() -> None:
    """Deja el encaje marcado como no disponible y limpia sus referencias.

    Se usa cuando la configuración, la apertura o la migración de la caché del
    encaje fallan: solo sus endpoints responden ``503`` y la aplicación sigue
    arrancando (DEC-008, ALT-012).
    """
    app_state["config_encaje"] = None
    app_state["repositorio_encaje"] = None
    app_state["adaptador_lectura_encaje"] = None
    app_state["servicio_embeddings"] = None
    app_state["servicio_puntuacion"] = None
    app_state["cliente_ollama"] = None
    app_state["cliente_perfil"] = None
    app_state["tarea_embeddings"] = None
    app_state["tarea_recalc"] = None
    app_state["encaje_disponible"] = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Gestiona el ciclo de vida de la aplicación.
    
    Al arrancar:
    - Lee configuración del buscador desde config/buscador.yaml
    - Crea/lee data/seen_codes.json si no existe
    - Instancia y arranca scheduler con hora configurada
    
    Al apagar:
    - Cancela scheduler gracefulmente
    - Limpia recursos
    """
    # === STARTUP ===
    # Parte 1: Buscador (existente)
    try:
        # 1. Cargar configuración del buscador
        config = cargar_configuracion()
        logger.info(f"Configuración del buscador cargada: hora={config.hora_pasada:02d}:00")
        
        # 2. Asegurar que existe seen_codes.json
        seen_codes_path = Path(config.ruta_seen_codes) if config.ruta_seen_codes else Path("data/seen_codes.json")
        if not seen_codes_path.exists():
            seen_codes_path.parent.mkdir(parents=True, exist_ok=True)
            seen_codes_path.write_text("[]", encoding="utf-8")
            logger.info(f"Creado fichero vacío de códigos vistos: {seen_codes_path}")
        
        # 3. Crear cliente HTTP, limitador y coordinador real
        cliente_http = httpx.Client(
            headers={"User-Agent": config.user_agent},
            follow_redirects=True,
            timeout=config.delay_peticiones + 20.0,
        )
        limitador = LimitadorPeticiones(
            delay_segundos=config.delay_peticiones,
            user_agent=config.user_agent,
        )
        coordinador = CoordinadorPasada(
            config=config,
            cliente=cliente_http,
            limitador=limitador,
            ruta_seen_codes=Path(config.ruta_seen_codes) if config.ruta_seen_codes else Path("data/seen_codes.json"),
            ruta_failed_htmls=Path(config.ruta_failed_htmls) if config.ruta_failed_htmls else Path("data/failed_htmls"),
            dias_purga=config.dias_purga,
        )

        app_state["config"] = config
        app_state["coordinador"] = coordinador
        app_state["cliente_http"] = cliente_http
        
        # 4. Instanciar y arrancar scheduler
        scheduler = Scheduler(
            coordinador=coordinador,
            config=config,
        )
        scheduler.iniciar()
        app_state["scheduler"] = scheduler
        
    except ErrorConfiguracionBuscador as e:
        logger.error(f"Error al cargar configuración del buscador: {e}")
        logger.info("Continuando con configuración por defecto")
        # Usar configuración por defecto
        from source.api.buscador.models import ConfigBuscador
        config = ConfigBuscador()
        app_state["config"] = config
        app_state["coordinador"] = None
        app_state["scheduler"] = None
    except Exception as e:
        logger.error(f"Error inesperado al arrancar el buscador: {e}")
        from source.api.buscador.models import ConfigBuscador
        config = ConfigBuscador()
        app_state["config"] = None
        app_state["coordinador"] = None
        app_state["scheduler"] = None

    # Parte 2: Persistencia (TASK-013) — independiente del buscador
    try:
        # 5.1 Cargar configuración de persistencia
        config_persistencia = cargar_configuracion_persistencia()
        logger.info(
            "Configuración de persistencia cargada: ruta_bd=%s, cadencia=%ds",
            config_persistencia.ruta_bd,
            config_persistencia.cadencia_segundos,
        )

        # 5.2 Abrir conexión SQLite con WAL
        conexion_persistencia = abrir_conexion(config_persistencia.ruta_bd)
        logger.info(
            "Conexión SQLite abierta: %s (WAL activado)",
            config_persistencia.ruta_bd,
        )

        # 5.3 Aplicar migraciones
        version_esquema = migrar(conexion_persistencia)
        logger.info("Migraciones aplicadas: versión %d", version_esquema)

        # 5.4 Importar códigos vistos (no bloquea si falla - ALT-003)
        ruta_seen_codes_import = (
            Path(config.ruta_seen_codes)
            if getattr(config, "ruta_seen_codes", None)
            else Path("data/seen_codes.json")
        )
        try:
            resultado_importacion = importar_codigos_vistos(
                conexion_persistencia, ruta_seen_codes_import
            )
            logger.info(
                "Importación de códigos vistos: %d importados, %d existentes",
                resultado_importacion.importados,
                resultado_importacion.existentes,
            )
        except Exception as exc:
            logger.warning(
                "Error importando códigos vistos desde %s: %s. Continuando.",
                ruta_seen_codes_import,
                exc,
            )

        # 5.5 Crear repositorio y cliente buscador
        repositorio = RepositorioOfertas(conexion_persistencia)
        cliente_buscador = ClienteBuscador(
            url_base=config_persistencia.url_base_buscador
        )

        # 5.6 Arrancar TareaIngesta
        tarea_ingesta = TareaIngesta(
            cliente_buscador=cliente_buscador,
            repositorio=repositorio,
            conexion=conexion_persistencia,
            cadencia_segundos=config_persistencia.cadencia_segundos,
        )
        tarea_ingesta.iniciar()
        logger.info("Tarea de ingesta arrancada")

        # 5.7 Arrancar TareaPurga
        tarea_purga = TareaPurga(
            repositorio=repositorio,
            conexion=conexion_persistencia,
            dias_retencion=config_persistencia.dias_retencion,
            frecuencia_segundos=config_persistencia.frecuencia_segundos,
        )
        tarea_purga.iniciar()
        logger.info("Tarea de purga arrancada")

        # 5.8 Guardar referencias en app_state
        app_state["config_persistencia"] = config_persistencia
        app_state["conexion_persistencia"] = conexion_persistencia
        app_state["repositorio"] = repositorio
        app_state["cliente_buscador"] = cliente_buscador
        app_state["tarea_ingesta"] = tarea_ingesta
        app_state["tarea_purga"] = tarea_purga

        logger.info("API arrancada correctamente con coordinador real y scheduler iniciado")

    except (ErrorConfiguracionPersistencia, ErrorMigracion) as exc:
        logger.error("Error crítico en persistencia: %s", exc)
        raise

    # Parte 3: Histórico (TASK-016) — independiente de buscador y persistencia
    try:
        # 6.1 Cargar configuración del histórico
        config_historico = cargar_configuracion_historico()
        logger.info(
            "Configuración del histórico cargada: zona=%s, hora=%02d:00",
            config_historico.zona_horaria,
            config_historico.hora_ejecucion,
        )

        # 6.2 Abrir conexión SQLite propia con WAL
        conexion_historico = abrir_conexion_historico(
            config_historico.ruta_sqlite_historico
        )
        logger.info(
            "Conexión SQLite del histórico abierta: %s (WAL activado)",
            config_historico.ruta_sqlite_historico,
        )

        # 6.3 Aplicar migraciones propias
        version_historico = migrar_historico(conexion_historico)
        logger.info(
            "Migraciones del histórico aplicadas: versión %d", version_historico
        )

        # 6.4 Instanciar repositorios
        repositorio_presencia = RepositorioPresencia(conexion_historico)
        repositorio_abstenciones = RepositorioAbstenciones(conexion_historico)
        repositorio_ejecucion = RepositorioEjecucion(conexion_historico)

        # 6.5 Instanciar adaptadores y clientes
        cliente_estado_buscador = ClienteEstadoBuscador(
            url_base=config_historico.url_base_buscador
        )
        cliente_persistencia_historico = ClientePersistencia(
            url_base=config_historico.url_base_persistencia
        )
        adaptador_lectura = AdaptadorLecturaHistorica(
            ruta_bd=config_historico.ruta_sqlite_persistencia
        )

        # Resolver la URL del PDF a partir del identificador configurado
        comunidades_pdf = cargar_comunidades()
        url_pdf = None
        for comunidad_pdf in comunidades_pdf:
            if comunidad_pdf.identificador == config_historico.pdf_identificador:
                url_pdf = comunidad_pdf.url_pdf
                break
        if url_pdf is None:
            raise ErrorConfiguracionHistorico(
                f"No se encontró la URL del PDF para el identificador "
                f"'{config_historico.pdf_identificador}' en config/comunidades.yaml."
            )

        adaptador_pdf = AdaptadorListadoPDF(
            url_pdf=url_pdf,
            comunidad=config_historico.pdf_comunidad,
        )

        # 6.6 Instanciar y arrancar tarea programada
        tarea_historico = TareaHistorico(
            config=config_historico,
            cliente_buscador=cliente_estado_buscador,
            cliente_persistencia=cliente_persistencia_historico,
            repositorio_presencia=repositorio_presencia,
            repositorio_abstenciones=repositorio_abstenciones,
            repositorio_ejecucion=repositorio_ejecucion,
            adaptador_pdf=adaptador_pdf,
        )
        tarea_historico.iniciar()
        logger.info("Tarea del histórico arrancada")

        # 6.7 Guardar referencias en app_state
        app_state["config_historico"] = config_historico
        app_state["conexion_historico"] = conexion_historico
        app_state["repositorio_presencia"] = repositorio_presencia
        app_state["repositorio_abstenciones"] = repositorio_abstenciones
        app_state["repositorio_ejecucion"] = repositorio_ejecucion
        app_state["cliente_estado_buscador"] = cliente_estado_buscador
        app_state["cliente_persistencia_historico"] = cliente_persistencia_historico
        app_state["adaptador_lectura_historica"] = adaptador_lectura
        app_state["adaptador_pdf"] = adaptador_pdf
        app_state["tarea_historico"] = tarea_historico

        logger.info("Histórico inicializado correctamente")

    except (ErrorConfiguracionHistorico, ErrorMigracionHistorico) as exc:
        logger.error(
            "Error en la configuración o migración del histórico: %s. "
            "La app continúa sin el histórico.",
            exc,
        )
    except Exception as exc:
        logger.error(
            "Error inesperado al inicializar el histórico: %s. "
            "La app continúa sin el histórico.",
            exc,
        )

    # Parte 4: Integridad (TASK-014) — independiente de buscador, persistencia
    # e histórico; convive con sus tareas en el mismo proceso (DEC-006).
    try:
        # 7.1 Cargar configuración de la integridad
        config_integridad = cargar_configuracion_integridad()
        logger.info(
            "Configuración de la integridad cargada: zona=%s, hora=%02d:00, "
            "margen=%d min",
            config_integridad.zona_horaria,
            config_integridad.hora_ejecucion,
            config_integridad.margen_catchup,
        )

        # 7.2 Almacén de PDFs y metadatos del día (sin SQLite, DEC-001)
        almacen_integridad = AlmacenPDFs(
            config_integridad.ruta_base_pdfs,
            config_integridad.zona_horaria,
        )

        # 7.3 Adaptadores, comparador, avisos e índice de ejecuciones
        adaptador_descarga = AdaptadorDescarga()
        adaptador_parseo = AdaptadorParseo()
        cliente_estado_integridad = ClienteEstadoBuscadorIntegridad(
            config_integridad.url_base_buscador
        )
        comparador_integridad = ComparadorRecuentos(
            config_integridad.tolerancia_absoluta,
            config_integridad.tolerancia_relativa_pct,
            config_integridad.umbral_cordura,
        )
        almacen_avisos = AlmacenAvisos(almacen_integridad)
        indice_ejecuciones = IndiceEjecuciones(
            config_integridad.ruta_base_pdfs,
            config_integridad.zona_horaria,
        )

        # 7.4 Instanciar y arrancar la tarea diaria de integridad
        tarea_integridad = TareaIntegridad(
            config=config_integridad,
            almacen=almacen_integridad,
            adaptador_descarga=adaptador_descarga,
            adaptador_parseo=adaptador_parseo,
            cliente_buscador=cliente_estado_integridad,
            comparador=comparador_integridad,
            avisos=almacen_avisos,
            ejecuciones=indice_ejecuciones,
            purger=purgar,
        )
        tarea_integridad.iniciar()
        logger.info("Tarea de integridad arrancada")

        # 7.5 Guardar referencias en app_state
        app_state["config_integridad"] = config_integridad
        app_state["almacen_integridad"] = almacen_integridad
        app_state["indice_ejecuciones"] = indice_ejecuciones
        app_state["tarea_integridad"] = tarea_integridad

        logger.info("Integridad inicializada correctamente")

    except ErrorConfiguracionIntegridad as exc:
        logger.error(
            "Error de configuración de la integridad: %s. "
            "La app continúa sin la integridad.",
            exc,
        )
        app_state["tarea_integridad"] = None
    except Exception as exc:
        logger.error(
            "Error inesperado al inicializar la integridad: %s. "
            "La app continúa sin la integridad.",
            exc,
        )
        app_state["tarea_integridad"] = None

    # Parte 5: Listado (TASK-010) — independiente del resto. No abre recursos
    # de vida larga ni arranca tareas: cada consulta abre y cierra su conexión
    # mode=ro (DEC-001), así que no interviene en el apagado.
    try:
        # 8.1 Cargar configuración del listado
        config_listado = cargar_configuracion_listado()
        logger.info(
            "Configuración del listado cargada: ruta_bd=%s, página=%d, máximo=%d",
            config_listado.ruta_bd,
            config_listado.tamano_pagina_por_defecto,
            config_listado.tamano_pagina_maximo,
        )

        # 8.2 Adaptador de lectura y repositorio de consulta
        adaptador_listado = AdaptadorLecturaListado(
            ruta_bd=config_listado.ruta_bd
        )
        repositorio_listado = RepositorioListado(adaptador=adaptador_listado)

        # 8.3 Guardar referencias en app_state (claves que usa listado/routes.py)
        app_state["config_listado"] = config_listado
        app_state["adaptador_listado"] = adaptador_listado
        app_state["repositorio_listado"] = repositorio_listado

        logger.info("Listado inicializado correctamente")

    except ErrorConfiguracionListado as exc:
        logger.error(
            "Error de configuración del listado: %s. "
            "La app continúa sin el listado.",
            exc,
        )
        app_state["config_listado"] = None
        app_state["adaptador_listado"] = None
        app_state["repositorio_listado"] = None
    except Exception as exc:
        logger.error(
            "Error inesperado al inicializar el listado: %s. "
            "La app continúa sin el listado.",
            exc,
        )
        app_state["config_listado"] = None
        app_state["adaptador_listado"] = None
        app_state["repositorio_listado"] = None

    # Parte 6: Perfil (TASK-009) — independiente del resto. No abre recursos de
    # vida larga ni arranca tareas: cada operación abre y cierra su conexión
    # (DEC-009), así que no interviene en el apagado. Si la configuración, la
    # apertura o la migración fallan, el perfil queda no disponible y la app
    # sigue arrancando con el resto de features (DEC-008, ALT-011).
    try:
        # 9.1 Cargar configuración del perfil
        config_perfil = cargar_configuracion_perfil()
        logger.info(
            "Configuración del perfil cargada: ruta_bd=%s, busy_timeout=%dms",
            config_perfil.ruta_bd,
            config_perfil.busy_timeout_ms,
        )

        # 9.2 Abrir la conexión al SQLite propio, migrarlo y cerrarla
        conexion_perfil = abrir_conexion_perfil(
            config_perfil.ruta_bd, config_perfil.busy_timeout_ms
        )
        try:
            version_perfil = migrar_perfil(conexion_perfil)
        finally:
            conexion_perfil.close()
        logger.info(
            "Migraciones del perfil aplicadas: versión %d", version_perfil
        )

        # 9.3 Repositorio y estado compartido del perfil
        repositorio_perfil = RepositorioPerfil(
            config_perfil.ruta_bd, config_perfil.busy_timeout_ms
        )

        app_state["config_perfil"] = config_perfil
        app_state["repositorio_perfil"] = repositorio_perfil
        app_state["perfil_disponible"] = True

        logger.info("Perfil inicializado correctamente")

    except (
        ErrorConfiguracionPerfil,
        ErrorAlmacenamientoPerfil,
        ErrorMigracionPerfil,
    ) as exc:
        logger.error(
            "Error en la configuración, la apertura o la migración del perfil: "
            "%s. La app continúa sin el perfil (DEC-008).",
            exc,
        )
        app_state["config_perfil"] = None
        app_state["repositorio_perfil"] = None
        app_state["perfil_disponible"] = False
    except Exception as exc:
        logger.error(
            "Error inesperado al inicializar el perfil: %s. "
            "La app continúa sin el perfil.",
            exc,
        )
        app_state["config_perfil"] = None
        app_state["repositorio_perfil"] = None
        app_state["perfil_disponible"] = False

    # Parte 7: Encaje (TASK-017) — independiente del resto. Carga su
    # configuración, abre y migra su caché propia, reconcilia las tareas
    # huérfanas, instancia la cadena de servicios y arranca sus dos tareas de
    # fondo. Si algo falla, solo el encaje queda no disponible y la app sigue
    # arrancando con el resto de features (DEC-008, ALT-012).
    try:
        # 10.1 Cargar configuración del encaje
        config_encaje = cargar_configuracion_encaje()
        logger.info(
            "Configuración del encaje cargada: ruta_cache=%s, cadencia=%ds",
            config_encaje.cache.ruta_bd,
            config_encaje.sondeo.cadencia_segundos,
        )

        # 10.2 Abrir la caché propia y aplicar su migrador
        version_encaje = migrar_cache_encaje(
            config_encaje.cache.ruta_bd,
            config_encaje.cache.busy_timeout_ms,
        )
        logger.info(
            "Migraciones de la caché del encaje aplicadas: versión %d",
            version_encaje,
        )

        # 10.3 Repositorio de la caché y reconciliación de tareas huérfanas
        repositorio_encaje = RepositorioEncaje(
            config_encaje.cache.ruta_bd,
            config_encaje.cache.busy_timeout_ms,
        )
        tareas_reconciliadas = repositorio_encaje.reconciliar_tareas_huerfanas()
        logger.info(
            "Tareas huérfanas del encaje reconciliadas: %d",
            tareas_reconciliadas,
        )

        # 10.4 Ruta del fichero de ofertas de api-persistencia. La feature no
        # lo abre aquí: cada adaptador abre y cierra su conexión por operación
        # (DEC-009). Sin persistencia disponible se usa la ruta por defecto.
        config_persistencia_actual = app_state.get("config_persistencia")
        ruta_ofertas_encaje = getattr(
            config_persistencia_actual, "ruta_bd", RUTA_BD_OFERTAS
        )

        # 10.5 Adaptadores, clientes y servicios del encaje
        adaptador_lectura_encaje = AdaptadorLecturaOfertas(ruta_ofertas_encaje)
        adaptador_escritura_encaje = AdaptadorEscrituraEmbedding(
            ruta_ofertas_encaje,
            config_encaje.cache.busy_timeout_ms,
        )
        cliente_ollama = ClienteOllama(config_encaje)
        cliente_perfil = ClientePerfil(URL_BASE_API)
        servicio_embeddings = ServicioEmbeddings(
            config_encaje,
            cliente_ollama,
            adaptador_escritura_encaje,
            repositorio_encaje,
        )
        servicio_puntuacion = ServicioPuntuacion(
            config_encaje,
            cliente_ollama,
            repositorio_encaje,
        )

        # 10.6 Arrancar las dos tareas de fondo (DEC-004)
        tarea_embeddings = TareaEmbeddings(
            config_encaje,
            adaptador_lectura_encaje,
            servicio_embeddings,
            repositorio_encaje,
        )
        tarea_recalc = TareaRecalcEncajes(
            config_encaje,
            adaptador_lectura_encaje,
            cliente_perfil,
            servicio_puntuacion,
            repositorio_encaje,
        )
        await tarea_embeddings.iniciar()
        await tarea_recalc.iniciar()
        logger.info("Tareas del encaje arrancadas (embeddings y recálculo)")

        # 10.7 Guardar referencias en app_state
        app_state["config_encaje"] = config_encaje
        app_state["repositorio_encaje"] = repositorio_encaje
        app_state["adaptador_lectura_encaje"] = adaptador_lectura_encaje
        app_state["servicio_embeddings"] = servicio_embeddings
        app_state["servicio_puntuacion"] = servicio_puntuacion
        app_state["cliente_ollama"] = cliente_ollama
        app_state["cliente_perfil"] = cliente_perfil
        app_state["tarea_embeddings"] = tarea_embeddings
        app_state["tarea_recalc"] = tarea_recalc
        app_state["encaje_disponible"] = True

        logger.info("Encaje inicializado correctamente")

    except (
        ErrorConfiguracionEncaje,
        ErrorAlmacenamientoEncaje,
        ErrorMigracionEncaje,
    ) as exc:
        logger.error(
            "Error en la configuración, la apertura o la migración del encaje: "
            "%s. La app continúa sin el encaje (DEC-008, ALT-012).",
            exc,
        )
        _marcar_encaje_no_disponible()
    except Exception as exc:
        logger.error(
            "Error inesperado al inicializar el encaje: %s. "
            "La app continúa sin el encaje.",
            exc,
        )
        _marcar_encaje_no_disponible()

    yield
    
    # === SHUTDOWN ===
    # 0. Detener las dos tareas del encaje ANTES de cerrar las conexiones
    #    SQLite de persistencia, del histórico y de la caché propia, y antes de
    #    cancelar el resto de tareas y el scheduler (DEC-008, ALT-010).
    tarea_recalc = app_state.get("tarea_recalc")
    if tarea_recalc is not None:
        try:
            await tarea_recalc.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea de recálculo de encajes: {e}")

    tarea_embeddings = app_state.get("tarea_embeddings")
    if tarea_embeddings is not None:
        try:
            await tarea_embeddings.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea de embeddings del encaje: {e}")

    # 0b. Cerrar los clientes HTTP del encaje tras parar sus tareas.
    cliente_ollama = app_state.get("cliente_ollama")
    if cliente_ollama is not None:
        try:
            cliente_ollama.cerrar()
        except Exception as e:
            logger.error(f"Error al cerrar el cliente de Ollama: {e}")

    cliente_perfil = app_state.get("cliente_perfil")
    if cliente_perfil is not None:
        try:
            cliente_perfil.cerrar()
        except Exception as e:
            logger.error(f"Error al cerrar el cliente del perfil: {e}")

    # 1. Detener la tarea de integridad PRIMERO: se detiene antes que las demás
    #    tareas, las conexiones SQLite y el scheduler del buscador (DEC-006).
    tarea_integridad = app_state.get("tarea_integridad")
    if tarea_integridad is not None:
        try:
            tarea_integridad.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea de integridad: {e}")

    # 2. Detener tareas de persistencia (antes de cerrar conexión)
    tarea_ingesta = app_state.get("tarea_ingesta")
    if tarea_ingesta is not None:
        try:
            tarea_ingesta.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea de ingesta: {e}")

    tarea_purga = app_state.get("tarea_purga")
    if tarea_purga is not None:
        try:
            tarea_purga.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea de purga: {e}")

    # 3. Detener tarea del histórico (antes del scheduler y de cerrar su conexión)
    tarea_historico = app_state.get("tarea_historico")
    if tarea_historico is not None:
        try:
            tarea_historico.detener()
        except Exception as e:
            logger.error(f"Error al detener tarea del histórico: {e}")

    # 4. Cerrar conexión SQLite del histórico
    conexion_historico = app_state.get("conexion_historico")
    if conexion_historico is not None:
        try:
            conexion_historico.close()
            logger.info("Conexión SQLite del histórico cerrada correctamente")
        except Exception as e:
            logger.error(f"Error al cerrar conexión del histórico: {e}")

    # 5. Cerrar conexión SQLite de persistencia
    conexion_persistencia = app_state.get("conexion_persistencia")
    if conexion_persistencia is not None:
        try:
            conexion_persistencia.close()
            logger.info("Conexión SQLite cerrada correctamente")
        except Exception as e:
            logger.error(f"Error al cerrar conexión SQLite: {e}")

    # 6. Detener scheduler del buscador
    scheduler = app_state.get("scheduler")
    if scheduler is not None:
        try:
            logger.info("Deteniendo scheduler...")
            scheduler.detener()
            logger.info("Scheduler detenido correctamente")
        except Exception as e:
            logger.error(f"Error al detener scheduler: {e}")
    
    cliente_http = app_state.get("cliente_http")
    if cliente_http is not None:
        try:
            cliente_http.close()
            logger.info("Cliente HTTP cerrado correctamente")
        except Exception as e:
            logger.error(f"Error al cerrar cliente HTTP: {e}")
    
    # Limpiar estado
    app_state.clear()
    logger.info("API apagada correctamente")


app = FastAPI(title="Job Emcan Tracking API", lifespan=lifespan)

# Registrar rutas del buscador
app.include_router(buscador_router)

# Registrar rutas de persistencia (TASK-013)
app.include_router(persistencia_router)

# Registrar rutas del histórico (TASK-016)
app.include_router(historico_router)

# Registrar rutas de la integridad (TASK-014)
app.include_router(integridad_router)

# Registrar rutas del listado (TASK-010)
app.include_router(listado_router)

# Registrar rutas del perfil (TASK-009): el router se registra siempre, también
# cuando el perfil no está disponible; sus endpoints responden 503 (DEC-008).
app.include_router(perfil_router)

# Registrar rutas del encaje (TASK-017): el router se registra siempre, también
# cuando el encaje no está disponible; su dependencia de router responde 503
# con el modelo de error común (DEC-008, ALT-012).
app.include_router(encaje_router)


@app.exception_handler(EncajeNoDisponible)
async def _encaje_no_disponible(_request, _exc) -> object:
    """Convierte ``EncajeNoDisponible`` en un ``503`` del modelo común."""
    return respuesta_no_disponible()


@app.get("/health")
def healthcheck() -> dict[str, str]:
    """Healthcheck endpoint para monitoring externo."""
    return {"status": "healthy"}


@app.get("/parse")
def parsear_ofertas() -> dict[str, object]:
    """Procesa los PDFs de todas las comunidades configuradas."""
    try:
        comunidades = cargar_comunidades()
    except ErrorConfiguracionPDF as error:
        raise HTTPException(status_code=500, detail=str(error)) from error

    resultados = []
    for comunidad in comunidades:
        descarga = descargar_pdf(comunidad.url_pdf)
        if isinstance(descarga, ErrorDescarga):
            resultados.append(
                ResultadoPorComunidad(
                    comunidad=comunidad.identificador,
                    estado="error",
                    mensaje_error=descarga.mensaje,
                )
            )
            continue

        resultados.append(
            ResultadoPorComunidad(
                comunidad=comunidad.identificador,
                estado="ok",
                ofertas=extraer_ofertas_desde_pdf(
                    descarga,
                    comunidad=comunidad.identificador,
                ),
            )
        )

    return ensamblar_respuesta(resultados)
