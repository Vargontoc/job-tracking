"""Pruebas unitarias de los modelos y DTOs del perfil (TASK-005)."""

import json
from dataclasses import asdict

import pytest

from source.api.perfil.models import (
    CAMPOS_LISTA,
    CONFLICTO_VERSION,
    ERROR_ALMACENAMIENTO,
    PARAMETRO_INVALIDO,
    PERFIL_NO_ENCONTRADO,
    SERVICIO_NO_DISPONIBLE,
    VALIDACION_ERROR,
    ContenidoPerfil,
    EntradaHistorial,
    ErrorComun,
    ErrorValidacionCampo,
    PerfilVersion,
    RespuestaActivo,
    RespuestaGuardado,
    RespuestaValidacion,
    RespuestaVersiones,
    contenido_a_json,
    contenido_desde_json,
)


# ---------------------------------------------------------------------------
# Serialización del contenido
# ---------------------------------------------------------------------------

def test_serializacion_conserva_tildes_y_enes_sin_escapes() -> None:
    """El JSON conserva "Técnico", "Santander" y "Preferencia por teletrabajo"."""
    perfil = ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        criterios="Preferencia por teletrabajo",
    )

    texto = contenido_a_json(perfil)

    assert "Técnico" in texto
    assert "Santander" in texto
    assert "Preferencia por teletrabajo" in texto
    assert "\\u" not in texto
    assert json.loads(texto)["criterios"] == "Preferencia por teletrabajo"


def test_serializacion_incluye_las_seis_listas_y_criterios() -> None:
    """El objeto serializado tiene exactamente los siete campos del perfil."""
    perfil = ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python", "remoto"],
        criterios="Preferencia por teletrabajo",
    )

    datos = json.loads(contenido_a_json(perfil))

    assert set(datos) == {"sectores", "municipios", "provincias", "contrato",
                          "jornada", "palabras_clave", "criterios"}
    assert datos["palabras_clave"] == ["Python", "remoto"]
    assert datos["municipios"] == ["Santander"]


def test_deserializacion_conserva_todo_el_contenido() -> None:
    """Serializar y leer de nuevo devuelve el mismo contenido."""
    perfil = ContenidoPerfil(
        sectores=["Técnico", "Administración"],
        municipios=["Santander", "Torrelavega"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python", "remoto"],
        criterios="Preferencia por puestos con posibilidad de teletrabajo.",
    )

    assert contenido_desde_json(contenido_a_json(perfil)) == perfil


def test_deserializacion_de_claves_ausentes_devuelve_vacios() -> None:
    """Las claves ausentes se leen como lista vacía y `criterios` vacío (DEC-002)."""
    perfil = contenido_desde_json('{"sectores": ["Técnico"]}')

    assert perfil.sectores == ["Técnico"]
    assert perfil.municipios == []
    assert perfil.provincias == []
    assert perfil.contrato == []
    assert perfil.jornada == []
    assert perfil.palabras_clave == []
    assert perfil.criterios == ""


def test_deserializacion_de_objeto_vacio_devuelve_contenido_vacio() -> None:
    """Un objeto JSON vacío devuelve todas las listas vacías y `criterios` vacío."""
    perfil = contenido_desde_json("{}")

    for campo in CAMPOS_LISTA:
        assert getattr(perfil, campo) == []
    assert perfil.criterios == ""


def test_deserializacion_de_json_que_no_es_objeto_falla() -> None:
    """Un JSON que no es un objeto se rechaza como contenido inválido."""
    with pytest.raises(ValueError):
        contenido_desde_json('["Técnico"]')


def test_deserializacion_de_campo_de_lista_con_tipo_incorrecto_falla() -> None:
    """Un campo de lista que no es lista se rechaza identificando el campo."""
    with pytest.raises(ValueError, match="sectores"):
        contenido_desde_json('{"sectores": "Técnico"}')


def test_listas_por_defecto_no_se_comparten_entre_instancias() -> None:
    """Dos contenidos vacíos no comparten las mismas listas."""
    primero = ContenidoPerfil()
    segundo = ContenidoPerfil()

    primero.sectores.append("Técnico")

    assert primero.sectores == ["Técnico"]
    assert segundo.sectores == []


# ---------------------------------------------------------------------------
# DTOs de versión y de historial
# ---------------------------------------------------------------------------

def test_dto_de_version_expone_numero_fecha_y_contenido_completo() -> None:
    """PerfilVersion expone `version`, `creado_en` y el contenido completo."""
    contenido = ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python"],
        criterios="",
    )

    version = PerfilVersion(
        version=3,
        creado_en="2026-11-22T09:15:00Z",
        perfil=contenido,
    )

    datos = asdict(version)

    assert set(datos) == {"version", "creado_en", "perfil"}
    assert datos["version"] == 3
    assert datos["creado_en"] == "2026-11-22T09:15:00Z"
    assert datos["perfil"] == asdict(contenido)
    assert datos["perfil"]["sectores"] == ["Técnico"]


def test_dto_de_historial_expone_version_fecha_y_activa() -> None:
    """EntradaHistorial expone `version`, `creado_en` y `activa`."""
    entrada = EntradaHistorial(
        version=5,
        creado_en="2026-11-24T08:00:00Z",
        activa=True,
    )

    assert asdict(entrada) == {
        "version": 5,
        "creado_en": "2026-11-24T08:00:00Z",
        "activa": True,
    }


# ---------------------------------------------------------------------------
# DTOs de respuesta de las operaciones
# ---------------------------------------------------------------------------

def test_respuesta_activo_expone_version_activa_y_perfil() -> None:
    """RespuestaActivo expone `version_activa` y `perfil`, que puede ser nulo."""
    contenido = ContenidoPerfil(sectores=["Técnico"], criterios="Remoto")

    con_perfil = RespuestaActivo(version_activa=5, perfil=contenido)
    sin_perfil = RespuestaActivo()

    assert set(asdict(con_perfil)) == {"version_activa", "perfil"}
    assert asdict(con_perfil)["perfil"]["criterios"] == "Remoto"
    assert sin_perfil.version_activa == 0
    assert sin_perfil.perfil is None
    assert asdict(sin_perfil)["perfil"] is None


def test_respuesta_versiones_expone_version_activa_y_versiones() -> None:
    """RespuestaVersiones expone `version_activa` y la lista de entradas."""
    respuesta = RespuestaVersiones(
        version_activa=2,
        versiones=[
            EntradaHistorial(version=1, creado_en="2026-11-20T10:00:00Z"),
            EntradaHistorial(version=2, creado_en="2026-11-21T11:30:00Z", activa=True),
        ],
    )

    datos = asdict(respuesta)

    assert set(datos) == {"version_activa", "versiones"}
    assert datos["version_activa"] == 2
    assert [entrada["version"] for entrada in datos["versiones"]] == [1, 2]
    assert [entrada["activa"] for entrada in datos["versiones"]] == [False, True]


def test_respuesta_versiones_sin_perfil_devuelve_lista_vacia() -> None:
    """Sin perfil, el historial se representa con una lista vacía (ALT-001)."""
    respuesta = RespuestaVersiones()

    assert respuesta.version_activa == 0
    assert respuesta.versiones == []


def test_respuesta_guardado_expone_version_activa_y_perfil() -> None:
    """RespuestaGuardado expone `version_activa` y el contenido activado."""
    respuesta = RespuestaGuardado(
        version_activa=1,
        perfil=ContenidoPerfil(sectores=["Técnico"], criterios="Teletrabajo"),
    )

    datos = asdict(respuesta)

    assert set(datos) == {"version_activa", "perfil"}
    assert datos["version_activa"] == 1
    assert datos["perfil"]["sectores"] == ["Técnico"]


# ---------------------------------------------------------------------------
# Modelo de error común y resultado de validación
# ---------------------------------------------------------------------------

def test_error_comun_expone_codigo_mensaje_y_detalles_nulo() -> None:
    """ErrorComun expone `codigo`, `mensaje` y `detalles`, nulo por defecto."""
    error = ErrorComun(
        codigo=PERFIL_NO_ENCONTRADO,
        mensaje="La versión solicitada no existe.",
    )

    assert set(asdict(error)) == {"codigo", "mensaje", "detalles"}
    assert error.codigo == "PERFIL_NO_ENCONTRADO"
    assert error.mensaje == "La versión solicitada no existe."
    assert error.detalles is None


def test_error_comun_admite_detalles() -> None:
    """ErrorComun puede llevar información adicional en `detalles`."""
    error = ErrorComun(
        codigo=VALIDACION_ERROR,
        mensaje="El borrador tiene errores de validación.",
        detalles=["El campo 'criterios' supera la longitud máxima permitida."],
    )

    assert error.detalles == [
        "El campo 'criterios' supera la longitud máxima permitida."
    ]


def test_respuesta_validacion_incluye_la_lista_de_campos_con_error() -> None:
    """RespuestaValidacion lleva `valido` y la lista de errores por campo (ALT-004)."""
    respuesta = RespuestaValidacion(
        valido=False,
        errores=[
            ErrorValidacionCampo(
                campo="criterios",
                mensaje="El campo supera la longitud máxima permitida.",
            ),
            ErrorValidacionCampo(
                campo="sectores",
                mensaje="El campo supera la longitud máxima permitida por entrada.",
            ),
        ],
    )

    datos = asdict(respuesta)

    assert set(datos) == {"valido", "errores"}
    assert datos["valido"] is False
    assert [error["campo"] for error in datos["errores"]] == ["criterios", "sectores"]
    assert datos["errores"][0]["mensaje"] == "El campo supera la longitud máxima permitida."


def test_respuesta_validacion_valida_no_tiene_errores() -> None:
    """Un borrador válido se representa con `valido: true` y sin errores."""
    respuesta = RespuestaValidacion(valido=True)

    assert respuesta.valido is True
    assert respuesta.errores == []


# ---------------------------------------------------------------------------
# Constantes del modelo de error común
# ---------------------------------------------------------------------------

def test_constantes_de_codigos_de_error_del_diseno() -> None:
    """Los códigos de error son los literales del modelo de error común."""
    assert VALIDACION_ERROR == "VALIDACION_ERROR"
    assert PARAMETRO_INVALIDO == "PARAMETRO_INVALIDO"
    assert PERFIL_NO_ENCONTRADO == "PERFIL_NO_ENCONTRADO"
    assert CONFLICTO_VERSION == "CONFLICTO_VERSION"
    assert ERROR_ALMACENAMIENTO == "ERROR_ALMACENAMIENTO"
    assert SERVICIO_NO_DISPONIBLE == "SERVICIO_NO_DISPONIBLE"


def test_campos_lista_son_las_seis_listas_de_sup_d() -> None:
    """CAMPOS_LISTA enumera los seis campos estructurados del perfil."""
    assert CAMPOS_LISTA == (
        "sectores",
        "municipios",
        "provincias",
        "contrato",
        "jornada",
        "palabras_clave",
    )
