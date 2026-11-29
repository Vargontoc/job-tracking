"""Pruebas unitarias del repositorio de versiones del perfil (TASK-008).

Todo se ejecuta sobre un SQLite temporal creado con el migrador real del
perfil. Se cubren el primer guardado, el control optimista por ``version_base``,
las lecturas de activo, historial y versión concreta, el rollback por copia, la
atomicidad de la transacción de escritura, el ``SQLITE_BUSY`` controlado, la
conservación del historial y el aislamiento respecto de ``data/job_emcan.db``.
"""

import sqlite3
from pathlib import Path

import pytest

from source.api.perfil.connection import (
    ErrorAlmacenamiento,
    abrir_conexion,
    transaccion_escritura,
)
from source.api.perfil.migrations import migrar
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import (
    ConflictoVersion,
    PerfilInexistente,
    RepositorioPerfil,
    VersionInexistente,
)

RAIZ_PROYECTO = Path(__file__).resolve().parents[2]
RUTA_PERSISTENCIA = RAIZ_PROYECTO / "data" / "job_emcan.db"


# ---------------------------------------------------------------------------
# Fixtures y utilidades
# ---------------------------------------------------------------------------

@pytest.fixture
def ruta_db(tmp_path):
    """Crea un SQLite temporal del perfil migrado con el migrador real."""
    ruta = tmp_path / "job_emcan_perfil.db"
    conexion = abrir_conexion(ruta)
    try:
        migrar(conexion)
    finally:
        conexion.close()
    return ruta


@pytest.fixture
def repositorio(ruta_db):
    """Devuelve un repositorio sobre el SQLite temporal ya migrado."""
    return RepositorioPerfil(ruta_db, busy_timeout_ms=5000)


def _contenido(
    sector: str = "Técnico", criterios: str = "Remoto"
) -> ContenidoPerfil:
    """Construye un contenido mínimo válido del perfil."""
    return ContenidoPerfil(
        sectores=[sector],
        municipios=["Santander"],
        provincias=["Cantabria"],
        contrato=["Indefinido"],
        jornada=["Completa"],
        palabras_clave=["Python"],
        criterios=criterios,
    )


def _versiones(repositorio: RepositorioPerfil) -> list[int]:
    """Devuelve los números de versión del historial, en orden ascendente."""
    return [entrada.version for entrada in repositorio.listar_historial()]


def _ejecutar_sql(ruta_db: Path, *sentencias: str) -> None:
    """Ejecuta sentencias sueltas fuera del repositorio (preparación de pruebas)."""
    conexion = sqlite3.connect(str(ruta_db), isolation_level=None)
    try:
        for sentencia in sentencias:
            conexion.execute(sentencia)
    finally:
        conexion.close()


def _crear_trigger(ruta_db: Path, sentencia: str) -> None:
    """Crea un disparador de SQLite con una transacción de escritura."""
    with transaccion_escritura(ruta_db, 5000) as conexion:
        conexion.execute(sentencia)


# ---------------------------------------------------------------------------
# Primer guardado y control optimista
# ---------------------------------------------------------------------------

class TestGuardado:
    """El guardado crea la versión n+1, la activa y respeta version_base."""

    def test_primer_guardado_con_base_cero_crea_version_1(self, repositorio):
        version = repositorio.guardar(0, _contenido())

        assert version.version == 1
        assert version.creado_en
        assert repositorio.leer_activo().version == 1
        assert _versiones(repositorio) == [1]

    def test_sin_perfil_base_distinta_de_cero_es_conflicto(self, repositorio):
        with pytest.raises(ConflictoVersion) as info:
            repositorio.guardar(3, _contenido())

        assert info.value.version_base == 3
        assert info.value.version_activa == 0
        assert repositorio.leer_activo() is None
        assert _versiones(repositorio) == []

    def test_guardado_con_base_activa_crea_la_siguiente(self, repositorio):
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segundo"))

        version = repositorio.guardar(2, _contenido(criterios="Tercero"))

        assert version.version == 3
        assert repositorio.leer_activo().version == 3
        assert _versiones(repositorio) == [1, 2, 3]

    def test_base_obsoleta_es_conflicto_y_no_cambia_la_activa(
        self, repositorio
    ):
        for base in range(4):
            repositorio.guardar(base, _contenido(criterios=f"Versión {base}"))

        with pytest.raises(ConflictoVersion) as info:
            repositorio.guardar(3, _contenido(criterios="Obsoleta"))

        assert info.value.version_activa == 4
        assert repositorio.leer_activo().version == 4
        assert _versiones(repositorio) == [1, 2, 3, 4]

    def test_ausencia_de_perfil_se_distingue_del_conflicto(self, repositorio):
        # Sin perfil: leer_activo() lo comunica explícitamente con None.
        assert repositorio.leer_activo() is None

        # El rollback sin perfil comunicado con su excepción propia.
        with pytest.raises(PerfilInexistente):
            repositorio.rollback(0, 1)

        # Un version_base no numérico es un parámetro inválido, no un conflicto.
        with pytest.raises(TypeError):
            repositorio.guardar(None, _contenido())

        # Un conflicto de versión es otra excepción distinta.
        with pytest.raises(ConflictoVersion):
            repositorio.guardar(1, _contenido())

    def test_version_nueva_es_la_inmediatamente_superior_sin_reutilizar(
        self, ruta_db, repositorio
    ):
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segunda"))

        # Se elimina el puntero y la versión más alta fuera del repositorio:
        # AUTOINCREMENT no debe reutilizar su número (REQ-002, DEC-010). Sin
        # perfil activo, la base aceptada vuelve a ser 0.
        _ejecutar_sql(
            ruta_db,
            "DELETE FROM perfil_activo;",
            "DELETE FROM perfil_version WHERE version = 2;",
        )

        version = repositorio.guardar(0, _contenido(criterios="Tercera"))

        assert version.version == 3
        assert _versiones(repositorio) == [1, 3]


# ---------------------------------------------------------------------------
# Lecturas
# ---------------------------------------------------------------------------

class TestLecturas:
    """Lectura del perfil activo, del historial y de una versión concreta."""

    def test_leer_activo_devuelve_version_y_campos(self, repositorio):
        original = _contenido(
            sector="Técnico", criterios="Preferencia por remoto"
        )
        repositorio.guardar(0, original)

        activo = repositorio.leer_activo()

        assert activo is not None
        assert activo.version == 1
        assert activo.perfil.sectores == ["Técnico"]
        assert activo.perfil.municipios == ["Santander"]
        assert activo.perfil.criterios == "Preferencia por remoto"

    def test_leer_activo_sin_perfil_devuelve_none(self, repositorio):
        assert repositorio.leer_activo() is None

    def test_historial_orden_creciente_sin_contenido_y_con_activa(
        self, repositorio
    ):
        for base in range(3):
            repositorio.guardar(base, _contenido(criterios=f"Versión {base}"))

        historial = repositorio.listar_historial()

        assert [entrada.version for entrada in historial] == [1, 2, 3]
        assert [entrada.activa for entrada in historial] == [False, False, True]
        assert all(entrada.creado_en for entrada in historial)
        assert set(historial[0].__dataclass_fields__) == {
            "version",
            "creado_en",
            "activa",
        }

    def test_historial_sin_perfil_esta_vacio(self, repositorio):
        assert repositorio.listar_historial() == []

    def test_leer_version_devuelve_contenido_completo(self, repositorio):
        repositorio.guardar(0, _contenido(criterios="Primera"))
        repositorio.guardar(
            1, _contenido(sector="Administración", criterios="Segunda")
        )

        version = repositorio.leer_version(1)

        assert version.version == 1
        assert version.creado_en
        assert version.perfil.sectores == ["Técnico"]
        assert version.perfil.criterios == "Primera"

    def test_leer_version_inexistente_es_error(self, repositorio):
        repositorio.guardar(0, _contenido())

        with pytest.raises(VersionInexistente) as info:
            repositorio.leer_version(99)

        assert info.value.version == 99

    def test_las_consultas_no_alteran_activa_ni_historial(self, repositorio):
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segunda"))

        repositorio.leer_activo()
        repositorio.listar_historial()
        repositorio.leer_version(1)

        assert repositorio.leer_activo().version == 2
        assert _versiones(repositorio) == [1, 2]

    def test_no_expone_actualizacion_ni_borrado(self):
        publicos = {
            nombre
            for nombre in dir(RepositorioPerfil)
            if not nombre.startswith("_")
        }

        assert publicos == {
            "guardar",
            "leer_activo",
            "leer_version",
            "listar_historial",
            "rollback",
        }


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

class TestRollback:
    """El rollback copia una versión anterior a una nueva y la activa."""

    def test_rollback_crea_la_siguiente_y_conserva_la_original(
        self, repositorio
    ):
        repositorio.guardar(0, _contenido(criterios="Primera"))
        repositorio.guardar(1, _contenido(criterios="Segunda"))

        nueva = repositorio.rollback(2, 1)

        assert nueva.version == 3
        assert nueva.perfil.criterios == "Primera"
        assert repositorio.leer_activo().version == 3
        assert _versiones(repositorio) == [1, 2, 3]
        original = repositorio.leer_version(1)
        assert original.perfil.criterios == "Primera"

    def test_rollback_a_la_activa_es_conflicto(self, repositorio):
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segunda"))

        with pytest.raises(ConflictoVersion, match="ya es la activa"):
            repositorio.rollback(2, 2)

        assert _versiones(repositorio) == [1, 2]
        assert repositorio.leer_activo().version == 2

    def test_rollback_a_version_inexistente_no_crea_ninguna(self, repositorio):
        repositorio.guardar(0, _contenido())

        with pytest.raises(VersionInexistente):
            repositorio.rollback(1, 42)

        assert _versiones(repositorio) == [1]
        assert repositorio.leer_activo().version == 1

    def test_rollback_con_base_obsoleta_es_conflicto(self, repositorio):
        repositorio.guardar(0, _contenido())
        repositorio.guardar(1, _contenido(criterios="Segunda"))

        with pytest.raises(ConflictoVersion):
            repositorio.rollback(1, 1)

        assert _versiones(repositorio) == [1, 2]


# ---------------------------------------------------------------------------
# Atomicidad de la escritura
# ---------------------------------------------------------------------------

class TestAtomicidad:
    """Un fallo durante la escritura deshace la transacción completa."""

    def test_fallo_al_insertar_la_version_no_deja_nada(
        self, ruta_db, repositorio
    ):
        repositorio.guardar(0, _contenido())
        _crear_trigger(
            ruta_db,
            "CREATE TRIGGER fallo_version BEFORE INSERT ON perfil_version "
            "BEGIN SELECT RAISE(ABORT, 'fallo simulado'); END;",
        )

        with pytest.raises(ErrorAlmacenamiento):
            repositorio.guardar(1, _contenido(criterios="No debe guardarse"))

        assert _versiones(repositorio) == [1]
        assert repositorio.leer_activo().version == 1

    def test_fallo_al_actualizar_el_puntero_deshace_la_version(
        self, ruta_db, repositorio
    ):
        repositorio.guardar(0, _contenido())
        _crear_trigger(
            ruta_db,
            "CREATE TRIGGER fallo_puntero BEFORE UPDATE ON perfil_activo "
            "BEGIN SELECT RAISE(ABORT, 'fallo simulado'); END;",
        )

        with pytest.raises(ErrorAlmacenamiento):
            repositorio.guardar(1, _contenido(criterios="No debe quedar"))

        assert _versiones(repositorio) == [1]
        assert repositorio.leer_activo().version == 1

    def test_fallo_en_el_rollback_no_deja_version_parcial(
        self, ruta_db, repositorio
    ):
        repositorio.guardar(0, _contenido(criterios="Primera"))
        repositorio.guardar(1, _contenido(criterios="Segunda"))
        _crear_trigger(
            ruta_db,
            "CREATE TRIGGER fallo_rollback BEFORE INSERT ON perfil_version "
            "BEGIN SELECT RAISE(ABORT, 'fallo simulado'); END;",
        )

        with pytest.raises(ErrorAlmacenamiento):
            repositorio.rollback(2, 1)

        assert _versiones(repositorio) == [1, 2]
        assert repositorio.leer_activo().version == 2

    def test_sqlite_busy_se_traduce_en_error_de_almacenamiento(self, ruta_db):
        repositorio = RepositorioPerfil(ruta_db, busy_timeout_ms=50)
        repositorio.guardar(0, _contenido())

        bloqueo = sqlite3.connect(str(ruta_db), isolation_level=None)
        try:
            bloqueo.execute("BEGIN IMMEDIATE;")
            with pytest.raises(ErrorAlmacenamiento):
                repositorio.guardar(1, _contenido(criterios="Bloqueada"))
        finally:
            bloqueo.execute("ROLLBACK;")
            bloqueo.close()

        assert _versiones(repositorio) == [1]
        assert repositorio.leer_activo().version == 1


# ---------------------------------------------------------------------------
# Conservación del historial y aislamiento del SQLite de api-persistencia
# ---------------------------------------------------------------------------

def test_diez_guardados_sobre_diez_versiones_conservan_veinte(repositorio):
    for base in range(10):
        repositorio.guardar(base, _contenido(criterios=f"Versión {base}"))
    for base in range(10, 20):
        repositorio.guardar(base, _contenido(criterios=f"Versión {base}"))

    assert _versiones(repositorio) == list(range(1, 21))
    assert repositorio.leer_activo().version == 20


def test_no_altera_el_sqlite_de_persistencia(repositorio):
    estado_antes = None
    if RUTA_PERSISTENCIA.exists():
        stat = RUTA_PERSISTENCIA.stat()
        estado_antes = (stat.st_mtime_ns, stat.st_size)

    repositorio.guardar(0, _contenido())
    repositorio.guardar(1, _contenido(criterios="Segunda"))
    repositorio.rollback(2, 1)
    repositorio.leer_activo()
    repositorio.listar_historial()
    repositorio.leer_version(1)

    if estado_antes is None:
        assert not RUTA_PERSISTENCIA.exists()
    else:
        stat = RUTA_PERSISTENCIA.stat()
        assert (stat.st_mtime_ns, stat.st_size) == estado_antes
