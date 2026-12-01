"""Tarea de fondo de generación de embeddings.

Recorre periódicamente las ofertas candidatas con texto (``vigente`` y
``cerrada`` reciente), pide los vectores que falten o hayan cambiado y los
persiste de forma acotada mediante el servicio de embeddings. Es idempotente
(una oferta cuyo hash guardado coincide no se reprocesa), reanudable (tras un
reinicio continúa por las pendientes sin regenerar lo procesado), no requiere
perfil activo (funciona con ``version_activa: 0``) y se detiene de forma
ordenada en el apagado sin iniciar nuevos ciclos (DEC-004, DEC-016, ALT-010).

Cada ciclo se ejecuta fuera del bucle de eventos con ``asyncio.to_thread``, de
modo que el escaneo y las escrituras no bloquean el resto de endpoints
(NFR-003). El progreso y los fallos se registran en la caché propia con las
operaciones de tareas del repositorio (REQ-013); un ciclo sin nada que hacer no
deja ninguna fila. Nunca calcula encajes ni invoca ``/api/generate`` (DEC-004) y
no registra en el log el texto de la oferta ni el vector (NFR-005).
"""

from __future__ import annotations

import asyncio
import logging

from source.api.encaje.config import ConfigEncaje
from source.api.encaje.connection import ErrorAlmacenamiento
from source.api.encaje.embedding_service import (
    ResumenEmbeddings,
    ServicioEmbeddings,
)
from source.api.encaje.models import (
    ESTADO_TAREA_COMPLETADA,
    ESTADO_TAREA_FALLIDA,
    TIPO_TAREA_EMBEDDINGS,
)
from source.api.encaje.read_adapter import (
    AdaptadorLecturaOfertas,
    ErrorAccesoOfertas,
    OfertaLeida,
)
from source.api.encaje.repository import RepositorioEncaje

_LOG = logging.getLogger(__name__)

#: Espera máxima, en segundos, al detener la tarea antes de cancelarla.
_AGUARDO_PARADA_SEGUNDOS = 30.0

#: Nombre de la tarea ``asyncio``, útil para identificarla en el apagado.
_NOMBRE_TAREA = "tarea-embeddings"


class TareaEmbeddings:
    """Tarea ``asyncio`` periódica que rellena los embeddings pendientes.

    Al arrancar ejecuta un ciclo de inmediato (relleno inicial) y después
    espera ``sondeo.cadencia_segundos`` entre ciclos. Cada ciclo escanea las
    ofertas ``vigente`` con texto y las ``cerrada`` de los últimos
    ``recalc.dias_reciente`` días en modo solo lectura y delega en
    :class:`ServicioEmbeddings` la omisión por hash y la escritura acotada de
    los vectores. No consulta el perfil ni llama a ``/api/generate``.

    Args:
        config: Configuración del encaje; se usan la cadencia de sondeo y los
            días de reciente.
        adaptador: Adaptador de lectura en modo ``mode=ro`` de las ofertas.
        servicio: Servicio que genera y persiste los embeddings.
        repositorio: Repositorio de la caché propia para registrar la tarea,
            su progreso y sus ofertas fallidas.
    """

    def __init__(
        self,
        config: ConfigEncaje,
        adaptador: AdaptadorLecturaOfertas,
        servicio: ServicioEmbeddings,
        repositorio: RepositorioEncaje,
    ) -> None:
        self._cadencia = float(config.sondeo.cadencia_segundos)
        self._dias_reciente = int(config.recalc.dias_reciente)
        self._adaptador = adaptador
        self._servicio = servicio
        self._repositorio = repositorio
        self._parada = asyncio.Event()
        self._tarea: asyncio.Task[None] | None = None
        self._ultimo_id_tarea: str | None = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    @property
    def activa(self) -> bool:
        """Indica si el ciclo periódico está en marcha."""
        return self._tarea is not None and not self._tarea.done()

    @property
    def ultimo_id_tarea(self) -> str | None:
        """Identificador de la última tarea registrada, o ``None``."""
        return self._ultimo_id_tarea

    async def iniciar(self) -> None:
        """Arranca el ciclo periódico en una tarea ``asyncio`` propia.

        Si ya hay una tarea activa no se arranca otra y se registra el aviso.
        """
        if self.activa:
            _LOG.warning("La tarea de embeddings ya está en ejecución.")
            return

        self._parada.clear()
        self._tarea = asyncio.create_task(
            self._ciclo_periodico(), name=_NOMBRE_TAREA
        )
        _LOG.info(
            "Tarea de embeddings iniciada (cadencia de %d s).",
            int(self._cadencia),
        )

    async def detener(self) -> None:
        """Detiene el ciclo de forma ordenada, sin iniciar nuevos ciclos.

        Marca la parada y espera a que termine el ciclo en curso. Si no acaba
        dentro del aguardo, cancela la tarea pendiente; los ciclos ya no
        vuelven a arrancar porque la parada queda marcada.
        """
        _LOG.info("Deteniendo tarea de embeddings...")
        self._parada.set()
        tarea = self._tarea
        if tarea is None:
            return

        try:
            await asyncio.wait_for(
                asyncio.shield(tarea), _AGUARDO_PARADA_SEGUNDOS
            )
        except asyncio.TimeoutError:
            _LOG.warning(
                "La tarea de embeddings no se detuvo en el tiempo esperado; "
                "se cancela."
            )
            tarea.cancel()
            try:
                await tarea
            except asyncio.CancelledError:
                pass
        except asyncio.CancelledError:
            pass
        finally:
            self._tarea = None
            _LOG.info("Tarea de embeddings detenida.")

    async def ejecutar_ciclo(self) -> str | None:
        """Ejecuta un único ciclo de relleno de embeddings.

        El trabajo pesado (escaneo, peticiones a inferencia y escrituras) se
        ejecuta en un hilo aparte con :func:`asyncio.to_thread` para no
        bloquear el bucle de eventos. No arranca nada si la parada ya está
        marcada.

        Returns:
            El identificador de la tarea registrada, o ``None`` si no había
            nada que procesar, la parada estaba marcada o el escaneo falló.
        """
        if self._parada.is_set():
            return None
        return await asyncio.to_thread(self._ciclo_bloqueante)

    # ------------------------------------------------------------------
    # Ciclo interno
    # ------------------------------------------------------------------

    async def _ciclo_periodico(self) -> None:
        """Ejecuta un ciclo y espera la cadencia hasta que se pida la parada."""
        while not self._parada.is_set():
            try:
                await self.ejecutar_ciclo()
            except Exception as error:  # pragma: no cover - salvaguarda
                _LOG.error(
                    "Error en el ciclo de la tarea de embeddings: %s.",
                    type(error).__name__,
                )
            if await self._esperar_cadencia():
                break
        _LOG.info("Ciclo periódico de la tarea de embeddings finalizado.")

    async def _esperar_cadencia(self) -> bool:
        """Espera la cadencia; devuelve ``True`` si se pidió la parada."""
        try:
            await asyncio.wait_for(self._parada.wait(), timeout=self._cadencia)
        except asyncio.TimeoutError:
            return False
        return True

    def _ciclo_bloqueante(self) -> str | None:
        """Escanea, procesa y registra el resultado de un ciclo."""
        if self._parada.is_set():
            return None

        try:
            candidatas = self._escanear()
        except ErrorAccesoOfertas as error:
            _LOG.warning(
                "Tarea de embeddings: no se pudieron leer las ofertas (%s); "
                "se reintentará en el siguiente ciclo.",
                error.motivo,
            )
            return None

        if not candidatas:
            _LOG.debug("Tarea de embeddings: no hay ofertas candidatas.")
            return None

        resumen = self._servicio.procesar(candidatas)
        if resumen.exitos == 0 and resumen.fallos == 0:
            # Todo estaba ya embebido con el digest actual: no se escribe nada.
            _LOG.debug(
                "Tarea de embeddings: %d oferta(s) sin cambios.",
                resumen.omitidas,
            )
            return None

        return self._registrar(resumen)

    def _escanear(self) -> list[OfertaLeida]:
        """Devuelve las ofertas ``vigente`` y ``cerrada`` reciente con texto."""
        vigentes = self._adaptador.escanear_vigentes_con_texto()
        cerradas = self._adaptador.escanear_cerradas_recientes(
            self._dias_reciente
        )
        return [*vigentes, *cerradas]

    def _registrar(self, resumen: ResumenEmbeddings) -> str | None:
        """Registra la tarea, su progreso y sus ofertas fallidas en la caché.

        Una tarea con algún fallo queda ``fallida`` para que el siguiente ciclo
        reintente las ofertas pendientes; sin fallos queda ``completada``. Solo
        se anotan el tipo y los códigos de error, nunca el texto ni el vector.
        """
        procesadas = resumen.procesadas
        exitos = resumen.exitos
        fallos = resumen.fallos
        ofertas_fallidas = resumen.ofertas_fallidas

        try:
            id_tarea = self._repositorio.crear_tarea(
                TIPO_TAREA_EMBEDDINGS, procesadas
            )
        except ErrorAlmacenamiento as error:
            _LOG.warning(
                "Tarea de embeddings: no se pudo registrar la tarea (%s).",
                error.motivo,
            )
            return None

        self._ultimo_id_tarea = id_tarea
        try:
            self._repositorio.actualizar_progreso(
                id_tarea, procesadas, exitos, fallos
            )
            for fallo in ofertas_fallidas:
                self._repositorio.registrar_fallo(
                    id_tarea,
                    fallo.comunidad,
                    fallo.codigo,
                    fallo.error,
                )
            estado = (
                ESTADO_TAREA_COMPLETADA if fallos == 0 else ESTADO_TAREA_FALLIDA
            )
            self._repositorio.finalizar_tarea(id_tarea, estado)
        except ErrorAlmacenamiento as error:
            # La tarea queda en ``en_curso`` y la reconciliación del arranque
            # la marcará como interrumpida (DEC-014).
            _LOG.warning(
                "Tarea de embeddings %s: no se pudo guardar el progreso (%s).",
                id_tarea,
                error.motivo,
            )
            return id_tarea

        _LOG.info(
            "Tarea de embeddings %s: %d procesadas, %d con éxito, %d fallidas.",
            id_tarea,
            procesadas,
            exitos,
            fallos,
        )
        return id_tarea
