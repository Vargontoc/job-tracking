"""Endpoints del perfil de búsqueda bajo el prefijo ``/perfil``.

Expone la consulta del perfil activo, del historial y de una versión concreta,
el guardado de una versión nueva, el rollback a una versión anterior y la
validación previa de un borrador, que no crea ninguna versión.

El router se registra siempre en la aplicación, también cuando el perfil no
está disponible: son sus endpoints los que responden 503 mientras la
inicialización del perfil no haya ido bien (DEC-008).

Todas las respuestas de error usan el modelo de error común del diseño
``{codigo, mensaje, detalles}`` (constantes de ``models.py``), no el ``detail``
de ``HTTPException``.
"""

from __future__ import annotations

import json
from dataclasses import asdict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.connection import ErrorAlmacenamiento
from source.api.perfil.models import (
    CAMPOS_LISTA,
    CONFLICTO_VERSION,
    ERROR_ALMACENAMIENTO,
    PARAMETRO_INVALIDO,
    PERFIL_NO_ENCONTRADO,
    SERVICIO_NO_DISPONIBLE,
    VALIDACION_ERROR,
    ContenidoPerfil,
    ErrorComun,
    PerfilVersion,
    RespuestaActivo,
    RespuestaGuardado,
    RespuestaValidacion,
    RespuestaVersiones,
)
from source.api.perfil.normalizer import normalizar_contenido
from source.api.perfil.repository import (
    ConflictoVersion,
    PerfilInexistente,
    RepositorioPerfil,
    VersionInexistente,
)
from source.api.perfil.validator import (
    comprobar_tamano_payload,
    sin_cambios,
    validar,
)

router = APIRouter(prefix="/perfil", tags=["perfil"])


# ---------------------------------------------------------------------------
# Helpers internos
# ---------------------------------------------------------------------------


def _respuesta_error(
    status_code: int,
    codigo: str,
    mensaje: str,
    detalles: object | None = None,
) -> JSONResponse:
    """Arma una respuesta de error con el modelo común del diseño.

    Args:
        status_code: Código HTTP de la respuesta (400, 404, 500 o 503).
        codigo: Identificador corto del error (constante de ``models.py``).
        mensaje: Descripción legible del error.
        detalles: Información adicional opcional; ``None`` por defecto.

    Returns:
        La respuesta JSON con ``codigo``, ``mensaje`` y ``detalles`` en la raíz.
    """
    return JSONResponse(
        status_code=status_code,
        content=asdict(
            ErrorComun(codigo=codigo, mensaje=mensaje, detalles=detalles)
        ),
    )


def _repositorio_disponible() -> RepositorioPerfil | None:
    """Recupera el repositorio del perfil desde ``app_state``.

    Reproduce el patrón de ``historico/routes.py`` y ``listado/routes.py``: se lee
    el estado compartido en la propia llamada. Devuelve ``None`` si el perfil no
    está disponible por un fallo de inicialización o si falta el repositorio.
    """
    from source.api.main import app_state

    if not app_state.get("perfil_disponible"):
        return None
    return app_state.get("repositorio_perfil")


def _no_disponible() -> JSONResponse:
    """Respuesta 503 del perfil no disponible (DEC-008)."""
    return _respuesta_error(
        503,
        SERVICIO_NO_DISPONIBLE,
        "El perfil no está disponible. Comprueba la configuración.",
    )


def _perfil_disponible() -> bool:
    """Indica si el perfil se inicializó correctamente en el arranque.

    La validación previa no toca el repositorio, así que solo necesita la marca
    de disponibilidad que deja el ``lifespan`` en ``app_state`` (DEC-008).
    """
    from source.api.main import app_state

    return bool(app_state.get("perfil_disponible"))


def _error_almacenamiento() -> JSONResponse:
    """Respuesta 500 ante un fallo de lectura del almacenamiento del perfil."""
    return _respuesta_error(
        500,
        ERROR_ALMACENAMIENTO,
        "No se pudo leer el almacenamiento del perfil.",
    )


def _error_almacenamiento_escritura() -> JSONResponse:
    """Respuesta 500 ante un fallo de escritura del almacenamiento del perfil."""
    return _respuesta_error(
        500,
        ERROR_ALMACENAMIENTO,
        "No se pudo guardar la nueva versión del perfil.",
    )


def _configuracion() -> ConfigPerfil:
    """Recupera la configuración del perfil desde ``app_state``.

    Los límites de validación y el tamaño máximo de payload vienen de la
    configuración cargada en el arranque (NFR-005); si no está disponible se
    usan los valores por defecto, que son los mismos del diseño.
    """
    from source.api.main import app_state

    return app_state.get("config_perfil") or ConfigPerfil()


def _contenido_desde_perfil(datos: object) -> ContenidoPerfil:
    """Convierte el campo ``perfil`` del cuerpo en el contenido del borrador.

    Acepta las claves ausentes como lista vacía o cadena vacía (DEC-002), pero
    exige que las listas sean listas de texto y que ``criterios`` sea texto, de
    modo que un tipo incorrecto se responda con 400 y no provoque un fallo
    interno.

    Args:
        datos: Valor de la clave ``perfil`` del cuerpo JSON.

    Returns:
        El contenido del borrador, sin normalizar.

    Lanza:
        TypeError: si el valor no es un objeto o un campo tiene un tipo
            incorrecto.
    """
    if not isinstance(datos, dict):
        raise TypeError("El campo 'perfil' debe ser un objeto JSON.")

    listas: dict[str, list[str]] = {}
    for campo in CAMPOS_LISTA:
        valor = datos.get(campo, [])
        if not isinstance(valor, list) or not all(
            isinstance(entrada, str) for entrada in valor
        ):
            raise TypeError(
                f"El campo 'perfil.{campo}' debe ser una lista de texto."
            )
        listas[campo] = list(valor)

    criterios = datos.get("criterios", "")
    if not isinstance(criterios, str):
        raise TypeError("El campo 'perfil.criterios' debe ser texto.")

    return ContenidoPerfil(criterios=criterios, **listas)


def _parsear_version(texto: str) -> int | None:
    """Convierte el parámetro de ruta ``version`` en un entero mayor o igual que 1.

    El parámetro se declara como cadena para parsearlo a mano y responder 400
    (y no el 422 por defecto de FastAPI) cuando no es un entero válido (ALT-002).

    Returns:
        El número de versión, o ``None`` si no es un entero o es menor que 1.
    """
    try:
        numero = int(texto)
    except (TypeError, ValueError):
        return None
    return numero if numero >= 1 else None


# ---------------------------------------------------------------------------
# Endpoints de consulta
# ---------------------------------------------------------------------------


@router.get("/activo", response_model=RespuestaActivo)
def consultar_activo() -> RespuestaActivo | JSONResponse:
    """Devuelve el perfil activo y el número de versión que lo identifica.

    Sin perfil guardado responde 200 con ``version_activa: 0`` y
    ``perfil: null`` (REQ-020, DEC-005, ALT-001). Si el perfil no está
    disponible, responde 503.
    """
    repositorio = _repositorio_disponible()
    if repositorio is None:
        return _no_disponible()

    try:
        activo = repositorio.leer_activo()
    except ErrorAlmacenamiento:
        return _error_almacenamiento()

    if activo is None:
        return RespuestaActivo()
    return RespuestaActivo(
        version_activa=activo.version, perfil=activo.perfil
    )


@router.get("/versiones", response_model=RespuestaVersiones)
def consultar_versiones() -> RespuestaVersiones | JSONResponse:
    """Devuelve el historial completo en orden ascendente, sin el contenido.

    Cada entrada lleva ``version``, ``creado_en`` y ``activa`` (REQ-009). Sin
    perfil guardado responde 200 con ``version_activa: 0`` y ``versiones: []``
    (ALT-001). Si el perfil no está disponible, responde 503.
    """
    repositorio = _repositorio_disponible()
    if repositorio is None:
        return _no_disponible()

    try:
        historial = repositorio.listar_historial()
    except ErrorAlmacenamiento:
        return _error_almacenamiento()

    version_activa = next(
        (entrada.version for entrada in historial if entrada.activa), 0
    )
    return RespuestaVersiones(
        version_activa=version_activa, versiones=historial
    )


@router.get("/versiones/{version}", response_model=PerfilVersion)
def consultar_version(version: str) -> PerfilVersion | JSONResponse:
    """Devuelve el contenido completo de una versión concreta (REQ-010).

    Args:
        version: Número de versión como cadena; se parsea a mano para responder
            400 cuando no es un entero o es menor que 1 (ALT-002).

    Returns:
        200 con ``version``, ``creado_en`` y ``perfil``; 400 si el parámetro no
        es válido; 404 si la versión no existe; 500 si falla la lectura; 503 si
        el perfil no está disponible.
    """
    repositorio = _repositorio_disponible()
    if repositorio is None:
        return _no_disponible()

    numero = _parsear_version(version)
    if numero is None:
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El parámetro 'version' debe ser un entero mayor o igual que 1; "
            f"recibido: {version!r}.",
        )

    try:
        encontrada = repositorio.leer_version(numero)
    except VersionInexistente:
        return _respuesta_error(
            404,
            PERFIL_NO_ENCONTRADO,
            f"La versión {numero} del perfil no existe.",
        )
    except ErrorAlmacenamiento:
        return _error_almacenamiento()

    return encontrada


# ---------------------------------------------------------------------------
# Endpoints de escritura
# ---------------------------------------------------------------------------


@router.post("/versiones", status_code=201, response_model=RespuestaGuardado)
async def guardar_version(request: Request) -> RespuestaGuardado | JSONResponse:
    """Crea una versión nueva del perfil a partir del borrador y la activa.

    El cuerpo lleva ``version_base`` (entero obligatorio; ``0`` en el primer
    guardado) y el objeto ``perfil``. El tamaño del cuerpo se comprueba en bruto
    antes de parsearlo (ALT-003); después se normalizan y validan las listas
    (TASK-006, TASK-007) y se delega en el repositorio la creación y activación
    de la versión en una sola transacción (REQ-011, NFR-002).

    Returns:
        201 con ``version_activa`` y el contenido guardado; 400 si el cuerpo no
        es JSON, falta ``version_base`` o no es entero, o el borrador incumple
        una regla; 409 si ``version_base`` no coincide con la activa (ALT-006,
        ALT-009) o el contenido no cambia respecto al activo (ALT-005); 500 si
        falla el almacenamiento (ALT-010); 503 si el perfil no está disponible.
        Ninguna validación fallida llama al repositorio: no se crea versión.
    """
    repositorio = _repositorio_disponible()
    if repositorio is None:
        return _no_disponible()

    limites = _configuracion()

    cuerpo = await request.body()
    if not comprobar_tamano_payload(
        len(cuerpo), limites.tamano_maximo_payload_bytes
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición supera el tamaño máximo permitido.",
            f"Recibidos {len(cuerpo)} bytes; el máximo es "
            f"{limites.tamano_maximo_payload_bytes} bytes.",
        )

    try:
        datos = json.loads(cuerpo)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición no es un JSON válido.",
        )

    if not isinstance(datos, dict):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición debe ser un objeto JSON.",
        )

    version_base = datos.get("version_base")
    if (
        "version_base" not in datos
        or isinstance(version_base, bool)
        or not isinstance(version_base, int)
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "'version_base' es obligatoria y debe ser un entero.",
        )

    try:
        contenido = _contenido_desde_perfil(datos.get("perfil", {}))
    except TypeError as error:
        return _respuesta_error(400, PARAMETRO_INVALIDO, str(error))

    normalizado = normalizar_contenido(contenido)
    resultado = validar(normalizado, limites)
    if not resultado.valido:
        return _respuesta_error(
            400,
            VALIDACION_ERROR,
            "El borrador del perfil no es válido.",
            [asdict(error) for error in resultado.errores],
        )

    try:
        activo = repositorio.leer_activo()
    except ErrorAlmacenamiento:
        return _error_almacenamiento()

    if activo is not None and sin_cambios(normalizado, activo.perfil):
        return _respuesta_error(
            409,
            CONFLICTO_VERSION,
            "El perfil activo ya contiene esos valores; no se ha creado una "
            "versión nueva.",
        )

    try:
        creada = repositorio.guardar(version_base, normalizado)
    except ConflictoVersion as error:
        return _respuesta_error(409, CONFLICTO_VERSION, str(error))
    except ErrorAlmacenamiento:
        return _error_almacenamiento_escritura()

    return RespuestaGuardado(version_activa=creada.version, perfil=creada.perfil)


@router.post("/rollback", status_code=201, response_model=RespuestaGuardado)
async def rollback_version(
    request: Request,
) -> RespuestaGuardado | JSONResponse:
    """Copia una versión anterior a una versión nueva y la activa.

    El cuerpo lleva solo ``version_base`` (entero obligatorio; debe coincidir
    con la versión activa) y ``version_objetivo`` (entero mayor o igual que 1).
    El cuerpo se parsea y valida a mano, como en el guardado, para responder 400
    y no el 422 por defecto de FastAPI. La existencia del objetivo, el rechazo
    del objetivo ya activo y la comprobación de ``version_base`` los resuelve
    ``RepositorioPerfil.rollback`` dentro de su transacción (ALT-006, ALT-008),
    de modo que no se decide nada fuera de ella.

    Returns:
        201 con ``version_activa`` y el contenido copiado de la versión
        objetivo; 400 si el cuerpo no es JSON, falta alguno de los dos campos,
        no son enteros o ``version_objetivo`` es menor que 1; 404 si la versión
        objetivo no existe (ALT-002) o no hay ningún perfil guardado; 409 si el
        objetivo ya es la activa (REQ-026, ALT-008) o ``version_base`` no
        coincide con la activa (ALT-006); 500 si falla el almacenamiento
        (ALT-010); 503 si el perfil no está disponible (DEC-008). La versión
        original no se modifica (SUP-C, REQ-003) y ningún error crea versión.
    """
    repositorio = _repositorio_disponible()
    if repositorio is None:
        return _no_disponible()

    limites = _configuracion()

    cuerpo = await request.body()
    if not comprobar_tamano_payload(
        len(cuerpo), limites.tamano_maximo_payload_bytes
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición supera el tamaño máximo permitido.",
            f"Recibidos {len(cuerpo)} bytes; el máximo es "
            f"{limites.tamano_maximo_payload_bytes} bytes.",
        )

    try:
        datos = json.loads(cuerpo)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición no es un JSON válido.",
        )

    if not isinstance(datos, dict):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición debe ser un objeto JSON.",
        )

    version_base = datos.get("version_base")
    if (
        "version_base" not in datos
        or isinstance(version_base, bool)
        or not isinstance(version_base, int)
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "'version_base' es obligatoria y debe ser un entero.",
        )

    version_objetivo = datos.get("version_objetivo")
    if (
        "version_objetivo" not in datos
        or isinstance(version_objetivo, bool)
        or not isinstance(version_objetivo, int)
        or version_objetivo < 1
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "'version_objetivo' es obligatoria y debe ser un entero mayor o "
            "igual que 1.",
        )

    try:
        creada = repositorio.rollback(version_base, version_objetivo)
    except VersionInexistente:
        return _respuesta_error(
            404,
            PERFIL_NO_ENCONTRADO,
            f"La versión {version_objetivo} del perfil no existe.",
        )
    except PerfilInexistente:
        return _respuesta_error(
            404,
            PERFIL_NO_ENCONTRADO,
            "No existe ningún perfil guardado.",
        )
    except ConflictoVersion as error:
        return _respuesta_error(409, CONFLICTO_VERSION, str(error))
    except ErrorAlmacenamiento:
        return _error_almacenamiento_escritura()

    return RespuestaGuardado(version_activa=creada.version, perfil=creada.perfil)


@router.post("/validar", response_model=RespuestaValidacion)
async def validar_borrador(
    request: Request,
) -> RespuestaValidacion | JSONResponse:
    """Valida un borrador del perfil sin crear ni activar ninguna versión.

    El cuerpo lleva el mismo objeto ``perfil`` que ``POST /perfil/versiones``,
    sin ``version_base``. El tamaño del cuerpo se comprueba en bruto antes de
    parsearlo (ALT-003); después se normalizan y validan las listas (TASK-006,
    TASK-007). El resultado de la validación es el resultado normal de la
    operación, así que se responde **siempre 200** con ``{valido, errores}``
    y no con el modelo de error común (DEC-011).

    Returns:
        200 con ``valido`` y la lista ``errores`` (cada uno con ``campo`` y
        ``mensaje``), tanto si el borrador es válido como si no; 400 con el
        modelo de error común si el cuerpo no es JSON, no es un objeto, tiene
        tipos incorrectos o supera el tamaño máximo (errores de transporte);
        503 si el perfil no está disponible (DEC-008). No se llama al
        repositorio: no se crea ninguna versión ni cambia la activa (REQ-013).
    """
    if not _perfil_disponible():
        return _no_disponible()

    limites = _configuracion()

    cuerpo = await request.body()
    if not comprobar_tamano_payload(
        len(cuerpo), limites.tamano_maximo_payload_bytes
    ):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición supera el tamaño máximo permitido.",
            f"Recibidos {len(cuerpo)} bytes; el máximo es "
            f"{limites.tamano_maximo_payload_bytes} bytes.",
        )

    try:
        datos = json.loads(cuerpo)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición no es un JSON válido.",
        )

    if not isinstance(datos, dict):
        return _respuesta_error(
            400,
            PARAMETRO_INVALIDO,
            "El cuerpo de la petición debe ser un objeto JSON.",
        )

    try:
        contenido = _contenido_desde_perfil(datos.get("perfil", {}))
    except TypeError as error:
        return _respuesta_error(400, PARAMETRO_INVALIDO, str(error))

    normalizado = normalizar_contenido(contenido)
    return validar(normalizado, limites)
