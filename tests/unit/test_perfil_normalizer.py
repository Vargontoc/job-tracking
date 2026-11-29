"""Pruebas unitarias del normalizador de listas del perfil (TASK-006)."""

from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.normalizer import clave_normalizada, normalizar_contenido


def _contenido(**campos: object) -> ContenidoPerfil:
    """Contenido del perfil con las listas indicadas y criterios vacíos."""
    return ContenidoPerfil(**campos)


# ---------------------------------------------------------------------------
# Clave de comparación
# ---------------------------------------------------------------------------

def test_clave_normalizada_quita_tildes_y_mayusculas() -> None:
    """La clave de "TÉCNICO" es la de "tecnico" (NFD -> Mn -> casefold)."""
    assert clave_normalizada("TÉCNICO") == "tecnico"
    assert clave_normalizada("Técnico") == "tecnico"
    assert clave_normalizada("tecnico") == "tecnico"


def test_clave_normalizada_quita_la_tilde_de_la_enye() -> None:
    """La eñe y la ene producen la misma clave (DEC-007)."""
    assert clave_normalizada("Año") == clave_normalizada("ano")
    assert clave_normalizada("Málaga") == "malaga"


def test_clave_normalizada_de_texto_vacio_es_vacia() -> None:
    """Un texto vacío o de solo espacios no produce caracteres significativos."""
    assert clave_normalizada("") == ""
    assert clave_normalizada("   ") == "   "


# ---------------------------------------------------------------------------
# Deduplicación de cada lista
# ---------------------------------------------------------------------------

def test_duplicado_que_solo_difiere_en_tilde_conserva_la_primera_forma() -> None:
    """["Técnico", "tecnico"] queda como ["Técnico"] (DEC-007, REQ-018)."""
    contenido = _contenido(sectores=["Técnico", "tecnico"])

    assert normalizar_contenido(contenido).sectores == ["Técnico"]


def test_varias_variantes_del_mismo_valor_quedan_en_una_sola_entrada() -> None:
    """["Técnico", "TECNICO", "técnico"] queda con una sola entrada (REQ-018)."""
    contenido = _contenido(sectores=["Técnico", "TECNICO", "técnico"])

    assert normalizar_contenido(contenido).sectores == ["Técnico"]


def test_entradas_vacias_o_de_solo_espacios_se_descartan() -> None:
    """["  Santander  ", "", "   "] queda como ["Santander"] (REQ-018, SUP-H)."""
    contenido = _contenido(municipios=["  Santander  ", "", "   "])

    assert normalizar_contenido(contenido).municipios == ["Santander"]


def test_pymes_y_pymes_son_duplicados_por_la_clave() -> None:
    """La entrada "Pymes" y la entrada "PYMES" son duplicados (DEC-007)."""
    contenido = _contenido(sectores=["Pymes", "PYMES"])

    assert normalizar_contenido(contenido).sectores == ["Pymes"]


def test_malaga_conserva_la_tilde_de_la_forma_escrita() -> None:
    """["Málaga", "malaga"] conserva la tilde de la primera forma (NFR-004)."""
    contenido = _contenido(municipios=["Málaga", "malaga"])

    assert normalizar_contenido(contenido).municipios == ["Málaga"]


def test_ano_y_ano_son_duplicados_por_la_clave() -> None:
    """["Año", "ano"] queda con una sola entrada que conserva la eñe (DEC-007)."""
    contenido = _contenido(palabras_clave=["Año", "ano"])

    assert normalizar_contenido(contenido).palabras_clave == ["Año"]


def test_duplicado_que_solo_difiere_en_espacios_exteriores_se_deduplica() -> None:
    """Un duplicado tras el recorte de extremos también se elimina (SUP-H)."""
    contenido = _contenido(provincias=[" Santander", "Santander "])

    assert normalizar_contenido(contenido).provincias == ["Santander"]


def test_espacios_interiores_distintos_conservan_ambas_entradas() -> None:
    """Dos entradas que solo difieren en espacios interiores se conservan (SUP-H)."""
    contenido = _contenido(municipios=["Santander", "Sant ander"])

    assert normalizar_contenido(contenido).municipios == ["Santander", "Sant ander"]


def test_el_orden_de_entrada_se_conserva() -> None:
    """Las entradas conservadas mantienen el orden en que se escribieron."""
    contenido = _contenido(contrato=["Indefinido", "temporal", "INDEFINIDO"])

    assert normalizar_contenido(contenido).contrato == ["Indefinido", "temporal"]


def test_se_normalizan_las_seis_listas_del_contenido() -> None:
    """Las seis listas de texto pasan por el mismo proceso (SUP-D, SUP-H)."""
    contenido = ContenidoPerfil(
        sectores=["Técnico", "tecnico"],
        municipios=["  Santander  ", ""],
        provincias=["Málaga", "malaga"],
        contrato=["Indefinido", "INDEFINIDO"],
        jornada=["Completa", "COMPLETA"],
        palabras_clave=["Año", "ano"],
        criterios="Preferencia por teletrabajo",
    )

    normalizado = normalizar_contenido(contenido)

    assert normalizado.sectores == ["Técnico"]
    assert normalizado.municipios == ["Santander"]
    assert normalizado.provincias == ["Málaga"]
    assert normalizado.contrato == ["Indefinido"]
    assert normalizado.jornada == ["Completa"]
    assert normalizado.palabras_clave == ["Año"]
    assert normalizado.criterios == "Preferencia por teletrabajo"


def test_criterios_no_se_normaliza() -> None:
    """El texto libre `criterios` se deja tal cual en el normalizador."""
    criterios = "  Preferencia  por  remoto, con  teletrabajo  "
    contenido = _contenido(criterios=criterios)

    assert normalizar_contenido(contenido).criterios == criterios


# ---------------------------------------------------------------------------
# Estabilidad y límites
# ---------------------------------------------------------------------------

def test_la_normalizacion_es_idempotente() -> None:
    """Normalizar dos veces el resultado no lo altera (SUP-H)."""
    contenido = ContenidoPerfil(
        sectores=["Técnico", "tecnico", "  "],
        municipios=["  Santander  ", "SANTANDER"],
        palabras_clave=["Año", "ano"],
        criterios="Remoto",
    )

    una_vez = normalizar_contenido(contenido)
    dos_veces = normalizar_contenido(una_vez)

    assert dos_veces == una_vez


def test_no_se_descartan_entradas_que_superan_el_limite_de_longitud() -> None:
    """Una entrada larga se conserva: el límite es del validador (REQ-019)."""
    larga = "x" * 500
    contenido = _contenido(sectores=[larga])

    assert normalizar_contenido(contenido).sectores == [larga]


def test_no_se_descartan_elementos_que_superan_el_maximo_de_la_lista() -> None:
    """El número máximo de elementos por lista es del validador (REQ-019)."""
    entradas = [f"Sector {indice}" for indice in range(150)]
    contenido = _contenido(sectores=entradas)

    assert normalizar_contenido(contenido).sectores == entradas


def test_no_se_modifica_el_contenido_de_entrada() -> None:
    """La normalización devuelve un contenido nuevo sin alterar el original."""
    contenido = ContenidoPerfil(sectores=["Técnico", "tecnico"], criterios="Remoto")

    normalizar_contenido(contenido)

    assert contenido.sectores == ["Técnico", "tecnico"]
    assert contenido.criterios == "Remoto"
