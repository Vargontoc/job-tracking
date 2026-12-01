"""Tarea de fondo de recálculo de encajes.

Sondea ``GET /perfil/activo`` con la cadencia configurada y compara la
``version_activa`` con la ``ultima_version_perfil`` de ``control_perfil``: si la
versión activa es mayor, o si quedó un recálculo pendiente, encola un recálculo
para esa versión. Con la versión sin cambios o con ``version_activa: 0`` no
encola nada (ALT-001).

También atiende el **lanzamiento manual** (``lanzar``) con la opción
``forzar``, que invalida solo la clave de la versión activa, del modelo y de la
versión de prompt actuales, y el **reintento** de los fallos pendientes con
``recalc_pendiente = 1``. Si hay una petición manual mientras la tarea está en
curso, se devuelve el identificador en curso y no se inicia una segunda
(ALT-008).

El recálculo escanea las ofertas ``vigente`` y ``cerrada`` reciente con texto y,
por cada una, consulta la caché con la clave completa
``(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)``: si falta
la entrada o, teniendo texto, el hash difiere del guardado, pide la puntuación
al servicio, la valida y la guarda. Si la oferta ya no tiene texto pero existe
una entrada evaluable para la versión solicitada, esa entrada se conserva como
histórico sin recalcularla, sin borrarla y sin sobrescribirla con una no
evaluable (ALT-018). Las entradas de versiones anteriores del perfil no se
tocan (REQ-008, DEC-003).

Al terminar, solo avanza ``ultima_version_perfil`` si no hubo fallos; con
fallos mantiene la versión anterior y deja ``recalc_pendiente = 1`` para
reintentar en el siguiente ciclo (DEC-015). Si la versión activa cambia a mitad,
la tarea termina con la versión con la que empezó y el siguiente ciclo detecta
la nueva (ALT-009).

Cada ciclo y cada oferta se ejecutan fuera del bucle de eventos con
``asyncio.to_thread``, para no bloquear el resto de endpoints (NFR-003). La
tarea usa el mismo cliente de inferencia (y, por tanto, el mismo semáforo
global) que la tarea de embeddings (DEC-005), registra su estado y sus ofertas
fallidas en la caché propia (REQ-013) y se detiene de forma ordenada en el
apagado sin iniciar nuevos ciclos (ALT-010). Nunca registra en el log el texto
de la oferta ni el motivo devuelto (REQ-015, NFR-005).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.connection import ErrorAlmacenamiento
from source.api.encaje.models import (
    ESTADO_TAREA_CANCELADA,
    ESTADO_TAREA_COMPLETADA,
    ESTADO_TAREA_FALLIDA,
    TIPO_TAREA_RECALC,
    ClaveCache,
    FalloOferta,
)
from source.api.encaje.ollama_client import ErrorOllama
from source.api.encaje.perfil_client import (
    ClientePerfil,
    ErrorPerfil,
    PerfilActivo,
)
from source.api.encaje.prompt_builder import VERSION_PROMPT, ErrorPrompt
from source.api.encaje.read_adapter import (
    AdaptadorLecturaOfertas,
    ErrorAccesoOfertas,
    OfertaLeida,
)
from source.api.encaje.repository import ControlPerfil, RepositorioEncaje
from source.api.encaje.scoring_service import ErrorPuntuacion, ServicioPuntuacion

_LOG = logging.getLogger(__name__)

#: Espera máxima, en segundos, al detener las tareas antes de cancelarlas.
_AGUARDO_PARADA_SEGUNDOS = 30.0

#: Nombre de la tarea ``asyncio`` del ciclo periódico.
_NOMBRE_TAREA_CICLO = "tarea-recalc-encajes"

#: Nombre de la tarea ``asyncio`` de un recálculo lanzado a mano.
_NOMBRE_TAREA_RECALC = "tarea-recalc-encajes-ejecucion"

#: Código de error con el que se registra un fallo del prompt.
_CODIGO_ERROR_PROMPT = "prompt"


@dataclass(frozen=True)
class ResultadoLanzamiento:
    """Resultado de una petición manual de recálculo.

    Atributos:
        id_tarea: Identificador de la tarea iniciada o en curso, o ``None`` si
            no se ha encolado nada.
        version_perfil: Versión del perfil con la que se recalcula, o ``0`` si
            no hay perfil activo.
        en_curso: Indica que el identificador devuelto pertenece a una tarea
            que ya estaba en curso y no a una nueva (ALT-008).
    """

    id_tarea: str | None = None
    version_perfil: int = 0
    en_curso: bool = False

    @property
    def lanzada(self) -> bool:
        """Indica si hay una tarea que consultar."""
        return self.id_tarea is not None

    @property
    def sin_perfil(self) -> bool:
        """Indica que no se encoló nada porque no hay perfil activo."""
        return self.id_tarea is None and self.version_perfil == 0


class TareaRecalcEncajes:
    """Tarea ``asyncio`` que sondea el perfil y recalcula los encajes.

    Al arrancar ejecuta un sondeo de inmediato y después espera
    ``sondeo.cadencia_segundos`` entre sondeos. Un recálculo lanzado a mano se
    ejecuta en segundo plano y devuelve su identificador para que el endpoint
    pueda responder ``202`` sin esperar a que termine.

    Args:
        config: Configuración del encaje; se usan la cadencia de sondeo, los
            días de reciente y el modelo de puntuación.
        adaptador: Adaptador de lectura en modo ``mode=ro`` de las ofertas.
        cliente_perfil: Cliente que consulta ``GET /perfil/activo``.
        servicio: Servicio que pide, valida y normaliza la puntuación.
        repositorio: Repositorio de la caché propia para leer y guardar
            encajes, controlar la versión del perfil y registrar la tarea.
    """

    def __init__(
        self,
        config: ConfigEncaje,
        adaptador: AdaptadorLecturaOfertas,
        cliente_perfil: ClientePerfil,
        servicio: ServicioPuntuacion,
        repositorio: RepositorioEncaje,
    ) -> None:
        self._cadencia = float(config.sondeo.cadencia_segundos)
        self._dias_reciente = int(config.recalc.dias_reciente)
        self._modelo_encaje = config.ollama.modelo_encaje
        self._adaptador = adaptador
        self._cliente_perfil = cliente_perfil
        self._servicio = servicio
        self._repositorio = repositorio
        self._parada = asyncio.Event()
        self._candado: asyncio.Lock | None = None
        self._candado_loop: asyncio.AbstractEventLoop | None = None
        self._tarea_ciclo: asyncio.Task[None] | None = None
        self._tarea_recalc: asyncio.Task[None] | None = None
        self._id_tarea_en_curso: str | None = None
        self._version_en_curso: int = 0
        self._ultimo_id_tarea: str | None = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    @property
    def activa(self) -> bool:
        """Indica si el ciclo periódico está en marcha."""
        return self._tarea_ciclo is not None and not self._tarea_ciclo.done()

    @property
    def recalculando(self) -> bool:
        """Indica si hay un recálculo en ejecución."""
        if self._id_tarea_en_curso is not None:
            return True
        return self._tarea_recalc is not None and not self._tarea_recalc.done()

    @property
    def id_tarea_en_curso(self) -> str | None:
        """Identificador del recálculo en curso, o ``None`` si no hay ninguno."""
        return self._id_tarea_en_curso

    @property
    def version_en_curso(self) -> int:
        """Versión del perfil del recálculo en curso, o ``0``."""
        return self._version_en_curso

    @property
    def ultimo_id_tarea(self) -> str | None:
        """Identificador de la última tarea registrada, o ``None``."""
        return self._ultimo_id_tarea

    async def iniciar(self) -> None:
        """Arranca el ciclo periódico en una tarea ``asyncio`` propia.

        Si ya hay una tarea activa no se arranca otra y se registra el aviso.
        """
        if self.activa:
            _LOG.warning("La tarea de recálculo de encajes ya está en ejecución.")
            return

        self._parada.clear()
        self._tarea_ciclo = asyncio.create_task(
            self._ciclo_periodico(), name=_NOMBRE_TAREA_CICLO
        )
        _LOG.info(
            "Tarea de recálculo de encajes iniciada (cadencia de %d s).",
            int(self._cadencia),
        )

    async def detener(self) -> None:
        """Detiene el ciclo y el recálculo en curso, sin iniciar otros.

        Marca la parada, espera a que el ciclo en curso y el recálculo lanzado
        a mano terminen y, si no acaban dentro del aguardo, cancela las tareas
        pendientes. Un recálculo interrumpido deja ``recalc_pendiente = 1``
        para reanudarse en el siguiente arranque (ALT-010).
        """
        _LOG.info("Deteniendo tarea de recálculo de encajes...")
        self._parada.set()

        for tarea in (self._tarea_ciclo, self._tarea_recalc):
            await self._aguardar_tarea(tarea)

        self._tarea_ciclo = None
        self._tarea_recalc = None
        self._id_tarea_en_curso = None
        _LOG.info("Tarea de recálculo de encajes detenida.")

    async def ejecutar_ciclo(self) -> str | None:
        """Ejecuta un sondeo completo y, si toca, el recálculo en línea.

        El trabajo pesado (consulta del perfil, escaneo, peticiones a
        inferencia y escrituras) se ejecuta en hilos aparte con
        :func:`asyncio.to_thread` para no bloquear el bucle de eventos. No
        arranca nada si la parada ya está marcada.

        Returns:
            El identificador de la tarea registrada, o ``None`` si no había
            que recalcular, no había perfil, la parada estaba marcada o el
            escaneo falló.
        """
        if self._parada.is_set():
            return None

        async with self._candado_actual():
            if self.recalculando:
                return self._id_tarea_en_curso

            perfil = await self._obtener_perfil()
            if perfil is None or not perfil.hay_perfil:
                return None

            version = perfil.version_activa
            control = await self._leer_control()
            if not _necesita_recalculo(
                version,
                control.ultima_version_perfil if control else None,
                control.recalc_pendiente if control else False,
            ):
                _LOG.debug(
                    "Tarea de recálculo: el perfil no ha cambiado (versión %d).",
                    version,
                )
                return None

            candidatas = await self._escanear()
            if candidatas is None:
                return None

            id_tarea = await self._crear_tarea(candidatas)
            if id_tarea is None:
                return None

            self._marcar_en_curso(id_tarea, version)

        try:
            await asyncio.to_thread(
                self._procesar, id_tarea, version, perfil, False, candidatas
            )
        finally:
            self._limpiar_en_curso()
        return id_tarea

    async def lanzar(self, forzar: bool = False) -> ResultadoLanzamiento:
        """Lanza un recálculo manual, o devuelve el que ya está en curso.

        Consulta el perfil activo; si no hay perfil no encola nada. Si ya hay
        un recálculo en ejecución, devuelve su identificador sin arrancar una
        segunda tarea (ALT-008). En otro caso, escanea las ofertas, registra la
        tarea y la ejecuta en segundo plano para poder responder con su
        identificador.

        Args:
            forzar: Si es ``True``, invalida la clave de la versión activa, del
                modelo y de la versión de prompt actuales antes de recalcular;
                no borra las entradas de versiones anteriores del perfil.

        Returns:
            El identificador de la tarea nueva o en curso, la versión del
            perfil y si ya estaba en curso.
        """
        if self._parada.is_set():
            return ResultadoLanzamiento()

        async with self._candado_actual():
            if self.recalculando and self._id_tarea_en_curso is not None:
                return ResultadoLanzamiento(
                    id_tarea=self._id_tarea_en_curso,
                    version_perfil=self._version_en_curso,
                    en_curso=True,
                )

            perfil = await self._obtener_perfil()
            if perfil is None or not perfil.hay_perfil:
                return ResultadoLanzamiento()

            version = perfil.version_activa
            candidatas = await self._escanear()
            if candidatas is None:
                return ResultadoLanzamiento(version_perfil=version)

            id_tarea = await self._crear_tarea(candidatas)
            if id_tarea is None:
                return ResultadoLanzamiento(version_perfil=version)

            self._marcar_en_curso(id_tarea, version)
            self._tarea_recalc = asyncio.create_task(
                self._ejecutar_en_segundo_plano(
                    id_tarea, version, perfil, forzar, candidatas
                ),
                name=_NOMBRE_TAREA_RECALC,
            )

        return ResultadoLanzamiento(
            id_tarea=id_tarea, version_perfil=version
        )

    # ------------------------------------------------------------------
    # Ciclo periódico
    # ------------------------------------------------------------------

    async def _ciclo_periodico(self) -> None:
        """Ejecuta un sondeo y espera la cadencia hasta que se pida la parada."""
        while not self._parada.is_set():
            try:
                await self.ejecutar_ciclo()
            except Exception as error:  # pragma: no cover - salvaguarda
                _LOG.error(
                    "Error en el ciclo de la tarea de recálculo: %s.",
                    type(error).__name__,
                )
            if await self._esperar_cadencia():
                break
        _LOG.info("Ciclo periódico de la tarea de recálculo finalizado.")

    async def _esperar_cadencia(self) -> bool:
        """Espera la cadencia; devuelve ``True`` si se pidió la parada."""
        try:
            await asyncio.wait_for(self._parada.wait(), timeout=self._cadencia)
        except asyncio.TimeoutError:
            return False
        return True

    async def _aguardar_tarea(self, tarea: asyncio.Task[None] | None) -> None:
        """Espera una tarea con aguardo y la cancela si no termina a tiempo."""
        if tarea is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(tarea), _AGUARDO_PARADA_SEGUNDOS
            )
        except asyncio.TimeoutError:
            _LOG.warning(
                "Una tarea de recálculo no se detuvo en el tiempo esperado; "
                "se cancela."
            )
            tarea.cancel()
            try:
                await tarea
            except asyncio.CancelledError:
                pass
        except asyncio.CancelledError:
            pass

    async def _ejecutar_en_segundo_plano(
        self,
        id_tarea: str,
        version: int,
        perfil: PerfilActivo,
        forzar: bool,
        candidatas: list[OfertaLeida],
    ) -> None:
        """Ejecuta el recálculo manual en un hilo y limpia el estado al acabar."""
        try:
            await asyncio.to_thread(
                self._procesar, id_tarea, version, perfil, forzar, candidatas
            )
        except Exception as error:  # pragma: no cover - salvaguarda
            _LOG.error(
                "Error inesperado en el recálculo %s: %s.",
                id_tarea,
                type(error).__name__,
            )
        finally:
            self._limpiar_en_curso()
            self._tarea_recalc = None

    # ------------------------------------------------------------------
    # Acceso al perfil, control, escaneo y registro
    # ------------------------------------------------------------------

    async def _obtener_perfil(self) -> PerfilActivo | None:
        """Consulta el perfil activo; un fallo controlado devuelve ``None``."""
        try:
            return await asyncio.to_thread(
                self._cliente_perfil.obtener_perfil_activo
            )
        except ErrorPerfil as error:
            _LOG.warning(
                "Tarea de recálculo: no se pudo consultar el perfil (%s); "
                "se reintentará en el siguiente ciclo.",
                error.motivo,
            )
            return None

    async def _leer_control(self) -> ControlPerfil | None:
        """Lee el control de versión de la caché; un fallo devuelve ``None``."""
        try:
            return await asyncio.to_thread(
                self._repositorio.leer_control_perfil
            )
        except ErrorAlmacenamiento as error:
            _LOG.warning(
                "Tarea de recálculo: no se pudo leer el control del perfil "
                "(%s).",
                error.motivo,
            )
            return None

    async def _escanear(self) -> list[OfertaLeida] | None:
        """Escanea vigentes con texto y cerradas recientes con texto."""
        try:
            vigentes = await asyncio.to_thread(
                self._adaptador.escanear_vigentes_con_texto
            )
            cerradas = await asyncio.to_thread(
                self._adaptador.escanear_cerradas_recientes,
                self._dias_reciente,
            )
        except ErrorAccesoOfertas as error:
            _LOG.warning(
                "Tarea de recálculo: no se pudieron leer las ofertas (%s); "
                "se reintentará en el siguiente ciclo.",
                error.motivo,
            )
            return None
        return [*vigentes, *cerradas]

    async def _crear_tarea(self, candidatas: list[OfertaLeida]) -> str | None:
        """Registra la tarea con el total de candidatas, o ``None`` si falla."""
        try:
            return await asyncio.to_thread(
                self._repositorio.crear_tarea,
                TIPO_TAREA_RECALC,
                len(candidatas),
            )
        except ErrorAlmacenamiento as error:
            _LOG.warning(
                "Tarea de recálculo: no se pudo registrar la tarea (%s).",
                error.motivo,
            )
            return None

    def _candado_actual(self) -> asyncio.Lock:
        """Devuelve el candado del bucle en curso, creado si hace falta.

        El ciclo periódico y los lanzamientos manuales viven en el mismo bucle
        de eventos, pero las pruebas pueden reutilizar la tarea en varios
        ``asyncio.run``. Se crea un candado por bucle para no atar la instancia
        a un bucle cerrado.
        """
        loop = asyncio.get_running_loop()
        if self._candado is None or self._candado_loop is not loop:
            self._candado = asyncio.Lock()
            self._candado_loop = loop
        return self._candado

    def _marcar_en_curso(self, id_tarea: str, version: int) -> None:
        """Anota el identificador y la versión del recálculo en curso."""
        self._id_tarea_en_curso = id_tarea
        self._version_en_curso = version
        self._ultimo_id_tarea = id_tarea

    def _limpiar_en_curso(self) -> None:
        """Olvida el recálculo en curso al terminar."""
        self._id_tarea_en_curso = None
        self._version_en_curso = 0

    # ------------------------------------------------------------------
    # Procesamiento (síncrono, se ejecuta fuera del bucle de eventos)
    # ------------------------------------------------------------------

    def _procesar(
        self,
        id_tarea: str,
        version: int,
        perfil_activo: PerfilActivo,
        forzar: bool,
        candidatas: list[OfertaLeida],
    ) -> None:
        """Procesa las candidatas, registra el progreso y cierra la tarea.

        El recálculo termina siempre con la versión con la que empezó, aunque
        el perfil activo haya cambiado a mitad (ALT-009). Un fallo de una
        oferta no detiene a las demás (REQ-012).
        """
        perfil = _perfil_para_puntuar(perfil_activo, version)
        procesadas = 0
        exitos = 0
        fallos = 0
        fallidas: list[FalloOferta] = []
        cancelada = False

        for oferta in candidatas:
            if self._parada.is_set():
                cancelada = True
                break

            procesadas += 1
            actual: OfertaLeida | None = None
            try:
                actual = self._adaptador.leer_oferta(
                    oferta.comunidad, oferta.codigo
                )
                if actual is not None:
                    self._procesar_oferta(perfil, actual, version, forzar)
                exitos += 1
            except ErrorAccesoOfertas as error:
                fallos += 1
                fallidas.append(
                    _fallo(oferta, self._codigo_error(error))
                )
            except (
                ErrorOllama,
                ErrorPuntuacion,
                ErrorAlmacenamiento,
                ErrorPrompt,
            ) as error:
                fallos += 1
                fallidas.append(
                    _fallo(actual if actual is not None else oferta,
                           self._codigo_error(error))
                )
            except Exception as error:  # pragma: no cover - salvaguarda
                fallos += 1
                fallidas.append(
                    _fallo(actual if actual is not None else oferta,
                           type(error).__name__)
                )

            self._actualizar_progreso(
                id_tarea, procesadas, exitos, fallos
            )

        self._cerrar_tarea(
            id_tarea,
            version,
            procesadas,
            exitos,
            fallos,
            fallidas,
            cancelada,
        )

    def _procesar_oferta(
        self,
        perfil: Mapping[str, Any],
        oferta: OfertaLeida,
        version: int,
        forzar: bool,
    ) -> None:
        """Recalcula o reutiliza el encaje de una oferta.

        Una oferta que ya no tiene texto no se recalcula: solo se consulta la
        caché para conservar la entrada evaluable histórica, sin borrarla ni
        sobrescribirla con una no evaluable (ALT-018).
        """
        clave = self._clave(oferta, version)

        if not self._servicio.es_evaluable(oferta):
            # Consulta sin escritura: la entrada evaluable se conserva.
            self._repositorio.leer_encaje(
                clave, self._servicio.texto_hash(oferta), tiene_texto=False
            )
            return

        if forzar:
            # Invalida solo la clave de la versión, modelo y prompt actuales.
            self._repositorio.invalidar_forzado(clave)

        hash_texto = self._servicio.texto_hash(oferta)
        entrada = self._repositorio.leer_encaje(
            clave, hash_texto, tiene_texto=True
        )
        if entrada is not None:
            return

        resultado = self._servicio.puntuar(perfil, oferta)
        self._repositorio.guardar_encaje(clave, resultado)

    def _clave(self, oferta: OfertaLeida, version: int) -> ClaveCache:
        """Compone la clave de cinco campos de una oferta y una versión."""
        return ClaveCache(
            comunidad=oferta.comunidad,
            codigo=oferta.codigo,
            version_perfil=version,
            modelo_encaje=self._modelo_encaje,
            version_prompt=VERSION_PROMPT,
        )

    def _actualizar_progreso(
        self,
        id_tarea: str,
        procesadas: int,
        exitos: int,
        fallos: int,
    ) -> None:
        """Guarda el progreso de la tarea, sin abortar el recálculo si falla."""
        try:
            self._repositorio.actualizar_progreso(
                id_tarea, procesadas, exitos, fallos
            )
        except ErrorAlmacenamiento as error:
            _LOG.warning(
                "Tarea de recálculo %s: no se pudo guardar el progreso (%s).",
                id_tarea,
                error.motivo,
            )

    def _cerrar_tarea(
        self,
        id_tarea: str,
        version: int,
        procesadas: int,
        exitos: int,
        fallos: int,
        fallidas: list[FalloOferta],
        cancelada: bool,
    ) -> None:
        """Avanza el control solo sin fallos y finaliza la tarea registrada."""
        if cancelada:
            estado = ESTADO_TAREA_CANCELADA
            self._actualizar_control(version=None, pendiente=True)
        elif fallos == 0:
            estado = ESTADO_TAREA_COMPLETADA
            self._actualizar_control(
                version=version, pendiente=False
            )
        else:
            estado = ESTADO_TAREA_FALLIDA
            self._actualizar_control(version=None, pendiente=True)

        try:
            for fallo in fallidas:
                self._repositorio.registrar_fallo(
                    id_tarea,
                    fallo.comunidad,
                    fallo.codigo,
                    fallo.error,
                )
            self._repositorio.actualizar_progreso(
                id_tarea, procesadas, exitos, fallos
            )
            self._repositorio.finalizar_tarea(id_tarea, estado)
        except ErrorAlmacenamiento as error:
            # La tarea queda en_curso y la reconciliación la marcará como
            # interrumpida en el siguiente arranque (DEC-014).
            _LOG.warning(
                "Tarea de recálculo %s: no se pudo cerrar la tarea (%s).",
                id_tarea,
                error.motivo,
            )
            return

        _LOG.info(
            "Tarea de recálculo %s: versión %d, %d procesadas, %d con éxito, "
            "%d fallidas.",
            id_tarea,
            version,
            procesadas,
            exitos,
            fallos,
        )

    def _actualizar_control(
        self, *, version: int | None, pendiente: bool
    ) -> None:
        """Actualiza el control de versión, conservando la versión si es nula."""
        try:
            self._repositorio.actualizar_control_perfil(
                ultima_version_perfil=version, recalc_pendiente=pendiente
            )
        except ErrorAlmacenamiento as error:
            _LOG.warning(
                "Tarea de recálculo: no se pudo actualizar el control del "
                "perfil (%s).",
                error.motivo,
            )

    @staticmethod
    def _codigo_error(error: Exception) -> str:
        """Devuelve un código estable del error, sin texto ni motivo."""
        if isinstance(error, ErrorOllama):
            return error.motivo
        if isinstance(error, ErrorPuntuacion):
            return error.codigo
        if isinstance(error, ErrorAlmacenamiento):
            return error.motivo
        if isinstance(error, ErrorAccesoOfertas):
            return error.motivo
        if isinstance(error, ErrorPrompt):
            return _CODIGO_ERROR_PROMPT
        return type(error).__name__


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _necesita_recalculo(
    version: int,
    ultima: int | None,
    pendiente: bool,
) -> bool:
    """Indica si la versión activa exige un nuevo recálculo.

    Sin perfil (``version`` cero) nunca se recalcula (ALT-001). La primera vez
    (sin ``ultima_version_perfil``) se recalcula la versión activa; después,
    solo si la versión activa es mayor o si quedó un pendiente de la misma o de
    una versión superior (DEC-015).
    """
    if version <= 0:
        return False
    if ultima is None:
        return True
    if version > ultima:
        return True
    return pendiente and version >= ultima


def _perfil_para_puntuar(
    perfil_activo: PerfilActivo, version: int
) -> Mapping[str, Any]:
    """Compone el perfil que consume el servicio de puntuación.

    ``PerfilActivo`` trae el contenido y la versión activa por separado; el
    ``prompt-builder`` y la clave de caché esperan un único objeto con la
    ``version_perfil`` con la que se recalcula. Se usa la versión capturada al
    empezar, no la activa, para no mezclar versiones (ALT-009).
    """
    contenido = perfil_activo.perfil
    if contenido is None:
        return {"version_perfil": version}
    datos: dict[str, Any] = asdict(contenido)
    datos["version_perfil"] = version
    return datos


def _fallo(oferta: OfertaLeida, error: str) -> FalloOferta:
    """Compone la oferta fallida con su código de error."""
    return FalloOferta(
        comunidad=oferta.comunidad,
        codigo=oferta.codigo,
        error=error,
    )
