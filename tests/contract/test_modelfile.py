import re
from pathlib import Path


RAIZ_PROYECTO = Path(__file__).resolve().parents[2]
CODIGO_API = RAIZ_PROYECTO / "source" / "api"
CARPETA_ENCAJE = CODIGO_API / "encaje"

# Único fichero fuera de `source/api/encaje/` que puede nombrar al cliente de
# Ollama: el `lifespan` de `main.py` lo instancia, lo guarda y lo cierra
# (TASK-017). La invocación a Ollama sigue viviendo solo en el subpaquete.
FICHEROS_COM_REFERENCIA_AL_CLIENTE = ("source/api/main.py",)

# Referencias legítimas a la integración del encaje: el módulo del cliente,
# los nombres de la clase y de la variable con la que `main.py` lo usa y la
# frase del mensaje de log con la que lo nombra al cerrarlo.
REFERENCIA_AL_CLIENTE_OLLAMA = re.compile(
    r"source\.api\.encaje\.ollama_client|cliente_?ollama|cliente de ollama"
)

# Ficheros que la prohibición debe seguir cubriendo. Si la exclusión del
# subpaquete del encaje se llevara por delante alguno, el contrato falla.
FICHEROS_CUBIERTOS_OBLIGATORIOS = (
    "source/api/__init__.py",
    "source/api/assembler.py",
    "source/api/config.py",
    "source/api/downloader.py",
    "source/api/main.py",
    "source/api/models.py",
    "source/api/parser.py",
    "source/api/buscador/__init__.py",
    "source/api/historico/__init__.py",
    "source/api/integridad/__init__.py",
    "source/api/listado/__init__.py",
    "source/api/perfil/__init__.py",
    "source/api/persistencia/__init__.py",
)


def _ficheros_cubiertos() -> list[Path]:
    """Ficheros de `source/api` fuera del subpaquete del encaje."""
    return sorted(
        fichero
        for fichero in CODIGO_API.rglob("*.py")
        if CARPETA_ENCAJE not in fichero.parents
    )


def test_modelfile_existe_y_define_un_modelo_de_referencia() -> None:
    modelfile = RAIZ_PROYECTO / "Modelfile"

    assert modelfile.is_file()
    contenido = modelfile.read_text(encoding="utf-8").strip()
    assert contenido
    assert "FROM " in contenido


def test_api_no_referencia_ollama_ni_inferencia() -> None:
    ficheros_cubiertos = _ficheros_cubiertos()

    # La exclusión es solo por ruta y solo del subpaquete del encaje: ni un
    # fichero de menos (prohibición debilitada) ni uno de más.
    assert set(ficheros_cubiertos) == {
        fichero
        for fichero in CODIGO_API.rglob("*.py")
        if "encaje" not in fichero.relative_to(CODIGO_API).parts
    }
    rutas_cubiertas = {
        fichero.relative_to(RAIZ_PROYECTO).as_posix()
        for fichero in ficheros_cubiertos
    }
    assert set(FICHEROS_CUBIERTOS_OBLIGATORIOS) <= rutas_cubiertas

    trozos: list[str] = []
    for fichero in ficheros_cubiertos:
        relativa = fichero.relative_to(RAIZ_PROYECTO).as_posix()
        texto = fichero.read_text(encoding="utf-8").lower()
        filtrado = REFERENCIA_AL_CLIENTE_OLLAMA.sub(" ", texto)
        if filtrado != texto:
            assert relativa in FICHEROS_COM_REFERENCIA_AL_CLIENTE, (
                f"{relativa} referencia al cliente de Ollama del encaje y no es "
                "el punto de integración de la aplicación"
            )
        trozos.append(filtrado)

    contenido = "\n".join(trozos)

    assert "ollama" not in contenido
    assert "api/generate" not in contenido
    assert "api/chat" not in contenido


def test_dependencias_no_incluyen_cliente_de_ollama() -> None:
    pyproject = (RAIZ_PROYECTO / "pyproject.toml").read_text(encoding="utf-8").lower()

    assert "ollama" not in pyproject
