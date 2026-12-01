"""Pruebas unitarias del servicio de generación de embeddings (TASK-011).

Comprueban la composición exacta del texto, la normalización de espacios y
caracteres de control, el truncado con hash sobre el texto truncado, las
peticiones en lotes de 8, la omisión de las ofertas cuyo hash ya coincide, el
re-embedding cuando el hash cambia, el rechazo de una dimensión distinta de 768
sin escribir, la persistencia en las cinco columnas con ``float32`` y el digest
del modelo, el deshacer de una escritura fallida y la ausencia de texto o
vector en los logs (REQ-001, REQ-003, DEC-002, DEC-005, DEC-016, ALT-007,
ALT-014, NFR-005).

Las pruebas generales usan un cliente de Ollama y un adaptador de escritura
simulados sobre una caché temporal migrada; las de persistencia usan el
adaptador real sobre un SQLite temporal que reproduce el esquema de
``api-persistencia``.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.embedding_service import (
    DIMENSION_EMBEDDINGS,
    MOTIVO_DIMENSION_INVALIDA,
    ServicioEmbeddings,
)
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.ollama_client import ErrorOllama
from source.api.encaje.prompt_builder import MARCA_TRUNCADO, truncar_texto
from source.api.encaje.read_adapter import OfertaLeida
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding

_COMUNIDAD = "Cantabria"
_DIGEST = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
_TEXTO = "Se busca peón para almacén con carretilla elevadora."


# ---------------------------------------------------------------------------
# Dobles de prueba
# ---------------------------------------------------------------------------

class OllamaFalso:
    """Cliente de Ollama simulado que registra peticiones y devuelve vectores."""

    def __init__(
        self,
        digest: str = _DIGEST,
        dimension: int = DIMENSION_EMBEDDINGS,
        valor: float = 0.5,
    ) -> None:
        self.digest = digest
        self.dimension = dimension
        self.valor = valor
        self.digest_llamadas = 0
        self.lotes: list[list[str]] = []
        self.error_digest: Exception | None = None
        self.error_embeber: Exception | None = None

    def obtener_digest(self, modelo: str | None = None) -> str:
        self.digest_llamadas += 1
        if self.error_digest is not None:
            raise self.error_digest
        return self.digest

    def embeber(self, textos: list[str]) -> list[list[float]]:
        self.lotes.append(list(textos))
        if self.error_embeber is not None:
            raise self.error_embeber
        return [[self.valor] * self.dimension for _ in textos]


class EscrituraFalsa:
    """Adaptador de escritura simulado que registra las llamadas."""

    def __init__(self) -> None:
        self.llamadas: list[dict[str, object]] = []
        self.error: Exception | None = None

    def escribir_embedding(
        self,
        comunidad: str,
        codigo: str,
        vector: object,
        modelo: str,
        digest: str,
        dimension: int,
    ) -> None:
        self.llamadas.append(
            {
                "comunidad": comunidad,
                "codigo": codigo,
                "vector": vector,
                "modelo": modelo,
                "digest": digest,
                "dimension": dimension,
            }
        )
        if self.error is not None:
            raise self.error


# ---------------------------------------------------------------------------
# Ayudas
# ---------------------------------------------------------------------------

def _oferta(
    codigo: str = "OF-1",
    *,
    estado: str = "vigente",
    ocupacion: str = "Peón de almacén",
    municipio: str = "Torrelavega",
    provincia: str = "Cantabria",
    texto: str | None = _TEXTO,
) -> OfertaLeida:
    """Construye una oferta leída con los valores indicados."""
    return OfertaLeida(
        comunidad=_COMUNIDAD,
        codigo=codigo,
        estado=estado,
        ocupacion=ocupacion,
        municipio=municipio,
        provincia=provincia,
        texto_libre=texto,
    )


def _hash_actual(
    servicio: ServicioEmbeddings, oferta: OfertaLeida
) -> str:
    """Hash que el servicio calcula para una oferta en este entorno."""
    return servicio.hash_texto(servicio.preparar_texto(oferta))


# Esquema mínimo que reproduce las columnas relevantes que crea la migración de
# api-persistencia, incluidas las cinco del embedding y los centinelas.
_SCHEMA_OFERTAS = """\
CREATE TABLE ofertas (
    comunidad TEXT NOT NULL,
    provincia TEXT,
    codigo TEXT NOT NULL,
    ocupacion TEXT,
    municipio TEXT,
    sector TEXT DEFAULT '',
    nivel TEXT DEFAULT '',
    contrato TEXT DEFAULT '',
    fecha_inicio_difusion TEXT,
    fecha_fin_difusion TEXT,
    estado TEXT NOT NULL,
    texto_libre TEXT,
    contacto TEXT,
    embedding BLOB,
    embedding_model_name TEXT,
    embedding_model_version TEXT,
    embedding_dim INTEGER,
    interesada INTEGER DEFAULT 0,
    fecha_alta TEXT NOT NULL,
    fecha_cierre TEXT,
    fecha_ultima_actualizacion TEXT NOT NULL,
    PRIMARY KEY (comunidad, codigo)
);
"""

_SQL_INSERT = """\
INSERT INTO ofertas
    (comunidad, provincia, codigo, ocupacion, municipio, sector, nivel,
     contrato, fecha_inicio_difusion, fecha_fin_difusion, estado, texto_libre,
     contacto, embedding, embedding_model_name, embedding_model_version,
     embedding_dim, interesada, fecha_alta, fecha_cierre,
     fecha_ultima_actualizacion)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_CENTINELAS = {
    "texto_libre": "Texto libre confidencial que nadie debe tocar",
    "contacto": "Ana Pérez - 600 123 123 - ana@example.test",
    "estado": "vigente",
    "interesada": 1,
    "fecha_alta": "2026-01-02T03:04:05+00:00",
    "fecha_cierre": "2026-02-03",
    "ocupacion": "Programador",
    "municipio": "Santander",
    "provincia": "Cantabria",
    "fecha_inicio_difusion": "2026-01-01",
    "fecha_fin_difusion": "2026-02-01",
}


def _insertar_oferta(
    conexion: sqlite3.Connection,
    codigo: str,
    *,
    comunidad: str = _COMUNIDAD,
    **valores: object,
) -> None:
    """Inserta una oferta con los centinelas y los valores indicados."""
    datos: dict[str, object] = {
        "comunidad": comunidad,
        "provincia": "Cantabria",
        "codigo": codigo,
        "ocupacion": "Programador",
        "municipio": "Santander",
        "sector": "",
        "nivel": "",
        "contrato": "",
        "fecha_inicio_difusion": "2026-01-01",
        "fecha_fin_difusion": "2026-02-01",
        "estado": "vigente",
        "texto_libre": _TEXTO,
        "contacto": "contacto@example.test",
        "embedding": None,
        "embedding_model_name": None,
        "embedding_model_version": None,
        "embedding_dim": None,
        "interesada": 0,
        "fecha_alta": "2026-01-02T03:04:05+00:00",
        "fecha_cierre": None,
        "fecha_ultima_actualizacion": "2026-01-02T03:04:05+00:00",
    }
    datos.update(valores)
    conexion.execute(
        _SQL_INSERT,
        (
            datos["comunidad"],
            datos["provincia"],
            datos["codigo"],
            datos["ocupacion"],
            datos["municipio"],
            datos["sector"],
            datos["nivel"],
            datos["contrato"],
            datos["fecha_inicio_difusion"],
            datos["fecha_fin_difusion"],
            datos["estado"],
            datos["texto_libre"],
            datos["contacto"],
            datos["embedding"],
            datos["embedding_model_name"],
            datos["embedding_model_version"],
            datos["embedding_dim"],
            datos["interesada"],
            datos["fecha_alta"],
            datos["fecha_cierre"],
            datos["fecha_ultima_actualizacion"],
        ),
    )


def _crear_bd_ofertas(
    ruta: str | Path, ofertas: list[dict[str, object]] | None = None
) -> str:
    """Crea un SQLite de ofertas con la tabla y las filas indicadas."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.executescript(_SCHEMA_OFERTAS)
        for oferta in ofertas or []:
            _insertar_oferta(conexion, **oferta)
        conexion.commit()
    finally:
        conexion.close()
    return str(ruta)


def _fila_oferta(
    ruta: str, comunidad: str = _COMUNIDAD, codigo: str = "OF-1"
) -> dict:
    """Devuelve una oferta como diccionario de columnas a valores."""
    conexion = sqlite3.connect(ruta)
    try:
        conexion.row_factory = sqlite3.Row
        fila = conexion.execute(
            "SELECT * FROM ofertas WHERE comunidad = ? AND codigo = ?;",
            (comunidad, codigo),
        ).fetchone()
    finally:
        conexion.close()
    assert fila is not None
    return dict(fila)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def config() -> ConfigEncaje:
    """Configuración con los valores por defecto del diseño."""
    return ConfigEncaje()


@pytest.fixture()
def ruta_cache(tmp_path: Path) -> Path:
    """Caché temporal propia del encaje, migrada desde cero."""
    ruta = tmp_path / "job_emcan_encaje.db"
    migrar_cache(ruta)
    return ruta


@pytest.fixture()
def repositorio(ruta_cache: Path) -> RepositorioEncaje:
    """Repositorio de la caché temporal."""
    return RepositorioEncaje(ruta_cache, 5000)


@pytest.fixture()
def cliente() -> OllamaFalso:
    """Cliente de Ollama simulado."""
    return OllamaFalso()


@pytest.fixture()
def escritura() -> EscrituraFalsa:
    """Adaptador de escritura simulado."""
    return EscrituraFalsa()


@pytest.fixture()
def servicio(
    config: ConfigEncaje,
    cliente: OllamaFalso,
    escritura: EscrituraFalsa,
    repositorio: RepositorioEncaje,
) -> ServicioEmbeddings:
    """Servicio con el cliente y la escritura simulados y la caché real."""
    return ServicioEmbeddings(config, cliente, escritura, repositorio)


# ---------------------------------------------------------------------------
# Composición y normalización
# ---------------------------------------------------------------------------

class TestComposicionYNormalizacion:
    """El texto compuesto y su normalización siguen el diseño."""

    def test_texto_compuesto_exacto(self, servicio: ServicioEmbeddings) -> None:
        oferta = _oferta(
            ocupacion="Peón de almacén",
            municipio="Torrelavega",
            provincia="Cantabria",
            texto="Se busca peón para almacén con carretilla.",
        )

        assert servicio.componer_texto(oferta) == (
            "Ocupación: Peón de almacén. Municipio: Torrelavega. "
            "Provincia: Cantabria. Texto: Se busca peón para almacén con "
            "carretilla."
        )

    def test_normalizacion_espacios_y_control(
        self, servicio: ServicioEmbeddings
    ) -> None:
        texto = "  Peón\tde\n\nalmacén\x00  con   carretilla  \r\n"

        assert servicio.normalizar_texto(texto) == (
            "Peón de almacén con carretilla"
        )

    def test_normalizacion_conserva_tildes_y_enes(
        self, servicio: ServicioEmbeddings
    ) -> None:
        texto = "Diseñador en Santander: ñandú, ágil y añoso"

        assert servicio.normalizar_texto(texto) == texto


# ---------------------------------------------------------------------------
# Truncado y hash (ALT-007)
# ---------------------------------------------------------------------------

class TestTruncadoYHash:
    """El texto se trunca y el hash se calcula sobre el texto truncado."""

    def test_texto_largo_se_trunca_y_el_hash_es_sobre_el_truncado(
        self, servicio: ServicioEmbeddings, config: ConfigEncaje
    ) -> None:
        limite = config.prompt.max_caracteres_texto
        texto = "palabra " * limite
        oferta = _oferta(texto=texto)

        preparado = servicio.preparar_texto(oferta)

        assert len(preparado) <= limite
        assert preparado.endswith(MARCA_TRUNCADO)
        assert servicio.hash_texto(texto) == servicio.hash_texto(
            truncar_texto(texto, limite)
        )
        assert servicio.hash_texto(texto) != hashlib.sha256(
            texto.encode("utf-8")
        ).hexdigest()

    def test_el_hash_es_estable(self, servicio: ServicioEmbeddings) -> None:
        texto = "Texto de la oferta con tildes: ñandú y diseño."

        assert servicio.hash_texto(texto) == servicio.hash_texto(texto)
        assert len(servicio.hash_texto(texto)) == 64


# ---------------------------------------------------------------------------
# Lotes, omisión y actualización del hash (DEC-005, REQ-003, DEC-016)
# ---------------------------------------------------------------------------

class TestLotesYHashAlmacenado:
    """Peticiones en lotes de 8, omisión por hash y actualización del hash."""

    def test_nueve_ofertas_dos_peticiones_8_y_1(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
    ) -> None:
        ofertas = [_oferta(f"OF-{numero}") for numero in range(9)]

        resumen = servicio.procesar(ofertas)

        assert len(cliente.lotes) == 2
        assert [len(lote) for lote in cliente.lotes] == [8, 1]
        assert resumen.procesadas == 9
        assert resumen.exitos == 9
        assert resumen.fallos == 0
        assert len(escritura.llamadas) == 9

    def test_hash_coincidente_omite_sin_pedir_vectores(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
        repositorio: RepositorioEncaje,
    ) -> None:
        oferta = _oferta()
        repositorio.guardar_hash_embedding(
            _COMUNIDAD,
            oferta.codigo,
            servicio._modelo,
            cliente.digest,
            _hash_actual(servicio, oferta),
        )

        resumen = servicio.procesar([oferta])

        assert cliente.lotes == []
        assert escritura.llamadas == []
        assert resumen.omitidas == 1
        assert resumen.exitos == 0
        assert resumen.fallos == 0

    def test_hash_distinto_reeembe_y_actualiza(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
        repositorio: RepositorioEncaje,
    ) -> None:
        oferta = _oferta()
        repositorio.guardar_hash_embedding(
            _COMUNIDAD,
            oferta.codigo,
            servicio._modelo,
            cliente.digest,
            "hash-de-un-texto-anterior",
        )

        resumen = servicio.procesar([oferta])

        assert len(cliente.lotes) == 1
        assert len(escritura.llamadas) == 1
        assert resumen.exitos == 1
        assert repositorio.leer_hash_embedding(
            _COMUNIDAD, oferta.codigo, servicio._modelo, cliente.digest
        ) == _hash_actual(servicio, oferta)

    def test_nombre_digest_y_dimension_del_modelo(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
    ) -> None:
        servicio.procesar([_oferta()])

        llamada = escritura.llamadas[0]
        assert llamada["modelo"] == "nomic-embed-text"
        assert llamada["digest"] == cliente.digest
        assert llamada["dimension"] == DIMENSION_EMBEDDINGS
        assert llamada["vector"] == [cliente.valor] * DIMENSION_EMBEDDINGS

    def test_sin_texto_o_sin_ficha_no_se_embeben(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
    ) -> None:
        ofertas = [
            _oferta("SIN-TEXTO", texto=None),
            _oferta("VACIO", texto=""),
            _oferta("BLANCOS", texto="   "),
            _oferta("SIN-FICHA", estado="sin_ficha"),
        ]

        resumen = servicio.procesar(ofertas)

        assert resumen.procesadas == 0
        assert cliente.lotes == []
        assert cliente.digest_llamadas == 0
        assert escritura.llamadas == []


# ---------------------------------------------------------------------------
# Dimensión del vector
# ---------------------------------------------------------------------------

class TestDimension:
    """Un vector con dimensión distinta de 768 se marca fallido sin escribir."""

    def test_dimension_distinta_marca_fallida_sin_escribir(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
        repositorio: RepositorioEncaje,
    ) -> None:
        cliente.dimension = 512
        oferta = _oferta()

        resumen = servicio.procesar([oferta])

        assert resumen.fallos == 1
        assert resumen.exitos == 0
        assert resumen.ofertas_fallidas[0].codigo == oferta.codigo
        assert resumen.ofertas_fallidas[0].error == MOTIVO_DIMENSION_INVALIDA
        assert escritura.llamadas == []
        assert repositorio.leer_hash_embedding(
            _COMUNIDAD, oferta.codigo, servicio._modelo, cliente.digest
        ) is None


# ---------------------------------------------------------------------------
# Persistencia con el adaptador real (DEC-002, DEC-016, ALT-014)
# ---------------------------------------------------------------------------

class TestPersistenciaReal:
    """El servicio persiste las cinco columnas con el adaptador real."""

    def _servicio(
        self,
        tmp_path: Path,
        config: ConfigEncaje,
        cliente: OllamaFalso,
        *,
        con_centinelas: bool = False,
        trigger_fallo: bool = False,
    ) -> tuple[ServicioEmbeddings, str, RepositorioEncaje]:
        oferta = {"codigo": "OF-1"}
        if con_centinelas:
            oferta.update(_CENTINELAS)
        ruta_ofertas = _crear_bd_ofertas(
            tmp_path / "job_emcan.db", [oferta]
        )
        if trigger_fallo:
            conexion = sqlite3.connect(ruta_ofertas)
            try:
                conexion.executescript(
                    """
                    CREATE TRIGGER fallo_simulado
                    BEFORE UPDATE ON ofertas
                    BEGIN
                        SELECT RAISE(ABORT, 'fallo simulado');
                    END;
                    """
                )
                conexion.commit()
            finally:
                conexion.close()

        ruta_cache = tmp_path / "job_emcan_encaje.db"
        migrar_cache(ruta_cache)
        repositorio = RepositorioEncaje(ruta_cache, 5000)
        servicio = ServicioEmbeddings(
            config,
            cliente,
            AdaptadorEscrituraEmbedding(ruta_ofertas, 5000),
            repositorio,
        )
        return servicio, ruta_ofertas, repositorio

    def test_vector_float32_dimension_y_metadatos(
        self,
        config: ConfigEncaje,
        cliente: OllamaFalso,
        tmp_path: Path,
    ) -> None:
        servicio, ruta_ofertas, _ = self._servicio(
            tmp_path, config, cliente
        )

        resumen = servicio.procesar([_oferta()])

        assert resumen.exitos == 1
        fila = _fila_oferta(ruta_ofertas)
        assert isinstance(fila["embedding"], bytes)
        assert len(fila["embedding"]) == DIMENSION_EMBEDDINGS * 4
        vector = np.frombuffer(fila["embedding"], dtype="<f4")
        assert vector.shape == (DIMENSION_EMBEDDINGS,)
        assert np.array_equal(
            vector,
            np.full(DIMENSION_EMBEDDINGS, cliente.valor, dtype="<f4"),
        )
        assert fila["embedding_model_name"] == "nomic-embed-text"
        assert fila["embedding_model_version"] == cliente.digest
        assert fila["embedding_dim"] == DIMENSION_EMBEDDINGS

    def test_solo_cambian_las_cinco_columnas(
        self,
        config: ConfigEncaje,
        cliente: OllamaFalso,
        tmp_path: Path,
    ) -> None:
        servicio, ruta_ofertas, _ = self._servicio(
            tmp_path, config, cliente, con_centinelas=True
        )
        antes = _fila_oferta(ruta_ofertas)

        servicio.procesar([_oferta()])

        despues = _fila_oferta(ruta_ofertas)
        columnas_ajenas = set(antes) - {
            "embedding",
            "embedding_model_name",
            "embedding_model_version",
            "embedding_dim",
            "fecha_ultima_actualizacion",
        }
        for columna in columnas_ajenas:
            assert despues[columna] == antes[columna], columna
        assert despues["embedding"] is not None

    def test_fallo_de_escritura_deshace_y_no_guarda_hash(
        self,
        config: ConfigEncaje,
        cliente: OllamaFalso,
        tmp_path: Path,
    ) -> None:
        servicio, ruta_ofertas, repositorio = self._servicio(
            tmp_path, config, cliente, con_centinelas=True, trigger_fallo=True
        )
        antes = _fila_oferta(ruta_ofertas)

        resumen = servicio.procesar([_oferta()])

        assert resumen.fallos == 1
        assert resumen.exitos == 0
        assert resumen.ofertas_fallidas[0].error == "escritura"
        despues = _fila_oferta(ruta_ofertas)
        for columna in (
            "embedding",
            "embedding_model_name",
            "embedding_model_version",
            "embedding_dim",
            "fecha_ultima_actualizacion",
        ):
            assert despues[columna] == antes[columna], columna
        assert repositorio.leer_hash_embedding(
            _COMUNIDAD, "OF-1", servicio._modelo, cliente.digest
        ) is None


# ---------------------------------------------------------------------------
# Fallo de Ollama y privacidad del log (REQ-015, NFR-005)
# ---------------------------------------------------------------------------

class TestFallosYPrivacidad:
    """Un fallo de Ollama se anota y los logs no contienen texto ni vector."""

    def test_fallo_al_pedir_vectores_marca_las_ofertas_de_lote(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        escritura: EscrituraFalsa,
    ) -> None:
        cliente.error_embeber = ErrorOllama("timeout")

        resumen = servicio.procesar([_oferta("OF-1"), _oferta("OF-2")])

        assert resumen.fallos == 2
        assert resumen.exitos == 0
        assert {fallo.error for fallo in resumen.ofertas_fallidas} == {
            "timeout"
        }
        assert escritura.llamadas == []

    def test_logs_sin_texto_ni_vector(
        self,
        servicio: ServicioEmbeddings,
        cliente: OllamaFalso,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cliente.valor = 9876.5432
        texto = "TEXTO_SECRETO_DE_PRUEBA"
        caplog.set_level(logging.DEBUG)

        servicio.procesar([_oferta(texto=texto)])

        assert texto not in caplog.text
        assert "9876.5432" not in caplog.text
