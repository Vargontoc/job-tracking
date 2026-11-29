"""Pruebas de importación del subpaquete del perfil y sus dependencias.

Comprueban que ``source.api.perfil`` y sus módulos hosting se importan sin
error, que las dependencias que exige el diseño están disponibles (PyYAML),
que el paquete no introduce motores de base de datos servidor, extensiones
vectoriales de SQLite ni FTS5 (DEC-001), que no importa ni escribe en los
módulos ajenos del API (SUP-A) y que importarlo no crea ni abre ningún fichero
SQLite (DEC-001, DEC-009). Todas las comprobaciones son locales: sin red y sin
escribir fuera de ``tmp_path``.
"""

import hashlib
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PAQUETE_PERFIL = _REPO_ROOT / "source" / "api" / "perfil"
_CABECERA_SQLITE = b"SQLite format 3\x00"

_MODULOS_PERFIL = [
    "source.api.perfil",
    "source.api.perfil.config",
    "source.api.perfil.connection",
    "source.api.perfil.migrations",
    "source.api.perfil.models",
    "source.api.perfil.normalizer",
    "source.api.perfil.validator",
    "source.api.perfil.repository",
    "source.api.perfil.routes",
]

# Motores de BD servidor, extensiones vectoriales y motores de texto prohibidos
# por DEC-001: el perfil usa la stdlib de SQLite sobre su propio fichero.
_PREFIJOS_IMPORT_PROHIBIDOS = [
    "sqlalchemy",
    "psycopg2",
    "psycopg",
    "asyncpg",
    "mysql.connector",
    "mysql",
    "pymysql",
    "sqlite_vec",
    "sqlite_vss",
    "sqlite-vec",
    "sqlite-vss",
]

_TOKENS_FUENTE_PROHIBIDOS = [
    "sqlalchemy",
    "psycopg",
    "pymysql",
    "mysql",
    "postgres",
    "sqlite_vec",
    "sqlite_vss",
    "sqlite-vec",
    "sqlite-vss",
    "fts5",
    "fts4",
    "using fts",
]

_MODULOS_PROTEGIDOS = [
    "source.api.buscador",
    "source.api.persistencia",
    "source.api.historico",
    "source.api.integridad",
    "source.api.listado",
    "source.api.parser",
    "source.api.downloader",
    "source.api.assembler",
]

_RUTAS_PROTEGIDAS = [
    _REPO_ROOT / "source" / "api" / "buscador",
    _REPO_ROOT / "source" / "api" / "persistencia",
    _REPO_ROOT / "source" / "api" / "historico",
    _REPO_ROOT / "source" / "api" / "integridad",
    _REPO_ROOT / "source" / "api" / "listado",
    _REPO_ROOT / "source" / "api" / "parser.py",
    _REPO_ROOT / "source" / "api" / "downloader.py",
    _REPO_ROOT / "source" / "api" / "assembler.py",
]


def _importar_perfil() -> None:
    """Importa el subpaquete y todos sus módulos hosting."""
    for nombre in _MODULOS_PERFIL:
        importlib.import_module(nombre)


def _importar_perfil_fresco() -> set[str]:
    """Reimporta el perfil desde cero y devuelve los módulos nuevos."""
    for nombre in [
        nombre
        for nombre in list(sys.modules)
        if nombre == "source.api.perfil" or nombre.startswith("source.api.perfil.")
    ]:
        del sys.modules[nombre]

    modulos_antes = set(sys.modules)

    _importar_perfil()

    return set(sys.modules) - modulos_antes


def _ficheros_protegidos() -> list[Path]:
    """Lista los ficheros de los módulos ajenos que el perfil no debe tocar."""
    ficheros: list[Path] = []
    for ruta in _RUTAS_PROTEGIDAS:
        if ruta.is_dir():
            ficheros.extend(
                ordenado
                for ordenado in sorted(ruta.rglob("*"))
                if ordenado.is_file() and "__pycache__" not in ordenado.parts
            )
        elif ruta.is_file():
            ficheros.append(ruta)
    return ficheros


def _huella(fichero: Path) -> tuple[str, int]:
    """Hash del contenido y marca de modificación de un fichero."""
    return (
        hashlib.sha256(fichero.read_bytes()).hexdigest(),
        fichero.stat().st_mtime_ns,
    )


def _fuentes_del_paquete() -> list[Path]:
    """Ficheros .py del subpaquete del perfil."""
    ficheros = sorted(_PAQUETE_PERFIL.glob("*.py"))
    assert ficheros, "Debe haber módulos .py en source/api/perfil/"
    return ficheros


def _ficheros_sqlite(raiz: Path) -> list[Path]:
    """Ficheros bajo ``raiz`` cuya cabecera es la de un fichero SQLite."""
    encontrados: list[Path] = []
    for fichero in sorted(raiz.rglob("*")):
        if not fichero.is_file():
            continue
        with fichero.open("rb") as manejador:
            if manejador.read(len(_CABECERA_SQLITE)) == _CABECERA_SQLITE:
                encontrados.append(fichero)
    return encontrados


def _nombres_en_data() -> set[str]:
    """Nombres de los ficheros del directorio ``data`` del proyecto."""
    directorio = _REPO_ROOT / "data"
    if not directorio.is_dir():
        return set()
    return {entrada.name for entrada in directorio.iterdir()}


def _script_importacion() -> str:
    """Script que importa el perfil con la apertura de SQLite interceptada."""
    return (
        "import importlib\n"
        "import sqlite3\n"
        "\n"
        "def _conexion_prohibida(*args, **kwargs):\n"
        "    raise AssertionError('importar el perfil no debe abrir SQLite')\n"
        "\n"
        "sqlite3.connect = _conexion_prohibida\n"
        "\n"
        f"for nombre in {_MODULOS_PERFIL!r}:\n"
        "    importlib.import_module(nombre)\n"
    )


def _importar_en_proceso_aislado(directorio: Path) -> subprocess.CompletedProcess:
    """Importa el perfil desde un intérprete nuevo con el directorio indicado."""
    entorno = os.environ.copy()
    partes = [str(_REPO_ROOT), entorno.get("PYTHONPATH", "")]
    entorno["PYTHONPATH"] = os.pathsep.join(parte for parte in partes if parte)
    entorno["PYTHONDONTWRITEBYTECODE"] = "1"
    entorno["PYTHONIOENCODING"] = "utf-8"

    return subprocess.run(
        [sys.executable, "-c", _script_importacion()],
        cwd=directorio,
        env=entorno,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def test_perfil_subpackage_imports_without_error() -> None:
    """Importar source.api.perfil no lanza error."""
    assert importlib.import_module("source.api.perfil") is not None


def test_perfil_hosting_modules_import_without_error() -> None:
    """Los módulos hosting de los componentes del diseño importan sin error."""
    for nombre in _MODULOS_PERFIL:
        assert importlib.import_module(nombre) is not None


@pytest.mark.parametrize("module_name", ["yaml"])
def test_required_dependencies_are_available(module_name: str) -> None:
    """Las dependencias que exige el diseño se pueden importar."""
    assert importlib.import_module(module_name) is not None


def test_perfil_does_not_import_database_engines() -> None:
    """El perfil no importa motores de BD servidor ni extensiones vectoriales."""
    for nombre in _importar_perfil_fresco():
        minusculas = nombre.lower()
        for prohibido in _PREFIJOS_IMPORT_PROHIBIDOS:
            assert not (
                minusculas == prohibido
                or minusculas.startswith(prohibido + ".")
                or minusculas.startswith(prohibido + "-")
                or minusculas.startswith(prohibido + "_")
            ), f"source.api.perfil no debe importar '{prohibido}': {nombre}"


def test_perfil_sources_do_not_reference_forbidden_engines() -> None:
    """El código del perfil no referencia motores servidor, vectores ni FTS5."""
    for fuente in _fuentes_del_paquete():
        contenido = fuente.read_text(encoding="utf-8").lower()
        for token in _TOKENS_FUENTE_PROHIBIDOS:
            assert token not in contenido, (
                f"{fuente.name} no debe referenciar '{token}' conforme a DEC-001"
            )


def test_perfil_does_not_import_protected_modules() -> None:
    """Los módulos del perfil no importan los módulos protegidos del API."""
    for nombre in _importar_perfil_fresco():
        for protegido in _MODULOS_PROTEGIDOS:
            assert not (nombre == protegido or nombre.startswith(protegido + ".")), (
                f"source.api.perfil no debe importar '{protegido}': {nombre}"
            )


def test_perfil_does_not_reference_protected_paths() -> None:
    """El código del perfil no referencia las rutas de los módulos ajenos."""
    rutas: list[str] = []
    for ruta in _RUTAS_PROTEGIDAS:
        rutas.append(ruta.as_posix())
        rutas.append(str(ruta))

    for fuente in _fuentes_del_paquete():
        contenido = fuente.read_text(encoding="utf-8")
        for ruta in rutas:
            assert ruta not in contenido, (
                f"{fuente.name} no debe referenciar la ruta protegida '{ruta}'"
            )


def test_perfil_import_does_not_modify_protected_files() -> None:
    """Importar el perfil no escribe ni modifica los ficheros de módulos ajenos."""
    ficheros = _ficheros_protegidos()
    assert ficheros, "Deben existir ficheros en los módulos protegidos"

    huellas_antes = {fichero: _huella(fichero) for fichero in ficheros}

    _importar_perfil_fresco()

    huellas_despues = {fichero: _huella(fichero) for fichero in ficheros}
    assert huellas_despues == huellas_antes, (
        "Importar source.api.perfil no debe escribir ni modificar ficheros de "
        "los módulos ajenos"
    )


def test_perfil_import_does_not_create_or_open_sqlite_files(tmp_path: Path) -> None:
    """Importar el perfil no crea ni abre ningún fichero SQLite (DEC-001, DEC-009)."""
    nombres_antes = _nombres_en_data()

    resultado = _importar_en_proceso_aislado(tmp_path)

    assert resultado.returncode == 0, (
        "Importar source.api.perfil no debe abrir SQLite ni fallar: "
        f"{resultado.stderr.strip()}"
    )
    assert _ficheros_sqlite(tmp_path) == [], (
        "Importar source.api.perfil no debe crear ficheros SQLite en el "
        "directorio de trabajo"
    )
    assert _nombres_en_data() == nombres_antes, (
        "Importar source.api.perfil no debe crear ficheros SQLite en data/"
    )
