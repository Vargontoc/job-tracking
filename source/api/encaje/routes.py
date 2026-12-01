"""Endpoints del encaje bajo el prefijo ``/encaje``.

Expone la consulta de un encaje cacheado, su cálculo, el recálculo manual, el
estado de las tareas y el listado de pendientes. Las rutas estáticas
(``/pendientes``, ``/recalcular`` y ``/tareas/{id}``) se registran antes que la
genérica ``/{comunidad}/{codigo}``, de modo que ``GET /encaje/tareas/abc`` nunca
se interpreta como ``comunidad=tareas`` (DEC-013).

El router se registra siempre en la aplicación, también cuando la caché del
encaje no está disponible: una dependencia de router comprueba la marca
``encaje_disponible`` de ``app_state`` y, si es falsa, responde ``503`` con el
modelo de error común ``{codigo, mensaje, detalles}`` (DEC-008, ALT-012). Toda
ruta que se añada a este router queda cubierta por esa comprobación sin tener
que repetirla.

``GET /encaje/{comunidad}/{codigo}`` solo lee la caché: devuelve el encaje de la
versión activa del perfil o el de la versión indicada en ``version_perfil``, el
histórico de una oferta purgada con entrada evaluable, o ``404`` si no hay
entrada. ``POST /encaje/{comunidad}/{codigo}`` calcula el encaje si no está
cacheado y responde con los códigos del diseño (``OLLAMA_NO_DISPONIBLE``,
``MOTOR_OCUPADO`` con ``detalles.reintentar_en_segundos`` y
``RESPUESTA_MODELO_INVALIDA``). Además, el router publica una sonda de
disponibilidad en ``GET /encaje`` fuera del esquema OpenAPI.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from source.api.encaje.connection import ErrorAlmacenamiento
from source.api.encaje.models import (
    ENCAJE_NO_ENCONTRADO,
    ERROR_ALMACENAMIENTO,
    ESTADO_PENDIENTE_AMBOS,
    ESTADO_PENDIENTE_SIN_EMBEDDING,
    ESTADO_PENDIENTE_SIN_ENCAJE,
    MOTOR_OCUPADO,
    OFERTA_NO_ENCONTRADA,
    OLLAMA_NO_DISPONIBLE,
    PARAMETRO_INVALIDO,
    RESPUESTA_MODELO_INVALIDA,
    SERVICIO_NO_DISPONIBLE,
    TAREA_NO_ENCONTRADA,
    ClaveCache,
    Encaje,
    ErrorComun,
    EstadoTarea,
    Pendiente,
    RespuestaPendientes,
    ResultadoEncaje,
)
from source.api.encaje.ollama_client import MOTIVO_OCUPADO, ErrorOllama
from source.api.encaje.perfil_client import ErrorPerfil
from source.api.encaje.prompt_builder import VERSION_PROMPT
from source.api.encaje.read_adapter import (
    ErrorAccesoOfertas,
    OfertaLeida,
)
from source.api.encaje.scoring_service import ErrorPuntuacion


class EncajeNoDisponible(Exception):
    """Indica que la feature del encaje no se inicializó correctamente.

    La lanza la dependencia :func:`requiere_encaje_disponible`; la aplicación
    la convierte en una respuesta ``503`` con el modelo de error común
    (DEC-008, ALT-012).
    """


def respuesta_no_disponible() -> JSONResponse:
    """Arma la respuesta ``503`` del encaje no disponible.

    Returns:
        La respuesta JSON con ``codigo``, ``mensaje`` y ``detalles`` en la raíz.
    """
    return JSONResponse(
        status_code=503,
        content=asdict(
            ErrorComun(
                codigo=SERVICIO_NO_DISPONIBLE,
                mensaje=(
                    "El encaje no está disponible. Comprueba la configuración "
                    "y la caché del encaje."
                ),
            )
        ),
    )


def requiere_encaje_disponible() -> None:
    """Dependencia de router: exige que el encaje esté disponible.

    Lee la marca que deja el ``lifespan`` en ``app_state`` (el import se hace
    dentro de la función para no crear un ciclo entre ``main`` y ``routes``).

    Lanza:
        EncajeNoDisponible: si el encaje no se inicializó correctamente.
    """
    from source.api.main import app_state

    if not app_state.get("encaje_disponible"):
        raise EncajeNoDisponible()


router = APIRouter(
    prefix="/encaje",
    tags=["encaje"],
    dependencies=[Depends(requiere_encaje_disponible)],
)


@router.get("", include_in_schema=False)
def estado_encaje() -> dict[str, bool]:
    """Sonda de disponibilidad del encaje.

    Responde ``200`` cuando la feature está disponible y, si no lo está, la
    dependencia del router responde ``503`` antes de llegar aquí. No aparece en
    el esquema OpenAPI: el contrato solo cubre los cinco endpoints de TASK-018.
    """
    return {"disponible": True}


# ---------------------------------------------------------------------------
# Rutas estáticas (antes que la genérica, DEC-013)
# ---------------------------------------------------------------------------

@router.get("/pendientes", response_model=RespuestaPendientes)
def listar_pendientes() -> dict | JSONResponse:
    """Lista las ofertas con texto pendientes de embedding o de encaje.

    Solo incluye ofertas con ``texto_libre`` no vacío: las purgadas o en
    ``sin_ficha`` no se listan (REQ-014, ALT-018). Sin perfil activo solo se
    listan las pendientes de embedding, sin inventar pendientes de encaje
    (ALT-001).

    Returns:
        El ``perfil_activo`` vigente y la lista de ``Pendiente``, o un error
        con el modelo común.
    """
    estado = _estado_app()
    config = estado.get("config_encaje")
    repositorio = estado.get("repositorio_encaje")
    adaptador = estado.get("adaptador_lectura_encaje")
    cliente_perfil = estado.get("cliente_perfil")
    servicio = estado.get("servicio_puntuacion")
    cliente_ollama = estado.get("cliente_ollama")
    if _faltan(
        config,
        repositorio,
        adaptador,
        cliente_perfil,
        servicio,
        cliente_ollama,
    ):
        return _error(
            503, SERVICIO_NO_DISPONIBLE, "El encaje no está disponible."
        )

    try:
        perfil = cliente_perfil.obtener_perfil_activo()
    except ErrorPerfil:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudo consultar el perfil activo.",
        )

    modelo_embeddings = config.ollama.modelo_embeddings
    try:
        version_modelo = cliente_ollama.obtener_digest(modelo_embeddings)
    except ErrorOllama:
        # Sin digest no se puede afirmar que el embedding esté al día: se
        # informa de las ofertas como pendientes de embedding (ALT-005).
        version_modelo = ""

    try:
        ofertas = adaptador.escanear_ofertas_con_embedding(
            modelo_embeddings, version_modelo
        )
    except ErrorAccesoOfertas:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudieron leer las ofertas.",
        )

    version = perfil.version_activa
    pendientes: list[Pendiente] = []
    for oferta in ofertas:
        sin_embedding = not oferta.tiene_embedding
        sin_encaje = False
        if version >= 1:
            try:
                entrada = repositorio.leer_encaje(
                    _clave_cache(
                        oferta.comunidad, oferta.codigo, version, config
                    ),
                    servicio.texto_hash(oferta),
                    tiene_texto=True,
                )
            except ErrorAlmacenamiento:
                return _error(
                    500,
                    ERROR_ALMACENAMIENTO,
                    "No se pudo consultar la caché del encaje.",
                )
            sin_encaje = entrada is None

        if not sin_embedding and not sin_encaje:
            continue
        if sin_embedding and sin_encaje:
            estado_pendiente = ESTADO_PENDIENTE_AMBOS
        elif sin_embedding:
            estado_pendiente = ESTADO_PENDIENTE_SIN_EMBEDDING
        else:
            estado_pendiente = ESTADO_PENDIENTE_SIN_ENCAJE
        pendientes.append(
            Pendiente(
                comunidad=oferta.comunidad,
                codigo=oferta.codigo,
                estado=estado_pendiente,
                tiene_texto=True,
            )
        )

    return asdict(
        RespuestaPendientes(perfil_activo=version, pendientes=pendientes)
    )


@router.post("/recalcular", response_model=None)
async def recalcular_encaje(request: Request) -> JSONResponse:
    """Encola un recálculo masivo de encajes para la versión activa.

    El cuerpo es opcional; ``{"forzar": true}`` invalida solo las entradas de
    la versión activa, del modelo y de la versión de prompt actuales (REQ-010).
    Con una tarea ya en curso devuelve su identificador sin arrancar otra
    (ALT-008) y sin perfil activo responde ``200`` sin encolar nada (ALT-001).

    Returns:
        ``202`` con el ``id`` de la tarea nueva o en curso, ``200`` sin perfil
        o un error con el modelo común.
    """
    estado = _estado_app()
    tarea = estado.get("tarea_recalc")
    cliente_perfil = estado.get("cliente_perfil")
    if tarea is None or cliente_perfil is None:
        return _error(
            503, SERVICIO_NO_DISPONIBLE, "El encaje no está disponible."
        )

    forzar = await _leer_forzar(request)

    try:
        perfil = cliente_perfil.obtener_perfil_activo()
    except ErrorPerfil:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudo consultar el perfil activo.",
        )

    if perfil.version_activa < 1:
        return JSONResponse(
            status_code=200,
            content={
                "id": None,
                "perfil_activo": 0,
                "mensaje": (
                    "No hay perfil activo; no se encola ningún recálculo."
                ),
            },
        )

    resultado = await tarea.lanzar(forzar=forzar)
    if resultado.sin_perfil:
        return JSONResponse(
            status_code=200,
            content={
                "id": None,
                "perfil_activo": 0,
                "mensaje": (
                    "No hay perfil activo; no se encola ningún recálculo."
                ),
            },
        )
    if resultado.id_tarea is None:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudo encolar el recálculo del encaje.",
        )

    return JSONResponse(
        status_code=202,
        content={
            "id": resultado.id_tarea,
            "perfil_activo": resultado.version_perfil,
            "en_curso": resultado.en_curso,
        },
    )


@router.get("/tareas/{id}", response_model=EstadoTarea)
def consultar_tarea(id: str) -> dict | JSONResponse:
    """Consulta el estado y el progreso de una tarea de fondo.

    Args:
        id: Identificador de la tarea.

    Returns:
        El ``EstadoTarea`` o ``404`` si el identificador no existe (REQ-013).
    """
    repositorio = _estado_app().get("repositorio_encaje")
    if repositorio is None:
        return _error(
            503, SERVICIO_NO_DISPONIBLE, "El encaje no está disponible."
        )

    try:
        estado_tarea = repositorio.consultar_tarea(id)
    except ErrorAlmacenamiento:
        return _error(
            500,
            ERROR_ALMACENAMIENTO,
            "No se pudo consultar la tarea del encaje.",
        )
    if estado_tarea is None:
        return _error(404, TAREA_NO_ENCONTRADA, "La tarea no existe.")
    return asdict(estado_tarea)


# ---------------------------------------------------------------------------
# Ruta genérica de la oferta (después de las estáticas, DEC-013)
# ---------------------------------------------------------------------------

@router.get("/{comunidad}/{codigo}", response_model=Encaje)
def consultar_encaje(
    comunidad: str,
    codigo: str,
    version_perfil: str | None = None,
) -> dict | JSONResponse:
    """Devuelve el encaje cacheado de una oferta sin llamar a Ollama.

    Consulta la versión activa del perfil o la indicada en ``version_perfil``
    (entero mayor o igual que 1). Si la oferta fue purgada y existe una entrada
    evaluable, la devuelve como histórico con el ``perfil_activo`` actual, sin
    borrarla ni sobrescribirla (ALT-018). Sin perfil activo devuelve ``200``
    informativo (DEC-011).

    Returns:
        El ``Encaje``, ``400`` con el parámetro inválido, ``404`` sin caché o
        un error con el modelo común.
    """
    estado = _estado_app()
    config = estado.get("config_encaje")
    repositorio = estado.get("repositorio_encaje")
    adaptador = estado.get("adaptador_lectura_encaje")
    cliente_perfil = estado.get("cliente_perfil")
    servicio = estado.get("servicio_puntuacion")
    if _faltan(config, repositorio, adaptador, cliente_perfil, servicio):
        return _error(
            503, SERVICIO_NO_DISPONIBLE, "El encaje no está disponible."
        )

    version_solicitada, error = _leer_version_perfil(version_perfil)
    if error is not None:
        return error

    try:
        perfil = cliente_perfil.obtener_perfil_activo()
    except ErrorPerfil:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudo consultar el perfil activo.",
        )

    try:
        oferta = adaptador.leer_oferta(comunidad, codigo)
    except ErrorAccesoOfertas:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudieron leer las ofertas.",
        )
    if oferta is None:
        return _error(404, OFERTA_NO_ENCONTRADA, "La oferta no existe.")

    if version_solicitada is None and perfil.version_activa < 1:
        return asdict(
            _encaje_sin_perfil(comunidad, codigo, oferta, config, servicio)
        )

    version = (
        version_solicitada
        if version_solicitada is not None
        else perfil.version_activa
    )
    try:
        entrada = repositorio.leer_encaje(
            _clave_cache(comunidad, codigo, version, config),
            servicio.texto_hash(oferta),
            servicio.es_evaluable(oferta),
        )
    except ErrorAlmacenamiento:
        return _error(
            500,
            ERROR_ALMACENAMIENTO,
            "No se pudo consultar la caché del encaje.",
        )

    if entrada is None:
        return _error(
            404,
            ENCAJE_NO_ENCONTRADO,
            (
                "No hay encaje cacheado para la versión solicitada; "
                "debe calcularse primero."
            ),
        )

    return asdict(_encaje_desde_entrada(entrada, perfil.version_activa))


@router.post("/{comunidad}/{codigo}", response_model=Encaje)
def calcular_encaje(comunidad: str, codigo: str) -> dict | JSONResponse:
    """Calcula el encaje de una oferta o devuelve el cacheado.

    Sin perfil activo devuelve ``200`` con ``perfil_activo: 0`` y
    ``puntuacion: null`` (ALT-001); con la oferta no evaluable, ``200`` con
    ``evaluable: false`` sin invocar Ollama (ALT-002); con la oferta purgada y
    una entrada evaluable, su histórico sin sobrescribirlo (ALT-018).

    Returns:
        El ``Encaje``, ``404`` si la oferta no existe o un error con el modelo
        común (``OLLAMA_NO_DISPONIBLE``, ``MOTOR_OCUPADO`` y
        ``RESPUESTA_MODELO_INVALIDA``).
    """
    estado = _estado_app()
    config = estado.get("config_encaje")
    repositorio = estado.get("repositorio_encaje")
    adaptador = estado.get("adaptador_lectura_encaje")
    cliente_perfil = estado.get("cliente_perfil")
    servicio = estado.get("servicio_puntuacion")
    if _faltan(config, repositorio, adaptador, cliente_perfil, servicio):
        return _error(
            503, SERVICIO_NO_DISPONIBLE, "El encaje no está disponible."
        )

    try:
        perfil = cliente_perfil.obtener_perfil_activo()
    except ErrorPerfil:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudo consultar el perfil activo.",
        )

    try:
        oferta = adaptador.leer_oferta(comunidad, codigo)
    except ErrorAccesoOfertas:
        return _error(
            503,
            SERVICIO_NO_DISPONIBLE,
            "No se pudieron leer las ofertas.",
        )
    if oferta is None:
        return _error(404, OFERTA_NO_ENCONTRADA, "La oferta no existe.")

    if perfil.version_activa < 1:
        return asdict(
            _encaje_sin_perfil(comunidad, codigo, oferta, config, servicio)
        )

    version = perfil.version_activa
    clave = _clave_cache(comunidad, codigo, version, config)
    try:
        entrada = repositorio.leer_encaje(
            clave,
            servicio.texto_hash(oferta),
            servicio.es_evaluable(oferta),
        )
    except ErrorAlmacenamiento:
        return _error(
            500,
            ERROR_ALMACENAMIENTO,
            "No se pudo consultar la caché del encaje.",
        )

    if entrada is not None:
        return asdict(_encaje_desde_entrada(entrada, version))

    try:
        resultado = servicio.puntuar(
            _perfil_para_puntuar(perfil, version),
            oferta,
            esperar=False,
        )
    except ErrorOllama as error:
        if error.motivo == MOTIVO_OCUPADO:
            return _error(
                503,
                MOTOR_OCUPADO,
                (
                    "El servicio de inferencia está ocupado por una tarea "
                    "masiva; reintenta más tarde."
                ),
                {"reintentar_en_segundos": int(config.sondeo.cadencia_segundos)},
            )
        return _error(
            503,
            OLLAMA_NO_DISPONIBLE,
            (
                "El servicio de inferencia no está disponible o falta el "
                "modelo; la operación queda pendiente."
            ),
        )
    except ErrorPuntuacion:
        return _error(
            500,
            RESPUESTA_MODELO_INVALIDA,
            "El modelo no devolvió una puntuación válida tras reintentar.",
        )
    except ErrorAlmacenamiento:
        return _error(
            500,
            ERROR_ALMACENAMIENTO,
            "No se pudo guardar el encaje en la caché.",
        )

    if resultado.evaluable:
        try:
            repositorio.guardar_encaje(clave, resultado)
        except ErrorAlmacenamiento:
            return _error(
                500,
                ERROR_ALMACENAMIENTO,
                "No se pudo guardar el encaje en la caché.",
            )

    return asdict(
        _encaje_desde_resultado(
            comunidad, codigo, version, config, resultado
        )
    )


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _estado_app() -> dict:
    """Devuelve el ``app_state`` vigente (import diferido, sin ciclos)."""
    from source.api.main import app_state

    return app_state


def _faltan(*valores: object) -> bool:
    """Indica si alguno de los servicios necesarios no está inicializado."""
    return any(valor is None for valor in valores)


def _error(
    status_code: int,
    codigo: str,
    mensaje: str,
    detalles: Any | None = None,
) -> JSONResponse:
    """Arma una respuesta de error con el modelo común."""
    return JSONResponse(
        status_code=status_code,
        content=asdict(
            ErrorComun(codigo=codigo, mensaje=mensaje, detalles=detalles)
        ),
    )


def _leer_version_perfil(
    valor: str | None,
) -> tuple[int | None, JSONResponse | None]:
    """Parsea ``version_perfil`` a mano para responder ``400`` (no ``422``).

    Args:
        valor: Cadena recibida en el parámetro de consulta, o ``None``.

    Returns:
        La versión válida o ``None``, y la respuesta ``400`` si no lo es.
    """
    if valor is None:
        return None, None
    texto = valor.strip()
    try:
        version = int(texto)
    except (TypeError, ValueError):
        return None, _error(
            400,
            PARAMETRO_INVALIDO,
            (
                "El parámetro version_perfil debe ser un entero mayor o "
                "igual que 1."
            ),
            {"version_perfil": valor},
        )
    if version < 1:
        return None, _error(
            400,
            PARAMETRO_INVALIDO,
            (
                "El parámetro version_perfil debe ser un entero mayor o "
                "igual que 1."
            ),
            {"version_perfil": valor},
        )
    return version, None


async def _leer_forzar(request: Request) -> bool:
    """Lee el ``forzar`` opcional del cuerpo de ``POST /recalcular``.

    Un cuerpo ausente, vacío o no válido equivale a ``forzar = false``; el
    endpoint no devuelve ``422`` por el cuerpo.
    """
    try:
        cuerpo = await request.body()
    except Exception:
        return False
    if not cuerpo:
        return False
    try:
        datos = json.loads(cuerpo)
    except (TypeError, ValueError):
        return False
    if isinstance(datos, dict):
        return datos.get("forzar") is True
    return False


def _clave_cache(
    comunidad: str,
    codigo: str,
    version: int,
    config: object,
) -> ClaveCache:
    """Compone la clave de cinco campos de una oferta y una versión."""
    return ClaveCache(
        comunidad=comunidad,
        codigo=codigo,
        version_perfil=version,
        modelo_encaje=config.ollama.modelo_encaje,
        version_prompt=VERSION_PROMPT,
    )


def _perfil_para_puntuar(perfil: object, version: int) -> dict:
    """Compone el perfil que consume el servicio de puntuación."""
    contenido = getattr(perfil, "perfil", None)
    if contenido is None:
        return {"version_perfil": version}
    datos = asdict(contenido)
    datos["version_perfil"] = version
    return datos


def _encaje_sin_perfil(
    comunidad: str,
    codigo: str,
    oferta: OfertaLeida,
    config: object,
    servicio: object,
) -> Encaje:
    """Arma la respuesta ``200`` informativa de la ausencia de perfil."""
    return Encaje(
        comunidad=comunidad,
        codigo=codigo,
        perfil_activo=0,
        version_perfil=0,
        modelo=config.ollama.modelo_encaje,
        version_prompt=VERSION_PROMPT,
        evaluable=servicio.es_evaluable(oferta),
        puntuacion=None,
        motivo=(
            "No hay un perfil activo; no se puede calcular el encaje de la "
            "oferta."
        ),
        creado_en=_ahora(),
    )


def _encaje_desde_entrada(entrada: object, perfil_activo: int) -> Encaje:
    """Arma el ``Encaje`` de una entrada cacheada (incluido el histórico)."""
    return Encaje(
        comunidad=entrada.clave.comunidad,
        codigo=entrada.clave.codigo,
        perfil_activo=perfil_activo,
        version_perfil=entrada.clave.version_perfil,
        modelo=entrada.clave.modelo_encaje,
        version_prompt=entrada.clave.version_prompt,
        evaluable=entrada.evaluable,
        puntuacion=entrada.puntuacion,
        motivo=entrada.motivo,
        creado_en=entrada.creado_en,
    )


def _encaje_desde_resultado(
    comunidad: str,
    codigo: str,
    version: int,
    config: object,
    resultado: ResultadoEncaje,
) -> Encaje:
    """Arma el ``Encaje`` de una puntuación recién calculada."""
    return Encaje(
        comunidad=comunidad,
        codigo=codigo,
        perfil_activo=version,
        version_perfil=version,
        modelo=config.ollama.modelo_encaje,
        version_prompt=VERSION_PROMPT,
        evaluable=resultado.evaluable,
        puntuacion=resultado.puntuacion,
        motivo=resultado.motivo,
        creado_en=_ahora(),
    )


def _ahora() -> str:
    """Devuelve la marca temporal actual en ISO 8601 UTC."""
    return datetime.now(timezone.utc).isoformat()
