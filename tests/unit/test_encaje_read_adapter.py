"""Pruebas unitarias del AdaptadorLecturaOfertas (TASK-007).

Comprueban que el adaptador lee las ofertas en modo solo lectura sobre un
SQLite que simula el esquema de api-persistencia: consulta por clave natural,
escaneo de vigentes con texto, escaneo de cerradas recientes con texto y
consulta de pendientes de embedding. Verifican también que no escribe, que no
crea el fichero si no existe, que no altera su marca de modificación y que un
fichero inexistente, no válido o sin la tabla ``ofertas`` produce un error
controlado distinguible. Todas las pruebas trabajan sobre ``tmp_path``.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import pytest

from source.api.encaje.read_adapter import (
    MOTIVO_INEXISTENTE,
    MOTIVO_NO_VALIDO,
    MOTIVO_SIN_TABLA_OFERTAS,
    AdaptadorLecturaOfertas,
    ErrorAccesoOfertas,
    OfertaConEmbedding,
    OfertaLeida,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_RUTA_PERSISTENCIA = _REPO_ROOT / "source" / "api" / "persistencia"

# Misma tabla `ofertas` que crea la migración 001 de api-persistencia, con las
# columnas del embedding y `fecha_cierre` incluidas.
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

#: Modelo y digest con los que se comprueba el estado del embedding.
_MODELO = "nomic-embed-text"
_VERSION_MODELO = "digest-actual"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _insertar(
    conexion: sqlite3.Connection,
    codigo: str,
    *,
    comunidad: str = "Cantabria",
    estado: str = "vigente",
    texto_libre: str | None = "Texto libre de la oferta",
    fecha_cierre: str | None = None,
    interesada: int = 0,
    embedding: bytes | None = None,
    embedding_model_name: str | None = None,
    embedding_model_version: str | None = None,
) -> None:
    """Inserta una oferta con los valores por defecto del esquema simulado."""
    conexion.execute(
        _SQL_INSERT,
        (
            comunidad,
            "Cantabria",
            codigo,
            "Programador",
            "Santander",
            "",
            "",
            "",
            "15/11/2026",
            "20/11/2026",
            estado,
            texto_libre,
            "contacto@test.com",
            embedding,
            embedding_model_name,
            embedding_model_version,
            768 if embedding is not None else None,
            interesada,
            "2026-11-15T10:00:00+00:00",
            fecha_cierre,
            "2026-11-15T10:00:00+00:00",
        ),
    )


def _crear_bd(
    ruta: str | Path, ofertas: list[dict[str, object]] | None = None
) -> str:
    """Crea un SQLite con la tabla ``ofertas`` y las ofertas indicadas."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(_SCHEMA)
        for oferta in ofertas or []:
            _insertar(conexion, **oferta)
        conexion.commit()
    finally:
        conexion.close()
    return str(ruta)


def _fecha_hace(dias: int) -> str:
    """Fecha ISO 8601 de hace ``dias`` días, como la escribe api-historico."""
    return (date.today() - timedelta(days=dias)).isoformat()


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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def ruta_bd(tmp_path: Path) -> str:
    """SQLite temporal que simula el esquema de api-persistencia."""
    return _crear_bd(
        tmp_path / "job_emcan.db",
        [
            {"codigo": "VIG-001"},
            {"codigo": "VIG-002", "texto_libre": "Otro texto libre"},
        ],
    )


@pytest.fixture()
def adaptador(ruta_bd: str) -> AdaptadorLecturaOfertas:
    return AdaptadorLecturaOfertas(ruta_bd)


# ---------------------------------------------------------------------------
# Pruebas: conexión en solo lectura (DEC-009)
# ---------------------------------------------------------------------------

class TestSoloLectura:
    """La conexión es de solo consulta y se cierra al terminar cada operación."""

    @pytest.mark.parametrize(
        "escritura",
        [
            "INSERT INTO ofertas (comunidad, codigo, estado, fecha_alta, "
            "fecha_ultima_actualizacion) VALUES "
            "('Cantabria', '999999999999', 'vigente', '2026-11-22', '2026-11-22')",
            "UPDATE ofertas SET ocupacion = 'Otro'",
            "DELETE FROM ofertas",
        ],
    )
    def test_escritura_rechazada_por_sqlite(
        self, adaptador: AdaptadorLecturaOfertas, escritura: str
    ) -> None:
        with adaptador._conexion() as conexion:
            with pytest.raises(sqlite3.OperationalError):
                conexion.execute(escritura)

        # Los datos siguen intactos.
        assert len(adaptador.escanear_vigentes_con_texto()) == 2

    def test_busy_timeout_mayor_que_cero(
        self, adaptador: AdaptadorLecturaOfertas
    ) -> None:
        with adaptador._conexion() as conexion:
            timeout = conexion.execute("PRAGMA busy_timeout;").fetchone()[0]

        assert timeout > 0

    def test_no_queda_conexion_abierta_al_terminar(
        self, adaptador: AdaptadorLecturaOfertas, ruta_bd: str
    ) -> None:
        adaptador.leer_oferta("Cantabria", "VIG-001")
        adaptador.escanear_vigentes_con_texto()
        adaptador.escanear_cerradas_recientes(7)
        adaptador.escanear_ofertas_con_embedding(_MODELO, _VERSION_MODELO)

        # En Windows el fichero no se puede renombrar con una conexión abierta.
        destino = ruta_bd + ".renombrado"
        os.replace(ruta_bd, destino)

        assert os.path.isfile(destino)

    def test_marca_de_modificacion_no_cambia(
        self, adaptador: AdaptadorLecturaOfertas, ruta_bd: str
    ) -> None:
        antes = os.stat(ruta_bd).st_mtime_ns

        adaptador.leer_oferta("Cantabria", "VIG-001")
        adaptador.escanear_vigentes_con_texto()
        adaptador.escanear_cerradas_recientes(7)
        adaptador.escanear_ofertas_con_embedding(_MODELO, _VERSION_MODELO)

        assert os.stat(ruta_bd).st_mtime_ns == antes

    def test_no_escribe_bajo_el_modulo_de_persistencia(
        self, adaptador: AdaptadorLecturaOfertas
    ) -> None:
        assert _RUTA_PERSISTENCIA.is_dir()
        antes = _huellas_persistencia()
        assert antes, "Deben existir ficheros en source/api/persistencia/"

        adaptador.leer_oferta("Cantabria", "VIG-001")
        adaptador.escanear_vigentes_con_texto()

        assert _huellas_persistencia() == antes


# ---------------------------------------------------------------------------
# Pruebas: errores de acceso (ALT-011)
# ---------------------------------------------------------------------------

_OPERACIONES = {
    "leer_oferta": lambda adaptador: adaptador.leer_oferta("Cantabria", "VIG-001"),
    "vigentes": lambda adaptador: adaptador.escanear_vigentes_con_texto(),
    "cerradas": lambda adaptador: adaptador.escanear_cerradas_recientes(7),
    "embedding": lambda adaptador: adaptador.escanear_ofertas_con_embedding(
        _MODELO, _VERSION_MODELO
    ),
}


class TestErroresAcceso:
    """Un fichero inexistente, no válido o sin ofertas da un error distinguible."""

    @pytest.mark.parametrize(
        "operacion", list(_OPERACIONES.values()), ids=list(_OPERACIONES)
    )
    def test_fichero_inexistente_no_lo_crea(
        self, tmp_path: Path, operacion: Callable[[AdaptadorLecturaOfertas], object]
    ) -> None:
        ruta = tmp_path / "no_existe.db"
        adaptador = AdaptadorLecturaOfertas(str(ruta))

        with pytest.raises(ErrorAccesoOfertas) as error:
            operacion(adaptador)

        assert error.value.motivo == MOTIVO_INEXISTENTE
        assert not ruta.exists()

    @pytest.mark.parametrize(
        "operacion", list(_OPERACIONES.values()), ids=list(_OPERACIONES)
    )
    def test_sqlite_sin_tabla_ofertas(
        self, tmp_path: Path, operacion: Callable[[AdaptadorLecturaOfertas], object]
    ) -> None:
        ruta = tmp_path / "sin_ofertas.db"
        conexion = sqlite3.connect(str(ruta))
        try:
            conexion.execute("CREATE TABLE migraciones (version INTEGER NOT NULL)")
            conexion.commit()
        finally:
            conexion.close()

        adaptador = AdaptadorLecturaOfertas(str(ruta))

        with pytest.raises(ErrorAccesoOfertas) as error:
            operacion(adaptador)

        assert error.value.motivo == MOTIVO_SIN_TABLA_OFERTAS

    def test_fichero_que_no_es_sqlite(self, tmp_path: Path) -> None:
        ruta = tmp_path / "no_sqlite.db"
        ruta.write_bytes(b"esto no es un fichero SQLite" * 200)

        adaptador = AdaptadorLecturaOfertas(str(ruta))

        with pytest.raises(ErrorAccesoOfertas) as error:
            adaptador.leer_oferta("Cantabria", "VIG-001")

        assert error.value.motivo == MOTIVO_NO_VALIDO

    def test_el_error_no_propaga_detalles_internos(self, tmp_path: Path) -> None:
        ruta = tmp_path / "no_existe.db"
        adaptador = AdaptadorLecturaOfertas(str(ruta))

        with pytest.raises(ErrorAccesoOfertas) as error:
            adaptador.leer_oferta("Cantabria", "VIG-001")

        assert not isinstance(error.value, sqlite3.Error)
        assert error.value.mensaje
        assert str(tmp_path) not in str(error.value)
        assert "Error de acceso a las ofertas" in str(error.value)


# ---------------------------------------------------------------------------
# Pruebas: consulta por clave natural (REQ-009)
# ---------------------------------------------------------------------------

class TestLeerOferta:
    """La consulta por (comunidad, codigo) devuelve la oferta o un vacío."""

    def test_devuelve_estado_y_datos_de_la_oferta(
        self, adaptador: AdaptadorLecturaOfertas
    ) -> None:
        oferta = adaptador.leer_oferta("Cantabria", "VIG-001")

        assert isinstance(oferta, OfertaLeida)
        assert oferta.comunidad == "Cantabria"
        assert oferta.codigo == "VIG-001"
        assert oferta.estado == "vigente"
        assert oferta.ocupacion == "Programador"
        assert oferta.municipio == "Santander"
        assert oferta.provincia == "Cantabria"
        assert oferta.texto_libre == "Texto libre de la oferta"

    def test_clave_inexistente_devuelve_none_sin_excepcion(
        self, adaptador: AdaptadorLecturaOfertas
    ) -> None:
        assert adaptador.leer_oferta("Cantabria", "NO-EXISTE") is None

    def test_la_clave_es_natural_y_no_solo_el_codigo(
        self, adaptador: AdaptadorLecturaOfertas
    ) -> None:
        assert adaptador.leer_oferta("Otra", "VIG-001") is None


# ---------------------------------------------------------------------------
# Pruebas: escaneo de vigentes con texto (SUP-004)
# ---------------------------------------------------------------------------

class TestEscanearVigentes:
    """Solo devuelve ofertas vigentes con texto_libre no vacío."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        return _crear_bd(
            tmp_path / "job_emcan.db",
            [
                {"codigo": "VIG-001"},
                {"codigo": "VIG-002", "texto_libre": "  Otro texto  "},
                {"codigo": "VIG-SIN-TEXTO", "texto_libre": None},
                {"codigo": "VIG-VACIO", "texto_libre": ""},
                {"codigo": "VIG-ESPACIOS", "texto_libre": "   \n\t "},
                {
                    "codigo": "CERRADA-001",
                    "estado": "cerrada",
                    "fecha_cierre": _fecha_hace(1),
                },
                {"codigo": "SIN-FICHA-001", "estado": "sin_ficha"},
            ],
        )

    def test_devuelve_solo_vigentes_con_texto(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        ofertas = adaptador.escanear_vigentes_con_texto()

        assert [oferta.codigo for oferta in ofertas] == ["VIG-001", "VIG-002"]
        assert all(oferta.estado == "vigente" for oferta in ofertas)
        assert all(oferta.texto_libre for oferta in ofertas)

    def test_sin_ofertas_devuelve_lista_vacia(self, tmp_path: Path) -> None:
        ruta = _crear_bd(tmp_path / "vacia.db")
        adaptador = AdaptadorLecturaOfertas(ruta)

        assert adaptador.escanear_vigentes_con_texto() == []


# ---------------------------------------------------------------------------
# Pruebas: escaneo de cerradas recientes (REQ-007, SUP-005)
# ---------------------------------------------------------------------------

class TestEscanearCerradasRecientes:
    """Solo devuelve cerradas con texto y cierre dentro de los días indicados."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        return _crear_bd(
            tmp_path / "job_emcan.db",
            [
                {
                    "codigo": "HOY",
                    "estado": "cerrada",
                    "fecha_cierre": _fecha_hace(0),
                },
                {
                    "codigo": "SIETE-DIAS",
                    "estado": "cerrada",
                    "fecha_cierre": _fecha_hace(7),
                },
                {
                    "codigo": "OCHO-DIAS",
                    "estado": "cerrada",
                    "fecha_cierre": _fecha_hace(8),
                },
                {
                    "codigo": "NO-INTERESADA",
                    "estado": "cerrada",
                    "fecha_cierre": _fecha_hace(3),
                    "interesada": 0,
                },
                {
                    "codigo": "FORMATO-DD-MM-AAAA",
                    "estado": "cerrada",
                    "fecha_cierre": (date.today() - timedelta(days=2)).strftime(
                        "%d/%m/%Y"
                    ),
                },
                {
                    "codigo": "SIN-FECHA",
                    "estado": "cerrada",
                    "fecha_cierre": None,
                },
                {
                    "codigo": "SIN-TEXTO",
                    "estado": "cerrada",
                    "texto_libre": "  ",
                    "fecha_cierre": _fecha_hace(1),
                },
                {"codigo": "VIGENTE", "estado": "vigente"},
                {"codigo": "SIN-FICHA", "estado": "sin_ficha"},
            ],
        )

    def test_devuelve_solo_cerradas_recientes_con_texto(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        ofertas = adaptador.escanear_cerradas_recientes(7)
        codigos = [oferta.codigo for oferta in ofertas]

        assert codigos == [
            "FORMATO-DD-MM-AAAA",
            "HOY",
            "NO-INTERESADA",
            "SIETE-DIAS",
        ]
        assert "OCHO-DIAS" not in codigos
        assert all(oferta.estado == "cerrada" for oferta in ofertas)
        assert all(oferta.texto_libre for oferta in ofertas)

    def test_una_cerrada_con_interesada_false_aparece(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        codigos = {
            oferta.codigo
            for oferta in adaptador.escanear_cerradas_recientes(7)
        }

        assert "NO-INTERESADA" in codigos

    def test_cero_dias_solo_incluye_el_cierre_de_hoy(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        codigos = {
            oferta.codigo
            for oferta in adaptador.escanear_cerradas_recientes(0)
        }

        assert codigos == {"HOY"}


# ---------------------------------------------------------------------------
# Pruebas: consulta de pendientes de embedding (REQ-014)
# ---------------------------------------------------------------------------

class TestEscanearOfertasConEmbedding:
    """Devuelve ofertas con texto junto con el estado de su embedding."""

    @pytest.fixture()
    def ruta(self, tmp_path: Path) -> str:
        return _crear_bd(
            tmp_path / "job_emcan.db",
            [
                {"codigo": "SIN-EMBEDDING"},
                {
                    "codigo": "EMBEDDING-ACTUAL",
                    "embedding": b"\x00\x00\x80\x3f",
                    "embedding_model_name": _MODELO,
                    "embedding_model_version": _VERSION_MODELO,
                },
                {
                    "codigo": "EMBEDDING-OTRO-DIGEST",
                    "embedding": b"\x00\x00\x80\x3f",
                    "embedding_model_name": _MODELO,
                    "embedding_model_version": "digest-anterior",
                },
                {
                    "codigo": "EMBEDDING-OTRO-MODELO",
                    "embedding": b"\x00\x00\x80\x3f",
                    "embedding_model_name": "otro-modelo",
                    "embedding_model_version": _VERSION_MODELO,
                },
                {
                    "codigo": "SIN-FICHA-001",
                    "estado": "sin_ficha",
                    "embedding": b"\x00\x00\x80\x3f",
                    "embedding_model_name": _MODELO,
                    "embedding_model_version": _VERSION_MODELO,
                },
                {"codigo": "SIN-TEXTO", "texto_libre": ""},
            ],
        )

    def test_clasifica_el_estado_del_embedding(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        ofertas = adaptador.escanear_ofertas_con_embedding(
            _MODELO, _VERSION_MODELO
        )

        assert all(isinstance(oferta, OfertaConEmbedding) for oferta in ofertas)
        estado = {oferta.codigo: oferta.tiene_embedding for oferta in ofertas}
        assert estado == {
            "SIN-EMBEDDING": False,
            "EMBEDDING-ACTUAL": True,
            "EMBEDDING-OTRO-DIGEST": False,
            "EMBEDDING-OTRO-MODELO": False,
        }

    def test_excluye_sin_ficha_y_sin_texto(self, ruta: str) -> None:
        adaptador = AdaptadorLecturaOfertas(ruta)

        codigos = {
            oferta.codigo
            for oferta in adaptador.escanear_ofertas_con_embedding(
                _MODELO, _VERSION_MODELO
            )
        }

        assert "SIN-FICHA-001" not in codigos
        assert "SIN-TEXTO" not in codigos
