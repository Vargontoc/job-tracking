"""Pruebas unitarias de los modelos y DTOs del encaje (TASK-005).

Comprueban los campos del DTO ``Encaje`` y la validación de su puntuación y su
motivo; los diez campos y los cinco estados del DTO ``EstadoTarea``; los tres
estados del DTO ``Pendiente``; el modelo de error común con ``detalles`` nulo
por defecto; la respuesta de pendientes; el resultado interno que distingue
«no evaluable» de «puntuado»; y la clave de caché congelada de cinco campos,
que distingue por ``version_prompt`` y es hashable (REQ-005, REQ-006, REQ-009,
REQ-013, REQ-014, SUP-007, SUP-010, DEC-003, DEC-011, DEC-012).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, asdict
from typing import Any

import pytest

from source.api.encaje.models import (
    ENCAJE_NO_ENCONTRADO,
    ESTADO_PENDIENTE_AMBOS,
    ESTADO_PENDIENTE_SIN_EMBEDDING,
    ESTADO_PENDIENTE_SIN_ENCAJE,
    ESTADO_TAREA_CANCELADA,
    ESTADO_TAREA_COMPLETADA,
    ESTADO_TAREA_EN_CURSO,
    ESTADO_TAREA_FALLIDA,
    ESTADO_TAREA_INTERRUMPIDA,
    ESTADOS_PENDIENTE,
    ESTADOS_TAREA,
    MOTOR_OCUPADO,
    OLLAMA_NO_DISPONIBLE,
    RESPUESTA_MODELO_INVALIDA,
    TIPO_TAREA_EMBEDDINGS,
    TIPO_TAREA_RECALC,
    TIPOS_TAREA,
    ClaveCache,
    Encaje,
    ErrorComun,
    EstadoTarea,
    FalloOferta,
    Pendiente,
    ResultadoEncaje,
    RespuestaPendientes,
)

_CAMPOS_ENCAJE = {
    "comunidad",
    "codigo",
    "perfil_activo",
    "version_perfil",
    "modelo",
    "version_prompt",
    "evaluable",
    "puntuacion",
    "motivo",
    "creado_en",
}

_CAMPOS_ESTADO_TAREA = {
    "id",
    "tipo",
    "estado",
    "total",
    "procesadas",
    "exitos",
    "fallos",
    "ofertas_fallidas",
    "creado_en",
    "finalizada_en",
}


def _encaje(**cambios: Any) -> Encaje:
    """Construye un encaje con los valores de referencia y los cambios dados."""
    valores: dict[str, Any] = {
        "comunidad": "Cantabria",
        "codigo": "062026003633",
        "perfil_activo": 3,
        "version_perfil": 3,
        "modelo": "llama3.1:8b",
        "version_prompt": 1,
        "evaluable": True,
        "puntuacion": 7,
        "motivo": "Coincide con el sector y la ubicación.",
        "creado_en": "2026-11-29T10:00:00Z",
    }
    valores.update(cambios)
    return Encaje(**valores)


# ---------------------------------------------------------------------------
# DTO Encaje
# ---------------------------------------------------------------------------

def test_encaje_expone_los_diez_campos_del_diseno() -> None:
    """El DTO Encaje expone exactamente los diez campos de la API del diseño."""
    encaje = _encaje()
    datos = asdict(encaje)

    assert set(datos) == _CAMPOS_ENCAJE
    assert datos["comunidad"] == "Cantabria"
    assert datos["codigo"] == "062026003633"
    assert datos["perfil_activo"] == 3
    assert datos["version_perfil"] == 3
    assert datos["modelo"] == "llama3.1:8b"
    assert datos["version_prompt"] == 1
    assert datos["evaluable"] is True
    assert datos["puntuacion"] == 7
    assert datos["motivo"] == "Coincide con el sector y la ubicación."
    assert datos["creado_en"] == "2026-11-29T10:00:00Z"


@pytest.mark.parametrize("puntuacion", [None, 0, 10])
def test_encaje_admite_puntuacion_nula_o_en_rango(puntuacion: int | None) -> None:
    """La puntuación admite None y los extremos del rango 0–10 (SUP-007)."""
    assert _encaje(puntuacion=puntuacion).puntuacion == puntuacion


@pytest.mark.parametrize("puntuacion", [7.5, 0.5, True, False, -1, 11, "7"])
def test_encaje_rechaza_puntuacion_fraccionada_booleana_o_fuera_de_rango(
    puntuacion: Any,
) -> None:
    """Una puntuación fraccionada, booleana o fuera de 0–10 se rechaza."""
    with pytest.raises(ValueError):
        _encaje(puntuacion=puntuacion)


@pytest.mark.parametrize("motivo", [None, "", "   "])
def test_encaje_rechaza_motivo_nulo_o_vacio(motivo: Any) -> None:
    """El motivo no admite None ni una cadena vacía (REQ-006, DEC-011)."""
    with pytest.raises(ValueError):
        _encaje(motivo=motivo)


# ---------------------------------------------------------------------------
# DTO EstadoTarea
# ---------------------------------------------------------------------------

def test_estado_tarea_expone_sus_diez_campos() -> None:
    """El DTO EstadoTarea expone sus diez campos, con los fallos anidados."""
    tarea = EstadoTarea(
        id="tarea-20261129-abc123",
        tipo=TIPO_TAREA_RECALC,
        estado=ESTADO_TAREA_EN_CURSO,
        total=100,
        procesadas=42,
        exitos=40,
        fallos=2,
        ofertas_fallidas=[
            FalloOferta(
                comunidad="Cantabria",
                codigo="062026003633",
                error=RESPUESTA_MODELO_INVALIDA,
            )
        ],
        creado_en="2026-11-29T10:00:00Z",
    )
    datos = asdict(tarea)

    assert set(datos) == _CAMPOS_ESTADO_TAREA
    assert datos["id"] == "tarea-20261129-abc123"
    assert datos["tipo"] == "recalc"
    assert datos["estado"] == "en_curso"
    assert datos["total"] == 100
    assert datos["procesadas"] == 42
    assert datos["exitos"] == 40
    assert datos["fallos"] == 2
    assert datos["ofertas_fallidas"] == [
        {
            "comunidad": "Cantabria",
            "codigo": "062026003633",
            "error": "RESPUESTA_MODELO_INVALIDA",
        }
    ]
    assert datos["creado_en"] == "2026-11-29T10:00:00Z"
    assert datos["finalizada_en"] is None


@pytest.mark.parametrize("estado", ESTADOS_TAREA)
def test_estado_tarea_admite_los_cinco_estados_previstos(estado: str) -> None:
    """Los cinco estados del diseño son válidos (REQ-013)."""
    tarea = EstadoTarea(id="tarea-1", tipo=TIPO_TAREA_EMBEDDINGS, estado=estado)

    assert tarea.estado == estado


def test_estado_tarea_rechaza_un_estado_no_previsto() -> None:
    """Un estado fuera de los cinco del diseño se rechaza."""
    with pytest.raises(ValueError):
        EstadoTarea(id="tarea-1", tipo=TIPO_TAREA_EMBEDDINGS, estado="pausada")


def test_estado_tarea_rechaza_un_tipo_no_previsto() -> None:
    """Un tipo fuera de ``embeddings`` y ``recalc`` se rechaza."""
    with pytest.raises(ValueError):
        EstadoTarea(id="tarea-1", tipo="purga", estado=ESTADO_TAREA_EN_CURSO)


# ---------------------------------------------------------------------------
# DTO Pendiente y respuesta de pendientes
# ---------------------------------------------------------------------------

def test_pendiente_expone_sus_cuatro_campos() -> None:
    """El DTO Pendiente expone `comunidad`, `codigo`, `estado` y `tiene_texto`."""
    pendiente = Pendiente(
        comunidad="Cantabria",
        codigo="062026003633",
        estado=ESTADO_PENDIENTE_SIN_EMBEDDING,
        tiene_texto=True,
    )

    assert asdict(pendiente) == {
        "comunidad": "Cantabria",
        "codigo": "062026003633",
        "estado": "sin_embedding",
        "tiene_texto": True,
    }


@pytest.mark.parametrize(
    "estado",
    [
        ESTADO_PENDIENTE_SIN_EMBEDDING,
        ESTADO_PENDIENTE_SIN_ENCAJE,
        ESTADO_PENDIENTE_AMBOS,
    ],
)
def test_pendiente_admite_los_tres_estados_previstos(estado: str) -> None:
    """El estado de un pendiente solo admite los tres valores del diseño."""
    assert Pendiente(estado=estado).estado == estado


def test_pendiente_rechaza_un_estado_no_previsto() -> None:
    """Un estado de pendiente fuera de los tres del diseño se rechaza."""
    with pytest.raises(ValueError):
        Pendiente(estado="sin_perfil")


def test_respuesta_pendientes_expone_perfil_activo_y_pendientes() -> None:
    """La respuesta de pendientes expone `perfil_activo` y la lista (REQ-014)."""
    respuesta = RespuestaPendientes(
        perfil_activo=3,
        pendientes=[
            Pendiente(
                comunidad="Cantabria",
                codigo="062026003633",
                estado=ESTADO_PENDIENTE_SIN_EMBEDDING,
                tiene_texto=True,
            ),
            Pendiente(
                comunidad="Cantabria",
                codigo="062026003634",
                estado=ESTADO_PENDIENTE_SIN_ENCAJE,
                tiene_texto=True,
            ),
        ],
    )
    datos = asdict(respuesta)

    assert set(datos) == {"perfil_activo", "pendientes"}
    assert datos["perfil_activo"] == 3
    assert [pendiente["estado"] for pendiente in datos["pendientes"]] == [
        "sin_embedding",
        "sin_encaje",
    ]


def test_respuesta_pendientes_sin_perfil_activo_usa_cero_y_lista_vacia() -> None:
    """Sin perfil activo la respuesta usa `perfil_activo: 0` (ALT-001)."""
    respuesta = RespuestaPendientes()

    assert respuesta.perfil_activo == 0
    assert respuesta.pendientes == []


# ---------------------------------------------------------------------------
# Modelo de error común
# ---------------------------------------------------------------------------

def test_error_comun_expone_codigo_mensaje_y_detalles_nulo_por_defecto() -> None:
    """ErrorComun expone `codigo`, `mensaje` y `detalles`, nulo por defecto."""
    error = ErrorComun(
        codigo=OLLAMA_NO_DISPONIBLE,
        mensaje="Ollama no responde; la operación queda pendiente.",
    )

    assert set(asdict(error)) == {"codigo", "mensaje", "detalles"}
    assert error.codigo == "OLLAMA_NO_DISPONIBLE"
    assert error.mensaje == "Ollama no responde; la operación queda pendiente."
    assert error.detalles is None


def test_error_comun_admite_detalles() -> None:
    """ErrorComun puede llevar información adicional en `detalles`."""
    error = ErrorComun(
        codigo=MOTOR_OCUPADO,
        mensaje="El motor está ocupado; reintentar más tarde.",
        detalles={"reintentar_en_segundos": 60},
    )

    assert error.detalles == {"reintentar_en_segundos": 60}


# ---------------------------------------------------------------------------
# Resultado interno
# ---------------------------------------------------------------------------

def test_resultado_encaje_puntuado_incluye_puntuacion_motivo_y_hash() -> None:
    """Un resultado evaluable y puntuado conserva su puntuación y su hash."""
    resultado = ResultadoEncaje(
        evaluable=True,
        puntuacion=7,
        motivo="Coincide con el sector y la ubicación.",
        texto_hash="hash-del-texto",
    )

    assert resultado.evaluable is True
    assert resultado.puntuacion == 7
    assert resultado.motivo == "Coincide con el sector y la ubicación."
    assert resultado.texto_hash == "hash-del-texto"


def test_resultado_encaje_distingue_la_oferta_no_evaluable() -> None:
    """Una oferta no evaluable lleva puntuación nula, motivo y hash."""
    resultado = ResultadoEncaje(
        evaluable=False,
        puntuacion=None,
        motivo="La oferta no tiene texto evaluable.",
        texto_hash="hash-del-texto-compuesto-vacio",
    )

    assert resultado.evaluable is False
    assert resultado.puntuacion is None
    assert resultado.motivo == "La oferta no tiene texto evaluable."
    assert resultado.texto_hash == "hash-del-texto-compuesto-vacio"


def test_resultado_encaje_no_evaluable_rechaza_puntuacion() -> None:
    """Una oferta no evaluable no puede llevar puntuación."""
    with pytest.raises(ValueError):
        ResultadoEncaje(
            evaluable=False,
            puntuacion=7,
            motivo="La oferta no tiene texto evaluable.",
            texto_hash="hash-del-texto-compuesto-vacio",
        )


def test_resultado_encaje_exige_texto_hash() -> None:
    """El hash del texto es obligatorio, también con texto compuesto vacío."""
    with pytest.raises(ValueError):
        ResultadoEncaje(
            evaluable=False,
            puntuacion=None,
            motivo="La oferta no tiene texto evaluable.",
            texto_hash="",
        )


# ---------------------------------------------------------------------------
# Clave de caché
# ---------------------------------------------------------------------------

def _clave(**cambios: Any) -> ClaveCache:
    """Construye una clave de caché con los valores de referencia."""
    valores: dict[str, Any] = {
        "comunidad": "Cantabria",
        "codigo": "062026003633",
        "version_perfil": 3,
        "modelo_encaje": "llama3.1:8b",
        "version_prompt": 1,
    }
    valores.update(cambios)
    return ClaveCache(**valores)


def test_clave_cache_expone_los_cinco_campos() -> None:
    """La clave de caché expone los cinco campos del diseño (SUP-010)."""
    clave = _clave()

    assert asdict(clave) == {
        "comunidad": "Cantabria",
        "codigo": "062026003633",
        "version_perfil": 3,
        "modelo_encaje": "llama3.1:8b",
        "version_prompt": 1,
    }


def test_dos_claves_con_distinto_version_prompt_son_distintas() -> None:
    """Con los cuatro primeros campos iguales, distinto prompt da otra clave."""
    primera = _clave(version_prompt=1)
    segunda = _clave(version_prompt=2)

    assert primera != segunda
    assert len({primera, segunda}) == 2


def test_claves_iguales_son_iguales_y_hashables() -> None:
    """Dos claves con el mismo contenido son iguales y sirven de clave."""
    primera = _clave()
    segunda = _clave()

    assert primera == segunda
    assert hash(primera) == hash(segunda)
    assert {primera: "cacheado"}[segunda] == "cacheado"


def test_clave_cache_es_inmutable() -> None:
    """La clave congelada no permite modificar sus campos."""
    clave = _clave()

    with pytest.raises(FrozenInstanceError):
        setattr(clave, "version_prompt", 2)


# ---------------------------------------------------------------------------
# Constantes del diseño
# ---------------------------------------------------------------------------

def test_constantes_de_estados_y_tipos_del_diseno() -> None:
    """Los estados, los tipos y los códigos usan los literales del diseño."""
    assert ESTADOS_TAREA == (
        "en_curso",
        "interrumpida",
        "completada",
        "cancelada",
        "fallida",
    )
    assert ESTADOS_PENDIENTE == ("sin_embedding", "sin_encaje", "ambos")
    assert TIPOS_TAREA == ("embeddings", "recalc")
    assert ESTADO_TAREA_EN_CURSO == "en_curso"
    assert ESTADO_TAREA_INTERRUMPIDA == "interrumpida"
    assert ESTADO_TAREA_COMPLETADA == "completada"
    assert ESTADO_TAREA_CANCELADA == "cancelada"
    assert ESTADO_TAREA_FALLIDA == "fallida"
    assert TIPO_TAREA_EMBEDDINGS == "embeddings"
    assert TIPO_TAREA_RECALC == "recalc"
    assert OLLAMA_NO_DISPONIBLE == "OLLAMA_NO_DISPONIBLE"
    assert MOTOR_OCUPADO == "MOTOR_OCUPADO"
    assert RESPUESTA_MODELO_INVALIDA == "RESPUESTA_MODELO_INVALIDA"
    assert ENCAJE_NO_ENCONTRADO == "ENCAJE_NO_ENCONTRADO"
