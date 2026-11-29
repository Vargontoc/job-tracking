"""Pruebas unitarias de la carga y validación de la configuración del perfil."""

from pathlib import Path

import pytest

from source.api.perfil.config import (
    DEFAULT_CONFIG_PATH,
    ConfigPerfil,
    ErrorConfiguracion,
    cargar_configuracion,
)


def test_carga_completa_del_fichero_de_configuracion() -> None:
    """El fichero real devuelve la ruta, el busy_timeout y los cuatro límites."""
    config = cargar_configuracion()

    assert isinstance(config, ConfigPerfil)
    assert config.ruta_bd == "data/job_emcan_perfil.db"
    assert config.busy_timeout_ms == 5000
    assert config.longitud_maxima_elemento == 200
    assert config.maximo_elementos_por_lista == 100
    assert config.longitud_maxima_criterios == 5000
    assert config.tamano_maximo_payload_bytes == 1048576


def test_fichero_real_coincide_con_la_ruta_por_defecto() -> None:
    """La carga de DEFAULT_CONFIG_PATH devuelve los mismos valores por defecto."""
    assert Path("config/perfil.yaml") == DEFAULT_CONFIG_PATH

    config = cargar_configuracion(DEFAULT_CONFIG_PATH)

    assert config.ruta_bd == "data/job_emcan_perfil.db"
    assert config.busy_timeout_ms == 5000
    assert config.longitud_maxima_elemento == 200
    assert config.maximo_elementos_por_lista == 100
    assert config.longitud_maxima_criterios == 5000
    assert config.tamano_maximo_payload_bytes == 1048576


def test_sin_fichero_de_configuracion_usa_valores_por_defecto(tmp_path) -> None:
    """Sin fichero, la ruta, el busy_timeout y los cuatro límites son los del diseño."""
    ruta_inexistente = tmp_path / "no_existe.yaml"

    config = cargar_configuracion(ruta_inexistente)

    assert isinstance(config, ConfigPerfil)
    assert config.ruta_bd == "data/job_emcan_perfil.db"
    assert config.busy_timeout_ms == 5000
    assert config.longitud_maxima_elemento == 200
    assert config.maximo_elementos_por_lista == 100
    assert config.longitud_maxima_criterios == 5000
    assert config.tamano_maximo_payload_bytes == 1048576


def test_campos_ausentes_usan_valores_por_defecto(tmp_path) -> None:
    """Un fichero parcial completa los campos ausentes con sus valores por defecto."""
    configuracion = tmp_path / "parcial.yaml"
    configuracion.write_text(
        "perfil:\n  ruta_bd: data/otra_perfil.db\n",
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.ruta_bd == "data/otra_perfil.db"
    assert config.busy_timeout_ms == 5000
    assert config.longitud_maxima_elemento == 200
    assert config.maximo_elementos_por_lista == 100
    assert config.longitud_maxima_criterios == 5000
    assert config.tamano_maximo_payload_bytes == 1048576


def test_cambio_de_valores_se_refleja(tmp_path) -> None:
    """Cambiar un límite y recargar aplica el nuevo valor."""
    configuracion = tmp_path / "custom.yaml"
    configuracion.write_text(
        "perfil:\n"
        "  ruta_bd: data/job_emcan_perfil.db\n"
        "  busy_timeout_ms: 1500\n"
        "validacion:\n"
        "  longitud_maxima_elemento: 150\n"
        "  maximo_elementos_por_lista: 25\n"
        "  longitud_maxima_criterios: 3000\n"
        "  tamano_maximo_payload_bytes: 524288\n",
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.busy_timeout_ms == 1500
    assert config.longitud_maxima_elemento == 150
    assert config.maximo_elementos_por_lista == 25
    assert config.longitud_maxima_criterios == 3000
    assert config.tamano_maximo_payload_bytes == 524288


def test_busy_timeout_cero_es_valido(tmp_path) -> None:
    """Un busy_timeout de cero es válido: el diseño solo rechaza los negativos."""
    configuracion = tmp_path / "timeout_cero.yaml"
    configuracion.write_text(
        "perfil:\n  busy_timeout_ms: 0\n",
        encoding="utf-8",
    )

    config = cargar_configuracion(configuracion)

    assert config.busy_timeout_ms == 0


def test_fichero_vacio_produce_error_controlado(tmp_path) -> None:
    """Un fichero vacío produce un error controlado."""
    configuracion = tmp_path / "vacio.yaml"
    configuracion.write_text("", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="está vacío"):
        cargar_configuracion(configuracion)


def test_fichero_malformado_produce_error_controlado(tmp_path) -> None:
    """Un fichero con YAML malformado produce un error controlado."""
    configuracion = tmp_path / "mal.yaml"
    configuracion.write_text("perfil: [", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="YAML malformado"):
        cargar_configuracion(configuracion)


def test_fichero_con_raiz_no_mapa_produce_error_controlado(tmp_path) -> None:
    """Un YAML con raíz que no es un mapa produce un error controlado."""
    configuracion = tmp_path / "lista.yaml"
    configuracion.write_text("- 200\n- 100\n", encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match="se esperaba un mapa YAML"):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    ("contenido", "submapa"),
    [
        ("perfil: 3\n", "perfil"),
        ("perfil: [5000]\n", "perfil"),
        ("validacion: 200\n", "validacion"),
        ("validacion: [200, 100]\n", "validacion"),
    ],
)
def test_submapa_que_no_es_mapa_identifica_el_submapa(
    tmp_path, contenido: str, submapa: str
) -> None:
    """Un submapa que no es un mapa produce un error que identifica el submapa."""
    configuracion = tmp_path / "submapa.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match=f"'{submapa}' debe ser un mapa"):
        cargar_configuracion(configuracion)


@pytest.mark.parametrize(
    ("contenido", "campo"),
    [
        ("perfil:\n  ruta_bd: 123\n", "ruta_bd"),
        ("perfil:\n  ruta_bd: [data/perfil.db]\n", "ruta_bd"),
        ("perfil:\n  busy_timeout_ms: true\n", "busy_timeout_ms"),
        ("perfil:\n  busy_timeout_ms: '5000'\n", "busy_timeout_ms"),
        ("perfil:\n  busy_timeout_ms: 5000.5\n", "busy_timeout_ms"),
        ("validacion:\n  longitud_maxima_elemento: true\n", "longitud_maxima_elemento"),
        ("validacion:\n  maximo_elementos_por_lista: '100'\n", "maximo_elementos_por_lista"),
        ("validacion:\n  longitud_maxima_criterios: 5000.0\n", "longitud_maxima_criterios"),
        (
            "validacion:\n  tamano_maximo_payload_bytes: [1048576]\n",
            "tamano_maximo_payload_bytes",
        ),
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
        ("perfil:\n  busy_timeout_ms: -1\n", "busy_timeout_ms"),
        ("validacion:\n  longitud_maxima_elemento: 0\n", "longitud_maxima_elemento"),
        ("validacion:\n  longitud_maxima_elemento: -200\n", "longitud_maxima_elemento"),
        ("validacion:\n  maximo_elementos_por_lista: 0\n", "maximo_elementos_por_lista"),
        ("validacion:\n  longitud_maxima_criterios: 0\n", "longitud_maxima_criterios"),
        (
            "validacion:\n  tamano_maximo_payload_bytes: -1048576\n",
            "tamano_maximo_payload_bytes",
        ),
    ],
)
def test_limite_no_valido_se_rechaza_identificando_el_campo(
    tmp_path, contenido: str, campo: str
) -> None:
    """Un busy_timeout negativo o un límite no positivo se rechaza con su campo."""
    configuracion = tmp_path / "limite_invalido.yaml"
    configuracion.write_text(contenido, encoding="utf-8")

    with pytest.raises(ErrorConfiguracion, match=campo):
        cargar_configuracion(configuracion)


def test_configuracion_no_contiene_credenciales_ni_rutas_de_servidor() -> None:
    """La configuración no contiene rutas de servidor de BD ni credenciales."""
    config = cargar_configuracion()

    claves_prohibidas = {
        "host",
        "puerto",
        "usuario",
        "password",
        "contrasena",
        "dsn",
        "socket",
    }
    assert not set(vars(config)) & claves_prohibidas

    tokens_prohibidos = ("postgresql", "mysql", "sqlite:///")
    for valor in vars(config).values():
        if isinstance(valor, str):
            minusculas = valor.lower()
            for token in tokens_prohibidos:
                assert token not in minusculas

    texto = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8").lower()
    for token in ("password", "usuario", *tokens_prohibidos):
        assert token not in texto, (
            f"config/perfil.yaml no debe contener '{token}'"
        )
