"""Pruebas unitarias del AdaptadorEscrituraEmbedding (TASK-008).

Comprueban que el adaptador actualiza en un SQLite que simula el esquema de
``api-persistencia`` únicamente las cinco columnas del embedding, filtradas por
``(comunidad, codigo)``: los centinelas del resto de columnas siguen intactos,
el BLOB es ``float32`` contiguo con el nombre y el digest del modelo, una oferta
inexistente no inserta ninguna fila y un fallo de escritura deshace la
transacción. Verifican también que el esquema y ``schema_version`` no cambian y
que no se modifica ningún fichero bajo ``source/api/persistencia/``.
Todas las pruebas trabajan sobre ``tmp_path``.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from source.api.encaje.write_adapter import (
    MOTIVO_DIMENSION_INVALIDA,
    MOTIVO_OFERTA_INEXISTENTE,
    AdaptadorEscrituraEmbedding,
    ErrorEscrituraEmbedding,
    serializar_vector,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_RUTA_PERSISTENCIA = _REPO_ROOT / "source" / "api" / "persistencia"

_MODELO = "nomic-embed-text"
_DIGEST = "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
_DIMENSION = 768

#: Las cinco columnas que el adaptador puede modificar (DEC-002, SUP-002).
_COLUMNAS_EMBEDDING = (
    "embedding",
    "embedding_model_name",
    "embedding_model_version",
    "embedding_dim",
    "fecha_ultima_actualizacion",
)

# Misma tabla `ofertas` que crea la migración 001 de api-persistencia, con las
# columnas del embedding y `fecha_cierre` incluidas, más `schema_version`.
_SCHEMA = """\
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
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
INSERT INTO schema_version (version, applied_at)
VALUES (1, '2026-01-01T00:00:00+00:00');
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

#: Valores centinela que deben sobrevivir a la escritura del embedding.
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _vector() -> np.ndarray:
    """Vector de la dimensión configurada, en ``float32``."""
    return np.linspace(-1.0, 1.0, _DIMENSION, dtype=np.float32)


def _insertar(
    conexion: sqlite3.Connection,
    codigo: str,
    *,
    comunidad: str = "Cantabria",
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
        "texto_libre": "Texto libre de la oferta",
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


def _crear_bd(
    ruta: str | Path, ofertas: list[dict[str, object]] | None = None
) -> str:
    """Crea un SQLite con la tabla ``ofertas`` y las ofertas indicadas."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.executescript(_SCHEMA)
        for oferta in ofertas or []:
            _insertar(conexion, **oferta)
        conexion.commit()
    finally:
        conexion.close()
    return str(ruta)


def _fila(ruta: str, comunidad: str = "Cantabria", codigo: str = "OF-1") -> dict:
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


def _contar_ofertas(ruta: str) -> int:
    """Número de filas de la tabla ``ofertas``."""
    conexion = sqlite3.connect(ruta)
    try:
        return conexion.execute("SELECT COUNT(*) FROM ofertas;").fetchone()[0]
    finally:
        conexion.close()


def _esquema(ruta: str) -> list[tuple]:
    """Definición de tablas e índices del fichero, para detectar cambios."""
    conexion = sqlite3.connect(ruta)
    try:
        return conexion.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name;"
        ).fetchall()
    finally:
        conexion.close()


def _version_esquema(ruta: str) -> list[tuple]:
    """Contenido de la tabla ``schema_version``."""
    conexion = sqlite3.connect(ruta)
    try:
        return conexion.execute(
            "SELECT version, applied_at FROM schema_version ORDER BY version;"
        ).fetchall()
    finally:
        conexion.close()


def _huellas_persistencia() -> dict[str, tuple[int, int]]:
    """Marca de modificación y tamaño de los ficheros de api-persistencia."""
    return {
        str(ruta.relative_to(_RUTA_PERSISTENCIA)): (
            ruta.stat().st_mtime_ns,
            ruta.stat().st_size,
        )
        for ruta in sorted(_RUTA_PERSISTENCIA.rglob("*"))
        if ruta.is_file() and "__pycache__" not in ruta.parts
    }


def _escribir(
    adaptador: AdaptadorEscrituraEmbedding,
    codigo: str = "OF-1",
    comunidad: str = "Cantabria",
    vector: np.ndarray | None = None,
) -> None:
    """Escribe el embedding con el modelo, el digest y la dimensión de prueba."""
    adaptador.escribir_embedding(
        comunidad=comunidad,
        codigo=codigo,
        vector=_vector() if vector is None else vector,
        modelo=_MODELO,
        digest=_DIGEST,
        dimension=_DIMENSION,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def ruta_bd(tmp_path: Path) -> str:
    """SQLite temporal con una oferta que reproduce el esquema real."""
    return _crear_bd(tmp_path / "job_emcan.db", [{"codigo": "OF-1"}])


@pytest.fixture()
def adaptador(ruta_bd: str) -> AdaptadorEscrituraEmbedding:
    return AdaptadorEscrituraEmbedding(ruta_bd, 5000)


# ---------------------------------------------------------------------------
# Pruebas: centinelas y columnas ajenas (DEC-002, SUP-002)
# ---------------------------------------------------------------------------

class TestColumnasAjenasIntactas:
    """Solo cambian las cinco columnas del embedding."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        return _crear_bd(
            tmp_path / "job_emcan.db", [{"codigo": "OF-1", **_CENTINELAS}]
        )

    def test_centinelas_siguen_intactos(self, ruta: str) -> None:
        antes = _fila(ruta)
        for columna, valor in _CENTINELAS.items():
            assert antes[columna] == valor

        _escribir(AdaptadorEscrituraEmbedding(ruta, 5000))

        despues = _fila(ruta)
        for columna, valor in _CENTINELAS.items():
            assert despues[columna] == valor, columna

    def test_solo_cambian_las_cinco_columnas(self, ruta: str) -> None:
        antes = _fila(ruta)

        _escribir(AdaptadorEscrituraEmbedding(ruta, 5000))

        despues = _fila(ruta)
        columnas_ajenas = set(antes) - set(_COLUMNAS_EMBEDDING)
        assert columnas_ajenas
        for columna in columnas_ajenas:
            assert despues[columna] == antes[columna], columna

        assert despues["embedding"] != antes["embedding"]
        assert despues["embedding_model_name"] == _MODELO
        assert despues["embedding_model_version"] == _DIGEST
        assert despues["embedding_dim"] == _DIMENSION
        assert despues["fecha_ultima_actualizacion"] != antes[
            "fecha_ultima_actualizacion"
        ]

    def test_la_sentencia_no_nombra_otras_columnas(self) -> None:
        from source.api.encaje import write_adapter

        sentencia = write_adapter._SQL_UPDATE_EMBEDDING.lower()
        for columna in (
            "texto_libre",
            "contacto",
            "estado",
            "interesada",
            "fecha_alta",
            "fecha_cierre",
            "ocupacion",
            "municipio",
            "provincia",
            "fecha_inicio_difusion",
            "fecha_fin_difusion",
        ):
            assert columna not in sentencia
        assert sentencia.count("update") == 1


# ---------------------------------------------------------------------------
# Pruebas: filtro por la clave natural
# ---------------------------------------------------------------------------

class TestFiltroPorClaveNatural:
    """El UPDATE se filtra por (comunidad, codigo) y no toca otras ofertas."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        return _crear_bd(
            tmp_path / "job_emcan.db",
            [
                {"codigo": "OF-1"},
                {"codigo": "OF-1", "comunidad": "Asturias"},
                {"codigo": "OF-2"},
            ],
        )

    def test_no_altera_otras_ofertas(self, ruta: str) -> None:
        _escribir(AdaptadorEscrituraEmbedding(ruta, 5000))

        objetivo = _fila(ruta, "Cantabria", "OF-1")
        otra_comunidad = _fila(ruta, "Asturias", "OF-1")
        otro_codigo = _fila(ruta, "Cantabria", "OF-2")

        assert objetivo["embedding"] is not None
        assert otra_comunidad["embedding"] is None
        assert otro_codigo["embedding"] is None

    def test_escribe_cada_clave_por_separado(self, ruta: str) -> None:
        adaptador = AdaptadorEscrituraEmbedding(ruta, 5000)
        _escribir(adaptador, comunidad="Asturias", codigo="OF-1")

        assert _fila(ruta, "Asturias", "OF-1")["embedding"] is not None
        assert _fila(ruta, "Cantabria", "OF-1")["embedding"] is None


# ---------------------------------------------------------------------------
# Pruebas: serialización float32, nombre y digest (DEC-016)
# ---------------------------------------------------------------------------

class TestSerializacionYMetadatos:
    """El BLOB es float32 contiguo y los metadatos guardan nombre y digest."""

    def test_serializar_vector_es_float32_de_cuatro_bytes(
        self,
    ) -> None:
        blob = serializar_vector([0.0, 0.5, -1.0])

        assert isinstance(blob, bytes)
        assert len(blob) == 3 * 4
        assert np.frombuffer(blob, dtype="<f4").tolist() == [0.0, 0.5, -1.0]

    def test_blob_contiguo_de_longitud_dimension_por_cuatro(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        vector = _vector()

        _escribir(adaptador, vector=vector)

        blob = _fila(ruta_bd)["embedding"]
        assert isinstance(blob, bytes)
        assert len(blob) == _DIMENSION * 4
        assert blob == np.ascontiguousarray(
            np.asarray(vector, dtype="<f4")
        ).tobytes()

        reconstruido = np.frombuffer(blob, dtype="<f4")
        assert reconstruido.shape == (_DIMENSION,)
        assert np.array_equal(reconstruido, vector)

    def test_nombre_y_digest_del_modelo(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        _escribir(adaptador)

        fila = _fila(ruta_bd)
        assert fila["embedding_model_name"] == _MODELO
        assert fila["embedding_model_version"] == _DIGEST
        assert fila["embedding_model_version"] != fila["embedding_model_name"]

    def test_dimension_real_del_vector(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        _escribir(adaptador)

        assert _fila(ruta_bd)["embedding_dim"] == 768

    def test_dimension_inconsistente_no_escribe(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        with pytest.raises(ErrorEscrituraEmbedding) as error:
            adaptador.escribir_embedding(
                comunidad="Cantabria",
                codigo="OF-1",
                vector=_vector(),
                modelo=_MODELO,
                digest=_DIGEST,
                dimension=512,
            )

        assert error.value.motivo == MOTIVO_DIMENSION_INVALIDA
        assert _fila(ruta_bd)["embedding"] is None


# ---------------------------------------------------------------------------
# Pruebas: oferta inexistente (SUP-C-002)
# ---------------------------------------------------------------------------

class TestOfertaInexistente:
    """Una clave inexistente es un error controlado y no inserta filas."""

    def test_error_controlado_sin_insertar(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        filas_antes = _contar_ofertas(ruta_bd)

        with pytest.raises(ErrorEscrituraEmbedding) as error:
            _escribir(adaptador, codigo="NO-EXISTE")

        assert error.value.motivo == MOTIVO_OFERTA_INEXISTENTE
        assert _contar_ofertas(ruta_bd) == filas_antes
        assert _fila(ruta_bd)["embedding"] is None

        conexion = sqlite3.connect(ruta_bd)
        try:
            existe = conexion.execute(
                "SELECT 1 FROM ofertas WHERE codigo = 'NO-EXISTE';"
            ).fetchone()
        finally:
            conexion.close()
        assert existe is None

    def test_fichero_inexistente_no_se_crea(self, tmp_path: Path) -> None:
        ruta = tmp_path / "no_existe.db"
        adaptador = AdaptadorEscrituraEmbedding(str(ruta), 5000)

        with pytest.raises(ErrorEscrituraEmbedding) as error:
            _escribir(adaptador)

        assert error.value.motivo == "inexistente"
        assert not ruta.exists()

    def test_el_error_no_propaga_detalles_internos(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        with pytest.raises(ErrorEscrituraEmbedding) as error:
            _escribir(adaptador, codigo="NO-EXISTE")

        assert not isinstance(error.value, sqlite3.Error)
        assert error.value.mensaje
        assert ruta_bd not in str(error.value)
        assert "Error de escritura del embedding" in str(error.value)


# ---------------------------------------------------------------------------
# Pruebas: fallo de escritura y transacción (ALT-014)
# ---------------------------------------------------------------------------

class TestFalloDeEscritura:
    """Un fallo simulado deshace la transacción y conserva los valores previos."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        ruta = _crear_bd(tmp_path / "job_emcan.db", [{"codigo": "OF-1"}])
        conexion = sqlite3.connect(ruta)
        try:
            conexion.executescript(
                """
                CREATE TRIGGER fallo_simulado
                BEFORE UPDATE ON ofertas
                BEGIN
                    SELECT RAISE(ABORT, 'fallo de escritura simulado');
                END;
                """
            )
            conexion.commit()
        finally:
            conexion.close()
        return ruta

    def test_rollback_conserva_los_valores_previos(self, ruta: str) -> None:
        antes = _fila(ruta)

        with pytest.raises(ErrorEscrituraEmbedding):
            _escribir(AdaptadorEscrituraEmbedding(ruta, 5000))

        despues = _fila(ruta)
        for columna in _COLUMNAS_EMBEDDING:
            assert despues[columna] == antes[columna], columna
        assert despues["embedding"] is None
        assert despues["embedding_dim"] is None


# ---------------------------------------------------------------------------
# Pruebas: efectos sobre el fichero (SUP-002, SUP-C-002)
# ---------------------------------------------------------------------------

class TestEfectosSobreElFichero:
    """La marca de modificación cambia; el esquema y schema_version no."""

    def test_marca_de_modificacion_cambia_pero_el_esquema_no(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        marca_antigua = 1_600_000_000_000_000_000
        os.utime(ruta_bd, ns=(marca_antigua, marca_antigua))
        marca_antes = os.stat(ruta_bd).st_mtime_ns
        esquema_antes = _esquema(ruta_bd)
        version_antes = _version_esquema(ruta_bd)

        _escribir(adaptador)

        assert os.stat(ruta_bd).st_mtime_ns != marca_antes
        assert _esquema(ruta_bd) == esquema_antes
        assert _version_esquema(ruta_bd) == version_antes

    def test_numero_de_filas_identico(
        self, adaptador: AdaptadorEscrituraEmbedding, ruta_bd: str
    ) -> None:
        filas_antes = _contar_ofertas(ruta_bd)

        _escribir(adaptador)

        assert _contar_ofertas(ruta_bd) == filas_antes

    def test_no_modifica_bajo_el_modulo_de_persistencia(
        self, adaptador: AdaptadorEscrituraEmbedding
    ) -> None:
        assert _RUTA_PERSISTENCIA.is_dir()
        antes = _huellas_persistencia()
        assert antes, "Deben existir ficheros en source/api/persistencia/"

        _escribir(adaptador)

        assert _huellas_persistencia() == antes

    def test_el_adaptador_no_importa_el_repositorio_de_persistencia(self) -> None:
        from source.api.encaje import write_adapter

        fuente = Path(write_adapter.__file__).read_text(encoding="utf-8")
        assert "source.api.persistencia" not in fuente
        assert "serializar_embedding" not in fuente
