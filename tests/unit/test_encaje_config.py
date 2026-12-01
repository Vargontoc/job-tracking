"""Pruebas unitarias de la carga y validación de la configuración del encaje.

Comprueban los quince valores del diseño, los valores por defecto sin fichero,
la ausencia de cualquier corte de aviso, los errores controlados ante YAML
malformado, raíz o submapa que no son mapas y campos con tipo incorrecto o
fuera de rango, y que la ruta de la caché es relativa a la raíz del proyecto y
distinta de la del fichero de las ofertas (DEC-001, SUP-014).
"""

from dataclasses import is_dataclass
from pathlib import Path

import pytest
import yaml

from source.api.encaje.config import (
    DEFAULT_CONFIG_PATH,
    ConfigEncaje,
    ErrorConfiguracion,
    cargar_configuracion,
)

_CAMPOS_ESPERADOS = {
    "ollama.url_base",
    "ollama.modelo_encaje",
    "ollama.modelo_embeddings",
    "ollama.timeout_conexion_segundos",
    "ollama.timeout_inferencia_segundos",
    "ollama.reintentos",
    "ollama.concurrencia",
    "embeddings.lote",
    "cache.ruta_bd",
    "cache.busy_timeout_ms",
    "sondeo.cadencia_segundos",
    "recalc.dias_reciente",
    "prompt.max_caracteres_texto",
    "prompt.max_lineas_motivo",
    "prompt.max_caracteres_linea_motivo",
}


def _aplanar(config: ConfigEncaje) -> dict[str, object]:
    """Devuelve los valores de la configuración como un mapa ``grupo.campo``."""
    valores: dict[str, object] = {}
    for nombre, valor in vars(config).items():
        if is_dataclass(valor):
            for subcampo, subvalor in vars(valor).items():
                valores[f"{nombre}.{subcampo}"] = subvalor
        else:
            valores[nombre] = valor
    return valores


def _claves_yaml(contenido: dict, prefijo: str = "") -> set[str]:
    """Claves hoja de un mapa YAML anidado, con la forma ``grupo.campo``."""
    claves: set[str] = set()
    for clave, valor in contenido.items():
        ruta = f"{prefijo}.{clave}" if prefijo else str(clave)
        if isinstance(valor, dict):
            claves |= _claves_yaml(valor, ruta)
        else:
            claves.add(ruta)
    return claves


def test_carga_completa_del_fichero_de_configuracion() -> None:
    """El fichero real devuelve los quince valores del diseño."""
    config = cargar_configuracion()

    assert isinstance(config, ConfigEncaje)
    assert config.ollama.url_base == "http://localhost:11434"
    assert config.ollama.modelo_encaje == "llama3.1:8b"
    assert config.ollama.modelo_embeddings == "nomic-embed-text"
    assert config.ollama.timeout_conexion_segundos == 30
    assert config.ollama.timeout_inferencia_segundos == 120
    assert config.ollama.reintentos == 2
    assert config.ollama.concurrencia == 1
    assert config.embeddings.lote == 8
    assert config.cache.ruta_bd == "data/job_emcan_encaje.db"
    assert config.cache.busy_timeout_ms == 5000
    assert config.sondeo.cadencia_segundos == 60
    assert config.recalc.dias_reciente == 7
    assert config.prompt.max_caracteres_texto == 2000
    assert config.prompt.max_lineas_motivo == 2
    assert config.prompt.max_caracteres_linea_motivo == 200


def test_fichero_real_coincide_con_la_ruta_por_defecto() -> None:
    """La carga de DEFAULT_CONFIG_PATH devuelve los mismos valores por defecto."""
    assert Path("config/encaje.yaml") == DEFAULT_CONFIG_PATH

    config = cargar_configuracion(DEFAULT_CONFIG_PATH)

    assert _aplanar(config) == _aplanar(cargar_configuracion(Path("config/encaje.yaml")))


def test_fichero_tiene_los_quince_campos_del_diseno() -> None:
    """El fichero del proyecto declara exactamente los quince campos del diseño."""
    contenido = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))

    assert isinstance(contenido, dict)
    assert _claves_yaml(contenido) == _CAMPOS_ESPERADOS


def test_sin_fichero_de_configuracion_usa_valores_por_defecto(tmp_path) -> None:
    """Sin fichero, los quince valores son los del diseño (SUP-014, DEC-005)."""
    ruta_inexistente = tmp_path / "no_existe.yaml"

    config = cargar_configuracion(ruta_inexistente)

    assert isinstance(config, ConfigEncaje)
    assert config.ollama.url_base == "http://localhost:11434"
    assert config.ollama.modelo_encaje == "llama3.1:8b"
    assert config.ollama.modelo_embeddings == "nomic-embed-text"
    assert config.ollama.timeout_conexion_segundos == 30
    assert config.ollama.timeout_inferencia_segundos == 120
    assert config.ollama.reintentos == 2
    assert config.ollama.concurrencia == 1
    assert config.embeddings.lote == 8
    assert config.cache.ruta_bd == "data/job_emcan_encaje.db"
    assert config.cache.busy_timeout_ms == 5000
    assert config.sondeo.cadencia_segundos == 60
    assert config.recalc.dias_reciente == 7
    assert config.prompt.max_caracteres_texto == 2000
    assert config.prompt.max_lineas_motivo == 2
    assert config.prompt.max_caracteres_linea_motivo == 200


def test_campos_y_submapas_ausentes_usan_valores_por_defecto(tmp_path) -> None:
    """Un fichero parcial completa el resto con sus valores por defecto."""
    configuracion = tmp_path / "parcial.yaml"
    configuracion.write_text(
        "ollama:\n  concurrencia: 2\nembeddings:\n  lote: 4\n",
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.ollama.concurrencia == 2
    assert config.embeddings.lote == 4
    assert config.ollama.url_base == "http://localhost:11434"
    assert config.ollama.reintentos == 2
    assert config.cache.ruta_bd == "data/job_emcan_encaje.db"
    assert config.cache.busy_timeout_ms == 5000
    assert config.sondeo.cadencia_segundos == 60
    assert config.recalc.dias_reciente == 7
    assert config.prompt.max_caracteres_texto == 2000


def test_cambio_de_valores_se_refleja(tmp_path) -> None:
    """Cambiar concurrencia y lote y recargar aplica los nuevos valores."""
    configuracion = tmp_path / "custom.yaml"
    configuracion.write_text(
        "ollama:\n"
        "  concurrencia: 2\n"
        "embeddings:\n"
        "  lote: 4\n",
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.ollama.concurrencia == 2
    assert config.embeddings.lote == 4


def test_configuracion_no_contiene_ningun_corte_de_aviso() -> None:
    """La configuración no declara el corte de aviso 7/10 (SUP-014, PDEC-012)."""
    campos = set(_aplanar(cargar_configuracion()))
    assert not {campo for campo in campos if "umbral" in campo.lower()}

    contenido = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    claves = _claves_yaml(contenido)
    assert not {clave for clave in claves if "umbral" in clave.lower()}


def test_cadenas_se_recortan(tmp_path) -> None:
    """Los valores de texto se recortan antes de exponerse."""
    configuracion = tmp_path / "espacios.yaml"
    configuracion.write_text(
        'ollama:\n  url_base: "  http://localhost:11434  "\n',
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.ollama.url_base == "http://localhost:11434"


def test_fichero_vacio_produce_error_controlado(tmp_path) -> None:
    """Un fichero vacío produce un error controlado."""
    configuracion = tmp_path / "vacio.yaml"
    configuracion.write_text("", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="está vacío"):
        cargar_configuracion(configuracion)


def test_fichero_malformado_produce_error_controlado(tmp_path) -> None:
    """Un fichero con YAML malformado produce un error controlado."""
    configuracion = tmp_path / "mal.yaml"
    configuracion.write_text("ollama: [", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="YAML malformado"):
        cargar_configuracion(configuracion)


def test_fichero_con_raiz_no_mapa_produce_error_controlado(tmp_path) -> None:
    """Un YAML con raíz que no es un mapa produce un error controlado."""
    configuracion = tmp_path / "lista.yaml"
    configuracion.write_text("- 30\n- 120\n", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="se esperaba un mapa YAML"):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    "submapa",
    ["ollama", "embeddings", "cache", "sondeo", "recalc", "prompt"],
)
def test_submapa_que_no_es_mapa_identifica_el_submapa(
    tmp_path, submapa: str
) -> None:
    """Un submapa que no es un mapa produce un error que identifica el submapa."""
    configuracion = tmp_path / "submapa.yaml"
    configuracion.write_text(f"{submapa}: 3\n", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match=f"'{submapa}' debe ser un mapa"):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    ("contenido", "campo"),
    [
        ("ollama:\n  url_base: 11434\n", "url_base"),
        ("ollama:\n  modelo_encaje: true\n", "modelo_encaje"),
        ("ollama:\n  modelo_embeddings: [nomic]\n", "modelo_embeddings"),
        ("ollama:\n  timeout_conexion_segundos: '30'\n", "timeout_conexion_segundos"),
        ("ollama:\n  timeout_inferencia_segundos: 120.5\n", "timeout_inferencia_segundos"),
        ("ollama:\n  reintentos: true\n", "reintentos"),
        ("ollama:\n  concurrencia: '1'\n", "concurrencia"),
        ("embeddings:\n  lote: 8.5\n", "lote"),
        ("cache:\n  ruta_bd: 123\n", "ruta_bd"),
        ("cache:\n  busy_timeout_ms: 5000.0\n", "busy_timeout_ms"),
        ("sondeo:\n  cadencia_segundos: sesenta\n", "cadencia_segundos"),
        ("recalc:\n  dias_reciente: '7'\n", "dias_reciente"),
        ("prompt:\n  max_caracteres_texto: [2000]\n", "max_caracteres_texto"),
        ("prompt:\n  max_lineas_motivo: true\n", "max_lineas_motivo"),
        ("prompt:\n  max_caracteres_linea_motivo: 200.0\n", "max_caracteres_linea_motivo"),
    ],
)
def test_campo_con_tipo_incorrecto_identifica_el_campo(
    tmp_path, contenido: str, campo: str
) -> None:
    """Un campo con tipo incorrecto produce un error controlado que lo identifica."""
    configuracion = tmp_path / "tipo_incorrecto.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match=campo):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    ("contenido", "campo"),
    [
        ("ollama:\n  timeout_conexion_segundos: 0\n", "timeout_conexion_segundos"),
        ("ollama:\n  timeout_inferencia_segundos: -1\n", "timeout_inferencia_segundos"),
        ("ollama:\n  reintentos: -1\n", "reintentos"),
        ("ollama:\n  concurrencia: 0\n", "concurrencia"),
        ("embeddings:\n  lote: 0\n", "lote"),
        ("cache:\n  busy_timeout_ms: -1\n", "busy_timeout_ms"),
        ("sondeo:\n  cadencia_segundos: 0\n", "cadencia_segundos"),
        ("recalc:\n  dias_reciente: -1\n", "dias_reciente"),
        ("prompt:\n  max_caracteres_texto: 0\n", "max_caracteres_texto"),
        ("prompt:\n  max_lineas_motivo: 0\n", "max_lineas_motivo"),
        (
            "prompt:\n  max_caracteres_linea_motivo: 0\n",
            "max_caracteres_linea_motivo",
        ),
    ],
)
def test_entero_fuera_de_rango_se_rechaza_identificando_el_campo(
    tmp_path, contenido: str, campo: str
) -> None:
    """Un entero por debajo de su mínimo se rechaza con el campo (NFR-003)."""
    configuracion = tmp_path / "fuera_de_rango.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match=campo):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    ("contenido", "campo", "valor"),
    [
        ("ollama:\n  reintentos: 0\n", "ollama.reintentos", 0),
        ("cache:\n  busy_timeout_ms: 0\n", "cache.busy_timeout_ms", 0),
        ("recalc:\n  dias_reciente: 0\n", "recalc.dias_reciente", 0),
    ],
)
def test_enteros_que_admiten_cero(
    tmp_path, contenido: str, campo: str, valor: int
) -> None:
    """Reintentos, busy_timeout y días de reciente admiten cero (DEC-001)."""
    configuracion = tmp_path / "cero.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    config = cargar_configuracion(configuracion)

    grupo, nombre = campo.split(".")
    assert getattr(getattr(config, grupo), nombre) == valor


@pytest.mark.parametrize(
    "contenido",
    [
        "ollama:\n  url_base: '   '\n",
        "ollama:\n  modelo_encaje: ''\n",
        "ollama:\n  modelo_embeddings: \"  \"\n",
        "cache:\n  ruta_bd: ''\n",
    ],
)
def test_cadena_vacia_se_rechaza_identificando_el_campo(
    tmp_path, contenido: str
) -> None:
    """Una cadena recortada que queda vacía se rechaza con su campo."""
    configuracion = tmp_path / "vacia.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="vacío"):
        cargar_configuracion(configuracion)


def test_ruta_de_la_cache_es_relativa_y_distinta_de_las_ofertas() -> None:
    """La ruta de la caché es relativa a la raíz y distinta de la de ofertas."""
    config = cargar_configuracion()

    assert not Path(config.cache.ruta_bd).is_absolute()
    assert config.cache.ruta_bd != "data/job_emcan.db"


@pytest.mark.parametrize(
    "ruta_bd",
    ["data/job_emcan.db", "./data/job_emcan.db", "data\\job_emcan.db"],
)
def test_ruta_de_la_cache_igual_a_la_de_las_ofertas_se_rechaza(
    tmp_path, ruta_bd: str
) -> None:
    """La caché no puede apuntar al fichero SQLite de las ofertas (DEC-001)."""
    configuracion = tmp_path / "misma_bd.yaml"
    configuracion.write_text(
        f"cache:\n  ruta_bd: '{ruta_bd}'\n", encoding="utf-8"
    )

    with pytest.raises(ErrorConfiguracion, match="ruta_bd"):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    "ruta_bd",
    ["D:/datos/job_emcan_encaje.db", "/var/lib/encaje.db", "\\\\servidor\\encaje.db"],
)
def test_ruta_de_la_cache_absoluta_se_rechaza(tmp_path, ruta_bd: str) -> None:
    """Una ruta absoluta se rechaza: la caché es relativa a la raíz (DEC-001)."""
    configuracion = tmp_path / "absoluta.yaml"
    configuracion.write_text(
        f"cache:\n  ruta_bd: '{ruta_bd}'\n", encoding="utf-8"
    )

    with pytest.raises(ErrorConfiguracion, match="relativa a la raíz"):
        cargar_configuracion(configuracion)


def test_configuracion_no_contiene_credenciales_ni_rutas_de_servidor() -> None:
    """La configuración no contiene rutas de servidor de BD ni credenciales."""
    valores = _aplanar(cargar_configuracion())

    nombres_prohibidos = {
        "host",
        "puerto",
        "usuario",
        "password",
        "contrasena",
        "dsn",
        "socket",
        "url_servidor",
    }
    assert not {nombre.split(".")[-1] for nombre in valores} & nombres_prohibidos

    tokens_prohibidos = ("postgresql", "postgres", "mysql", "sqlite:///", "mongodb")
    for valor in valores.values():
        if isinstance(valor, str):
            minusculas = valor.lower()
            for token in tokens_prohibidos:
                assert token not in minusculas, (
                    f"La configuración no debe contener '{token}': {valor!r}"
                )
