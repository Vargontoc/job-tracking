"""Pruebas unitarias del validador del perfil (TASK-007)."""

from source.api.perfil.config import ConfigPerfil
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.validator import (
    CAMPO_CONTENIDO_MINIMO,
    ResultadoValidacion,
    comprobar_tamano_payload,
    sin_cambios,
    validar,
)

# Límites pequeños para que los casos de error sean legibles.
LIMITES = ConfigPerfil(
    longitud_maxima_elemento=10,
    maximo_elementos_por_lista=3,
    longitud_maxima_criterios=20,
    tamano_maximo_payload_bytes=100,
)


def _contenido(**campos: object) -> ContenidoPerfil:
    """Contenido del perfil con los campos indicados."""
    return ContenidoPerfil(**campos)


def _campos(resultado: ResultadoValidacion) -> list[str]:
    """Nombres de los campos con error, en el orden en que se acumulan."""
    return [error.campo for error in resultado.errores]


# ---------------------------------------------------------------------------
# Contenido mínimo
# ---------------------------------------------------------------------------

def test_contenido_completamente_vacio_produce_solo_el_error_minimo() -> None:
    """Todas las listas y criterios vacíos: un único error (REQ-017, SUP-F)."""
    resultado = validar(_contenido(), LIMITES)

    assert resultado.valido is False
    assert _campos(resultado) == [CAMPO_CONTENIDO_MINIMO]
    assert resultado.errores[0].mensaje


def test_un_sector_no_vacio_cumple_el_contenido_minimo() -> None:
    """Con un sector no vacío y el resto vacío no falta contenido (REQ-017)."""
    resultado = validar(_contenido(sectores=["Técnico"]), LIMITES)

    assert CAMPO_CONTENIDO_MINIMO not in _campos(resultado)
    assert resultado.valido is True


# ---------------------------------------------------------------------------
# Longitudes, número de elementos y caracteres de control
# ---------------------------------------------------------------------------

def test_una_entrada_por_encima_del_limite_identifica_el_campo() -> None:
    """Una entrada de más de 10 caracteres produce un error de `sectores`."""
    resultado = validar(_contenido(sectores=["Técnico", "x" * 11]), LIMITES)

    assert resultado.valido is False
    assert "sectores" in _campos(resultado)


def test_una_lista_con_mas_elementos_que_el_maximo_identifica_el_campo() -> None:
    """Una lista con cuatro elementos y máximo tres produce un error."""
    resultado = validar(
        _contenido(municipios=["Uno", "Dos", "Tres", "Cuatro"]), LIMITES
    )

    assert resultado.valido is False
    assert "municipios" in _campos(resultado)


def test_criterios_por_encima_del_limite_identifica_el_campo() -> None:
    """`criterios` con más de 20 caracteres produce un error de `criterios`."""
    resultado = validar(_contenido(criterios="x" * 21), LIMITES)

    assert resultado.valido is False
    assert _campos(resultado) == ["criterios"]


def test_una_entrada_con_caracteres_de_control_identifica_el_campo() -> None:
    """Un carácter de control no permitido en una lista produce un error."""
    resultado = validar(_contenido(sectores=["Técnico\x07"]), LIMITES)

    assert resultado.valido is False
    assert "sectores" in _campos(resultado)


# ---------------------------------------------------------------------------
# Acumulación de errores y caso válido
# ---------------------------------------------------------------------------

def test_un_perfil_valido_no_produce_ningun_error() -> None:
    """Un perfil que cumple todas las reglas es válido (REQ-013)."""
    contenido = ContenidoPerfil(
        sectores=["Técnico"],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python"],
        criterios="Remoto",
    )

    resultado = validar(contenido, LIMITES)

    assert resultado.valido is True
    assert resultado.errores == []


def test_varias_reglas_incumplidas_devuelven_todos_los_errores() -> None:
    """Los errores se acumulan en lugar de quedarse con el primero (ALT-004)."""
    contenido = _contenido(
        sectores=["x" * 11],
        municipios=["Uno", "Dos", "Tres", "Cuatro"],
        palabras_clave=["Python\x00"],
        criterios="y" * 21,
    )

    resultado = validar(contenido, LIMITES)

    assert resultado.valido is False
    assert set(_campos(resultado)) == {
        "sectores",
        "municipios",
        "palabras_clave",
        "criterios",
    }
    assert len(resultado.errores) == 4


# ---------------------------------------------------------------------------
# Comparación con la versión activa
# ---------------------------------------------------------------------------

def test_un_contenido_identico_esta_sin_cambios() -> None:
    """Un contenido normalizado igual al activo no tiene cambios (REQ-015)."""
    activo = _contenido(sectores=["Técnico"], criterios="Remoto")

    assert sin_cambios(_contenido(sectores=["Técnico"], criterios="Remoto"), activo)


def test_solo_mayusculas_o_tildes_cuenta_como_sin_cambios() -> None:
    """Las diferencias de mayúsculas o tildes no son cambios (SUP-H, DEC-007)."""
    activo = _contenido(
        sectores=["Técnico"],
        municipios=["Málaga"],
        palabras_clave=["Año"],
        criterios="Preferencia por teletrabajo",
    )
    nuevo = _contenido(
        sectores=["tecnico"],
        municipios=["malaga"],
        palabras_clave=["ano"],
        criterios="preferencia por TELETRABAJO",
    )

    assert sin_cambios(nuevo, activo) is True


def test_un_valor_real_distinto_no_esta_sin_cambios() -> None:
    """Cambiar un valor real de una lista o de criterios sí es un cambio."""
    activo = _contenido(sectores=["Técnico"], criterios="Remoto")

    assert not sin_cambios(
        _contenido(sectores=["Administración"], criterios="Remoto"), activo
    )
    assert not sin_cambios(
        _contenido(sectores=["Técnico"], criterios="Presencial"), activo
    )


# ---------------------------------------------------------------------------
# Tamaño del payload
# ---------------------------------------------------------------------------

def test_payload_por_encima_del_limite_se_rechaza_sin_analizar_campos() -> None:
    """El tamaño se comprueba sobre el cuerpo antes de mirar los campos."""
    limite = ConfigPerfil().tamano_maximo_payload_bytes

    # NFR-005: 1,5 MB se rechaza y 500 KB se acepta.
    assert comprobar_tamano_payload(1_500_000, limite) is False
    assert comprobar_tamano_payload(500_000, limite) is True
    # El límite es inclusivo: justo en el máximo se acepta (REQ-027).
    assert comprobar_tamano_payload(limite, limite) is True
    assert comprobar_tamano_payload(limite + 1, limite) is False
    # También se respeta el límite configurado en LIMITES.
    maximo = LIMITES.tamano_maximo_payload_bytes
    assert comprobar_tamano_payload(maximo, maximo) is True
    assert comprobar_tamano_payload(maximo + 1, maximo) is False
