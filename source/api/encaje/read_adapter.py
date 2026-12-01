"""Adaptador de lectura de ofertas para el encaje.

Abre el fichero compartido de ofertas en modo de solo consulta (``mode=ro``)
mediante :func:`abrir_conexion_lectura_ofertas` y consulta directamente la
tabla ``ofertas`` con el esquema documentado, sin escribir, sin crear el
fichero si no existe y sin modificar su esquema ni sus migraciones.

Ofrece:

- :meth:`AdaptadorLecturaOfertas.leer_oferta`: una oferta por su clave natural
  ``(comunidad, codigo)``, o ``None`` si no existe.
- :meth:`AdaptadorLecturaOfertas.escanear_vigentes_con_texto`: las ofertas
  ``vigente`` con ``texto_libre`` no vacío (un texto de solo blancos cuenta
  como vacío).
- :meth:`AdaptadorLecturaOfertas.escanear_cerradas_recientes`: las ofertas
  ``cerrada`` con ``texto_libre`` no vacío (un texto de solo blancos cuenta
  como vacío) cuyo cierre no supera los días indicados, con independencia de
  ``interesada``.
- :meth:`AdaptadorLecturaOfertas.escanear_ofertas_con_embedding`: las ofertas
  con texto junto con el estado de su embedding para un modelo y un digest,
  que usa ``GET /encaje/pendientes``.

Un fichero inexistente, un fichero que no es SQLite o un fichero sin la tabla
``ofertas`` producen :class:`ErrorAccesoOfertas` con un motivo distinguible,
sin propagar el mensaje en bruto de SQLite ni rutas del sistema de ficheros.
Los errores de SQLite se propagan desde el contexto de la conexión y aquí se
traducen al mismo error controlado (DEC-009, ALT-011).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from source.api.encaje.connection import (
    ErrorAlmacenamiento,
    abrir_conexion_lectura_ofertas,
)

# ---------------------------------------------------------------------------
# Motivos y error controlado
# ---------------------------------------------------------------------------

#: Motivo: el fichero SQLite no existe (no se crea).
MOTIVO_INEXISTENTE = "inexistente"
#: Motivo: el fichero existe pero no es un SQLite válido.
MOTIVO_NO_VALIDO = "no_valido"
#: Motivo: el SQLite es válido pero no contiene la tabla ``ofertas``.
MOTIVO_SIN_TABLA_OFERTAS = "sin_tabla_ofertas"
#: Motivo: SQLite ha rechazado la consulta o el resto de fallos de apertura.
MOTIVO_CONSULTA = "consulta"

#: Motivos que se conservan al traducir un ``ErrorAlmacenamiento`` de la
#: conexión; cualquier otro se comunica como :data:`MOTIVO_CONSULTA`.
_MOTIVOS_CONOCIDOS = (
    MOTIVO_INEXISTENTE,
    MOTIVO_NO_VALIDO,
    MOTIVO_SIN_TABLA_OFERTAS,
)

_MENSAJES = {
    MOTIVO_INEXISTENTE: "el fichero de ofertas no existe.",
    MOTIVO_NO_VALIDO: "el fichero de ofertas no es un SQLite válido.",
    MOTIVO_SIN_TABLA_OFERTAS: (
        "el fichero de ofertas no contiene la tabla 'ofertas'."
    ),
    MOTIVO_CONSULTA: "no se pudo consultar el fichero de ofertas.",
}


class ErrorAccesoOfertas(Exception):
    """Indica un fallo controlado de acceso a las ofertas.

    Atributos:
        motivo: Uno de los valores ``MOTIVO_*`` del módulo, que distingue un
            fichero inexistente, uno que no es SQLite válido, uno sin la tabla
            ``ofertas`` y una consulta rechazada por SQLite.
        mensaje: Descripción breve y estable del fallo, sin la ruta del fichero
            ni el mensaje en bruto de SQLite.
    """

    def __init__(self, motivo: str) -> None:
        self.motivo = motivo
        self.mensaje = _MENSAJES.get(motivo, _MENSAJES[MOTIVO_CONSULTA])
        super().__init__(
            f"Error de acceso a las ofertas ({motivo}): {self.mensaje}"
        )


# ---------------------------------------------------------------------------
# Estructuras de lectura
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OfertaLeida:
    """Datos de una oferta que necesita el encaje.

    Atributos:
        comunidad: Comunidad de la clave natural de la oferta.
        codigo: Código de la clave natural de la oferta.
        estado: Estado de la oferta (``vigente``, ``cerrada`` o ``sin_ficha``).
        ocupacion: Ocupación de la oferta, si la tiene.
        municipio: Municipio de la oferta, si lo tiene.
        provincia: Provincia de la oferta, si la tiene.
        texto_libre: Texto libre de la oferta, si lo tiene.
    """

    comunidad: str
    codigo: str
    estado: str
    ocupacion: str | None
    municipio: str | None
    provincia: str | None
    texto_libre: str | None


@dataclass(frozen=True)
class OfertaConEmbedding(OfertaLeida):
    """Oferta con texto y el estado de su embedding.

    Atributos:
        tiene_embedding: Indica que la oferta ya tiene un embedding generado
            con el modelo y el digest consultados.
    """

    tiene_embedding: bool


# ---------------------------------------------------------------------------
# Sentencias
# ---------------------------------------------------------------------------

_COLUMNAS_OFERTA = (
    "comunidad, codigo, estado, ocupacion, municipio, provincia, texto_libre"
)

#: Expresión que exige que ``texto_libre`` tenga algún carácter no blanco.
#: SQLite solo recorta espacios con ``TRIM`` de un argumento, así que se añaden
#: el tabulador, el salto de línea y el retorno de carro a la lista de
#: caracteres recortados: un texto de solo blancos cuenta como vacío.
_CON_TEXTO = (
    "TRIM(COALESCE(texto_libre, ''), "
    "' ' || CHAR(9) || CHAR(10) || CHAR(13)) <> ''"
)

_SELECT_OFERTA = f"""
SELECT {_COLUMNAS_OFERTA}
FROM ofertas
WHERE comunidad = ? AND codigo = ?;
"""

_SELECT_VIGENTES_CON_TEXTO = f"""
SELECT {_COLUMNAS_OFERTA}
FROM ofertas
WHERE estado = 'vigente' AND {_CON_TEXTO}
ORDER BY comunidad, codigo;
"""

_SELECT_CERRADAS_CON_TEXTO = f"""
SELECT {_COLUMNAS_OFERTA}, fecha_cierre
FROM ofertas
WHERE estado = 'cerrada'
  AND fecha_cierre IS NOT NULL
  AND {_CON_TEXTO}
ORDER BY comunidad, codigo;
"""

_SELECT_OFERTAS_CON_EMBEDDING = f"""
SELECT {_COLUMNAS_OFERTA},
       CASE WHEN embedding IS NOT NULL
                 AND embedding_model_name = ?
                 AND embedding_model_version = ?
            THEN 1 ELSE 0 END AS tiene_embedding
FROM ofertas
WHERE {_CON_TEXTO}
  AND estado <> 'sin_ficha'
ORDER BY comunidad, codigo;
"""

#: Formatos de fecha admitidos en ``fecha_cierre``: el ISO 8601 que escribe
#: ``api-historico`` y el ``dd/mm/aaaa`` de las ofertas descargadas.
_FORMATOS_FECHA = ("%Y-%m-%d", "%d/%m/%Y")


# ---------------------------------------------------------------------------
# Adaptador
# ---------------------------------------------------------------------------

class AdaptadorLecturaOfertas:
    """Consulta las ofertas de ``data/job_emcan.db`` en modo solo lectura.

    Cada operación abre una conexión ``mode=ro`` con :meth:`_conexion`,
    comprueba la tabla ``ofertas`` y la cierra al terminar. No escribe, no crea
    el fichero si no existe y no mantiene ninguna conexión entre llamadas.
    """

    def __init__(self, ruta_bd: str) -> None:
        """Inicializa el adaptador.

        Args:
            ruta_bd: Ruta absoluta o relativa al fichero SQLite compartido de
                ofertas (``data/job_emcan.db``).
        """
        self._ruta_bd = str(ruta_bd)

    # -- consultas ------------------------------------------------------------

    def leer_oferta(
        self, comunidad: str, codigo: str
    ) -> OfertaLeida | None:
        """Devuelve una oferta por su clave natural.

        Args:
            comunidad: Comunidad de la oferta.
            codigo: Código de la oferta.

        Returns:
            La oferta con su estado y sus datos, o ``None`` si la clave no
            existe.

        Raises:
            ErrorAccesoOfertas: si el fichero no existe, no es un SQLite
                válido, no contiene la tabla ``ofertas`` o SQLite rechaza la
                consulta.
        """
        filas = self._consultar(_SELECT_OFERTA, (comunidad, codigo))
        return _a_oferta(filas[0]) if filas else None

    def escanear_vigentes_con_texto(self) -> list[OfertaLeida]:
        """Devuelve las ofertas vigentes con texto no vacío.

        Candidatas a embedding y a recálculo: solo incluye ``estado =
        'vigente'`` con ``texto_libre`` no vacío, sin mirar ``interesada``.

        Returns:
            Lista de ofertas ordenada por ``(comunidad, codigo)``.

        Raises:
            ErrorAccesoOfertas: si el fichero no existe, no es un SQLite
                válido, no contiene la tabla ``ofertas`` o SQLite rechaza la
                consulta.
        """
        return [
            _a_oferta(fila) for fila in self._consultar(_SELECT_VIGENTES_CON_TEXTO)
        ]

    def escanear_cerradas_recientes(self, dias: int) -> list[OfertaLeida]:
        """Devuelve las ofertas cerradas recientes con texto no vacío.

        Solo incluye ``estado = 'cerrada'`` con ``texto_libre`` no vacío y
        ``fecha_cierre`` dentro de los últimos ``dias`` días, con
        independencia del valor de ``interesada``. Se admiten las fechas ISO
        8601 y las ``dd/mm/aaaa``; una fecha ausente o ilegible queda fuera.

        Args:
            dias: Días de recencia configurados (``recalc.dias_reciente``).

        Returns:
            Lista de ofertas ordenada por ``(comunidad, codigo)``.

        Raises:
            ErrorAccesoOfertas: si el fichero no existe, no es un SQLite
                válido, no contiene la tabla ``ofertas`` o SQLite rechaza la
                consulta.
        """
        limite = date.today() - timedelta(days=dias)
        ofertas: list[OfertaLeida] = []
        for fila in self._consultar(_SELECT_CERRADAS_CON_TEXTO):
            cierre = _leer_fecha(fila["fecha_cierre"])
            if cierre is not None and cierre >= limite:
                ofertas.append(_a_oferta(fila))
        return ofertas

    def escanear_ofertas_con_embedding(
        self, modelo: str, version_modelo: str
    ) -> list[OfertaConEmbedding]:
        """Devuelve las ofertas con texto y el estado de su embedding.

        Alimenta ``GET /encaje/pendientes``: incluye las ofertas con
        ``texto_libre`` no vacío que no están en ``sin_ficha`` y marca
        ``tiene_embedding`` cuando el embedding no es nulo y se generó con el
        modelo y el digest indicados. Una oferta con embedding nulo o con otro
        modelo o digest queda como pendiente de embedding.

        Args:
            modelo: Nombre del modelo de embeddings configurado.
            version_modelo: Digest del modelo devuelto por ``/api/tags``.

        Returns:
            Lista de ofertas ordenada por ``(comunidad, codigo)``.

        Raises:
            ErrorAccesoOfertas: si el fichero no existe, no es un SQLite
                válido, no contiene la tabla ``ofertas`` o SQLite rechaza la
                consulta.
        """
        return [
            _a_oferta_con_embedding(fila)
            for fila in self._consultar(
                _SELECT_OFERTAS_CON_EMBEDDING, (modelo, version_modelo)
            )
        ]

    # -- gestión de conexión --------------------------------------------------

    @contextmanager
    def _conexion(self) -> Iterator[sqlite3.Connection]:
        """Abre una conexión de solo lectura y la cierra al salir.

        Raises:
            ErrorAccesoOfertas: si el fichero no existe, no es un SQLite
                válido o no contiene la tabla ``ofertas``.
        """
        try:
            with abrir_conexion_lectura_ofertas(self._ruta_bd) as conexion:
                yield conexion
        except ErrorAlmacenamiento as error:
            raise _traducir(error) from error

    def _consultar(
        self, consulta: str, parametros: Sequence[object] = ()
    ) -> list[sqlite3.Row]:
        """Ejecuta una consulta parametrizada y devuelve sus filas.

        Raises:
            ErrorAccesoOfertas: si falla la apertura de la conexión o SQLite
                rechaza la consulta.
        """
        with self._conexion() as conexion:
            try:
                return conexion.execute(consulta, tuple(parametros)).fetchall()
            except sqlite3.Error as error:
                raise ErrorAccesoOfertas(MOTIVO_CONSULTA) from error


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _a_oferta(fila: sqlite3.Row) -> OfertaLeida:
    """Construye una :class:`OfertaLeida` a partir de una fila de SQLite."""
    return OfertaLeida(
        comunidad=fila["comunidad"],
        codigo=fila["codigo"],
        estado=fila["estado"],
        ocupacion=fila["ocupacion"],
        municipio=fila["municipio"],
        provincia=fila["provincia"],
        texto_libre=fila["texto_libre"],
    )


def _a_oferta_con_embedding(fila: sqlite3.Row) -> OfertaConEmbedding:
    """Construye una :class:`OfertaConEmbedding` desde una fila de SQLite."""
    oferta = _a_oferta(fila)
    return OfertaConEmbedding(
        comunidad=oferta.comunidad,
        codigo=oferta.codigo,
        estado=oferta.estado,
        ocupacion=oferta.ocupacion,
        municipio=oferta.municipio,
        provincia=oferta.provincia,
        texto_libre=oferta.texto_libre,
        tiene_embedding=bool(fila["tiene_embedding"]),
    )


def _leer_fecha(valor: str | None) -> date | None:
    """Convierte la fecha de cierre en ``date``, o ``None`` si no es válida."""
    if not valor:
        return None
    texto = valor.strip()[:10]
    for formato in _FORMATOS_FECHA:
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    return None


def _traducir(error: ErrorAlmacenamiento) -> ErrorAccesoOfertas:
    """Traduce un ``ErrorAlmacenamiento`` sin propagar su mensaje interno."""
    motivo = (
        error.motivo if error.motivo in _MOTIVOS_CONOCIDOS else MOTIVO_CONSULTA
    )
    return ErrorAccesoOfertas(motivo)
