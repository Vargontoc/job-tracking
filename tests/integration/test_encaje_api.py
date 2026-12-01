"""Pruebas de integración de los endpoints del encaje (TASK-018).

Montan una aplicación FastAPI mínima con el router del encaje, un SQLite
temporal de ofertas con el esquema documentado, la caché propia migrada con el
migrador real y los servicios de la feature en ``app_state``, como hace el
arranque. El cliente de Ollama y el del perfil se sustituyen por dobles, de modo
que no hay red real ni escrituras fuera de ``tmp_path``.

Cubren los cinco endpoints (``GET /encaje/pendientes``, ``POST
/encaje/recalcular``, ``GET /encaje/tareas/{id}`` y ``GET``/``POST
/encaje/{comunidad}/{codigo}``), el orden de las rutas estáticas antes de la
genérica, la consulta y el cálculo con caché, perfil ausente, oferta no
evaluable y oferta purgada con histórico, la invalidación por hash, los errores
``OLLAMA_NO_DISPONIBLE``, ``MOTOR_OCUPADO`` y ``RESPUESTA_MODELO_INVALIDA``, el
modelo de error común, el modo degradado y la ausencia de autenticación y de
solapes de rutas.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.encaje.config import (
    ConfigEncaje,
    ConfigOllama,
    ConfigSondeo,
)
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.models import ClaveCache, ResultadoEncaje
from source.api.encaje.ollama_client import (
    MOTIVO_NO_DISPONIBLE,
    MOTIVO_OCUPADO,
    ErrorOllama,
)
from source.api.encaje.perfil_client import ContenidoPerfil, PerfilActivo
from source.api.encaje.prompt_builder import VERSION_PROMPT
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.recalc_task import ResultadoLanzamiento
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.routes import (
    EncajeNoDisponible,
    respuesta_no_disponible,
    router,
)
from source.api.encaje.scoring_service import ServicioPuntuacion

#: Respuesta válida por defecto del cliente de Ollama simulado.
RESPUESTA_VALIDA = '{"puntuacion": 7, "motivo": "Coincide con el sector."}'

#: Digest simulado del modelo de embeddings.
DIGEST_ACTUAL = "digest-actual"


# ---------------------------------------------------------------------------
# Dobles de los servicios externos
# ---------------------------------------------------------------------------


class ClienteOllamaFalso:
    """Doble del cliente de Ollama con digest, respuesta y error configurables."""

    def __init__(self, digest: str = DIGEST_ACTUAL) -> None:
        self.digest = digest
        self.respuesta = RESPUESTA_VALIDA
        self.error: Exception | None = None
        self.error_digest: Exception | None = None
        self.llamadas_generar = 0

    def obtener_digest(self, modelo=None, *, esperar: bool = True) -> str:
        if self.error_digest is not None:
            raise self.error_digest
        return self.digest

    def generar(self, prompt: str, *, esperar: bool = True) -> str:
        self.llamadas_generar += 1
        if self.error is not None:
            raise self.error
        return self.respuesta

    def embeber(self, textos, *, esperar: bool = True):  # pragma: no cover
        raise AssertionError("Los endpoints no generan embeddings.")

    def cerrar(self) -> None:
        return None


class ClientePerfilFalso:
    """Doble del cliente del perfil activo con versión y error configurables."""

    def __init__(self, version: int = 3) -> None:
        self.version = version
        self.error: Exception | None = None
        self.llamadas = 0

    def obtener_perfil_activo(self) -> PerfilActivo:
        self.llamadas += 1
        if self.error is not None:
            raise self.error
        if self.version < 1:
            return PerfilActivo(version_activa=0, perfil=None)
        return PerfilActivo(
            version_activa=self.version,
            perfil=ContenidoPerfil(
                sectores=["Logística"],
                municipios=["Torrelavega"],
                provincias=["Cantabria"],
                contrato=["Indefinido"],
                jornada=["Completa"],
                palabras_clave=["carretilla"],
                criterios="Busco un puesto estable cerca de casa.",
            ),
        )

    def cerrar(self) -> None:  # pragma: no cover
        return None


class TareaRecalcFalsa:
    """Doble de la tarea de recálculo que anota los lanzamientos manuales."""

    def __init__(self) -> None:
        self.forzar: bool | None = None
        self.lanzamientos = 0
        self.resultado = ResultadoLanzamiento(
            id_tarea="tarea-20261201-abc123", version_perfil=3
        )

    async def lanzar(self, forzar: bool = False) -> ResultadoLanzamiento:
        self.lanzamientos += 1
        self.forzar = forzar
        return self.resultado


# ---------------------------------------------------------------------------
# Entorno de prueba
# ---------------------------------------------------------------------------


@dataclass
class Entorno:
    """Piezas que una prueba necesita para montar su escenario."""

    cliente: TestClient
    config: ConfigEncaje
    repositorio: RepositorioEncaje
    adaptador: AdaptadorLecturaOfertas
    servicio: ServicioPuntuacion
    cliente_ollama: ClienteOllamaFalso
    cliente_perfil: ClientePerfilFalso
    tarea: TareaRecalcFalsa
    ruta_ofertas: Path
    ruta_cache: Path


async def _manejar_no_disponible(_request, _exc):
    """Convierte ``EncajeNoDisponible`` en el ``503`` del modelo común."""
    return respuesta_no_disponible()


@pytest.fixture
def entorno(tmp_path, monkeypatch) -> Entorno:
    """Monta la app de prueba con la caché, las ofertas y los dobles."""
    ruta_cache = tmp_path / "cache" / "job_emcan_encaje.db"
    migrar_cache(ruta_cache, 5000)

    ruta_ofertas = tmp_path / "ofertas.db"
    _crear_bd_ofertas(ruta_ofertas)

    config = ConfigEncaje(
        ollama=ConfigOllama(
            modelo_encaje="llama3.1:8b",
            modelo_embeddings="nomic-embed-text",
        ),
        sondeo=ConfigSondeo(cadencia_segundos=30),
    )
    repositorio = RepositorioEncaje(ruta_cache, 5000)
    adaptador = AdaptadorLecturaOfertas(str(ruta_ofertas))
    cliente_ollama = ClienteOllamaFalso()
    cliente_perfil = ClientePerfilFalso()
    servicio = ServicioPuntuacion(config, cliente_ollama, repositorio)
    tarea = TareaRecalcFalsa()

    estado = _estado()
    monkeypatch.setitem(estado, "encaje_disponible", True)
    monkeypatch.setitem(estado, "config_encaje", config)
    monkeypatch.setitem(estado, "repositorio_encaje", repositorio)
    monkeypatch.setitem(estado, "adaptador_lectura_encaje", adaptador)
    monkeypatch.setitem(estado, "servicio_puntuacion", servicio)
    monkeypatch.setitem(estado, "cliente_ollama", cliente_ollama)
    monkeypatch.setitem(estado, "cliente_perfil", cliente_perfil)
    monkeypatch.setitem(estado, "tarea_recalc", tarea)

    app_prueba = FastAPI()
    app_prueba.include_router(router)
    app_prueba.add_exception_handler(
        EncajeNoDisponible, _manejar_no_disponible
    )

    with TestClient(app_prueba) as cliente:
        yield Entorno(
            cliente=cliente,
            config=config,
            repositorio=repositorio,
            adaptador=adaptador,
            servicio=servicio,
            cliente_ollama=cliente_ollama,
            cliente_perfil=cliente_perfil,
            tarea=tarea,
            ruta_ofertas=ruta_ofertas,
            ruta_cache=ruta_cache,
        )


# ---------------------------------------------------------------------------
# Consulta ``GET /encaje/{comunidad}/{codigo}``
# ---------------------------------------------------------------------------


class TestConsultaGet:
    """``GET`` solo lee la caché y devuelve el histórico tras la purga."""

    def test_get_con_cache_devuelve_200_sin_ollama(self, entorno):
        """Un encaje cacheado se devuelve con sus diez campos."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _guardar_encaje(entorno, puntuacion=7)

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        _assert_encaje(cuerpo)
        assert cuerpo["comunidad"] == "Cantabria"
        assert cuerpo["codigo"] == "OF-1"
        assert cuerpo["perfil_activo"] == 3
        assert cuerpo["version_perfil"] == 3
        assert cuerpo["puntuacion"] == 7
        assert entorno.cliente_ollama.llamadas_generar == 0

    def test_get_sin_cache_devuelve_404(self, entorno):
        """Sin entrada en caché, ``GET`` indica que debe calcularse primero."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "ENCAJE_NO_ENCONTRADO")

    def test_get_purgada_con_evaluable_devuelve_historico(self, entorno):
        """Una oferta purgada con entrada evaluable devuelve su histórico."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        clave = _guardar_encaje(entorno, puntuacion=9)
        hash_original = _hash(entorno)
        _actualizar_oferta(entorno.ruta_ofertas, "OF-1", texto_libre=None)

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["puntuacion"] == 9
        assert cuerpo["evaluable"] is True
        assert cuerpo["perfil_activo"] == 3
        assert entorno.cliente_ollama.llamadas_generar == 0
        # La entrada no se borra ni se sobrescribe.
        historico = entorno.repositorio.leer_encaje(
            clave, hash_original, tiene_texto=False
        )
        assert historico is not None
        assert historico.puntuacion == 9
        assert historico.texto_hash == hash_original

    def test_get_purgada_sin_evaluable_devuelve_404(self, entorno):
        """Una oferta purgada sin entrada evaluable no tiene histórico."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _actualizar_oferta(entorno.ruta_ofertas, "OF-1", texto_libre=None)

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "ENCAJE_NO_ENCONTRADO")

    def test_get_version_perfil_2_devuelve_esa_version(self, entorno):
        """La consulta histórica devuelve la versión pedida y el perfil activo."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _guardar_encaje(entorno, version=2, puntuacion=9, motivo="Versión dos.")
        _guardar_encaje(entorno, version=3, puntuacion=7)

        respuesta = entorno.cliente.get(
            "/encaje/Cantabria/OF-1", params={"version_perfil": "2"}
        )

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["version_perfil"] == 2
        assert cuerpo["puntuacion"] == 9
        assert cuerpo["perfil_activo"] == 3

    @pytest.mark.parametrize("valor", ["0", "abc"])
    def test_get_version_perfil_invalida_devuelve_400(self, entorno, valor):
        """Un ``version_perfil`` no entero o menor que 1 devuelve ``400``."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        respuesta = entorno.cliente.get(
            "/encaje/Cantabria/OF-1", params={"version_perfil": valor}
        )

        assert respuesta.status_code == 400
        _assert_error(respuesta.json(), "PARAMETRO_INVALIDO")

    def test_get_version_perfil_99_devuelve_404(self, entorno):
        """Una versión inexistente no tiene entrada en caché."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        respuesta = entorno.cliente.get(
            "/encaje/Cantabria/OF-1", params={"version_perfil": "99"}
        )

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "ENCAJE_NO_ENCONTRADO")

    def test_get_sin_perfil_devuelve_200_informativo(self, entorno):
        """Sin perfil activo, ``GET`` responde ``200`` sin llamar a Ollama."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        entorno.cliente_perfil.version = 0

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["perfil_activo"] == 0
        assert cuerpo["puntuacion"] is None
        assert cuerpo["evaluable"] is True
        assert isinstance(cuerpo["motivo"], str) and cuerpo["motivo"]
        assert entorno.cliente_ollama.llamadas_generar == 0


# ---------------------------------------------------------------------------
# Cálculo ``POST /encaje/{comunidad}/{codigo}``
# ---------------------------------------------------------------------------


class TestCalculoPost:
    """``POST`` calcula o devuelve el encaje cacheado con sus errores."""

    def test_post_sin_cache_calcula_y_devuelve_200(self, entorno):
        """Sin caché se pide la puntuación y se devuelve con su motivo."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        _assert_encaje(cuerpo)
        assert cuerpo["puntuacion"] == 7
        assert cuerpo["motivo"]
        assert entorno.cliente_ollama.llamadas_generar == 1
        assert _leer_cache(entorno) is not None

    def test_post_con_cache_devuelve_cacheado_sin_ollama(self, entorno):
        """Con caché válida no se invoca al modelo."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _guardar_encaje(entorno, puntuacion=8)

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        assert respuesta.json()["puntuacion"] == 8
        assert entorno.cliente_ollama.llamadas_generar == 0

    def test_post_oferta_inexistente_devuelve_404(self, entorno):
        """Una clave natural que no existe devuelve ``404``."""
        respuesta = entorno.cliente.post("/encaje/Cantabria/NO-EXISTE")

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "OFERTA_NO_ENCONTRADA")

    def test_post_sin_perfil_devuelve_200_informativo(self, entorno):
        """Sin perfil activo no se calcula ni se llama a Ollama."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        entorno.cliente_perfil.version = 0

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["perfil_activo"] == 0
        assert cuerpo["puntuacion"] is None
        assert cuerpo["evaluable"] is True
        assert cuerpo["motivo"]
        assert entorno.cliente_ollama.llamadas_generar == 0

    @pytest.mark.parametrize(
        "estado,texto",
        [("vigente", ""), ("vigente", "   "), ("sin_ficha", "Texto presente")],
    )
    def test_post_oferta_no_evaluable_devuelve_200(
        self, entorno, estado, texto
    ):
        """Sin texto o en ``sin_ficha`` se responde no evaluable sin Ollama."""
        _insertar_oferta(
            entorno.ruta_ofertas,
            codigo="OF-1",
            estado=estado,
            texto=texto,
        )

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["evaluable"] is False
        assert cuerpo["puntuacion"] is None
        assert isinstance(cuerpo["motivo"], str) and cuerpo["motivo"]
        assert entorno.cliente_ollama.llamadas_generar == 0
        # La entrada no evaluable queda cacheada con su hash.
        assert _filas_encajes(entorno) == 1

    def test_post_purgada_con_evaluable_devuelve_historico(self, entorno):
        """Tras la purga se devuelve el histórico sin sobrescribirlo."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        clave = _guardar_encaje(entorno, puntuacion=9, motivo="Histórico.")
        hash_original = _hash(entorno)
        _actualizar_oferta(entorno.ruta_ofertas, "OF-1", texto_libre=None)

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["puntuacion"] == 9
        assert cuerpo["motivo"] == "Histórico."
        assert cuerpo["evaluable"] is True
        assert entorno.cliente_ollama.llamadas_generar == 0
        historico = entorno.repositorio.leer_encaje(
            clave, hash_original, tiene_texto=False
        )
        assert historico is not None
        assert historico.evaluable is True
        assert historico.texto_hash == hash_original

    def test_post_purgada_sin_evaluable_devuelve_no_evaluable(
        self, entorno
    ):
        """Tras la purga sin histórico se responde no evaluable."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _actualizar_oferta(entorno.ruta_ofertas, "OF-1", texto_libre=None)

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["evaluable"] is False
        assert cuerpo["puntuacion"] is None
        assert cuerpo["motivo"]
        assert entorno.cliente_ollama.llamadas_generar == 0

    def test_oferta_que_gana_texto_invalida_y_calcula(self, entorno):
        """De ``sin_ficha`` a ``vigente`` con texto invalida la no evaluable."""
        _insertar_oferta(
            entorno.ruta_ofertas,
            codigo="OF-1",
            estado="sin_ficha",
            texto="",
        )
        primera = entorno.cliente.post("/encaje/Cantabria/OF-1")
        assert primera.json()["evaluable"] is False

        _actualizar_oferta(
            entorno.ruta_ofertas,
            "OF-1",
            estado="vigente",
            texto_libre="Se busca peón de almacén con carretilla elevadora.",
        )
        segunda = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert segunda.status_code == 200
        assert segunda.json()["puntuacion"] == 7
        assert entorno.cliente_ollama.llamadas_generar == 1

    def test_hash_igual_reutiliza_y_distinto_invalida(self, entorno):
        """Un texto igual reutiliza la caché y uno distinto la invalida."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        primera = entorno.cliente.post("/encaje/Cantabria/OF-1")
        assert primera.status_code == 200
        assert entorno.cliente_ollama.llamadas_generar == 1

        segunda = entorno.cliente.post("/encaje/Cantabria/OF-1")
        assert segunda.status_code == 200
        assert entorno.cliente_ollama.llamadas_generar == 1

        _actualizar_oferta(
            entorno.ruta_ofertas,
            "OF-1",
            texto_libre="Otro texto distinto para la misma oferta.",
        )
        tercera = entorno.cliente.post("/encaje/Cantabria/OF-1")
        assert tercera.status_code == 200
        assert entorno.cliente_ollama.llamadas_generar == 2

    def test_ollama_caido_devuelve_503(self, entorno):
        """Sin Ollama, ``POST`` responde ``OLLAMA_NO_DISPONIBLE``."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        entorno.cliente_ollama.error = ErrorOllama(MOTIVO_NO_DISPONIBLE)

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 503
        _assert_error(respuesta.json(), "OLLAMA_NO_DISPONIBLE")
        assert _leer_cache(entorno) is None

    def test_motor_ocupado_devuelve_503_con_detalles(self, entorno):
        """Con el semáforo ocupado se responde ``MOTOR_OCUPADO`` sin ``id``."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        entorno.cliente_ollama.error = ErrorOllama(MOTIVO_OCUPADO)

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 503
        cuerpo = respuesta.json()
        _assert_error(cuerpo, "MOTOR_OCUPADO")
        assert cuerpo["detalles"] == {
            "reintentar_en_segundos": entorno.config.sondeo.cadencia_segundos
        }
        assert "id" not in cuerpo

    def test_respuesta_invalida_devuelve_500(self, entorno):
        """Tras el reintento, una puntuación inválida produce ``500``."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        entorno.cliente_ollama.respuesta = '{"puntuacion": 11, "motivo": "x"}'

        respuesta = entorno.cliente.post("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 500
        _assert_error(respuesta.json(), "RESPUESTA_MODELO_INVALIDA")
        assert entorno.cliente_ollama.llamadas_generar == 2
        assert _leer_cache(entorno) is None


# ---------------------------------------------------------------------------
# Recálculo manual y consulta de tareas
# ---------------------------------------------------------------------------


class TestRecalcular:
    """``POST /encaje/recalcular`` atiende el lanzamiento manual (REQ-010)."""

    def test_recalcular_devuelve_202_con_id(self, entorno):
        """Sin tarea en curso se devuelve ``202`` con el identificador."""
        respuesta = entorno.cliente.post("/encaje/recalcular")

        assert respuesta.status_code == 202
        cuerpo = respuesta.json()
        assert cuerpo["id"] == "tarea-20261201-abc123"
        assert cuerpo["en_curso"] is False
        assert entorno.tarea.forzar is False

    def test_recalcular_en_curso_devuelve_el_mismo_id(self, entorno):
        """Con una tarea en curso se devuelve su identificador (ALT-008)."""
        entorno.tarea.resultado = ResultadoLanzamiento(
            id_tarea="tarea-en-curso", version_perfil=3, en_curso=True
        )

        respuesta = entorno.cliente.post("/encaje/recalcular")

        assert respuesta.status_code == 202
        assert respuesta.json()["id"] == "tarea-en-curso"
        assert respuesta.json()["en_curso"] is True

    def test_recalcular_forzar_true(self, entorno):
        """El cuerpo ``{"forzar": true}`` se traslada a la tarea."""
        respuesta = entorno.cliente.post(
            "/encaje/recalcular", json={"forzar": True}
        )

        assert respuesta.status_code == 202
        assert entorno.tarea.forzar is True

    def test_recalcular_sin_perfil_no_encola(self, entorno):
        """Sin perfil activo se responde ``200`` sin encolar (ALT-001)."""
        entorno.cliente_perfil.version = 0

        respuesta = entorno.cliente.post("/encaje/recalcular")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["id"] is None
        assert cuerpo["perfil_activo"] == 0
        assert cuerpo["mensaje"]
        assert entorno.tarea.lanzamientos == 0


class TestTareas:
    """``GET /encaje/tareas/{id}`` devuelve el estado o ``404`` (REQ-013)."""

    def test_tarea_existente_devuelve_200(self, entorno):
        """Una tarea registrada se consulta con su progreso y sus fallos."""
        id_tarea = entorno.repositorio.crear_tarea("recalc", 3)
        entorno.repositorio.actualizar_progreso(id_tarea, 2, 1, 1)
        entorno.repositorio.registrar_fallo(
            id_tarea, "Cantabria", "OF-1", "RESPUESTA_MODELO_INVALIDA"
        )

        respuesta = entorno.cliente.get(f"/encaje/tareas/{id_tarea}")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["id"] == id_tarea
        assert cuerpo["tipo"] == "recalc"
        assert cuerpo["estado"] == "en_curso"
        assert cuerpo["total"] == 3
        assert cuerpo["procesadas"] == 2
        assert cuerpo["exitos"] == 1
        assert cuerpo["fallos"] == 1
        assert cuerpo["ofertas_fallidas"] == [
            {
                "comunidad": "Cantabria",
                "codigo": "OF-1",
                "error": "RESPUESTA_MODELO_INVALIDA",
            }
        ]

    def test_tarea_inexistente_devuelve_404(self, entorno):
        """Un identificador desconocido devuelve ``404``."""
        respuesta = entorno.cliente.get("/encaje/tareas/no-existe")

        assert respuesta.status_code == 404
        _assert_error(respuesta.json(), "TAREA_NO_ENCONTRADA")

    def test_tareas_abc_resuelve_la_ruta_de_tareas(self, entorno):
        """``tareas/abc`` no se interpreta como ``comunidad=tareas``."""
        respuesta = entorno.cliente.get("/encaje/tareas/abc")

        assert respuesta.status_code == 404
        assert respuesta.json()["codigo"] == "TAREA_NO_ENCONTRADA"


# ---------------------------------------------------------------------------
# Pendientes
# ---------------------------------------------------------------------------


class TestPendientes:
    """``GET /encaje/pendientes`` lista solo ofertas con texto (REQ-014)."""

    def test_pendientes_devuelve_los_tres_estados(self, entorno):
        """Distingue ``ambos``, ``sin_encaje`` y ``sin_embedding``."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-A")
        _insertar_oferta(
            entorno.ruta_ofertas, codigo="OF-B", con_embedding=True
        )
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-C")
        _insertar_oferta(
            entorno.ruta_ofertas, codigo="OF-D", con_embedding=True
        )
        _guardar_encaje(entorno, codigo="OF-C")
        _guardar_encaje(entorno, codigo="OF-D")

        respuesta = entorno.cliente.get("/encaje/pendientes")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["perfil_activo"] == 3
        estados = {p["codigo"]: p["estado"] for p in cuerpo["pendientes"]}
        assert estados == {
            "OF-A": "ambos",
            "OF-B": "sin_encaje",
            "OF-C": "sin_embedding",
        }
        assert all(p["tiene_texto"] for p in cuerpo["pendientes"])

    def test_pendientes_todas_cacheadas_lista_vacia(self, entorno):
        """Con embedding y encaje no queda ninguna pendiente."""
        _insertar_oferta(
            entorno.ruta_ofertas, codigo="OF-1", con_embedding=True
        )
        _guardar_encaje(entorno, codigo="OF-1")

        respuesta = entorno.cliente.get("/encaje/pendientes")

        assert respuesta.status_code == 200
        assert respuesta.json() == {"perfil_activo": 3, "pendientes": []}

    def test_pendientes_sin_perfil_solo_sin_embedding(self, entorno):
        """Sin perfil activo solo se listan las pendientes de embedding."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-A")
        _insertar_oferta(
            entorno.ruta_ofertas, codigo="OF-B", con_embedding=True
        )
        entorno.cliente_perfil.version = 0

        respuesta = entorno.cliente.get("/encaje/pendientes")

        assert respuesta.status_code == 200
        cuerpo = respuesta.json()
        assert cuerpo["perfil_activo"] == 0
        assert [(p["codigo"], p["estado"]) for p in cuerpo["pendientes"]] == [
            ("OF-A", "sin_embedding")
        ]

    def test_pendientes_no_lista_ofertas_sin_texto(self, entorno):
        """Las ofertas purgadas o en ``sin_ficha`` no se listan."""
        _insertar_oferta(
            entorno.ruta_ofertas,
            codigo="OF-PURGADA",
            texto=None,
            con_embedding=True,
        )
        _insertar_oferta(
            entorno.ruta_ofertas,
            codigo="OF-SIN-FICHA",
            estado="sin_ficha",
            texto="Texto presente",
        )

        respuesta = entorno.cliente.get("/encaje/pendientes")

        assert respuesta.status_code == 200
        assert respuesta.json()["pendientes"] == []


# ---------------------------------------------------------------------------
# Errores, modo degradado y contrato
# ---------------------------------------------------------------------------


class TestErroresYContrato:
    """Modelo de error común, modo degradado y ausencia de solapes."""

    def test_no_disponible_todos_los_endpoints_503(
        self, entorno, monkeypatch
    ):
        """Con la feature no disponible, todo ``/encaje`` responde ``503``."""
        monkeypatch.setitem(_estado(), "encaje_disponible", False)

        peticiones = (
            ("get", "/encaje/pendientes"),
            ("post", "/encaje/recalcular"),
            ("get", "/encaje/tareas/x"),
            ("get", "/encaje/Cantabria/OF-1"),
            ("post", "/encaje/Cantabria/OF-1"),
        )
        for metodo, ruta in peticiones:
            respuesta = getattr(entorno.cliente, metodo)(ruta)
            assert respuesta.status_code == 503
            _assert_error(respuesta.json(), "SERVICIO_NO_DISPONIBLE")

    def test_motivo_nunca_nulo(self, entorno):
        """Las respuestas ``200`` siempre traen un motivo no nulo."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")

        calculado = entorno.cliente.post("/encaje/Cantabria/OF-1")
        assert calculado.status_code == 200
        assert calculado.json()["motivo"]

        entorno.cliente_perfil.version = 0
        sin_perfil = entorno.cliente.get("/encaje/Cantabria/OF-1")
        assert sin_perfil.status_code == 200
        assert sin_perfil.json()["motivo"]

    def test_sin_autenticacion(self, entorno):
        """Los endpoints no exigen autenticación ni devuelven 401/403."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _guardar_encaje(entorno, puntuacion=7)

        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")

        assert respuesta.status_code == 200
        assert respuesta.status_code not in (401, 403)

    def test_sin_solapes_con_los_otros_routers(self):
        """Las rutas del encaje no coinciden con las de otras features."""
        from source.api.buscador.routes import router as buscador_router
        from source.api.historico.routes import router as historico_router
        from source.api.integridad.routes import router as integridad_router
        from source.api.listado.routes import router as listado_router
        from source.api.perfil.routes import router as perfil_router
        from source.api.persistencia.routes import router as persistencia_router

        encaje = _rutas(router)
        for ajeno in (
            buscador_router,
            persistencia_router,
            historico_router,
            integridad_router,
            listado_router,
            perfil_router,
        ):
            assert encaje.isdisjoint(_rutas(ajeno))

    def test_encaje_cacheado_se_devuelve_en_menos_de_200_ms(self, entorno):
        """La consulta de un encaje cacheado cumple NFR-001."""
        _insertar_oferta(entorno.ruta_ofertas, codigo="OF-1")
        _guardar_encaje(entorno, puntuacion=7)
        # Calentamiento fuera de la medición.
        assert entorno.cliente.get("/encaje/Cantabria/OF-1").status_code == 200

        inicio = time.perf_counter()
        respuesta = entorno.cliente.get("/encaje/Cantabria/OF-1")
        duracion = time.perf_counter() - inicio

        assert respuesta.status_code == 200
        assert duracion < 0.2


# ---------------------------------------------------------------------------
# Ayudas
# ---------------------------------------------------------------------------


def _estado() -> dict:
    """Devuelve el ``app_state`` vigente del módulo de la aplicación."""
    from source.api.main import app_state

    return app_state


def _crear_bd_ofertas(ruta: Path) -> None:
    """Crea un SQLite con el esquema documentado de ``ofertas``."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(
            """
            CREATE TABLE ofertas (
                comunidad TEXT NOT NULL,
                codigo TEXT NOT NULL,
                estado TEXT NOT NULL,
                ocupacion TEXT,
                municipio TEXT,
                provincia TEXT,
                texto_libre TEXT,
                contacto TEXT,
                interesada INTEGER DEFAULT 0,
                fecha_alta TEXT,
                fecha_cierre TEXT,
                fecha_inicio_difusion TEXT,
                fecha_fin_difusion TEXT,
                embedding BLOB,
                embedding_model_name TEXT,
                embedding_model_version TEXT,
                embedding_dim INTEGER,
                fecha_ultima_actualizacion TEXT,
                PRIMARY KEY (comunidad, codigo)
            );
            """
        )
        conexion.commit()
    finally:
        conexion.close()


def _ejecutar_sql(ruta: Path, sentencia: str, parametros=()) -> None:
    """Ejecuta una sentencia de escritura en el SQLite de ofertas."""
    conexion = sqlite3.connect(str(ruta))
    try:
        conexion.execute(sentencia, parametros)
        conexion.commit()
    finally:
        conexion.close()


def _insertar_oferta(
    ruta: Path,
    *,
    comunidad: str = "Cantabria",
    codigo: str = "OF-1",
    estado: str = "vigente",
    texto: str | None = "Se busca peón de almacén con carretilla elevadora.",
    con_embedding: bool = False,
    version_modelo: str = DIGEST_ACTUAL,
) -> None:
    """Inserta una oferta de prueba con o sin embedding."""
    embedding = b"\x00\x00\x80\x3f" if con_embedding else None
    _ejecutar_sql(
        ruta,
        """
        INSERT INTO ofertas (
            comunidad, codigo, estado, ocupacion, municipio, provincia,
            texto_libre, contacto, interesada, embedding, embedding_model_name,
            embedding_model_version, embedding_dim
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            comunidad,
            codigo,
            estado,
            "Peón de almacén",
            "Torrelavega",
            "Cantabria",
            texto,
            "contacto de prueba",
            0,
            embedding,
            "nomic-embed-text" if con_embedding else None,
            version_modelo if con_embedding else None,
            768 if con_embedding else None,
        ),
    )


def _actualizar_oferta(ruta: Path, codigo: str, **campos) -> None:
    """Actualiza los campos indicados de una oferta de prueba."""
    columnas = ", ".join(f"{campo} = ?" for campo in campos)
    _ejecutar_sql(
        ruta,
        f"UPDATE ofertas SET {columnas} "
        "WHERE comunidad = ? AND codigo = ?;",
        (*campos.values(), "Cantabria", codigo),
    )


def _clave(entorno: Entorno, version: int = 3, codigo: str = "OF-1"):
    """Compone la clave de caché de una oferta de la versión indicada."""
    return ClaveCache(
        comunidad="Cantabria",
        codigo=codigo,
        version_perfil=version,
        modelo_encaje=entorno.config.ollama.modelo_encaje,
        version_prompt=VERSION_PROMPT,
    )


def _hash(entorno: Entorno, codigo: str = "OF-1") -> str:
    """Calcula el hash actual del texto de una oferta de prueba."""
    oferta = entorno.adaptador.leer_oferta("Cantabria", codigo)
    assert oferta is not None
    return entorno.servicio.texto_hash(oferta)


def _guardar_encaje(
    entorno: Entorno,
    *,
    version: int = 3,
    codigo: str = "OF-1",
    puntuacion: int | None = 7,
    motivo: str = "Encaja por sector y municipio.",
    evaluable: bool = True,
    texto_hash: str | None = None,
):
    """Guarda un encaje de prueba y devuelve su clave."""
    clave = _clave(entorno, version, codigo)
    entorno.repositorio.guardar_encaje(
        clave,
        ResultadoEncaje(
            evaluable=evaluable,
            puntuacion=puntuacion,
            motivo=motivo,
            texto_hash=(
                texto_hash if texto_hash is not None else _hash(entorno, codigo)
            ),
        ),
    )
    return clave


def _leer_cache(
    entorno: Entorno, version: int = 3, codigo: str = "OF-1"
):
    """Lee la entrada cacheada vigente de una oferta de prueba."""
    oferta = entorno.adaptador.leer_oferta("Cantabria", codigo)
    if oferta is None:
        return None
    return entorno.repositorio.leer_encaje(
        _clave(entorno, version, codigo),
        entorno.servicio.texto_hash(oferta),
        entorno.servicio.es_evaluable(oferta),
    )


def _filas_encajes(entorno: Entorno) -> int:
    """Cuenta las filas de la tabla ``encajes`` de la caché propia."""
    conexion = sqlite3.connect(str(entorno.ruta_cache))
    try:
        return conexion.execute("SELECT COUNT(*) FROM encajes;").fetchone()[0]
    finally:
        conexion.close()


def _assert_encaje(cuerpo: dict) -> None:
    """Comprueba los diez campos del DTO ``Encaje``."""
    assert set(cuerpo) == {
        "comunidad",
        "codigo",
        "perfil_activo",
        "version_perfil",
        "modelo",
        "version_prompt",
        "evaluable",
        "puntuacion",
        "motivo",
        "creado_en",
    }


def _assert_error(cuerpo: dict, codigo: str) -> None:
    """Comprueba el modelo de error común ``{codigo, mensaje, detalles}``."""
    assert set(cuerpo) == {"codigo", "mensaje", "detalles"}
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["mensaje"], str) and cuerpo["mensaje"]


def _rutas(router) -> set[tuple[str, str]]:
    """Pares (camino, método) de las rutas propias de un router."""
    pares: set[tuple[str, str]] = set()
    for ruta in router.routes:
        camino = getattr(ruta, "path", None)
        if camino is None:
            continue
        for metodo in getattr(ruta, "methods", set()):
            pares.add((camino, metodo))
    return pares
