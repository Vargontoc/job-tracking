"""Repositorio de la caché de encajes.

Implementa la lectura y el guardado de encajes con la clave de cinco campos, la
invalidación por cambio de hash del texto mientras la oferta conserve texto, el
histórico de la entrada evaluable tras la purga, la invalidación forzada
acotada a la versión activa, el hash de embedding y el control de versión del
perfil.

Cada método abre y cierra su propia conexión sobre la caché propia, sin tocar
el fichero compartido de ofertas ni su esquema (DEC-001, DEC-009).

La lectura aplica las cuatro reglas de DEC-003 en orden:

1. Con texto no vacío y un ``texto_hash`` distinto del guardado, se borran
   todas las entradas de esa oferta (todas las versiones de perfil y de
   prompt) y se devuelve ``None`` como si la caché estuviera vacía.
2. Sin texto y con una entrada evaluable para la clave solicitada, se devuelve
   como histórico sin borrarla, sin sobrescribirla con una no evaluable y sin
   tocar su ``texto_hash``.
3. Sin texto y sin una entrada evaluable, se devuelve ``None`` para que pueda
   cachearse la entrada no evaluable.
4. Si la oferta vuelve a tener texto, un hash distinto invalida y un hash
   igual reutiliza la entrada.

El registro de tareas cubre las tablas ``tareas`` y ``tareas_fallos``: creación
con identificador único, actualización del progreso, registro de una oferta
fallida, finalización y consulta del estado, además de la reconciliación de las
tareas huérfanas al arrancar (DEC-010, DEC-014, ALT-010). Las ofertas
pendientes no se guardan en ninguna cola persistente: se derivan del escaneo de
ofertas y de las entradas de ``encajes`` (DEC-010).
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from source.api.encaje.connection import (
    BUSY_TIMEOUT_POR_DEFECTO_MS,
    MOTIVO_CONSULTA,
    ErrorAlmacenamiento,
    abrir_conexion_cache,
    transaccion_escritura,
)
from source.api.encaje.models import (
    ESTADOS_TAREA,
    ESTADO_TAREA_EN_CURSO,
    ESTADO_TAREA_INTERRUMPIDA,
    TIPOS_TAREA,
    ClaveCache,
    EstadoTarea,
    FalloOferta,
    ResultadoEncaje,
)

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Sentencias
# ---------------------------------------------------------------------------

_SELECT_ENCAJE = """
SELECT comunidad, codigo, version_perfil, modelo_encaje, version_prompt,
       evaluable, puntuacion, motivo, texto_hash, creado_en
FROM encajes
WHERE comunidad = ? AND codigo = ? AND version_perfil = ?
  AND modelo_encaje = ? AND version_prompt = ?;
"""

_INSERTAR_ENCAJE = """
INSERT OR REPLACE INTO encajes (
    comunidad, codigo, version_perfil, modelo_encaje, version_prompt,
    evaluable, puntuacion, motivo, texto_hash, creado_en
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

_BORRAR_ENTRADAS_OFERTA = """
DELETE FROM encajes WHERE comunidad = ? AND codigo = ?;
"""

_BORRAR_CLAVE = """
DELETE FROM encajes
WHERE comunidad = ? AND codigo = ? AND version_perfil = ?
  AND modelo_encaje = ? AND version_prompt = ?;
"""

_SELECT_HASH_EMBEDDING = """
SELECT hash_texto FROM embedding_texto_hash
WHERE comunidad = ? AND codigo = ? AND modelo = ? AND version_modelo = ?;
"""

_INSERTAR_HASH_EMBEDDING = """
INSERT OR REPLACE INTO embedding_texto_hash (
    comunidad, codigo, modelo, version_modelo, hash_texto, generado_en
) VALUES (?, ?, ?, ?, ?, ?);
"""

_SELECT_CONTROL_PERFIL = """
SELECT ultima_version_perfil, recalc_pendiente, actualizado_en
FROM control_perfil WHERE id = 1;
"""

_INSERTAR_CONTROL_PERFIL = """
INSERT INTO control_perfil (
    id, ultima_version_perfil, recalc_pendiente, actualizado_en
) VALUES (1, ?, ?, ?);
"""

_ACTUALIZAR_CONTROL_PERFIL = """
UPDATE control_perfil
SET ultima_version_perfil = ?, recalc_pendiente = ?, actualizado_en = ?
WHERE id = 1;
"""

_SELECT_TAREA = """
SELECT id, tipo, estado, total, procesadas, exitos, fallos,
       creado_en, finalizada_en
FROM tareas WHERE id = ?;
"""

_SELECT_FALLOS_TAREA = """
SELECT comunidad, codigo, error
FROM tareas_fallos WHERE tarea_id = ? ORDER BY rowid;
"""

_INSERTAR_TAREA = """
INSERT INTO tareas (
    id, tipo, estado, total, procesadas, exitos, fallos,
    creado_en, finalizada_en
) VALUES (?, ?, ?, ?, 0, 0, 0, ?, NULL);
"""

_ACTUALIZAR_PROGRESO = """
UPDATE tareas SET procesadas = ?, exitos = ?, fallos = ? WHERE id = ?;
"""

_INSERTAR_FALLO = """
INSERT INTO tareas_fallos (tarea_id, comunidad, codigo, error, timestamp)
VALUES (?, ?, ?, ?, ?);
"""

_FINALIZAR_TAREA = """
UPDATE tareas SET estado = ?, finalizada_en = ? WHERE id = ?;
"""

_RECONCILIAR_TAREAS = """
UPDATE tareas SET estado = ?, finalizada_en = ? WHERE estado = ?;
"""


# ---------------------------------------------------------------------------
# Estructuras de lectura
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EntradaEncaje:
    """Entrada de encaje leída de la caché, con su clave y su texto_hash.

    Atributos:
        clave: Clave de cinco campos con la que se guardó el encaje.
        evaluable: Indica si la oferta tenía texto evaluable al puntuarse.
        puntuacion: Entero de 0 a 10, o ``None`` si no era evaluable.
        motivo: Motivo del encaje o texto informativo; nunca nulo ni vacío.
        texto_hash: Hash del texto con el que se puntuó; no cambia al purgar.
        creado_en: Marca temporal ISO 8601 UTC del cálculo.
    """

    clave: ClaveCache
    evaluable: bool
    puntuacion: int | None
    motivo: str
    texto_hash: str
    creado_en: str


@dataclass(frozen=True)
class ControlPerfil:
    """Control de la versión de perfil recalculada en la caché propia.

    Atributos:
        ultima_version_perfil: Última versión completada sin fallos, o ``None``.
        recalc_pendiente: Indica que hay que repetir el recálculo.
        actualizado_en: Marca temporal ISO 8601 UTC de la actualización.
    """

    ultima_version_perfil: int | None
    recalc_pendiente: bool
    actualizado_en: str


# ---------------------------------------------------------------------------
# Repositorio
# ---------------------------------------------------------------------------

class RepositorioEncaje:
    """Acceso a la caché propia de encajes, con una conexión por operación.

    Args:
        ruta_bd: Ruta al fichero SQLite propio de la caché
            (``data/job_emcan_encaje.db``), distinto del fichero de ofertas
            (DEC-001).
        busy_timeout_ms: Espera de escritura en milisegundos (DEC-009).
    """

    def __init__(
        self,
        ruta_bd: str | Path,
        busy_timeout_ms: int = BUSY_TIMEOUT_POR_DEFECTO_MS,
    ) -> None:
        self.ruta_bd = Path(ruta_bd)
        self.busy_timeout_ms = int(busy_timeout_ms)

    def leer_encaje(
        self,
        clave: ClaveCache,
        texto_hash: str,
        tiene_texto: bool,
    ) -> EntradaEncaje | None:
        """Lee el encaje de una clave aplicando la regla de DEC-003.

        Args:
            clave: Clave exacta de cinco campos.
            texto_hash: Hash del texto actual de la oferta.
            tiene_texto: Indica si la oferta conserva ``texto_libre`` no vacío.

        Returns:
            La entrada cacheada, o ``None`` si no hay una entrada válida.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la consulta o el borrado de
                las entradas obsoletas.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            fila = _consultar_fila(
                conexion, _SELECT_ENCAJE, _valores_clave(clave)
            )
            if fila is None:
                return None

            if tiene_texto:
                if fila["texto_hash"] != texto_hash:
                    # Regla 1: el texto cambió; toda la oferta queda obsoleta.
                    _borrar_entradas_oferta(
                        conexion, clave.comunidad, clave.codigo
                    )
                    return None
                # Regla 4: mismo texto, se reutiliza la entrada.
                return _entrada_desde_fila(fila)

            # Sin texto: solo la entrada evaluable sobrevive como histórico.
            if bool(fila["evaluable"]):
                return _entrada_desde_fila(fila)
            return None

    def guardar_encaje(
        self,
        clave: ClaveCache,
        resultado: ResultadoEncaje,
        creado_en: str | None = None,
    ) -> EntradaEncaje:
        """Guarda un encaje de forma idempotente sobre su clave de cinco campos.

        Usa ``INSERT OR REPLACE``: dos inserciones de la misma clave no crean
        duplicados y dejan el último resultado válido (ALT-017). El ``motivo``
        y el ``texto_hash`` del ``ResultadoEncaje`` son obligatorios y nunca se
        guardan nulos (DEC-003).

        Args:
            clave: Clave exacta de cinco campos.
            resultado: Puntuación y motivo, o resultado no evaluable.
            creado_en: Marca temporal ISO 8601 UTC; por defecto, la actual.

        Returns:
            La entrada tal y como se ha guardado.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la escritura; la transacción
                se deshace y no deja el encaje a medias (ALT-014).
        """
        creado = creado_en or _ahora()
        valores = (
            clave.comunidad,
            clave.codigo,
            clave.version_perfil,
            clave.modelo_encaje,
            clave.version_prompt,
            1 if resultado.evaluable else 0,
            resultado.puntuacion,
            resultado.motivo,
            resultado.texto_hash,
            creado,
        )

        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(_INSERTAR_ENCAJE, valores)

        return EntradaEncaje(
            clave=clave,
            evaluable=resultado.evaluable,
            puntuacion=resultado.puntuacion,
            motivo=resultado.motivo,
            texto_hash=resultado.texto_hash,
            creado_en=creado,
        )

    def invalidar_forzado(self, clave: ClaveCache) -> int:
        """Borra solo la entrada de la clave indicada.

        Es la invalidación de un recálculo forzado: afecta a la versión de
        perfil, al modelo y a la versión de prompt de la clave, nunca a las
        versiones anteriores del perfil (DEC-003).

        Args:
            clave: Clave exacta que se quiere invalidar.

        Returns:
            Número de entradas borradas.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza el borrado.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                cursor = conexion.execute(
                    _BORRAR_CLAVE, _valores_clave(clave)
                )
                return cursor.rowcount

    def leer_hash_embedding(
        self,
        comunidad: str,
        codigo: str,
        modelo: str,
        version_modelo: str,
    ) -> str | None:
        """Devuelve el hash del texto embebido para una versión del modelo.

        Args:
            comunidad: Comunidad de la oferta.
            codigo: Código de la oferta.
            modelo: Nombre del modelo de embeddings.
            version_modelo: Digest del modelo según ``/api/tags`` (DEC-016).

        Returns:
            El ``hash_texto`` guardado, o ``None`` si no existe la entrada.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la consulta.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            fila = _consultar_fila(
                conexion,
                _SELECT_HASH_EMBEDDING,
                (comunidad, codigo, modelo, version_modelo),
            )
        return fila["hash_texto"] if fila is not None else None

    def guardar_hash_embedding(
        self,
        comunidad: str,
        codigo: str,
        modelo: str,
        version_modelo: str,
        hash_texto: str,
        generado_en: str | None = None,
    ) -> str:
        """Guarda el hash del texto embebido para una versión del modelo.

        La clave incluye el digest como ``version_modelo``: un digest nuevo
        crea otra fila y no pisa la de la versión anterior (DEC-016).

        Args:
            comunidad: Comunidad de la oferta.
            codigo: Código de la oferta.
            modelo: Nombre del modelo de embeddings.
            version_modelo: Digest del modelo según ``/api/tags``.
            hash_texto: Hash del texto ya truncado que se embebió.
            generado_en: Marca temporal ISO 8601 UTC; por defecto, la actual.

        Returns:
            La marca temporal guardada.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la escritura.
        """
        generado = generado_en or _ahora()
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(
                    _INSERTAR_HASH_EMBEDDING,
                    (
                        comunidad,
                        codigo,
                        modelo,
                        version_modelo,
                        hash_texto,
                        generado,
                    ),
                )
        return generado

    def leer_control_perfil(self) -> ControlPerfil | None:
        """Devuelve el control de la versión de perfil, o ``None`` si no hay.

        Solo consulta la fila con ``id = 1`` (DEC-015).

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la consulta.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            fila = _consultar_fila(conexion, _SELECT_CONTROL_PERFIL, ())
        return _control_desde_fila(fila) if fila is not None else None

    def actualizar_control_perfil(
        self,
        ultima_version_perfil: int | None = None,
        recalc_pendiente: bool | None = None,
    ) -> ControlPerfil:
        """Crea o actualiza la única fila de ``control_perfil``.

        Los campos que se pasan como ``None`` conservan su valor anterior. La
        ``ultima_version_perfil`` solo debe avanzar cuando el recálculo termina
        sin fallos; si quedan fallos se deja ``recalc_pendiente`` a ``True``
        (DEC-015).

        Args:
            ultima_version_perfil: Versión completada sin fallos, o ``None``
                para conservar la anterior.
            recalc_pendiente: Indica si hay que repetir el recálculo, o
                ``None`` para conservar el valor anterior.

        Returns:
            El control resultante.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la lectura o la escritura.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                fila = _consultar_fila(conexion, _SELECT_CONTROL_PERFIL, ())
                ahora = _ahora()

                if fila is None:
                    version = ultima_version_perfil
                    pendiente = 1 if recalc_pendiente else 0
                    conexion.execute(
                        _INSERTAR_CONTROL_PERFIL,
                        (version, pendiente, ahora),
                    )
                else:
                    version = (
                        fila["ultima_version_perfil"]
                        if ultima_version_perfil is None
                        else ultima_version_perfil
                    )
                    pendiente = (
                        fila["recalc_pendiente"]
                        if recalc_pendiente is None
                        else (1 if recalc_pendiente else 0)
                    )
                    conexion.execute(
                        _ACTUALIZAR_CONTROL_PERFIL,
                        (version, pendiente, ahora),
                    )

        return ControlPerfil(
            ultima_version_perfil=version,
            recalc_pendiente=bool(pendiente),
            actualizado_en=ahora,
        )

    def crear_tarea(self, tipo: str, total: int) -> str:
        """Crea una tarea de fondo en estado ``en_curso``.

        Genera un identificador único no vacío con la forma
        ``tarea-<AAAAMMDD>-<sufijo>``, de modo que dos tareas consecutivas
        nunca comparten identificador (SUP-012).

        Args:
            tipo: ``embeddings`` o ``recalc`` (REQ-013).
            total: Total de ofertas a procesar, entero no negativo.

        Returns:
            El identificador de la tarea creada.

        Lanza:
            ValueError: si el tipo no es válido o el total no es un entero no
                negativo.
            ErrorAlmacenamiento: si SQLite rechaza la escritura.
        """
        _validar_tipo_tarea(tipo)
        _validar_cantidad(total, "total")

        identificador = _nuevo_identificador_tarea()
        creado = _ahora()
        valores = (
            identificador,
            tipo,
            ESTADO_TAREA_EN_CURSO,
            total,
            creado,
        )

        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(_INSERTAR_TAREA, valores)

        return identificador

    def actualizar_progreso(
        self,
        id: str,
        procesadas: int,
        exitos: int,
        fallos: int,
    ) -> None:
        """Actualiza el progreso de una tarea.

        Args:
            id: Identificador de la tarea.
            procesadas: Ofertas ya procesadas.
            exitos: Ofertas procesadas con éxito.
            fallos: Ofertas con error.

        Lanza:
            ValueError: si alguna cantidad no es un entero no negativo.
            ErrorAlmacenamiento: si SQLite rechaza la escritura.
        """
        _validar_cantidad(procesadas, "procesadas")
        _validar_cantidad(exitos, "exitos")
        _validar_cantidad(fallos, "fallos")

        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(
                    _ACTUALIZAR_PROGRESO,
                    (procesadas, exitos, fallos, id),
                )

    def registrar_fallo(
        self,
        id: str,
        comunidad: str,
        codigo: str,
        error: str,
    ) -> None:
        """Registra en ``tareas_fallos`` una oferta que no se pudo procesar.

        Args:
            id: Identificador de la tarea a la que pertenece el fallo.
            comunidad: Comunidad de la oferta.
            codigo: Código de la oferta.
            error: Código del error que impidió procesarla.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la escritura o no existe la
                tarea indicada.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(
                    _INSERTAR_FALLO,
                    (id, comunidad, codigo, error, _ahora()),
                )

    def finalizar_tarea(self, id: str, estado: str) -> None:
        """Finaliza una tarea con su estado y su marca de finalización.

        Args:
            id: Identificador de la tarea.
            estado: Uno de los estados válidos de ``models.ESTADOS_TAREA``.

        Lanza:
            ValueError: si el estado no es válido.
            ErrorAlmacenamiento: si SQLite rechaza la escritura.
        """
        _validar_estado_tarea(estado)

        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                conexion.execute(_FINALIZAR_TAREA, (estado, _ahora(), id))

    def consultar_tarea(self, id: str) -> EstadoTarea | None:
        """Devuelve el estado de una tarea, o ``None`` si no existe.

        Compone ``ofertas_fallidas`` desde ``tareas_fallos`` y nunca lanza una
        excepción por un identificador desconocido (REQ-013).

        Args:
            id: Identificador de la tarea.

        Returns:
            El ``EstadoTarea`` con su progreso y sus fallos, o ``None``.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la consulta.
        """
        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            fila = _consultar_fila(conexion, _SELECT_TAREA, (id,))
            if fila is None:
                return None
            fallos = [
                FalloOferta(
                    comunidad=fila_fallo["comunidad"],
                    codigo=fila_fallo["codigo"],
                    error=fila_fallo["error"],
                )
                for fila_fallo in _consultar_filas(
                    conexion, _SELECT_FALLOS_TAREA, (id,)
                )
            ]

        return EstadoTarea(
            id=fila["id"],
            tipo=fila["tipo"],
            estado=fila["estado"],
            total=fila["total"],
            procesadas=fila["procesadas"],
            exitos=fila["exitos"],
            fallos=fila["fallos"],
            ofertas_fallidas=fallos,
            creado_en=fila["creado_en"],
            finalizada_en=fila["finalizada_en"],
        )

    def reconciliar_tareas_huerfanas(self) -> int:
        """Marca como ``interrumpida`` todas las tareas que siguen ``en_curso``.

        Es la reconciliación del arranque (DEC-014): una única transacción
        ``BEGIN IMMEDIATE`` marca todas las filas ``en_curso`` como
        ``interrumpida`` y les asigna ``finalizada_en``. Las tareas terminadas
        se conservan sin cambios y no se borra ninguna. El resultado se
        registra en el log sin volcar textos ni motivos (REQ-015).

        Returns:
            Número de tareas reconciliadas.

        Lanza:
            ErrorAlmacenamiento: si SQLite rechaza la escritura.
        """
        ahora = _ahora()

        with abrir_conexion_cache(
            self.ruta_bd, self.busy_timeout_ms
        ) as conexion:
            with transaccion_escritura(conexion):
                cursor = conexion.execute(
                    _RECONCILIAR_TAREAS,
                    (ESTADO_TAREA_INTERRUMPIDA, ahora, ESTADO_TAREA_EN_CURSO),
                )
                reconciliadas = cursor.rowcount

        _LOG.info(
            "Reconciliación de tareas huérfanas: %d tarea(s) en curso marcada(s) "
            "como interrumpida(s).",
            reconciliadas,
        )
        return reconciliadas


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _ahora() -> str:
    """Devuelve la marca temporal actual en ISO 8601 UTC."""
    return datetime.now(timezone.utc).isoformat()


def _nuevo_identificador_tarea() -> str:
    """Genera un identificador único de tarea con la fecha y un sufijo."""
    fecha = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"tarea-{fecha}-{uuid4().hex[:8]}"


def _validar_tipo_tarea(tipo: str) -> None:
    """Valida que el tipo de tarea sea ``embeddings`` o ``recalc``."""
    if tipo not in TIPOS_TAREA:
        raise ValueError(f"Tipo de tarea no válido: '{tipo}'.")


def _validar_estado_tarea(estado: str) -> None:
    """Valida que el estado sea uno de los cinco estados de tarea."""
    if estado not in ESTADOS_TAREA:
        raise ValueError(f"Estado de tarea no válido: '{estado}'.")


def _validar_cantidad(valor: int, campo: str) -> None:
    """Valida que una cantidad sea un entero no negativo."""
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < 0:
        raise ValueError(
            f"El campo '{campo}' debe ser un entero no negativo."
        )


def _valores_clave(clave: ClaveCache) -> tuple[object, ...]:
    """Devuelve los cinco valores de la clave en el orden de las sentencias."""
    return (
        clave.comunidad,
        clave.codigo,
        clave.version_perfil,
        clave.modelo_encaje,
        clave.version_prompt,
    )


def _consultar_fila(
    conexion: sqlite3.Connection,
    sentencia: str,
    parametros: tuple[object, ...],
) -> sqlite3.Row | None:
    """Ejecuta una consulta de una fila y traduce un error de SQLite."""
    try:
        return conexion.execute(sentencia, parametros).fetchone()
    except sqlite3.Error as error:
        raise ErrorAlmacenamiento(MOTIVO_CONSULTA) from error


def _consultar_filas(
    conexion: sqlite3.Connection,
    sentencia: str,
    parametros: tuple[object, ...],
) -> list[sqlite3.Row]:
    """Ejecuta una consulta de varias filas y traduce un error de SQLite."""
    try:
        return conexion.execute(sentencia, parametros).fetchall()
    except sqlite3.Error as error:
        raise ErrorAlmacenamiento(MOTIVO_CONSULTA) from error


def _borrar_entradas_oferta(
    conexion: sqlite3.Connection,
    comunidad: str,
    codigo: str,
) -> None:
    """Borra todas las entradas de perfil y prompt de una oferta."""
    with transaccion_escritura(conexion):
        conexion.execute(_BORRAR_ENTRADAS_OFERTA, (comunidad, codigo))


def _entrada_desde_fila(fila: sqlite3.Row) -> EntradaEncaje:
    """Convierte una fila de ``encajes`` en una entrada de lectura."""
    return EntradaEncaje(
        clave=ClaveCache(
            comunidad=fila["comunidad"],
            codigo=fila["codigo"],
            version_perfil=fila["version_perfil"],
            modelo_encaje=fila["modelo_encaje"],
            version_prompt=fila["version_prompt"],
        ),
        evaluable=bool(fila["evaluable"]),
        puntuacion=fila["puntuacion"],
        motivo=fila["motivo"],
        texto_hash=fila["texto_hash"],
        creado_en=fila["creado_en"],
    )


def _control_desde_fila(fila: sqlite3.Row) -> ControlPerfil:
    """Convierte la fila de ``control_perfil`` en su estructura de lectura."""
    return ControlPerfil(
        ultima_version_perfil=fila["ultima_version_perfil"],
        recalc_pendiente=bool(fila["recalc_pendiente"]),
        actualizado_en=fila["actualizado_en"],
    )
