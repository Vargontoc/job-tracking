# Ejemplos de uso: api-encaje

## Componente: `api-encaje` (`source/api/encaje`)

Subpaquete del encaje de ofertas contra el perfil activo. Reúne un módulo por
componente del diseño, sin estado global compartido y sin importaciones entre
subpaquetes ajenos:

| Módulo | Componente del diseño | Responsabilidad |
|---|---|---|
| `config.py` | `config-encaje` | Carga tipada de `config/encaje.yaml` con sus valores por defecto. |
| `connection.py` | `db-connection-encaje` | Conexiones por operación: caché con WAL, lectura de solo consulta y escritura acotada. |
| `migrations.py` | `schema-migrator-encaje` | Migrador secuencial de la caché propia con `schema_version`. |
| `models.py` | `encaje-models` | DTOs, clave de caché, resultado interno y modelo de error común. |
| `repository.py` | `encaje-cache-repository` | Encajes, hashes de texto, tareas y control de versión del perfil. |
| `read_adapter.py` | `ofertas-read-adapter` | Consulta y escaneo de ofertas en modo de solo lectura. |
| `write_adapter.py` | `embedding-write-adapter` | `UPDATE` acotado de las cinco columnas del embedding. |
| `ollama_client.py` | `ollama-client` | Cliente HTTP con timeouts, reintentos, semáforo y parsing defensivo. |
| `prompt_builder.py` | `prompt-builder` | Prompt versionado con el perfil, la oferta truncada y la salida JSON. |
| `embedding_service.py` | `embedding-service` | Composición, normalización, hash, lotes y persistencia del vector. |
| `scoring_service.py` | `scoring-service` | Puntuación validada y motivo normalizado. |
| `perfil_client.py` | `perfil-client` | Cliente del perfil activo con ausencia de perfil distinguible. |
| `embeddings_task.py` | `tarea-embeddings` | Tarea de fondo idempotente y reanudable. |
| `recalc_task.py` | `tarea-recalc-encajes` | Tarea de fondo que sondea el perfil y recalcula. |
| `routes.py` | `encaje-api` | Endpoints bajo `/encaje` con el modelo de error común. |

En esta primera tarea los módulos son esqueletos con su docstring de cabecera:
importar el paquete no abre ninguna base de datos, no arranca tareas y no
mantiene estado global. Cada componente añade sus funciones y sus pruebas en su
propia tarea.

## Ejemplo: importar el paquete y comprobar que no abre ninguna base de datos

```python
import importlib

# Importar el subpaquete no crea ni abre ningún fichero SQLite (DEC-001).
importlib.import_module("source.api.encaje")

# Cada módulo hosting corresponde a un componente del diseño y se importa solo.
modulos = [
    "source.api.encaje.config",
    "source.api.encaje.connection",
    "source.api.encaje.migrations",
    "source.api.encaje.models",
    "source.api.encaje.repository",
    "source.api.encaje.read_adapter",
    "source.api.encaje.write_adapter",
    "source.api.encaje.ollama_client",
    "source.api.encaje.prompt_builder",
    "source.api.encaje.embedding_service",
    "source.api.encaje.scoring_service",
    "source.api.encaje.perfil_client",
    "source.api.encaje.embeddings_task",
    "source.api.encaje.recalc_task",
    "source.api.encaje.routes",
]

for nombre in modulos:
    modulo = importlib.import_module(nombre)
    print(nombre, modulo.__doc__.splitlines()[0])

# Todavía no hay funciones: cada componente se implementa en su tarea.
```

## Componente: `config-encaje` (`config/encaje.yaml` y `source/api/encaje/config.py`)

Fichero YAML con los quince campos del encaje, agrupados en `ollama`,
`embeddings`, `cache`, `sondeo`, `recalc` y `prompt`, y su cargador tipado.
`cargar_configuracion()` devuelve una `ConfigEncaje` con una sub-estructura por
grupo; un fichero ausente usa los valores por defecto del diseño y un YAML
malformado, un submapa que no es un mapa o un campo con tipo o rango
incorrecto lanzan `ErrorConfiguracion` identificando el campo. La ruta de la
caché es relativa a la raíz del proyecto y distinta de `data/job_emcan.db`
(DEC-001). No incluye el corte de aviso 7/10: pertenece a `api-digest`.

### Fichero `config/encaje.yaml`

```yaml
ollama:
  url_base: "http://localhost:11434"
  modelo_encaje: "llama3.1:8b"
  modelo_embeddings: "nomic-embed-text"
  timeout_conexion_segundos: 30
  timeout_inferencia_segundos: 120
  reintentos: 2
  concurrencia: 1

embeddings:
  lote: 8

cache:
  ruta_bd: "data/job_emcan_encaje.db"
  busy_timeout_ms: 5000

sondeo:
  cadencia_segundos: 60

recalc:
  dias_reciente: 7

prompt:
  max_caracteres_texto: 2000
  max_lineas_motivo: 2
  max_caracteres_linea_motivo: 200
```

## Ejemplo: cargar la configuración del encaje

```python
from source.api.encaje.config import ErrorConfiguracion, cargar_configuracion

config = cargar_configuracion()  # config/encaje.yaml

print(config.ollama.url_base)
print(config.ollama.modelo_encaje, config.ollama.modelo_embeddings)
print(config.embeddings.lote)
print(config.cache.ruta_bd, config.cache.busy_timeout_ms)
print(config.sondeo.cadencia_segundos, config.recalc.dias_reciente)
print(config.prompt.max_lineas_motivo)

# Un fichero malformado o un campo con tipo incorrecto lanza ErrorConfiguracion.
try:
    cargar_configuracion("config/encaje_roto.yaml")
except ErrorConfiguracion as error:
    print("Configuración no válida:", error)
```

## Componente: `db-connection-encaje` (`source/api/encaje/connection.py`)

Contextos de conexión SQLite por operación del encaje. Cada contexto abre su
propia conexión y la cierra en un `finally`, sin conexiones persistentes ni
`check_same_thread=False`. `abrir_conexion_cache()` crea el directorio padre y
configura `journal_mode = WAL`, `busy_timeout` y `foreign_keys` para la caché
propia (`data/job_emcan_encaje.db`). `abrir_conexion_lectura_ofertas()` abre
`data/job_emcan.db` en modo `mode=ro`, no crea el fichero y comprueba la tabla
`ofertas`; `abrir_conexion_escritura_embedding()` abre el mismo fichero en modo
escritura (`mode=rw`) con `busy_timeout` para el `UPDATE` acotado del embedding.
`transaccion_escritura()` ejecuta `BEGIN IMMEDIATE`, confirma con `COMMIT` y
deshace con `ROLLBACK`. Los fallos de SQLite se traducen a
`ErrorAlmacenamiento`, cuyo atributo `motivo` distingue `ocupado`,
`inexistente`, `no_valido`, `sin_tabla_ofertas` y `solo_lectura`.

## Ejemplo: escribir en la caché propia con una transacción

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.connection import (
    abrir_conexion_cache,
    transaccion_escritura,
)

config = cargar_configuracion()

# Cada operación abre y cierra su propia conexión (DEC-009).
with abrir_conexion_cache(
    config.cache.ruta_bd, config.cache.busy_timeout_ms
) as conexion:
    with transaccion_escritura(conexion):
        conexion.execute(
            "INSERT INTO encajes (comunidad, codigo, version_perfil, "
            "modelo_encaje, version_prompt, evaluable, puntuacion, motivo, "
            "texto_hash, creado_en) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
            (
                "Cantabria",
                "OF-1",
                3,
                "llama3.1:8b",
                1,
                1,
                7,
                "Encaja por sector y municipio.",
                "hash-del-texto",
                "2026-11-30T10:00:00Z",
            ),
        )
```

## Ejemplo: consultar las ofertas en modo solo lectura

```python
from source.api.encaje.connection import (
    ErrorAlmacenamiento,
    abrir_conexion_lectura_ofertas,
)

# mode=ro: no crea el fichero si no existe y SQLite rechaza cualquier escritura.
try:
    with abrir_conexion_lectura_ofertas("data/job_emcan.db") as conexion:
        fila = conexion.execute(
            "SELECT estado, ocupacion, municipio, provincia, texto_libre "
            "FROM ofertas WHERE comunidad = ? AND codigo = ?;",
            ("Cantabria", "OF-1"),
        ).fetchone()
    print(dict(fila) if fila is not None else "Oferta inexistente")
except ErrorAlmacenamiento as error:
    # motivo: inexistente, no_valido o sin_tabla_ofertas (ALT-011).
    print("No se puede leer el fichero de ofertas:", error.motivo)
```

## Ejemplo: actualizar las columnas del embedding

```python
from source.api.encaje.connection import (
    abrir_conexion_escritura_embedding,
    transaccion_escritura,
)

# mode=rw: abre el fichero existente sin crearlo si falta.
with abrir_conexion_escritura_embedding("data/job_emcan.db", 5000) as conexion:
    with transaccion_escritura(conexion):
        conexion.execute(
            "UPDATE ofertas SET embedding = ?, embedding_model_name = ?, "
            "embedding_model_version = ?, embedding_dim = ?, "
            "fecha_ultima_actualizacion = ? "
            "WHERE comunidad = ? AND codigo = ?;",
            (
                b"\x00\x00\x80\x3f",
                "nomic-embed-text",
                "digest-de-ollama",
                768,
                "2026-11-30T10:00:00Z",
                "Cantabria",
                "OF-1",
            ),
        )
```

## Ejemplo: distinguir un fallo de ocupación de uno de fichero

```python
from source.api.encaje.connection import (
    ErrorAlmacenamiento,
    abrir_conexion_cache,
    transaccion_escritura,
)

try:
    with abrir_conexion_cache("data/job_emcan_encaje.db", 5000) as conexion:
        with transaccion_escritura(conexion):
            conexion.execute(
                "UPDATE encajes SET puntuacion = ? "
                "WHERE comunidad = ? AND codigo = ? AND version_perfil = ? "
                "AND modelo_encaje = ? AND version_prompt = ?;",
                (8, "Cantabria", "OF-1", 3, "llama3.1:8b", 1),
            )
except ErrorAlmacenamiento as error:
    if error.motivo == "ocupado":
        print("Otro proceso tiene la caché ocupada; reintentar más tarde.")
    elif error.motivo == "inexistente":
        print("El fichero de la caché no existe.")
    else:
        print("Fallo de almacenamiento controlado:", error.motivo)
```

## Componente: `ofertas-read-adapter` (`source/api/encaje/read_adapter.py`)

Adaptador de lectura en modo solo consulta (`mode=ro`) del SQLite de
`api-persistencia` (`data/job_emcan.db`). Cada operación abre y cierra su
conexión y consulta la tabla `ofertas` sin escribir, sin crear el fichero si no
existe y sin tocar su esquema ni sus migraciones. `AdaptadorLecturaOfertas(ruta_bd)`
ofrece `leer_oferta(comunidad, codigo)`, que devuelve una `OfertaLeida` con
`estado`, `ocupacion`, `municipio`, `provincia` y `texto_libre`, o `None` si la
clave no existe; `escanear_vigentes_con_texto()`, con las ofertas `vigente` de
texto no vacío; `escanear_cerradas_recientes(dias)`, con las `cerrada` de texto
no vacío cuyo cierre no supera los días indicados y con independencia de
`interesada`; y `escanear_ofertas_con_embedding(modelo, version_modelo)`, que
devuelve las ofertas con texto (sin `sin_ficha`) y si su embedding está
generado con ese modelo y digest, para `GET /encaje/pendientes`. Los fallos de
acceso se comunican como `ErrorAccesoOfertas`, cuyo `motivo` distingue
`inexistente`, `no_valido` y `sin_tabla_ofertas` (DEC-009, ALT-011).

### Ejemplo: leer una oferta y escanear las candidatas a embedding y recálculo

```python
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas

adaptador = AdaptadorLecturaOfertas("data/job_emcan.db")

oferta = adaptador.leer_oferta("Cantabria", "062026003633")
if oferta is None:
    print("La oferta no existe")
else:
    print(oferta.estado, oferta.ocupacion, oferta.municipio)
    print(oferta.provincia, oferta.texto_libre)

# Candidatas a embedding: vigentes con texto.
para_embeddings = adaptador.escanear_vigentes_con_texto()

# Candidatas a recálculo: vigentes con texto y cerradas de los últimos 7 días.
para_recalculo = adaptador.escanear_vigentes_con_texto()
para_recalculo += adaptador.escanear_cerradas_recientes(7)
print(len(para_embeddings), len(para_recalculo))
```

### Ejemplo: consultar los pendientes de embedding y un fallo de acceso

```python
from source.api.encaje.read_adapter import (
    ErrorAccesoOfertas,
    AdaptadorLecturaOfertas,
)

adaptador = AdaptadorLecturaOfertas("data/job_emcan.db")

# GET /encaje/pendientes: ofertas con texto y el estado de su embedding.
ofertas = adaptador.escanear_ofertas_con_embedding(
    "nomic-embed-text", "digest-de-ollama"
)
sin_embedding = [oferta for oferta in ofertas if not oferta.tiene_embedding]
print(len(ofertas), "ofertas con texto;", len(sin_embedding), "sin embedding")

try:
    adaptador.escanear_cerradas_recientes(7)
except ErrorAccesoOfertas as error:
    # motivo: inexistente, no_valido o sin_tabla_ofertas (ALT-011).
    print("No se pueden leer las ofertas:", error.motivo)
```

## Componente: `embedding-write-adapter` (`source/api/encaje/write_adapter.py`)

Adaptador de escritura acotada sobre el SQLite de `api-persistencia`
(`data/job_emcan.db`). `AdaptadorEscrituraEmbedding(ruta_bd, busy_timeout_ms)`
expone `escribir_embedding(comunidad, codigo, vector, modelo, digest,
dimension)`, que ejecuta un **único `UPDATE`** filtrado por `(comunidad,
codigo)` y solo modifica `embedding`, `embedding_model_name`,
`embedding_model_version`, `embedding_dim` y `fecha_ultima_actualizacion`; el
resto de columnas conserva exactamente sus valores (DEC-002, SUP-002). El vector
se serializa con `serializar_vector` como bytes contiguos `float32`
little-endian, de forma local y sin importar el repositorio de
`api-persistencia`; `embedding_model_version` guarda el digest de `/api/tags`
(DEC-016). La escritura va dentro de `BEGIN IMMEDIATE`: si falla se deshace y no
queda un embedding a medias. Si la oferta no existe no se inserta ninguna fila
nueva y se lanza `ErrorEscrituraEmbedding` con motivo `oferta_inexistente`; los
fallos de almacenamiento se comunican con el mismo error (`inexistente`,
`ocupado`, `no_valido`, `escritura`), y una dimensión que no coincide con el
vector con `dimension_invalida` (ALT-014, SUP-C-002).

### Ejemplo: guardar el embedding de una oferta

```python
import numpy as np

from source.api.encaje.config import cargar_configuracion
from source.api.encaje.write_adapter import (
    AdaptadorEscrituraEmbedding,
    ErrorEscrituraEmbedding,
)

config = cargar_configuracion()
adaptador = AdaptadorEscrituraEmbedding(
    "data/job_emcan.db", config.cache.busy_timeout_ms
)

# Vector de ejemplo del modelo configurado (nomic-embed-text, 768 dimensiones).
vector = np.full(768, 0.01, dtype=np.float32)

try:
    adaptador.escribir_embedding(
        comunidad="Cantabria",
        codigo="062026003633",
        vector=vector,
        modelo=config.ollama.modelo_embeddings,
        digest="sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        dimension=768,
    )
except ErrorEscrituraEmbedding as error:
    # oferta_inexistente, inexistente, ocupado, no_valido o escritura.
    print("No se pudo escribir el embedding:", error.motivo)
```

## Componente: `schema-migrator-encaje` (`source/api/encaje/migrations.py`)

Migrador secuencial y transaccional del fichero propio de la caché
(`data/job_emcan_encaje.db`). Mantiene su propia tabla de versión
`schema_version` (`version`, `applied_at`) y aplica la migración 001, que crea
las cinco tablas del diseño: `encajes` (clave de cinco campos, `CHECK` de
puntuación 0–10 e índices por oferta y por versión), `embedding_texto_hash`
(clave con el digest como `version_modelo`), `tareas`, `tareas_fallos` (clave
foránea a `tareas(id)` con borrado en cascada) y `control_perfil` (una sola
fila con `id = 1`). `migrar_cache()` abre la caché, migra y cierra la conexión;
`migrar()` y `obtener_version_actual()` trabajan sobre una conexión ya abierta.
Un fichero ya migrado no reejecuta nada y una migración fallida se deshace. Una
versión futura, un fichero que no es SQLite o uno que no se puede abrir lanzan
`ErrorMigracion` sin sobrescribir el fichero, y su atributo `motivo` distingue
`version_futura`, `no_valido`, `no_abrible`, `fallo_migracion` y `escritura`
(DEC-001, DEC-008, ALT-012).

## Ejemplo: migrar la caché de encajes al arrancar

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.connection import abrir_conexion_cache
from source.api.encaje.migrations import (
    ErrorMigracion,
    migrar_cache,
    obtener_version_actual,
)

config = cargar_configuracion()

# Abre la caché propia, aplica las migraciones pendientes y la cierra (DEC-009).
try:
    version = migrar_cache(config.cache.ruta_bd, config.cache.busy_timeout_ms)
except ErrorMigracion as error:
    # Caché no disponible: solo /encaje responde 503 y el resto arranca.
    print("Encaje no disponible:", error.motivo)
else:
    print("Esquema de la caché en la versión", version)

# Sobre una conexión ya abierta se consulta la versión sin migrar nada.
with abrir_conexion_cache(
    config.cache.ruta_bd, config.cache.busy_timeout_ms
) as conexion:
    print("Versión actual:", obtener_version_actual(conexion))
```

## Componente: `encaje-models` (`source/api/encaje/models.py`)

Dataclasses de los DTOs del encaje y de sus respuestas, sin ORM ni Pydantic:
`Encaje` (los diez campos de la API del diseño, con `puntuacion` entero 0–10 o
nula y `motivo` obligatorio no vacío), `EstadoTarea` (tipo, uno de los cinco
estados, progreso y ofertas fallidas), `Pendiente` y `RespuestaPendientes`,
`ErrorComun` con `detalles` nulo por defecto y el resultado interno
`ResultadoEncaje`, que distingue «no evaluable» de «puntuado» e incorpora el
`texto_hash` con el que se calculó. `ClaveCache` es una dataclass congelada con
los cinco campos de la clave de caché: dos claves con distinto
`version_prompt` son distintas y se pueden usar en un conjunto o como clave de
diccionario (SUP-010, DEC-003). Los estados de tarea y de pendiente, los tipos
de tarea y los códigos de error del diseño se exponen como constantes.

### Ejemplo: construir un encaje y su clave de caché

```python
from dataclasses import asdict

from source.api.encaje.models import ClaveCache, Encaje

encaje = Encaje(
    comunidad="Cantabria",
    codigo="062026003633",
    perfil_activo=3,
    version_perfil=3,
    modelo="llama3.1:8b",
    version_prompt=1,
    evaluable=True,
    puntuacion=7,
    motivo="Coincide con el sector y la ubicación.",
    creado_en="2026-11-29T10:00:00Z",
)
print(asdict(encaje))

# La puntuación rechaza fraccionados, booleanos y valores fuera de 0–10.
try:
    Encaje(**{**asdict(encaje), "puntuacion": 11})
except ValueError as error:
    print("Puntuación no válida:", error)

clave = ClaveCache(
    comunidad="Cantabria",
    codigo="062026003633",
    version_perfil=3,
    modelo_encaje="llama3.1:8b",
    version_prompt=1,
)
otra_version = ClaveCache(
    comunidad="Cantabria",
    codigo="062026003633",
    version_perfil=3,
    modelo_encaje="llama3.1:8b",
    version_prompt=2,
)
assert clave != otra_version
assert len({clave, otra_version}) == 2
```

### Ejemplo: estado de tarea, pendientes y error común

```python
from dataclasses import asdict

from source.api.encaje.models import (
    ESTADO_PENDIENTE_SIN_ENCAJE,
    ESTADO_TAREA_EN_CURSO,
    TIPO_TAREA_RECALC,
    ErrorComun,
    EstadoTarea,
    FalloOferta,
    OLLAMA_NO_DISPONIBLE,
    Pendiente,
    RespuestaPendientes,
    ResultadoEncaje,
)

tarea = EstadoTarea(
    id="tarea-20261129-abc123",
    tipo=TIPO_TAREA_RECALC,
    estado=ESTADO_TAREA_EN_CURSO,
    total=100,
    procesadas=42,
    exitos=40,
    fallos=2,
    ofertas_fallidas=[
        FalloOferta(
            comunidad="Cantabria",
            codigo="062026003633",
            error="RESPUESTA_MODELO_INVALIDA",
        )
    ],
    creado_en="2026-11-29T10:00:00Z",
)
print(asdict(tarea)["ofertas_fallidas"])

respuesta = RespuestaPendientes(
    perfil_activo=3,
    pendientes=[
        Pendiente(
            comunidad="Cantabria",
            codigo="062026003633",
            estado=ESTADO_PENDIENTE_SIN_ENCAJE,
            tiene_texto=True,
        )
    ],
)
print(asdict(respuesta))

resultado = ResultadoEncaje(
    evaluable=False,
    puntuacion=None,
    motivo="La oferta no tiene texto evaluable.",
    texto_hash="hash-del-texto-compuesto-vacio",
)
print(resultado.evaluable, resultado.puntuacion)

error = ErrorComun(
    codigo=OLLAMA_NO_DISPONIBLE,
    mensaje="Ollama no responde; la operación queda pendiente.",
)
print(asdict(error))  # "detalles" es None por defecto
```

## Componente: `encaje-cache-repository` (`source/api/encaje/repository.py`)

Repositorio de la caché propia de encajes. Cada método abre y cierra su
conexión (DEC-009) y nunca toca `data/job_emcan.db`. `RepositorioEncaje` ofrece
la lectura por la clave de cinco campos aplicando las cuatro reglas de DEC-003,
el guardado idempotente con `INSERT OR REPLACE` (ALT-017), la invalidación
forzada de una sola clave, el hash del texto embebido por digest del modelo
(DEC-016) y el control de la versión del perfil (DEC-015).

`leer_encaje(clave, texto_hash, tiene_texto)` devuelve una `EntradaEncaje` o
`None`: con texto y un hash distinto borra todas las entradas de la oferta; sin
texto y con una entrada evaluable la devuelve como histórico sin modificarla;
sin texto y sin entrada evaluable se comporta como una caché vacía para que se
pueda guardar la entrada no evaluable. `guardar_encaje` recibe un
`ResultadoEncaje`, que garantiza que `motivo` y `texto_hash` nunca sean nulos y
que una entrada no evaluable tenga `puntuacion` nula. Un fallo de escritura se
deshace y se comunica como `ErrorAlmacenamiento` (ALT-014).

También lleva el registro de tareas sobre `tareas` y `tareas_fallos`:
`crear_tarea(tipo, total)` genera un identificador único
(`tarea-<AAAAMMDD>-<sufijo>`) y deja la tarea `en_curso`;
`actualizar_progreso(id, procesadas, exitos, fallos)` guarda el avance;
`registrar_fallo(id, comunidad, codigo, error)` anota una oferta fallida;
`finalizar_tarea(id, estado)` fija el estado final y `finalizada_en`;
`consultar_tarea(id)` devuelve un `EstadoTarea` con sus `ofertas_fallidas`, o
`None` si no existe; y `reconciliar_tareas_huerfanas()` marca en una única
transacción `BEGIN IMMEDIATE` todas las tareas `en_curso` como `interrumpida`
con `finalizada_en`, sin borrar las terminadas y registrándolo en el log sin
textos ni motivos (DEC-010, DEC-014, ALT-010). No hay cola persistente de
ofertas pendientes: se derivan del escaneo de ofertas y de las entradas de
`encajes` (DEC-010).

### Ejemplo: guardar un encaje y leer el histórico tras la purga

```python
from source.api.encaje.models import ClaveCache, ResultadoEncaje
from source.api.encaje.repository import RepositorioEncaje

repositorio = RepositorioEncaje("data/job_emcan_encaje.db", 5000)

clave = ClaveCache(
    comunidad="Cantabria",
    codigo="062026003633",
    version_perfil=3,
    modelo_encaje="llama3.1:8b",
    version_prompt=1,
)

repositorio.guardar_encaje(
    clave,
    ResultadoEncaje(
        evaluable=True,
        puntuacion=7,
        motivo="Coincide con el sector y la ubicación.",
        texto_hash="hash-del-texto-puntuado",
    ),
)

entrada = repositorio.leer_encaje(
    clave, "hash-del-texto-puntuado", tiene_texto=True
)
print(entrada.puntuacion, entrada.motivo)

# La oferta se purga: la entrada evaluable se sirve como histórico.
historico = repositorio.leer_encaje(
    clave, "hash-del-texto-vacio", tiene_texto=False
)
print(historico.puntuacion, historico.texto_hash)
```

### Ejemplo: invalidar la versión activa y guardar el hash del embedding

```python
# Un recálculo forzado borra solo esta clave, no las versiones anteriores.
borradas = repositorio.invalidar_forzado(clave)
print("Entradas invalidadas:", borradas)

# El digest del modelo forma la versión del hash del texto embebido (DEC-016).
repositorio.guardar_hash_embedding(
    comunidad="Cantabria",
    codigo="062026003633",
    modelo="nomic-embed-text",
    version_modelo="digest-de-ollama",
    hash_texto="hash-del-texto-truncado",
)
print(
    repositorio.leer_hash_embedding(
        "Cantabria", "062026003633", "nomic-embed-text", "digest-de-ollama"
    )
)
```

### Ejemplo: consultar y actualizar el control de la versión del perfil

```python
# Solo avanza la versión cuando el recálculo termina sin fallos (DEC-015).
repositorio.actualizar_control_perfil(
    ultima_version_perfil=3, recalc_pendiente=False
)
repositorio.actualizar_control_perfil(recalc_pendiente=True)

control = repositorio.leer_control_perfil()
print(control.ultima_version_perfil, control.recalc_pendiente)
# 3 True
```

### Ejemplo: registrar una tarea, su progreso y sus ofertas fallidas

```python
from source.api.encaje.repository import RepositorioEncaje

repositorio = RepositorioEncaje("data/job_emcan_encaje.db", 5000)

# Identificador único con la forma tarea-<AAAAMMDD>-<sufijo>; estado en_curso.
id_tarea = repositorio.crear_tarea("embeddings", total=50)

repositorio.actualizar_progreso(
    id_tarea, procesadas=10, exitos=9, fallos=1
)
repositorio.registrar_fallo(
    id_tarea,
    comunidad="Cantabria",
    codigo="062026003633",
    error="OLLAMA_NO_DISPONIBLE",
)

estado = repositorio.consultar_tarea(id_tarea)
print(estado.id, estado.tipo, estado.estado)  # tarea-... embeddings en_curso
print(estado.total, estado.procesadas, estado.exitos, estado.fallos)
for fallo in estado.ofertas_fallidas:
    # Solo la clave de la oferta y el código del error.
    print(fallo.comunidad, fallo.codigo, fallo.error)

# Al terminar queda con su estado final y su finalizada_en.
repositorio.finalizar_tarea(id_tarea, "completada")
```

### Ejemplo: consultar una tarea inexistente y reconciliar las huérfanas

```python
from source.api.encaje.repository import RepositorioEncaje

repositorio = RepositorioEncaje("data/job_emcan_encaje.db", 5000)

# Un identificador desconocido devuelve None, sin excepción (REQ-013).
assert repositorio.consultar_tarea("tarea-inexistente") is None

# Al arrancar, una única transacción marca todas las tareas en_curso como
# interrumpida con finalizada_en; las terminadas se conservan (DEC-014).
reconciliadas = repositorio.reconciliar_tareas_huerfanas()
print(reconciliadas, "tarea(s) huérfana(s) reconciliada(s)")
```

## Componente: `ollama-client` (`source/api/encaje/ollama_client.py`)

Cliente HTTP propio del servicio local de inferencia, implementado con
`httpx` (sin cliente de terceros). `ClienteOllama(config)` usa la URL base y los
modelos de `config.ollama` y expone `obtener_digest(modelo=None, *, esperar=True)`,
que consulta `GET /api/tags` y devuelve el digest del modelo (por defecto, el de
embeddings) o falla con `modelo_ausente` si no está descargado;
`embeber(textos, *, esperar=True)`, que envía el lote completo en una sola
petición a `POST /api/embed` y devuelve los vectores en el mismo orden; y
`generar(prompt, *, esperar=True)`, que llama a `POST /api/generate` con
`format: "json"`, `stream: false`, `temperature: 0.2` y `num_predict: 300` y
devuelve el texto generado.

El cliente aplica timeouts separados de conexión e inferencia, reintenta hasta
`ollama.reintentos` veces los fallos transitorios y comparte el semáforo global
`obtener_semaforo_global(ollama.concurrencia)`, que también se consulta con la
propiedad `semaforo` para que las tareas de fondo y los `POST` síncronos
reutilicen el mismo cupo (DEC-005, DEC-006, SUP-009). El parsing es defensivo:
un JSON mal formado, un campo ausente, un tipo inesperado o un número de
vectores distinto del de textos lanzan `ErrorOllama`, cuyo `motivo` distingue
`no_disponible`, `modelo_ausente`, `timeout`, `respuesta_invalida` y `ocupado`.
Ningún log contiene el texto enviado, el motivo devuelto ni la respuesta cruda.

### Ejemplo: consultar el digest, pedir embeddings y generar la puntuación

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.ollama_client import ClienteOllama

config = cargar_configuracion()
cliente = ClienteOllama(config)

# El digest identifica la versión local del modelo de embeddings (DEC-016).
digest = cliente.obtener_digest(config.ollama.modelo_embeddings)
print("Digest:", digest)

# El lote viaja en una sola petición y los vectores llegan en el mismo orden.
vectores = cliente.embeber(["Ocupación: Peón. Municipio: Torrelavega."])
print(len(vectores), "vector(es)")

# La generación fuerza JSON y las opciones del diseño (DEC-006).
respuesta = cliente.generar("Puntúa el encaje y responde solo con JSON.")
print(respuesta)

# El cliente se cierra al apagar la aplicación.
cliente.cerrar()
```

### Ejemplo: distinguir los fallos y responder «motor ocupado»

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.ollama_client import ClienteOllama, ErrorOllama

cliente = ClienteOllama(cargar_configuracion())

try:
    # Con esperar=False, si una tarea masiva tiene el semáforo ocupado no se
    # bloquea la petición: el motivo es "ocupado" (MOTOR_OCUPADO en el endpoint).
    texto = cliente.generar("Puntúa el encaje y responde solo con JSON.",
                            esperar=False)
except ErrorOllama as error:
    # Motivos: no_disponible, modelo_ausente, timeout, respuesta_invalida u ocupado.
    if error.motivo == "ocupado":
        print("Ollama está ocupado; reintentar en unos segundos.")
    elif error.motivo == "modelo_ausente":
        print("Falta el modelo; descargarlo con ollama pull.")
    else:
        print("La operación queda pendiente:", error.motivo)
```

## Componente: `prompt-builder` (`source/api/encaje/prompt_builder.py`)

Constructor del prompt versionado de puntuación. `construir_prompt(perfil, oferta,
max_caracteres_texto)` monta el contenido literal de la versión 1 en español: la
instrucción de rol, el bloque `Perfil (versión {version_perfil})` con las seis
listas (`sectores`, `municipios`, `provincias`, `contrato`, `jornada`,
`palabras_clave`) y los `criterios`, el bloque `Oferta` con `ocupacion`,
`municipio`, `provincia` y el `texto_libre` truncado en una sección delimitada,
la instrucción de responder solo con un JSON válido (`puntuacion` entera de 0 a
10 y `motivo` de máximo dos líneas y 200 caracteres por línea, sin datos
personales) y el ejemplo de respuesta. No incluye el `contacto` ni registra el
texto en el log.

El texto libre se aísla bajo una advertencia de que puede contener información
no verificada e instrucciones ajenas que no deben ejecutarse (ALT-016) y se
recorta por el final a `prompt.max_caracteres_texto` con la marca interna
`MARCA_TRUNCADO`, que cuenta dentro del límite (ALT-007). `truncar_texto` aplica
ese recorte por separado. `VERSION_PROMPT` vale `1` y forma parte de la clave de
caché (SUP-010): cualquier cambio de contenido del prompt obliga a subirla. El
constructor admite objetos con atributos o mapas y lanza `ErrorPrompt` si el
perfil no trae una `version_perfil` válida o el límite no es un entero positivo.

### Ejemplo: construir el prompt de una oferta

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.prompt_builder import VERSION_PROMPT, construir_prompt

config = cargar_configuracion()

perfil = {
    "version_perfil": 3,
    "sectores": ["Logística"],
    "municipios": ["Torrelavega"],
    "provincias": ["Cantabria"],
    "contrato": ["Indefinido"],
    "jornada": ["Completa"],
    "palabras_clave": ["carretilla"],
    "criterios": "Busco un puesto estable cerca de casa.",
}

oferta = {
    "ocupacion": "Peón de almacén",
    "municipio": "Torrelavega",
    "provincia": "Cantabria",
    "texto_libre": "Se busca peón para almacén con carretilla elevadora.",
    "contacto": "Datos que no entran en el prompt",
}

prompt = construir_prompt(perfil, oferta, config.prompt.max_caracteres_texto)
print(VERSION_PROMPT)  # 1: forma parte de la clave de caché
print(prompt)
```

### Ejemplo: truncar el texto y tratar un perfil sin versión

```python
from source.api.encaje.prompt_builder import (
    MARCA_TRUNCADO,
    ErrorPrompt,
    construir_prompt,
    truncar_texto,
)

# Recorte por el final con la marca interna, que cuenta en el límite (ALT-007).
texto = "Anuncio muy largo. " * 500
recortado = truncar_texto(texto, 200)
assert len(recortado) <= 200
assert recortado.endswith(MARCA_TRUNCADO)

# Sin una versión de perfil válida no se construye el prompt.
try:
    construir_prompt({"sectores": []}, {"texto_libre": ""}, 2000)
except ErrorPrompt as error:
    print("No se puede construir el prompt:", error)
```

## Componente: `embedding-service` (`source/api/encaje/embedding_service.py`)

Servicio de generación de embeddings de ofertas. `ServicioEmbeddings(config,
cliente, escritura, repositorio)` recibe el cliente de Ollama, el adaptador de
escritura acotada y el repositorio de la caché. `componer_texto(oferta)` arma el
texto con el orden y el formato del diseño:

```text
Ocupación: {ocupacion}. Municipio: {municipio}. Provincia: {provincia}. Texto: {texto_libre}
```

`normalizar_texto(texto)` sustituye los caracteres de control por espacios y
reduce las series de espacios, tabuladores y saltos de línea a uno solo, sin
romper tildes ni eñes. `preparar_texto(oferta)` compone, normaliza y trunca por
el final a `prompt.max_caracteres_texto` con la marca interna de truncado
(ALT-007). `hash_texto(texto)` devuelve el SHA-256 hexadecimal del texto ya
truncado, de modo que el truncado forma parte de la clave de invalidación.

`procesar(ofertas)` filtra las ofertas sin texto y las que están en `sin_ficha`,
consulta el hash guardado en `embedding_texto_hash` con el digest del modelo y
omite las que ya coinciden sin pedir sus vectores. Las pendientes se piden a
Ollama en lotes de `embeddings.lote` (8 por defecto); cada vector se comprueba
(768 dimensiones) y, si es válido, se escribe con el adaptador acotado usando el
nombre del modelo y el digest de `/api/tags` (DEC-002, DEC-005, DEC-016). Una
dimensión distinta de 768 se marca como fallida sin escribir. Devuelve un
`ResumenEmbeddings` con `procesadas`, `exitos`, `fallos`, `omitidas` y las
ofertas fallidas, sin incluir nunca texto ni vector en el log (NFR-005).

### Ejemplo: generar los embeddings de las ofertas vigentes

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.embedding_service import ServicioEmbeddings
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding

config = cargar_configuracion()
migrar_cache(config.cache.ruta_bd, config.cache.busy_timeout_ms)

cliente = ClienteOllama(config)
servicio = ServicioEmbeddings(
    config,
    cliente,
    AdaptadorEscrituraEmbedding(
        "data/job_emcan.db", config.cache.busy_timeout_ms
    ),
    RepositorioEncaje(
        config.cache.ruta_bd, config.cache.busy_timeout_ms
    ),
)

ofertas = AdaptadorLecturaOfertas("data/job_emcan.db").escanear_vigentes_con_texto()
resumen = servicio.procesar(ofertas)

print(
    resumen.procesadas,
    "candidatas;",
    resumen.exitos,
    "con embedding;",
    resumen.omitidas,
    "omitidas;",
    resumen.fallos,
    "fallidas",
)
for fallo in resumen.ofertas_fallidas:
    # Solo la clave y el código del error: nunca el texto ni el vector.
    print(fallo.comunidad, fallo.codigo, fallo.error)

cliente.cerrar()
```

### Ejemplo: componer, normalizar y calcular el hash de una oferta

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.embedding_service import ServicioEmbeddings
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding

config = cargar_configuracion()
cliente = ClienteOllama(config)
servicio = ServicioEmbeddings(
    config,
    cliente,
    AdaptadorEscrituraEmbedding(
        "data/job_emcan.db", config.cache.busy_timeout_ms
    ),
    RepositorioEncaje(
        config.cache.ruta_bd, config.cache.busy_timeout_ms
    ),
)

oferta = AdaptadorLecturaOfertas("data/job_emcan.db").leer_oferta(
    "Cantabria", "062026003633"
)
if oferta is not None:
    print(servicio.componer_texto(oferta))
    preparado = servicio.preparar_texto(oferta)
    print(len(preparado), "caracteres;", servicio.hash_texto(preparado))

cliente.cerrar()
```

## Componente: `scoring-service` (`source/api/encaje/scoring_service.py`)

Servicio de puntuación del encaje. `ServicioPuntuacion(config, cliente,
repositorio=None)` recibe el cliente de Ollama y, opcionalmente, el repositorio de
la caché. `puntuar(perfil, oferta)` construye el prompt con
`construir_prompt`, pide la generación al modelo y devuelve un
`ResultadoEncaje` con la `puntuacion` entera y el `motivo` normalizado.

La respuesta se parsea de forma defensiva: un JSON mal formado, una
`puntuacion` ausente, fraccionada, `NaN`, de tipo texto, booleana o fuera de
0–10 se considera inválida. Ante una puntuación inválida se reintenta una sola
vez; si la segunda también es inválida se lanza `ErrorPuntuacion` con
`codigo = RESPUESTA_MODELO_INVALIDA` y no se guarda nada en la caché (NFR-007,
ALT-006). `normalizar_motivo` conserva las dos primeras líneas, trunca cada una
a 200 caracteres y aplica `MOTIVO_RESPALDO` si queda vacío; nunca devuelve
`None`. El motivo no reproduce el contacto ni el texto libre completo.

`es_evaluable(oferta)` indica si la oferta tiene texto y no está en `sin_ficha`;
`texto_hash(oferta)` devuelve el SHA-256 del texto truncado que entra en el
prompt (o del texto vacío si no es evaluable). Una oferta no evaluable devuelve
`evaluable: false`, `puntuacion: null` y `MOTIVO_NO_EVALUABLE` sin invocar al
modelo. Si se inyecta el repositorio, una entrada evaluable histórica se
devuelve tal cual, sin borrarla ni sobrescribirla; si no existe, se guarda la
entrada no evaluable con el hash del texto vacío (ALT-002, ALT-018, DEC-003).
El servicio no registra el texto ni el motivo en el log (REQ-015, NFR-005).

### Ejemplo: puntuar una oferta con el cliente de Ollama

```python
from source.api.encaje.config import cargar_configuracion
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.scoring_service import (
    ErrorPuntuacion,
    ServicioPuntuacion,
)

config = cargar_configuracion()
cliente = ClienteOllama(config)
servicio = ServicioPuntuacion(
    config,
    cliente,
    RepositorioEncaje(config.cache.ruta_bd, config.cache.busy_timeout_ms),
)

perfil = {
    "version_perfil": 3,
    "sectores": ["Logística"],
    "municipios": ["Torrelavega"],
    "provincias": ["Cantabria"],
    "contrato": ["Indefinido"],
    "jornada": ["Completa"],
    "palabras_clave": ["carretilla"],
    "criterios": "Busco un puesto estable cerca de casa.",
}

oferta = {
    "comunidad": "Cantabria",
    "codigo": "062026003633",
    "estado": "vigente",
    "ocupacion": "Peón de almacén",
    "municipio": "Torrelavega",
    "provincia": "Cantabria",
    "texto_libre": "Se busca peón para almacén con carretilla elevadora.",
    "contacto": "Datos que no entran en el prompt",
}

try:
    resultado = servicio.puntuar(perfil, oferta)
except ErrorPuntuacion as error:
    # El modelo no devolvió una puntuación válida tras un reintento.
    print("Respuesta del modelo inválida:", error.codigo)
else:
    print(resultado.evaluable, resultado.puntuacion)
    print(resultado.motivo)
    print("Hash del texto:", resultado.texto_hash)

cliente.cerrar()
```

### Ejemplo: oferta no evaluable e histórico tras la purga

```python
from source.api.encaje.models import ClaveCache
from source.api.encaje.prompt_builder import VERSION_PROMPT

# Sin texto (o en sin_ficha) no se invoca al modelo.
sin_texto = {**oferta, "texto_libre": ""}
resultado = servicio.puntuar(perfil, sin_texto)
print(resultado.evaluable, resultado.puntuacion)  # False None
print(resultado.motivo)  # MOTIVO_NO_EVALUABLE

# Una entrada evaluable en caché se devuelve como histórico sin sobrescribirla.
clave = ClaveCache(
    comunidad=oferta["comunidad"],
    codigo=oferta["codigo"],
    version_perfil=perfil["version_perfil"],
    modelo_encaje=config.ollama.modelo_encaje,
    version_prompt=VERSION_PROMPT,
)
historico = RepositorioEncaje(
    config.cache.ruta_bd, config.cache.busy_timeout_ms
).leer_encaje(clave, "hash-del-texto-puntuado", tiene_texto=False)
if historico is not None:
    print(historico.puntuacion, historico.motivo)
```

## Componente: `perfil-client` (`source/api/encaje/perfil_client.py`)

Cliente HTTP del perfil activo publicado por la API. `ClientePerfil(url_base,
timeout=...)` solo emite `GET /perfil/activo` y `obtener_perfil_activo()`
devuelve un valor propio `PerfilActivo` con la `version_activa` y un
`ContenidoPerfil` con las seis listas (`sectores`, `municipios`, `provincias`,
`contrato`, `jornada`, `palabras_clave`) y los `criterios`. No importa ni
modifica las dataclasses de `api-perfil`, que se consumen solo por su contrato
HTTP (SUP-C-001).

La ausencia de perfil activo (`{"version_activa": 0, "perfil": null}`) se
expone de forma explícita como `PerfilActivo(version_activa=0, perfil=None)`,
distinguible de un fallo. Un error HTTP, un timeout o un fallo de red se
comunican con `ErrorPerfil`, cuyo atributo `motivo` distingue `http`,
`timeout`, `no_disponible` y `respuesta_invalida`; `estado_http` lleva el
código de la respuesta cuando lo hay. Ningún registro incluye el contenido del
perfil.

### Ejemplo: consultar el perfil activo y distinguir la ausencia de un error

```python
from source.api.encaje.perfil_client import ClientePerfil, ErrorPerfil

cliente = ClientePerfil("http://localhost:8000", timeout=10.0)

try:
    perfil = cliente.obtener_perfil_activo()
except ErrorPerfil as error:
    # http, timeout, no_disponible o respuesta_invalida: nunca la ausencia.
    print("No se pudo consultar el perfil activo:", error.motivo)
else:
    if perfil.hay_perfil and perfil.perfil is not None:
        print("Perfil activo versión", perfil.version_activa)
        print(perfil.perfil.sectores, perfil.perfil.municipios)
        print(perfil.perfil.contrato, perfil.perfil.jornada)
        print(perfil.perfil.palabras_clave)
        print(perfil.perfil.criterios)
    else:
        # version_activa 0 y perfil None: ausencia explícita, no un error.
        print("No hay perfil activo")

cliente.cerrar()
```

## Componente: `tarea-embeddings` (`source/api/encaje/embeddings_task.py`)

Tarea de fondo periódica que rellena los embeddings que faltan. `iniciar()` la
arranca como tarea `asyncio` propia con un `asyncio.Event` de parada y
`detener()` la para de forma ordenada: el ciclo en curso termina y no se inicia
ningún otro. `TareaEmbeddings(config, adaptador, servicio, repositorio)` atiende
la señal de arranque y parada del `lifespan` y usa la cadencia
`sondeo.cadencia_segundos` y los días `recalc.dias_reciente` de la
configuración.

Cada ciclo ejecuta un primer relleno al arrancar y después cada cadencia:
escanea en modo solo lectura las ofertas `vigente` con texto y las `cerrada`
recientes (≤ `recalc.dias_reciente` días), y delega en `ServicioEmbeddings` la
omisión por hash y la escritura acotada de las cinco columnas del embedding. Es
idempotente (un hash de `embedding_texto_hash` coincidente no se reprocesa),
reanudable tras un reinicio, no requiere perfil activo (`version_activa: 0`) y
no calcula encajes ni invoca `/api/generate` (DEC-004, DEC-016, ALT-010). El
trabajo pesado corre en un hilo con `asyncio.to_thread`, así que el escaneo no
bloquea el resto de endpoints (NFR-003).

El resultado se registra en la caché propia con las operaciones de tareas:
`crear_tarea`, `actualizar_progreso`, `registrar_fallo` y `finalizar_tarea`. Una
tarea con fallos queda `fallida` para reintentar las pendientes en el ciclo
siguiente; sin fallos queda `completada`. Un ciclo sin ofertas pendientes no
deja ninguna fila. `ultimo_id_tarea` devuelve el identificador consultable y
`activa` indica si el ciclo periódico sigue en marcha. Nunca registra el texto
de la oferta ni el vector.

### Ejemplo: arrancar y detener la tarea de embeddings en el `lifespan`

```python
import asyncio

from source.api.encaje.config import cargar_configuracion
from source.api.encaje.embedding_service import ServicioEmbeddings
from source.api.encaje.embeddings_task import TareaEmbeddings
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.write_adapter import AdaptadorEscrituraEmbedding


async def arrancar_y_parar() -> None:
    config = cargar_configuracion()
    migrar_cache(config.cache.ruta_bd, config.cache.busy_timeout_ms)

    cliente = ClienteOllama(config)
    repositorio = RepositorioEncaje(
        config.cache.ruta_bd, config.cache.busy_timeout_ms
    )
    tarea = TareaEmbeddings(
        config,
        AdaptadorLecturaOfertas("data/job_emcan.db"),
        ServicioEmbeddings(
            config,
            cliente,
            AdaptadorEscrituraEmbedding(
                "data/job_emcan.db", config.cache.busy_timeout_ms
            ),
            repositorio,
        ),
        repositorio,
    )

    await tarea.iniciar()  # relleno inicial y después cada cadencia
    print("Tarea activa:", tarea.activa)

    # En el apagado se detiene antes de cerrar las conexiones (ALT-010).
    await tarea.detener()
    print("Última tarea registrada:", tarea.ultimo_id_tarea)
    cliente.cerrar()


asyncio.run(arrancar_y_parar())
```

### Ejemplo: ejecutar un ciclo y consultar su progreso

```python
import asyncio

# `tarea` y `repositorio` son las instancias del ejemplo anterior.
id_tarea = asyncio.run(tarea.ejecutar_ciclo())
if id_tarea is not None:
    estado = repositorio.consultar_tarea(id_tarea)
    print(estado.id, estado.tipo, estado.estado)
    print(estado.total, estado.procesadas, estado.exitos, estado.fallos)
    for fallo in estado.ofertas_fallidas:
        # Solo la clave de la oferta y el código del error.
        print(fallo.comunidad, fallo.codigo, fallo.error)
else:
    # Sin ofertas pendientes (o sin fichero de ofertas) no se registra tarea.
    print("No había nada que embeber")
```

## Componente: `tarea-recalc-encajes` (`source/api/encaje/recalc_task.py`)

Tarea de fondo periódica que recalcula los encajes cuando cambia el perfil
activo. `TareaRecalcEncajes(config, adaptador, cliente_perfil, servicio,
repositorio)` recibe el cliente del perfil, el servicio de puntuación y el
repositorio de la caché. `iniciar()` la arranca como tarea `asyncio` con un
`asyncio.Event` de parada y `detener()` la para de forma ordenada, esperando al
recálculo en curso y sin iniciar nuevos ciclos (ALT-010). `lanzar(forzar=False)`
atiende la petición manual: devuelve un `ResultadoLanzamiento` con el
identificador de la tarea nueva o de la que ya está en curso, la versión del
perfil y si ya estaba en curso (ALT-008). Sin perfil activo devuelve
`id_tarea=None`, `version_perfil=0` y `sin_perfil=True`, sin encolar nada
(ALT-001).

En cada sondeo consulta `GET /perfil/activo` con `sondeo.cadencia_segundos` y
compara `version_activa` con `control_perfil.ultima_version_perfil`: si es
mayor, o si quedó `recalc_pendiente = 1`, encola el recálculo; con la versión
sin cambios o `0` no hace nada. El recálculo escanea las ofertas `vigente` y
`cerrada` reciente con texto y, por cada una, consulta la caché con la clave de
cinco campos. Si falta la entrada o el hash del texto cambió, pide, valida y
guarda la puntuación con el servicio; una oferta sin texto con una entrada
evaluable conserva ese histórico sin recalcularlo ni sobrescribirlo (ALT-018).
`forzar=True` invalida solo la clave de la versión activa, del modelo y de la
versión de prompt actuales, nunca las versiones anteriores del perfil (DEC-003,
REQ-008).

Al terminar, solo actualiza `ultima_version_perfil` si `fallos = 0`; con fallos
mantiene la versión anterior y deja `recalc_pendiente = 1` para reintentar en el
siguiente ciclo (DEC-015). Si la versión activa cambia a mitad, termina con la
versión con la que empezó y el siguiente ciclo detecta la nueva (ALT-009). El
trabajo pesado corre en hilos con `asyncio.to_thread` y usa el mismo cliente de
inferencia —y, por tanto, el mismo semáforo global— que la tarea de embeddings
(DEC-005). Registra el estado, el progreso y las ofertas fallidas en la caché
propia (REQ-013), y nunca registra el texto de la oferta ni el motivo
(REQ-015, NFR-005). `id_tarea_en_curso`, `recalculando`, `activa` y
`ultimo_id_tarea` permiten consultar su estado.

### Ejemplo: arrancar la tarea de recálculo y lanzar un recálculo forzado

```python
import asyncio

from source.api.encaje.config import cargar_configuracion
from source.api.encaje.migrations import migrar_cache
from source.api.encaje.ollama_client import ClienteOllama
from source.api.encaje.perfil_client import ClientePerfil
from source.api.encaje.read_adapter import AdaptadorLecturaOfertas
from source.api.encaje.recalc_task import TareaRecalcEncajes
from source.api.encaje.repository import RepositorioEncaje
from source.api.encaje.scoring_service import ServicioPuntuacion


async def main() -> None:
    config = cargar_configuracion()
    migrar_cache(config.cache.ruta_bd, config.cache.busy_timeout_ms)

    repositorio = RepositorioEncaje(
        config.cache.ruta_bd, config.cache.busy_timeout_ms
    )
    cliente_ollama = ClienteOllama(config)
    cliente_perfil = ClientePerfil("http://localhost:8000")
    tarea = TareaRecalcEncajes(
        config,
        AdaptadorLecturaOfertas("data/job_emcan.db"),
        cliente_perfil,
        ServicioPuntuacion(config, cliente_ollama),
        repositorio,
    )

    # Sondeo periódico del perfil activo (60 s por defecto).
    await tarea.iniciar()

    # Petición manual: recalcula la versión activa e ignora su caché.
    resultado = await tarea.lanzar(forzar=True)
    if resultado.sin_perfil:
        print("No hay perfil activo; no se encola ningún recálculo.")
    else:
        print("Tarea en curso o nueva:", resultado.id_tarea)
        print("En curso:", resultado.en_curso)
        print("Versión del perfil:", resultado.version_perfil)

    # Mientras corre, se puede consultar el identificador de la tarea.
    print("Identificador en curso:", tarea.id_tarea_en_curso)

    # En el apagado se detiene antes de cerrar las conexiones (ALT-010).
    await tarea.detener()
    cliente_perfil.cerrar()
    cliente_ollama.cerrar()


asyncio.run(main())
```

### Ejemplo: ejecutar un sondeo y consultar el control de versión

```python
import asyncio

# Con una instancia nueva, construida como en el ejemplo anterior y sin
# `iniciar()`, `ejecutar_ciclo` hace un único sondeo en línea.
id_tarea = asyncio.run(tarea.ejecutar_ciclo())
if id_tarea is None:
    print("El perfil no ha cambiado o no hay perfil activo")
else:
    estado = repositorio.consultar_tarea(id_tarea)
    print(estado.id, estado.tipo, estado.estado)
    print(estado.total, estado.procesadas, estado.exitos, estado.fallos)
    control = repositorio.leer_control_perfil()
    # Solo avanza si el recálculo terminó sin fallos (DEC-015).
    print(control.ultima_version_perfil, control.recalc_pendiente)
```

## Componente: `encaje-api` (`source/api/encaje/routes.py`)

Endpoints bajo el prefijo `/encaje`. Las rutas estáticas (`GET /encaje/pendientes`, `POST /encaje/recalcular` y `GET /encaje/tareas/{id}`) se registran **antes** que la genérica `GET`/`POST /encaje/{comunidad}/{codigo}`, de modo que `GET /encaje/tareas/abc` nunca se interpreta como la comunidad `tareas` (DEC-013). El router se registra siempre y su dependencia `requiere_encaje_disponible` responde `503` con el modelo común cuando la feature no está disponible (DEC-008).

- `GET /encaje/pendientes` devuelve `perfil_activo` y las ofertas **con texto** pendientes, con su `estado` (`sin_embedding`, `sin_encaje` o `ambos`) y `tiene_texto`. Las ofertas purgadas o en `sin_ficha` no se listan; sin perfil activo solo se listan las pendientes de embedding (REQ-014, ALT-001).
- `POST /encaje/recalcular` acepta un cuerpo opcional `{"forzar": boolean}` y devuelve `202` con el `id` de la tarea nueva o en curso (ALT-008). Sin perfil activo devuelve `200` con `id: null` y no encola nada (ALT-001).
- `GET /encaje/tareas/{id}` devuelve el `EstadoTarea` de una tarea registrada o `404` si no existe (REQ-013).
- `GET /encaje/{comunidad}/{codigo}` **solo lee la caché**: devuelve el `Encaje` de la versión activa o el de `?version_perfil=N` (entero ≥ 1), el histórico de una oferta purgada con entrada evaluable y, si no hay entrada, `404` con `ENCAJE_NO_ENCONTRADO` (REQ-005, ALT-018). Un `version_perfil` no entero o menor que 1 devuelve `400` con el modelo común, no el `422` por defecto de FastAPI.
- `POST /encaje/{comunidad}/{codigo}` calcula o devuelve el encaje cacheado: `200` con el `Encaje`; histórico tras purga sin invocar Ollama (ALT-018); `200` con `perfil_activo: 0`, `puntuacion: null` y un motivo informativo sin perfil activo (ALT-001); `200` con `evaluable: false` si la oferta no es evaluable (ALT-002); `404` si la oferta no existe; `503` `OLLAMA_NO_DISPONIBLE` si el servicio no responde o falta el modelo; `503` `MOTOR_OCUPADO` con `detalles.reintentar_en_segundos` y sin `id` si el semáforo está ocupado (ALT-015); y `500` `RESPUESTA_MODELO_INVALIDA` si la puntuación sigue inválida tras el reintento.

Todos los errores usan `{codigo, mensaje, detalles}` y `motivo` nunca es nulo en una respuesta `200`. No hay autenticación.

### Ejemplo: listar pendientes, lanzar el recálculo y consultar la tarea

```python
from fastapi.testclient import TestClient

from source.api.main import app

with TestClient(app) as cliente:
    pendientes = cliente.get("/encaje/pendientes")
    print(pendientes.status_code, pendientes.json()["perfil_activo"])
    for pendiente in pendientes.json()["pendientes"]:
        print(pendiente["codigo"], pendiente["estado"], pendiente["tiene_texto"])

    # Cuerpo opcional: {"forzar": true} ignora la caché de la versión activa.
    recalc = cliente.post("/encaje/recalcular", json={"forzar": True})
    print(recalc.status_code, recalc.json()["id"])  # 202 tarea-...

    tarea = cliente.get(f"/encaje/tareas/{recalc.json()['id']}")
    print(tarea.json()["estado"], tarea.json()["procesadas"])
```

### Ejemplo: consultar y calcular el encaje de una oferta

```python
from fastapi.testclient import TestClient

from source.api.main import app

with TestClient(app) as cliente:
    consulta = cliente.get("/encaje/Cantabria/062026003633")
    if consulta.status_code == 404:
        print("Sin caché; debe calcularse primero")
    else:
        print(consulta.json()["puntuacion"], consulta.json()["motivo"])

    # La versión histórica se consulta con el parámetro de consulta.
    historico = cliente.get(
        "/encaje/Cantabria/062026003633", params={"version_perfil": 2}
    )
    print(historico.status_code, historico.json().get("version_perfil"))

    calculo = cliente.post("/encaje/Cantabria/062026003633")
    print(calculo.json()["evaluable"], calculo.json()["puntuacion"])
```

### Ejemplo: tratar los errores con el modelo común

```python
respuesta = cliente.get(
    "/encaje/Cantabria/062026003633", params={"version_perfil": "abc"}
)
print(respuesta.status_code, respuesta.json()["codigo"])  # 400 PARAMETRO_INVALIDO

ocupado = cliente.post("/encaje/Cantabria/062026003633")
if ocupado.status_code == 503 and ocupado.json()["codigo"] == "MOTOR_OCUPADO":
    print(ocupado.json()["detalles"]["reintentar_en_segundos"])
```

## Componente: `api-service` (`source/api/main.py`)

El encaje se integra como Parte 7 del `lifespan`. Al arrancar carga
`config/encaje.yaml`, abre y migra la caché propia con `migrar_cache`,
reconcilia las tareas huérfanas y arranca `TareaEmbeddings` y
`TareaRecalcEncajes`; deja en `app_state` `config_encaje`, `repositorio_encaje`,
`adaptador_lectura_encaje`, `servicio_embeddings`, `servicio_puntuacion`,
`cliente_ollama`, `cliente_perfil`, `tarea_embeddings`, `tarea_recalc` y
`encaje_disponible`. Si la configuración, la apertura o la migración fallan, se
registra el error y se deja `encaje_disponible = False`: la aplicación sigue
arrancando con el resto de features y solo `/encaje` responde `503` con el
modelo de error común (DEC-008, ALT-012).

`encaje_router` se registra siempre. Su dependencia de router
`requiere_encaje_disponible` responde `503` con el código
`SERVICIO_NO_DISPONIBLE` cuando la marca de disponibilidad es falsa y cubre
cualquier ruta que se añada al router, también las de TASK-018. En el apagado,
las dos tareas del encaje se detienen con `await detener()` y los clientes HTTP
se cierran **antes** de cerrar las conexiones SQLite de persistencia, del
histórico y de la caché propia, y antes de cancelar el resto de tareas y el
planificador (ALT-010).

### Ejemplo: consultar la disponibilidad del encaje

```python
from fastapi.testclient import TestClient

from source.api.main import app

with TestClient(app) as cliente:
    print(cliente.get("/health").json())  # {"status": "healthy"}

    respuesta = cliente.get("/encaje")
    if respuesta.status_code == 503:
        # La dependencia de router corta con el modelo de error común.
        print(respuesta.json())
    else:
        print("Encaje disponible")
```

### Ejemplo: detener las tareas del encaje antes de cerrar conexiones

```python
from source.api.main import app_state

# Dentro del `lifespan`, en el apagado:
tarea_recalc = app_state.get("tarea_recalc")
if tarea_recalc is not None:
    await tarea_recalc.detener()

tarea_embeddings = app_state.get("tarea_embeddings")
if tarea_embeddings is not None:
    await tarea_embeddings.detener()

# Después se cierran las conexiones de persistencia, del histórico y de la
# caché propia, y se cancelan el resto de tareas y el planificador (ALT-010).
```

## Componente: `verificacion-integracion-encaje` (`tests/integration/test_encaje_integration.py`)

Verificación de extremo a extremo del encaje con la aplicación real montada con
`TestClient` y su `lifespan`. El test crea en `tmp_path` la configuración de las
siete features, un SQLite de ofertas con el esquema real de `api-persistencia`
(migrado con su propio migrador) y la caché propia, y sustituye solo los dos
extremos de red por dobles:

- un **Ollama simulado** con un `httpx.MockTransport` que responde
  `/api/tags` con el digest del modelo, `/api/embed` con un vector de 768
  dimensiones por texto y `/api/generate` con el JSON de puntuación; permite
  simular el servicio caído, el modelo ausente, el retardo de inferencia y una
  cola de respuestas;
- un `GET /perfil/activo` simulado con la misma técnica, con versión y retardo
  configurables.

El cliente de Ollama y el del perfil son las clases reales con ese transporte
inyectado, de modo que se ejercitan su semáforo, sus timeouts y su parsing. Las
dos tareas de fondo no ejecutan ciclos periódicos: cada prueba lanza el ciclo
real a demanda con `client.portal.call`, dentro del bucle de eventos de la
aplicación, y así el resultado es determinista. Como todo el entorno vive en
`tmp_path` y el directorio de trabajo se cambia a él, no hay red real ni
escrituras en `data/`.

Cubre el ciclo completo y los escenarios de degradación: arranque desde cero,
embeddings, puntuación y caché, cambio de perfil con recálculo, pendientes,
reinicio a mitad de tarea, caché corrupta o en versión futura, ausencia del
fichero de ofertas, Ollama caído, modelo ausente, dos instancias sobre la misma
caché, concurrencia con la ingesta y la purga, los límites de tiempo de
NFR-001/NFR-002/NFR-003, el texto largo, la inyección de instrucciones, los
`POST` simultáneos, la privacidad de los logs, el histórico tras la purga y la
integridad del fichero de ofertas.

### Ejemplo: ejecutar la verificación de integración

```python
# Toda la batería de integración del encaje, con su informe detallado:
#   python -m pytest tests/integration/test_encaje_integration.py -v
#
# Un único escenario, por nombre:
#   python -m pytest tests/integration/test_encaje_integration.py \
#       -k "purga" -v
```

### Ejemplo: simular Ollama y el perfil activo en una prueba

```python
import json

import httpx

def atender(peticion: httpx.Request) -> httpx.Response:
    """Responde a las tres rutas de inferencia y al perfil activo."""
    if peticion.url.host == "ollama.prueba":
        if peticion.url.path == "/api/tags":
            respuesta = {
                "models": [
                    {
                        "name": "nomic-embed-text",
                        "model": "nomic-embed-text",
                        "digest": "sha256:digest-del-modelo",
                    }
                ]
            }
            return httpx.Response(200, json=respuesta)
        if peticion.url.path == "/api/embed":
            textos = json.loads(peticion.content)["input"]
            return httpx.Response(
                200,
                json={
                    "embeddings": [[0.01] * 768 for _ in textos],
                },
            )
        return httpx.Response(
            200,
            json={
                "response": json.dumps(
                    {"puntuacion": 7, "motivo": "Coincide con el sector."},
                    ensure_ascii=False,
                )
            },
        )
    return httpx.Response(
        200,
        json={
            "version_activa": 3,
            "perfil": {
                "sectores": ["Logística"],
                "municipios": ["Torrelavega"],
                "provincias": ["Cantabria"],
                "contrato": ["Indefinido"],
                "jornada": ["Completa"],
                "palabras_clave": ["carretilla"],
                "criterios": "Busco un puesto estable cerca de casa.",
            },
        },
    )

# El transporte se inyecta en el cliente real, sin red ni servidor local.
transporte = httpx.MockTransport(atender)
```




