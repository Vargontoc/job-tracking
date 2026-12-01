"""Pruebas de importación del subpaquete del encaje y sus dependencias.

Comprueban que ``source.api.encaje`` y sus módulos hosting se importan sin
error, que las dependencias que exige el diseño están declaradas y disponibles
(``httpx``, ``numpy`` y ``PyYAML``), que no se añade ninguna dependencia con la
cadena ``ollama`` (SUP-013), que el paquete no introduce motores de base de
datos servidor, extensiones vectoriales de SQLite ni motores de texto completo
(DEC-001), que no importa ni escribe en los subpaquetes ajenos del API, que
importarlo no crea ni abre ningún fichero SQLite (DEC-001) y que ningún módulo
importa la serialización del embedding de otro subpaquete (DEC-002). Todas las
comprobaciones son locales: sin red y sin escribir fuera de ``tmp_path``.
"""

import hashlib
import importlib
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_PAQUETE_ENCAJE = _REPO_ROOT / "source" / "api" / "encaje"
_CABECERA_SQLITE = b"SQLite format 3\x00"

_MODULOS_ENCAJE = [
    "source.api.encaje",
    "source.api.encaje.config",
    "source.api.encaje.connection",
    "source.api.encaje.migrations",
    "source.api.encaje.models",
    "source.api.encaje.repository",
    "source.api.encaje.read_adapter",
    "source.api.encaje.write_adapter",
    "source.api.encaje.ollama_client",
    "source.api.encaje.prompt_builder",
    "source.api.encaje.embedding_service",
    "source.api.encaje.scoring_service",
    "source.api.encaje.perfil_client",
    "source.api.encaje.embeddings_task",
    "source.api.encaje.recalc_task",
    "source.api.encaje.routes",
]

# Motores de BD servidor, cliente de Ollama de terceros, extensiones vectoriales
# y motores de texto prohibidos por DEC-001 y SUP-013.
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
    "ollama",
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
    "source.api.perfil",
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
    _REPO_ROOT / "source" / "api" / "perfil",
    _REPO_ROOT / "source" / "api" / "parser.py",
    _REPO_ROOT / "source" / "api" / "downloader.py",
    _REPO_ROOT / "source" / "api" / "assembler.py",
]


def _importar_encaje() -> None:
    """Importa el subpaquete y todos sus módulos hosting."""
    for nombre in _MODULOS_ENCAJE:
        importlib.import_module(nombre)


def _importar_encaje_fresco() -> set[str]:
    """Reimporta el encaje desde cero y devuelve los módulos nuevos."""
    for nombre in [
        nombre
        for nombre in list(sys.modules)
        if nombre == "source.api.encaje" or nombre.startswith("source.api.encaje.")
    ]:
        del sys.modules[nombre]

    modulos_antes = set(sys.modules)

    _importar_encaje()

    return set(sys.modules) - modulos_antes


def _ficheros_protegidos() -> list[Path]:
    """Lista los ficheros de los módulos ajenos que el encaje no debe tocar."""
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
    """Ficheros .py del subpaquete del encaje."""
    ficheros = sorted(_PAQUETE_ENCAJE.glob("*.py"))
    assert ficheros, "Debe haber módulos .py en source/api/encaje/"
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


def _dependencias_declaradas() -> list[str]:
    """Dependencias declaradas en ``[project].dependencies`` de pyproject.toml."""
    with _PYPROJECT.open("rb") as manejador:
        contenido = tomllib.load(manejador)
    return list(contenido.get("project", {}).get("dependencies", []))


def _script_importacion() -> str:
    """Script que importa el encaje con la apertura de SQLite interceptada."""
    return (
        "import importlib\n"
        "import sqlite3\n"
        "\n"
        "def _conexion_prohibida(*args, **kwargs):\n"
        "    raise AssertionError('importar el encaje no debe abrir SQLite')\n"
        "\n"
        "sqlite3.connect = _conexion_prohibida\n"
        "\n"
        f"for nombre in {_MODULOS_ENCAJE!r}:\n"
        "    importlib.import_module(nombre)\n"
    )


def _importar_en_proceso_aislado(directorio: Path) -> subprocess.CompletedProcess:
    """Importa el encaje desde un intérprete nuevo con el directorio indicado."""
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


def test_encaje_subpackage_imports_without_error() -> None:
    """Importar source.api.encaje no lanza error."""
    assert importlib.import_module("source.api.encaje") is not None


def test_encaje_hosting_modules_import_without_error() -> None:
    """Los módulos hosting de los componentes del diseño importan sin error."""
    for nombre in _MODULOS_ENCAJE:
        assert importlib.import_module(nombre) is not None


@pytest.mark.parametrize("module_name", ["httpx", "numpy", "yaml"])
def test_required_dependencies_are_available(module_name: str) -> None:
    """Las dependencias que exige el diseño se pueden importar."""
    assert importlib.import_module(module_name) is not None


def test_required_dependencies_are_declared_in_pyproject() -> None:
    """httpx, numpy y PyYAML ya están declarados en pyproject.toml."""
    declaradas = {dependencia.lower() for dependencia in _dependencias_declaradas()}
    for requerida in ("httpx", "numpy", "pyyaml"):
        assert any(
            dependencia == requerida or dependencia.startswith(requerida + "[")
            or dependencia.startswith(requerida + " ")
            or dependencia.startswith(requerida + ";")
            or dependencia.startswith(requerida + "==")
            for dependencia in declaradas
        ), f"pyproject.toml debe declarar '{requerida}'"


def test_pyproject_has_no_ollama_dependency() -> None:
    """Ninguna dependencia de pyproject.toml contiene la cadena 'ollama' (SUP-013)."""
    for dependencia in _dependencias_declaradas():
        assert "ollama" not in dependencia.lower(), (
            f"pyproject.toml no debe declarar la dependencia '{dependencia}': "
            "el cliente se implementa con httpx (SUP-013)"
        )


def test_encaje_does_not_import_database_engines() -> None:
    """El encaje no importa motores de BD servidor, vectores ni clientes de terceros."""
    for nombre in _importar_encaje_fresco():
        minusculas = nombre.lower()
        for prohibido in _PREFIJOS_IMPORT_PROHIBIDOS:
            assert not (
                minusculas == prohibido
                or minusculas.startswith(prohibido + ".")
                or minusculas.startswith(prohibido + "-")
                or minusculas.startswith(prohibido + "_")
            ), f"source.api.encaje no debe importar '{prohibido}': {nombre}"


def test_encaje_sources_do_not_reference_forbidden_engines() -> None:
    """El código del encaje no referencia motores servidor, vectores ni texto completo."""
    for fuente in _fuentes_del_paquete():
        contenido = fuente.read_text(encoding="utf-8").lower()
        for token in _TOKENS_FUENTE_PROHIBIDOS:
            assert token not in contenido, (
                f"{fuente.name} no debe referenciar '{token}' conforme a DEC-001"
            )


def test_encaje_does_not_import_protected_modules() -> None:
    """Los módulos del encaje no importan los subpaquetes ajenos del API."""
    for nombre in _importar_encaje_fresco():
        for protegido in _MODULOS_PROTEGIDOS:
            assert not (nombre == protegido or nombre.startswith(protegido + ".")), (
                f"source.api.encaje no debe importar '{protegido}': {nombre}"
            )


def test_encaje_does_not_reference_protected_paths() -> None:
    """El código del encaje no referencia las rutas de los submódulos ajenos."""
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


def test_encaje_does_not_import_foreign_embedding_serializer() -> None:
    """Ningún módulo importa la serialización del embedding de otro subpaquete."""
    for fuente in _fuentes_del_paquete():
        contenido = fuente.read_text(encoding="utf-8")
        assert "serializar_embedding" not in contenido, (
            f"{fuente.name} no debe importar serializar_embedding: la "
            "serialización float32 se resuelve de forma local (DEC-002)"
        )

    for nombre in _importar_encaje_fresco():
        assert not nombre.startswith("source.api.persistencia"), (
            f"source.api.encaje no debe importar módulos de persistencia: {nombre}"
        )


def test_encaje_import_does_not_modify_protected_files() -> None:
    """Importar el encaje no escribe ni modifica los ficheros de módulos ajenos."""
    ficheros = _ficheros_protegidos()
    assert ficheros, "Deben existir ficheros en los módulos protegidos"

    huellas_antes = {fichero: _huella(fichero) for fichero in ficheros}

    _importar_encaje_fresco()

    huellas_despues = {fichero: _huella(fichero) for fichero in ficheros}
    assert huellas_despues == huellas_antes, (
        "Importar source.api.encaje no debe escribir ni modificar ficheros de "
        "los módulos ajenos"
    )


def test_encaje_import_does_not_create_or_open_sqlite_files(tmp_path: Path) -> None:
    """Importar el encaje no crea ni abre ningún fichero SQLite (DEC-001)."""
    nombres_antes = _nombres_en_data()

    resultado = _importar_en_proceso_aislado(tmp_path)

    assert resultado.returncode == 0, (
        "Importar source.api.encaje no debe abrir SQLite ni fallar: "
        f"{resultado.stderr.strip()}"
    )
    assert _ficheros_sqlite(tmp_path) == [], (
        "Importar source.api.encaje no debe crear ficheros SQLite en el "
        "directorio de trabajo"
    )
    assert _nombres_en_data() == nombres_antes, (
        "Importar source.api.encaje no debe crear ficheros SQLite en data/"
    )
