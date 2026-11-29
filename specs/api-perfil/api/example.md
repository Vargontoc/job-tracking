# Ejemplos de uso: db-connection-perfil

## Componente: `db-connection-perfil` (`source/api/perfil/connection.py`)

Conexión SQLite por operación del fichero propio del perfil (`data/job_emcan_perfil.db`). Expone `abrir_conexion(ruta, busy_timeout_ms)` para obtener una conexión configurada con WAL, `busy_timeout` y `foreign_keys`, el contexto `conexion_lectura(ruta, busy_timeout_ms)` para consultas y el contexto `transaccion_escritura(ruta, busy_timeout_ms)`, que inicia una transacción `BEGIN IMMEDIATE`, confirma con `COMMIT` y deshace con `ROLLBACK`. Cada operación abre su propia conexión y la cierra al terminar, sin conexiones persistentes compartidas entre hilos. Los errores de SQLite se traducen a `ErrorAlmacenamiento`; un `SQLITE_BUSY` tras agotar la espera también. Nunca abre conexión sobre el SQLite de `api-persistencia` ni conexión de red.

## Ejemplo: escribir una versión y activarla en una sola transacción

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import transaccion_escritura

# Configuración del perfil: ruta del SQLite propio y busy_timeout (TASK-002).
config = cargar_configuracion()

# Una escritura del repositorio: insertar la versión y actualizar el puntero.
with transaccion_escritura(config.ruta_bd, config.busy_timeout_ms) as conexion:
    cursor = conexion.execute(
        "INSERT INTO perfil_version (contenido, creado_en) VALUES (?, ?);",
        (
            '{"sectores": ["Técnico"], "criterios": "Preferencia por remoto"}',
            "2026-11-28T10:00:00Z",
        ),
    )
    version = cursor.lastrowid
    conexion.execute(
        "INSERT INTO perfil_activo (id, version) VALUES (1, ?) "
        "ON CONFLICT (id) DO UPDATE SET version = excluded.version;",
        (version,),
    )

print(f"Versión activa: {version}")
```

## Ejemplo: leer el perfil activo con una conexión de solo operación

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import conexion_lectura

config = cargar_configuracion()

with conexion_lectura(config.ruta_bd, config.busy_timeout_ms) as conexion:
    # row_factory = sqlite3.Row permite acceder por nombre de columna.
    fila = conexion.execute(
        "SELECT pv.version, pv.contenido "
        "FROM perfil_activo pa "
        "JOIN perfil_version pv ON pv.version = pa.version "
        "WHERE pa.id = 1;"
    ).fetchone()

if fila is None:
    print("No hay perfil activo")
else:
    print(f"Versión activa: {fila['version']}")
    print(f"Contenido: {fila['contenido']}")
```

## Ejemplo: deshacer la escritura ante un fallo de almacenamiento

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import ErrorAlmacenamiento, transaccion_escritura

config = cargar_configuracion()

try:
    with transaccion_escritura(config.ruta_bd, config.busy_timeout_ms) as conexion:
        conexion.execute(
            "INSERT INTO perfil_version (contenido, creado_en) VALUES (?, ?);",
            ('{"sectores": ["Técnico"]}', "2026-11-28T10:00:00Z"),
        )
        conexion.execute("INSERT INTO tabla_inexistente VALUES (1);")
except ErrorAlmacenamiento as error:
    # La transacción se ha deshecho y la conexión se ha cerrado: no queda
    # ninguna versión parcial ni cambia la versión activa (ALT-010).
    print(f"Fallo de almacenamiento controlado: {error}")
```

## Ejemplo: comprobar WAL, `busy_timeout` y `foreign_keys` con una conexión directa

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import abrir_conexion

config = cargar_configuracion()

conexion = abrir_conexion(config.ruta_bd, config.busy_timeout_ms)
try:
    modo = conexion.execute("PRAGMA journal_mode;").fetchone()[0]
    espera = conexion.execute("PRAGMA busy_timeout;").fetchone()[0]
    claves = conexion.execute("PRAGMA foreign_keys;").fetchone()[0]
    print(f"journal_mode={modo}, busy_timeout={espera}, foreign_keys={claves}")
finally:
    conexion.close()
```

# Ejemplos de uso: schema-migrator-perfil

## Componente: `schema-migrator-perfil` (`source/api/perfil/migrations.py`)

Migrador del esquema propio del fichero SQLite del perfil. Crea y mantiene su propia tabla de versión `schema_version_perfil` (`version INTEGER PRIMARY KEY`, `applied_at TEXT NOT NULL`), sin crear ni consultar la tabla `schema_version` de `api-persistencia`. Expone `MIGRACIONES` (lista ordenada, el índice más uno es el número de versión), `migrar(conexion) -> int`, que aplica las migraciones pendientes en su propia transacción y devuelve la versión final, `obtener_version_actual(conexion) -> int` y `ErrorMigracion`. La migración 001 crea `perfil_version` (`version INTEGER PRIMARY KEY AUTOINCREMENT`, `contenido`, `creado_en`) y `perfil_activo` (`id` forzado a `1` con `CHECK`, `version` con clave foránea a `perfil_version`). Una versión de esquema futura, un fichero que no es SQLite o una conexión no utilizable producen `ErrorMigracion` sin sobrescribir el fichero; un fichero ya migrado no reejecuta nada.

## Ejemplo: migrar el fichero propio del perfil al arrancar

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import ErrorAlmacenamiento, abrir_conexion
from source.api.perfil.migrations import ErrorMigracion, migrar

config = cargar_configuracion()

try:
    conexion = abrir_conexion(config.ruta_bd, config.busy_timeout_ms)
except ErrorAlmacenamiento as error:
    # Sin fichero propio no hay perfil: se marca no disponible (DEC-008).
    print(f"Perfil no disponible: {error}")
else:
    try:
        version = migrar(conexion)
        print(f"Esquema del perfil en la versión {version}")
    except ErrorMigracion as error:
        # Fichero corrupto o en versión futura: el perfil queda no disponible
        # y los endpoints de /perfil responderán 503 (ALT-011).
        print(f"Perfil no disponible: {error}")
    finally:
        conexion.close()
```

## Ejemplo: consultar la versión del esquema sin aplicar migraciones

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import abrir_conexion
from source.api.perfil.migrations import obtener_version_actual

config = cargar_configuracion()

conexion = abrir_conexion(config.ruta_bd, config.busy_timeout_ms)
try:
    # 0 si el fichero es nuevo; len(MIGRACIONES) si ya está migrado.
    print(f"Versión del esquema del perfil: {obtener_version_actual(conexion)}")
finally:
    conexion.close()
```

# Ejemplos de uso: perfil-models

## Componente: `perfil-models` (`source/api/perfil/models.py`)

Modelos y DTOs del perfil con dataclasses, sin ORM ni Pydantic. `ContenidoPerfil` reúne las seis listas de texto (`sectores`, `municipios`, `provincias`, `contrato`, `jornada`, `palabras_clave`) y el texto libre `criterios`; `PerfilVersion` (`version`, `creado_en`, `perfil`) y `EntradaHistorial` (`version`, `creado_en`, `activa`) describen una versión y su fila del historial; `RespuestaActivo`, `RespuestaVersiones` y `RespuestaGuardado` arman las respuestas de las operaciones; `RespuestaValidacion` (`valido`, `errores`) y `ErrorValidacionCampo` (`campo`, `mensaje`) son el resultado de la validación previa; y `ErrorComun` (`codigo`, `mensaje`, `detalles`) es el modelo de error común de los endpoints. `contenido_a_json(contenido)` serializa con `ensure_ascii=False` para conservar tildes y eñes, y `contenido_desde_json(texto)` lee una versión tratando las claves ausentes como lista vacía o cadena vacía. Los códigos de error (`VALIDACION_ERROR`, `PARAMETRO_INVALIDO`, `PERFIL_NO_ENCONTRADO`, `CONFLICTO_VERSION`, `ERROR_ALMACENAMIENTO`, `SERVICIO_NO_DISPONIBLE`) se declaran como constantes.

## Ejemplo: serializar el contenido de un perfil sin escapar tildes

```python
from source.api.perfil.models import ContenidoPerfil, contenido_a_json

perfil = ContenidoPerfil(
    sectores=["Técnico", "Administración"],
    municipios=["Santander"],
    provincias=["Cantabria"],
    palabras_clave=["Python", "remoto"],
    criterios="Preferencia por teletrabajo",
)

texto = contenido_a_json(perfil)
# {"sectores": ["Técnico", "Administración"], ..., "criterios": "Preferencia por teletrabajo"}
# "Técnico" y "teletrabajo" aparecen con sus tildes, sin secuencias \uXXXX.
print(texto)
```

## Ejemplo: leer una versión guardada con claves ausentes

```python
from source.api.perfil.models import contenido_desde_json

# Contenido de una versión antigua a la que le faltan campos posteriores.
texto = '{"sectores": ["Técnico"], "municipios": ["Santander"]}'

perfil = contenido_desde_json(texto)

# Las claves ausentes se leen como lista vacía y `criterios` como cadena vacía.
print(perfil.provincias)  # []
print(perfil.criterios)   # ""
```

## Ejemplo: armar la respuesta del perfil activo y el modelo de error común

```python
from dataclasses import asdict

from source.api.perfil.models import (
    PERFIL_NO_ENCONTRADO,
    ContenidoPerfil,
    ErrorComun,
    RespuestaActivo,
)

activo = RespuestaActivo(
    version_activa=5,
    perfil=ContenidoPerfil(sectores=["Técnico"], criterios="Teletrabajo"),
)
print(asdict(activo))
# {"version_activa": 5, "perfil": {"sectores": ["Técnico"], ..., "criterios": "Teletrabajo"}}

# Sin perfil guardado: 200 con version_activa 0 y perfil nulo.
sin_perfil = RespuestaActivo()
print(asdict(sin_perfil))  # {"version_activa": 0, "perfil": null}

error = ErrorComun(
    codigo=PERFIL_NO_ENCONTRADO,
    mensaje="La versión solicitada no existe.",
)
print(asdict(error))
# {"codigo": "PERFIL_NO_ENCONTRADO", "mensaje": "...", "detalles": null}
```

## Ejemplo: respuesta de la validación previa de un borrador

```python
from dataclasses import asdict

from source.api.perfil.models import (
    ErrorValidacionCampo,
    RespuestaValidacion,
)

# POST /perfil/validar responde siempre 200 con este esquema, no con ErrorComun.
resultado = RespuestaValidacion(
    valido=False,
    errores=[
        ErrorValidacionCampo(
            campo="criterios",
            mensaje="El campo supera la longitud máxima permitida.",
        ),
    ],
)

print(asdict(resultado))
# {"valido": false, "errores": [{"campo": "criterios", "mensaje": "..."}]}
```

# Ejemplos de uso: perfil-normalizer

## Componente: `perfil-normalizer` (`source/api/perfil/normalizer.py`)

Normalizador de las seis listas de texto del perfil. `normalizar_contenido(contenido)` devuelve un `ContenidoPerfil` nuevo con cada lista recortada (se descartan las entradas vacías o de solo espacios) y deduplicada sin distinguir mayúsculas ni tildes, conservando la primera forma escrita de cada grupo; `criterios` no se toca. `clave_normalizada(texto)` genera la clave de comparación usada para deduplicar: `NFD` → eliminación de los caracteres de categoría `Mn` → `casefold`. No aplica límites de longitud ni de número de elementos: eso corresponde al validador. La operación es idempotente y no altera los caracteres Unicode válidos, las tildes ni las eñes.

## Ejemplo: normalizar las listas de un borrador antes de validarlo

```python
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.normalizer import normalizar_contenido

borrador = ContenidoPerfil(
    sectores=["Técnico", "tecnico", "  "],
    municipios=["  Santander  "],
    palabras_clave=["Pymes", "PYMES"],
    criterios="Preferencia por teletrabajo",
)

normalizado = normalizar_contenido(borrador)

print(normalizado.sectores)        # ['Técnico']
print(normalizado.municipios)      # ['Santander']
print(normalizado.palabras_clave)  # ['Pymes']
print(normalizado.criterios)       # Preferencia por teletrabajo
```

## Ejemplo: comparar dos entradas sin distinguir mayúsculas ni tildes

```python
from source.api.perfil.normalizer import clave_normalizada

print(clave_normalizada("Técnico"))  # tecnico
print(clave_normalizada("Málaga"))   # malaga
print(clave_normalizada("Año") == clave_normalizada("ano"))  # True
```

# Ejemplos de uso: perfil-validator

## Componente: `perfil-validator` (`source/api/perfil/validator.py`)

Validador del contenido del perfil. `validar(contenido_normalizado, limites)` devuelve un `ResultadoValidacion` con `valido` y la lista de `ErrorValidacionCampo` (`campo` y `mensaje`), acumulando todos los errores (ALT-004): contenido mínimo (REQ-017, SUP-F), longitud máxima de cada entrada, número máximo de elementos por lista, longitud máxima de `criterios` y caracteres de control no permitidos (REQ-019). Los límites se toman de `ConfigPerfil`, nunca de constantes del código (NFR-005). `comprobar_tamano_payload(tamano_bytes, limite)` devuelve `True` si el cuerpo en bruto cabe en el límite, para que los endpoints lo apliquen antes de parsear y procesar campos (REQ-027, ALT-003). `sin_cambios(contenido_normalizado, contenido_activo)` compara cada lista y `criterios` con la clave del normalizador, de modo que las diferencias que solo afectan a mayúsculas o tildes no cuentan como cambios (REQ-015, SUP-H, DEC-007); solo informa, y es el endpoint de guardado quien lo traduce a 409 (ALT-005).

## Ejemplo: validar un borrador normalizado y leer sus errores

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.normalizer import normalizar_contenido
from source.api.perfil.validator import validar

limites = cargar_configuracion()

borrador = ContenidoPerfil(
    sectores=["Técnico", "tecnico"],
    criterios="Preferencia por teletrabajo",
)

resultado = validar(normalizar_contenido(borrador), limites)
print(resultado.valido)   # True
print(resultado.errores)  # []

# Con `criterios` por encima del límite, el error identifica el campo.
invalido = ContenidoPerfil(criterios="x" * 6000)
resultado = validar(invalido, limites)
print(resultado.valido)  # False
for error in resultado.errores:
    print(error.campo, error.mensaje)  # criterios Supera la longitud máxima...
```

## Ejemplo: rechazar un payload demasiado grande antes de parsearlo

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.validator import comprobar_tamano_payload

limites = cargar_configuracion()
cuerpo = b"{...}"  # cuerpo en bruto de la petición

if not comprobar_tamano_payload(
    len(cuerpo), limites.tamano_maximo_payload_bytes
):
    # ALT-003: se rechaza sin normalizar, validar ni persistir ningún campo.
    print("El payload supera el límite configurado.")
```

## Ejemplo: detectar que el borrador no cambia respecto a la versión activa

```python
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.normalizer import normalizar_contenido
from source.api.perfil.validator import sin_cambios

activo = ContenidoPerfil(sectores=["Técnico"], criterios="Remoto")
borrador = ContenidoPerfil(sectores=["TECNICO"], criterios="remoto")

if sin_cambios(normalizar_contenido(borrador), activo):
    # El endpoint de guardado responde 409 con el motivo (ALT-005).
    print("El perfil activo ya contiene esos valores.")
```

# Ejemplos de uso: perfil-repository

## Componente: `perfil-repository` (`source/api/perfil/repository.py`)

Repositorio de versiones del perfil sobre su fichero SQLite propio. `RepositorioPerfil(ruta_bd, busy_timeout_ms)` abre y cierra una conexión por operación a través de `connection.py` (DEC-009) y ofrece `leer_activo()`, que devuelve la versión activa con su contenido o `None` si no hay perfil; `listar_historial()`, con una entrada por versión (`version`, `creado_en`, `activa`) en orden ascendente y sin contenido; `leer_version(version)`, con el contenido completo de una versión; `guardar(version_base, contenido)`, que en una sola transacción `BEGIN IMMEDIATE` comprueba `version_base`, inserta la versión `n+1` (el número lo asigna SQLite con `AUTOINCREMENT`) y actualiza o inserta el puntero `id = 1` de `perfil_activo`; y `rollback(version_base, version_objetivo)`, que copia el contenido de la versión objetivo a una `n+1` y la activa sin tocar la original. No existe ninguna operación de actualización ni de borrado de versiones. Los errores se distinguen con las excepciones `ConflictoVersion` (base obsoleta, primer guardado con base distinta de `0` o rollback a la versión activa), `VersionInexistente`, `PerfilInexistente` y `ErrorAlmacenamiento` (también para el `SQLITE_BUSY` que agota el `busy_timeout`).

## Ejemplo: guardar el primer perfil y leer el activo

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import RepositorioPerfil

config = cargar_configuracion()
repositorio = RepositorioPerfil(config.ruta_bd, config.busy_timeout_ms)

# Sin perfil guardado, el primer guardado se hace con version_base 0 (ALT-009).
version = repositorio.guardar(
    0,
    ContenidoPerfil(sectores=["Técnico"], criterios="Preferencia por remoto"),
)
print(version.version)  # 1

activo = repositorio.leer_activo()
print(activo.version)              # 1
print(activo.perfil.sectores)      # ['Técnico']
print(activo.perfil.criterios)     # Preferencia por remoto
```

## Ejemplo: consultar el historial y una versión concreta

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.repository import RepositorioPerfil

config = cargar_configuracion()
repositorio = RepositorioPerfil(config.ruta_bd, config.busy_timeout_ms)

# Una entrada por versión, en orden ascendente, sin el contenido (REQ-009).
for entrada in repositorio.listar_historial():
    print(entrada.version, entrada.creado_en, entrada.activa)

# El contenido completo de una versión concreta se pide aparte (REQ-010).
version = repositorio.leer_version(1)
print(version.perfil.municipios)
```

## Ejemplo: hacer rollback a una versión anterior

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.repository import RepositorioPerfil

config = cargar_configuracion()
repositorio = RepositorioPerfil(config.ruta_bd, config.busy_timeout_ms)

activo = repositorio.leer_activo()

# Copia el contenido de la versión 1 a una versión nueva y la activa; la
# versión 1 sigue intacta en el historial (REQ-012, SUP-C).
nueva = repositorio.rollback(activo.version, 1)
print(nueva.version, nueva.perfil.criterios)
```

## Ejemplo: distinguir conflicto, versión inexistente y error de almacenamiento

```python
from source.api.perfil.config import cargar_configuracion
from source.api.perfil.connection import ErrorAlmacenamiento
from source.api.perfil.models import ContenidoPerfil
from source.api.perfil.repository import (
    ConflictoVersion,
    PerfilInexistente,
    RepositorioPerfil,
    VersionInexistente,
)

config = cargar_configuracion()
repositorio = RepositorioPerfil(config.ruta_bd, config.busy_timeout_ms)

try:
    # La versión base no es la activa: no se crea ninguna versión (ALT-006).
    repositorio.guardar(99, ContenidoPerfil(sectores=["Técnico"]))
except ConflictoVersion as error:
    print(f"Conflicto: {error}")
    print(error.version_base, error.version_activa)
except ErrorAlmacenamiento as error:
    # La transacción se ha deshecho: no queda ninguna versión parcial.
    print(f"Fallo de almacenamiento: {error}")

activo = repositorio.leer_activo()  # None si todavía no hay perfil
version_base = activo.version if activo else 0

try:
    # El contenido de la versión 42 no existe: no se crea ninguna versión.
    repositorio.rollback(version_base, 42)
except VersionInexistente as error:
    print(f"Versión inexistente: {error.version}")
except PerfilInexistente as error:
    print(f"Sin perfil: {error}")
```

# Ejemplos de uso: perfil-api

## Componente: `perfil-api` (`source/api/perfil/routes.py`)

Endpoints del perfil bajo el prefijo `/perfil`. Los de consulta son `GET /perfil/activo`, que devuelve `version_activa` y el `perfil` activo (o `perfil: null` y `version_activa: 0` si no hay perfil guardado), `GET /perfil/versiones`, que devuelve `version_activa` y una entrada por versión (`version`, `creado_en`, `activa`) en orden ascendente y sin contenido, y `GET /perfil/versiones/{version}`, que devuelve `version`, `creado_en` y el contenido completo. El endpoint de validación previa es `POST /perfil/validar`: recibe el mismo objeto `perfil` que el guardado, sin `version_base`, comprueba el tamaño del cuerpo antes de parsearlo, normaliza y valida el borrador y responde **siempre `200`** con su propio esquema `{valido, errores}` (cada error con `campo` y `mensaje`), sin usar el modelo de error común y sin crear ni activar ninguna versión (DEC-011); el `400` con el modelo común se reserva a los errores de transporte (JSON mal formado, tipos incorrectos, payload por encima del límite) y el `503` a que el perfil no esté disponible. El de escritura es `POST /perfil/versiones`: lee el cuerpo en bruto y comprueba su tamaño antes de parsearlo, exige `version_base` entero (`0` en el primer guardado), normaliza y valida el borrador, rechaza el contenido idéntico al activo y delega en `RepositorioPerfil.guardar` la creación y activación de la versión, respondiendo `201` con `version_activa` y el contenido guardado. `POST /perfil/rollback` recibe solo `version_base` y `version_objetivo` con el mismo parseo manual, delega en `RepositorioPerfil.rollback` la copia del contenido de la versión objetivo a una versión nueva y su activación, y responde `201` con `version_activa` y el contenido copiado, dejando intacta la versión original; devuelve `404` si el objetivo no existe, `409` si ya es la activa o si `version_base` está obsoleto, `500` si falla el almacenamiento y `503` si el perfil no está disponible. El repositorio se resuelve desde `app_state` (`repositorio_perfil`, `perfil_disponible`) y la configuración (`config_perfil`) en la propia llamada: si falta o el perfil no está disponible, responden `503`. El parámetro `version` se declara como cadena y se parsea a mano: si no es un entero o es menor que 1, responden `400` (no el `422` de FastAPI) y, si es válido pero no existe, `404`. Las respuestas de error usan el modelo común `{codigo, mensaje, detalles}` con las constantes de `models.py` (`PARAMETRO_INVALIDO` para el cuerpo o el parámetro inválido, `VALIDACION_ERROR` para el borrador que incumple una regla con la lista de `{campo, mensaje}` en `detalles`, `CONFLICTO_VERSION` para el `version_base` obsoleto o el contenido sin cambios, `PERFIL_NO_ENCONTRADO`, `ERROR_ALMACENAMIENTO` y `SERVICIO_NO_DISPONIBLE`), no el `detail` de `HTTPException`. Ningún endpoint exige autenticación.

## Ejemplo: consultar el perfil activo y el historial

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# 200 con la versión activa y su contenido; sin perfil, perfil: null y versión 0.
activo = cliente.get("/perfil/activo").json()
print(activo["version_activa"], activo["perfil"])

# 200 con una entrada por versión, en orden ascendente y sin el contenido.
historial = cliente.get("/perfil/versiones").json()
for entrada in historial["versiones"]:
    print(entrada["version"], entrada["creado_en"], entrada["activa"])
```

## Ejemplo: leer una versión concreta y distinguir 400, 404 y 503

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# 200 con el número, la marca temporal y el contenido completo de la versión.
respuesta = cliente.get("/perfil/versiones/1")
if respuesta.status_code == 200:
    version = respuesta.json()
    print(version["version"], version["perfil"]["sectores"])

# 400 si "version" no es un entero o es menor que 1 (modelo de error común).
invalida = cliente.get("/perfil/versiones/abc")
print(invalida.status_code, invalida.json())  # 400, codigo PARAMETRO_INVALIDO

# 404 si el número es válido pero no existe.
inexistente = cliente.get("/perfil/versiones/99")
print(inexistente.status_code, inexistente.json())  # 404, codigo PERFIL_NO_ENCONTRADO

# 503 si el perfil no está disponible (fallo de inicialización, DEC-008).
no_disponible = cliente.get("/perfil/activo")
print(no_disponible.status_code)  # 503, codigo SERVICIO_NO_DISPONIBLE
```

## Ejemplo: guardar una versión nueva del perfil

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# Primer guardado: no hay perfil, así que version_base es 0 (ALT-009).
respuesta = cliente.post(
    "/perfil/versiones",
    json={
        "version_base": 0,
        "perfil": {
            "sectores": ["Técnico", "tecnico"],
            "municipios": ["Santander"],
            "provincias": ["Cantabria"],
            "contrato": ["Indefinido"],
            "jornada": ["Completa"],
            "palabras_clave": ["Python"],
            "criterios": "Preferencia por teletrabajo",
        },
    },
)

print(respuesta.status_code)             # 201
print(respuesta.json()["version_activa"])  # 1
# Las listas se devuelven ya normalizadas: ["Técnico"] (REQ-018).
print(respuesta.json()["perfil"]["sectores"])
```

## Ejemplo: distinguir 400 y 409 al guardar (y el modelo común en 500 y 503)

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# 400: falta version_base o no es entero (ALT-007).
sin_base = cliente.post("/perfil/versiones", json={"perfil": {}})
print(sin_base.status_code)  # 400, codigo PARAMETRO_INVALIDO

# 400: el borrador incumple una regla; detalles lleva la lista de errores
# con el campo y el mensaje de cada uno (ALT-004).
vacio = cliente.post(
    "/perfil/versiones", json={"version_base": 0, "perfil": {}}
)
print(vacio.status_code)     # 400, codigo VALIDACION_ERROR
print(vacio.json()["detalles"])

# 409: version_base obsoleto o contenido idéntico al activo (ALT-006, ALT-005).
conflicto = cliente.post(
    "/perfil/versiones",
    json={"version_base": 99, "perfil": {"sectores": ["Técnico"]}},
)
print(conflicto.status_code)  # 409, codigo CONFLICTO_VERSION

# 500: un fallo de almacenamiento deshace la transacción y responde con el
# modelo común (ALT-010); un 503 indica que el perfil no está disponible
# (DEC-008). Ambos usan el mismo esquema {codigo, mensaje, detalles}.
print(conflicto.json()["mensaje"])
```

## Ejemplo: hacer rollback a una versión anterior

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# El cuerpo lleva solo version_base (la activa) y version_objetivo (a la que
# se quiere volver).
respuesta = cliente.post(
    "/perfil/rollback",
    json={"version_base": 5, "version_objetivo": 3},
)

print(respuesta.status_code)               # 201
print(respuesta.json()["version_activa"])  # 6
# El contenido es una copia de la versión 3; esa versión sigue intacta (SUP-C).
print(respuesta.json()["perfil"]["sectores"])

# 409 si el objetivo ya es la activa (ALT-008) o si version_base está
# obsoleto (ALT-006). No se crea ninguna versión.
activa = cliente.post(
    "/perfil/rollback",
    json={"version_base": 6, "version_objetivo": 6},
)
print(activa.status_code, activa.json()["codigo"])  # 409, CONFLICTO_VERSION

# 404 si el objetivo no existe (ALT-002).
inexistente = cliente.post(
    "/perfil/rollback",
    json={"version_base": 6, "version_objetivo": 99},
)
print(inexistente.status_code)  # 404, codigo PERFIL_NO_ENCONTRADO

# 400 si falta un campo, no es entero o el JSON está mal formado (DEC-004).
sin_objetivo = cliente.post("/perfil/rollback", json={"version_base": 6})
print(sin_objetivo.status_code)  # 400, codigo PARAMETRO_INVALIDO
```

## Ejemplo: validar un borrador sin crear ninguna versión

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from source.api.perfil.routes import router

app = FastAPI()
app.include_router(router)
cliente = TestClient(app)

# El cuerpo lleva solo el objeto `perfil`, igual que en el guardado pero sin
# `version_base`: la validación no guarda nada (REQ-013).
respuesta = cliente.post(
    "/perfil/validar",
    json={
        "perfil": {
            "sectores": ["Técnico", "tecnico"],
            "municipios": ["Santander"],
            "criterios": "Preferencia por teletrabajo",
        }
    },
)

print(respuesta.status_code)   # 200 siempre que el cuerpo esté bien formado
print(respuesta.json())        # {"valido": True, "errores": []}

# Un borrador que incumple una regla también responde 200, pero con
# `valido: false` y la lista de errores por campo (DEC-011, ALT-004).
# No se usa el modelo de error común {codigo, mensaje, detalles}.
invalido = cliente.post("/perfil/validar", json={"perfil": {}})
print(invalido.status_code)                 # 200
print(invalido.json()["valido"])            # False
for error in invalido.json()["errores"]:
    print(error["campo"], error["mensaje"])  # perfil El perfil no puede estar vacío...

# 400 solo para errores de transporte: JSON mal formado, tipos incorrectos
# (por ejemplo, una lista donde se espera texto) o payload por encima del
# límite configurado.
mal_formado = cliente.post(
    "/perfil/validar",
    content=b'{"perfil":',
    headers={"Content-Type": "application/json"},
)
print(mal_formado.status_code, mal_formado.json()["codigo"])  # 400 PARAMETRO_INVALIDO

# 503 si el perfil no está disponible por un fallo de inicialización (DEC-008).
```

# Ejemplos de uso: api-service

## Componente: `api-service` (`source/api/main.py`)

El `lifespan` de la aplicación integra el perfil después del bloque del listado: carga `config/perfil.yaml` con `cargar_configuracion()`, abre una conexión con `abrir_conexion(ruta_bd, busy_timeout_ms)`, aplica `migrar(conexion)` y la cierra, y crea un `RepositorioPerfil` con la misma ruta y el mismo `busy_timeout`. Deja en `app_state` las claves `config_perfil`, `repositorio_perfil` y `perfil_disponible`. El router de `source/api/perfil/routes.py` se registra siempre; si la configuración, la apertura o la migración fallan, el error se registra en el log, `perfil_disponible` queda en `False`, `repositorio_perfil` en `None` y la aplicación sigue arrancando con el resto de features (DEC-008, ALT-011). El perfil no abre recursos de vida larga ni arranca tareas nuevas, así que no altera el orden de apagado, y el arranque no crea ninguna versión por defecto (REQ-020).

## Ejemplo: resolver el repositorio del perfil en un endpoint

```python
from dataclasses import asdict

from fastapi.responses import JSONResponse

from source.api.main import app_state
from source.api.perfil.models import SERVICIO_NO_DISPONIBLE, ErrorComun


def resolver_repositorio_perfil():
    """Devuelve el repositorio del perfil o la respuesta 503 (DEC-008)."""
    if not app_state.get("perfil_disponible"):
        # Con el perfil no disponible, los endpoints de /perfil responden 503.
        error = ErrorComun(
            codigo=SERVICIO_NO_DISPONIBLE,
            mensaje="El perfil no está disponible.",
        )
        return JSONResponse(status_code=503, content=asdict(error))
    return app_state["repositorio_perfil"]
```

## Ejemplo: consultar el estado del perfil tras el arranque

```python
from source.api.main import app_state

config = app_state.get("config_perfil")
repositorio = app_state.get("repositorio_perfil")

if app_state.get("perfil_disponible"):
    print(f"Perfil disponible en {config.ruta_bd}")
    print(repositorio.listar_historial())
else:
    # El arranque registró el error: revisa el log antes de reintentar.
    print("Perfil no disponible: los endpoints de /perfil responden 503")
```

