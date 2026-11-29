# Tareas: api-encaje

Estado: aprobado
Revisión: 2
Basado en: requirements@3, design@3
Verificación: correcta

## Resumen

El trabajo se divide en veinticuatro tareas (TASK-001..TASK-024) que siguen la cadena de dependencias del diseño: primero la estructura del paquete y la configuración tipada, después las tres conexiones por operación (caché propia con WAL, lectura `mode=ro` de `data/job_emcan.db` y conexión de escritura acotada) y el migrador propio de la caché con su modo degradado, luego los modelos y DTOs y el repositorio de la caché, a continuación los adaptadores de lectura y de escritura del embedding, el cliente de Ollama, el `prompt-builder` v1, el `embedding-service` y el `scoring-service`, luego el cliente de perfil, las dos tareas de fondo y el registro de tareas, después el arranque y el apagado en el ciclo de vida de la aplicación y los cinco endpoints bajo `/encaje`, la verificación de integración, las dos tareas de contrato (`implementation-first`), el ajuste del test de contrato de Ollama, la verificación transversal y por último la actualización del mapa de arquitectura. Cada tarea de implementación incluye sus propias pruebas; solo la verificación de extremo a extremo se separa como tarea de integración.

Las tareas incorporan la **regla de purga e histórico de `design@3`** (DEC-003 en sus cuatro reglas y el nuevo escenario **ALT-018**): la invalidación por hash del texto solo se aplica mientras la oferta conserve `texto_libre` no vacío; una oferta purgada o en `sin_ficha` que conserva una entrada evaluable en caché se sirve como **histórico** con `200` desde `GET` y desde `POST`, sin borrarla, sin sobrescribirla con `evaluable: false` y sin invocar Ollama; y las ofertas sin texto no se listan en `GET /encaje/pendientes`.

Los componentes del encaje son detalle de implementación interno del módulo `API` y no reciben identificador propio en el mapa de arquitectura: todas las tareas llevan su línea `Módulo` con el identificador `APP`, aunque el código viva en `source/api/encaje/`. La actualización del mapa (TASK-024) se limita a la línea del módulo `API` y a los dos contratos nuevos.

`api-encaje` no modifica `api-buscador`, `api-persistencia`, `api-pdf-parser`, `api-historico`, `api-integridad`, `api-listado` ni `api-perfil`: la caché de encajes vive en un segundo fichero SQLite propio (`data/job_emcan_encaje.db`) con su propio migrador (`schema_version`), su propia conexión por operación y su propio `busy_timeout`, y la **única escritura permitida en `data/job_emcan.db` es un `UPDATE` acotado a las cinco columnas del embedding** (`embedding`, `embedding_model_name`, `embedding_model_version`, `embedding_dim` y `fecha_ultima_actualizacion`) filtrado por `(comunidad, codigo)`. El esquema y el migrador de `api-persistencia` no se tocan.

## Orden de implementación

1. TASK-001 Estructura del paquete y dependencias → TASK-002 Configuración del encaje.
2. TASK-003 Conexiones por operación → TASK-004 Migrador propio y modo degradado.
3. TASK-005 Modelos y DTOs → TASK-006 Repositorio de la caché.
4. TASK-007 Adaptador de lectura de ofertas → TASK-008 Adaptador de escritura acotada del embedding.
5. TASK-009 Cliente de Ollama → TASK-010 `prompt-builder` v1 → TASK-011 `embedding-service` → TASK-012 `scoring-service`.
6. TASK-013 Cliente de perfil.
7. TASK-014 Tarea de embeddings → TASK-015 Tarea de recálculo → TASK-016 Registro de tareas.
8. TASK-017 Arranque y apagado en la aplicación → TASK-018 Endpoints de encaje.
9. TASK-019 Verificación de integración.
10. TASK-020..TASK-021 Contratos (implementation-first).
11. TASK-022 Ajuste del test de contrato de Ollama → TASK-023 Verificación transversal → TASK-024 Actualización del mapa.

## Tareas

### [ ] TASK-001 Estructura del paquete del encaje y dependencias

- **Cubre:** REQ-001, REQ-004, SUP-013, DEC-001, DEC-013
- **Componente:** api-encaje | source/api/encaje
- **Módulo:** APP
- **Depende de:** -
- **Alcance:** Crear el subpaquete `source/api/encaje/` con su `__init__.py` y los módulos hosting de los componentes del diseño (`config.py`, `connection.py`, `migrations.py`, `models.py`, `repository.py`, `read_adapter.py`, `write_adapter.py`, `ollama_client.py`, `prompt_builder.py`, `embedding_service.py`, `scoring_service.py`, `perfil_client.py`, `embeddings_task.py`, `recalc_task.py`, `routes.py`), y declarar en `pyproject.toml` **solo** las dependencias que ya existen y que exige el diseño (`httpx` para el cliente de Ollama y para el cliente de perfil, `pyyaml` para la carga de `config/encaje.yaml`, `numpy` para la serialización `float32` del embedding), sin añadir ningún cliente de Ollama de terceros, sin motor de base de datos servidor, sin extensión vectorial ni motor de búsqueda de texto. El paquete no puede importar ni modificar `api-buscador`, `api-persistencia`, `api-pdf-parser`, `api-historico`, `api-integridad`, `api-listado` ni `api-perfil`.
- **Hecho cuando:** el subpaquete `source/api/encaje` se importa sin errores, `pyproject.toml` no contiene ninguna dependencia nueva ni ninguna con la cadena `ollama`, el runner de pruebas recorre `tests/` sin fallos de colección; y ninguna tarea de esta feature modifica ficheros de las features ya aprobadas.
- **Pruebas automáticas:**
  - La suite arranca sin errores de importación de `source.api.encaje` ni de las dependencias declaradas.
  - Una comprobación confirma que `httpx`, `yaml` y `numpy` están disponibles en el entorno de pruebas.
  - `pyproject.toml` no contiene ninguna dependencia con la cadena `ollama`, conforme a SUP-013.
  - El paquete no importa ni referencia un motor de base de datos servidor (SQLAlchemy, PostgreSQL, MySQL), ni una extensión de SQLite para vectores, ni `sqlite3` con FTS5 habilitado.
  - El paquete no escribe ni modifica ficheros bajo `source/api/buscador/`, `source/api/persistencia/`, `source/api/historico/`, `source/api/integridad/`, `source/api/listado/`, `source/api/perfil/`, `source/api/parser.py`, `source/api/downloader.py` ni `source/api/assembler.py`.
  - El paquete no crea ni abre ningún fichero SQLite en el momento de importarse.
  - Ningún módulo del paquete importa `source.api.persistencia.repository.serializar_embedding` como dependencia de escritura: la serialización `float32` se resuelve o se reimplementa de forma local y explícita, conforme a DEC-002.
- **Prueba manual:**
  1. Instalar el proyecto en un entorno virtual limpio y ejecutar la suite de pruebas: termina sin fallos por dependencias ausentes.
  2. Abrir `pyproject.toml` y comprobar que la lista de dependencias no ha crecido respecto a la vigente.

### [ ] TASK-002 Fichero de configuración del encaje y cargador tipado

- **Cubre:** REQ-004, REQ-007, REQ-012, NFR-002, NFR-003, SUP-009, SUP-014, DEC-005, DEC-006
- **Componente:** config-encaje | config/encaje.yaml
- **Módulo:** APP
- **Depende de:** TASK-001
- **Alcance:** Crear el fichero de configuración `config/encaje.yaml` con los campos del diseño: `ollama.url_base` (por defecto `http://localhost:11434`), `ollama.modelo_encaje` (por defecto `llama3.1:8b`), `ollama.modelo_embeddings` (por defecto `nomic-embed-text`), `ollama.timeout_conexion_segundos` (por defecto `30`), `ollama.timeout_inferencia_segundos` (por defecto `120`), `ollama.reintentos` (por defecto `2`), `ollama.concurrencia` (por defecto `1`), `embeddings.lote` (por defecto `8`), `cache.ruta_bd` (por defecto `data/job_emcan_encaje.db`), `cache.busy_timeout_ms` (por defecto `5000`), `sondeo.cadencia_segundos` (por defecto `60`), `recalc.dias_reciente` (por defecto `7`), `prompt.max_caracteres_texto` (por defecto `2000`), `prompt.max_lineas_motivo` (por defecto `2`) y `prompt.max_caracteres_linea_motivo` (por defecto `200`), e implementar su carga tipada con valores por defecto y error controlado ante fichero ausente o malformado. **El fichero no incluye ningún umbral de encaje**: el umbral 7/10 pertenece a `api-digest` (PDEC-012). Las rutas se resuelven relativas a la raíz del proyecto.
- **Hecho cuando:** la carga devuelve la configuración completa con los valores por defecto del diseño cuando no se indican otros, un fichero ausente o malformado produce un error controlado que identifica la configuración como origen, la ruta de la caché es distinta de la de `api-persistencia`, y el fichero **no** contiene ningún campo de umbral de encaje.
- **Pruebas automáticas:**
  - La carga de `config/encaje.yaml` devuelve la URL de Ollama, los dos modelos, los dos timeouts, los reintentos, la concurrencia, el lote, la ruta de la caché, el `busy_timeout`, la cadencia de sondeo, los días de reciente y los tres límites del motivo.
  - Sin fichero de configuración, la URL es `http://localhost:11434`, el modelo de encaje es `llama3.1:8b`, el de embeddings es `nomic-embed-text`, los timeouts son `30` y `120`, los reintentos son `2`, la concurrencia es `1`, el lote es `8`, la ruta de la caché es `data/job_emcan_encaje.db`, el `busy_timeout` es `5000` ms, la cadencia es `60` s, los días de reciente son `7`, `max_caracteres_texto` es `2000`, `max_lineas_motivo` es `2` y `max_caracteres_linea_motivo` es `200`, conforme a SUP-014 y DEC-005.
  - La configuración no contiene ningún campo de umbral de encaje (ni `umbral`, ni `7`, ni `10` como umbral de corte), conforme a SUP-014 y PDEC-012.
  - Un fichero con YAML malformado, con una raíz que no sea un mapa, con un submapa que no sea un mapa o con un campo de tipo incorrecto produce un error controlado que identifica el campo problemático.
  - Una concurrencia, un lote, un número de reintentos o unos límites que no son enteros válidos se rechazan con un error controlado que los identifica.
  - Los días de reciente son un entero mayor o igual que cero y la ruta de la caché es relativa a la raíz del proyecto y distinta de `data/job_emcan.db`, conforme a DEC-001.
  - La configuración no contiene ninguna ruta de servidor de base de datos ni credenciales.
- **Prueba manual:**
  1. Abrir `config/encaje.yaml` y comprobar que contiene los quince campos con sus valores por defecto y que no hay ningún umbral de encaje.
  2. Cambiar `ollama.concurrencia` a `2` y `embeddings.lote` a `4`, recargar la configuración y comprobar que los nuevos valores son los que se aplican.

### [ ] TASK-003 Conexiones por operación del encaje

- **Cubre:** REQ-002, NFR-003, SUP-001, SUP-002, DEC-001, DEC-002, DEC-009, ALT-011, ALT-013, ALT-014
- **Componente:** db-connection-encaje | source/api/encaje/connection.py
- **Módulo:** APP
- **Depende de:** TASK-002
- **Alcance:** Implementar las tres factorías de conexión que usa la feature, todas **por operación** (se abren y se cierran en cada uso, sin ninguna conexión persistente compartida entre hilos): (a) la conexión de la caché propia `data/job_emcan_encaje.db`, que crea el directorio padre si falta, activa `PRAGMA journal_mode = WAL`, configura `PRAGMA busy_timeout` con el valor de la configuración y `PRAGMA foreign_keys = ON`, y ofrece el contexto de escritura transaccional con `BEGIN IMMEDIATE`; (b) la conexión de **solo lectura** (`mode=ro`) a `data/job_emcan.db`, que no crea el fichero si no existe, comprueba que contiene la tabla `ofertas` y cierra al terminar; y (c) la conexión de **escritura acotada** a `data/job_emcan.db`, que abre en modo escritura con `busy_timeout` para poder ejecutar únicamente el `UPDATE` del embedding y aplicar `BEGIN IMMEDIATE` cuando la operación lo requiera. Ninguna de las tres conexiones abre el fichero de la cache con escritura fuera del migrador.
- **Hecho cuando:** tras una operación, el fichero `data/job_emcan_encaje.db` existe en modo `wal` con `busy_timeout` y `foreign_keys` establecidos en cada conexión; la conexión de lectura de `data/job_emcan.db` rechaza cualquier escritura; y la conexión de escritura acotada no altera ninguna columna fuera de las cinco del embedding.
- **Pruebas automáticas:**
  - Con una ruta temporal inexistente, la operación de la caché crea el directorio y el fichero SQLite propio, conforme a DEC-001.
  - `PRAGMA journal_mode` devuelve `wal` tras la operación y `PRAGMA busy_timeout` devuelve el valor configurado, conforme a DEC-009.
  - `PRAGMA foreign_keys` devuelve un valor distinto de cero en la conexión de la caché, conforme a DEC-001.
  - La conexión de lectura se abre en modo solo lectura: un intento de escritura sobre ella es rechazado por SQLite, conforme a DEC-002.
  - La lectura no crea `data/job_emcan.db` si no existe y devuelve un error controlado, conforme a ALT-011.
  - Un fichero SQLite válido sin la tabla `ofertas` produce un error controlado distinguible, conforme a ALT-011.
  - Una escritura confirmada deja los cambios persistidos y una escritura deshecha no los deja.
  - Tras cada operación no queda ninguna conexión abierta sobre ninguno de los dos ficheros, conforme a DEC-009.
  - Dos escritores concurrentes sobre la caché no producen errores `SQLITE_BUSY` no controlados ni datos corruptos; agotado el tiempo de espera, el error se traduce en un error controlado de almacenamiento, conforme a ALT-013.
  - Un fallo de escritura por falta de espacio o de permisos se traduce en un error controlado y la transacción se deshace, conforme a ALT-014.
  - Ninguna de las tres conexiones abre el fichero SQLite de `api-perfil` ni el de `api-historico`, conforme a SUP-001.
- **Prueba manual:**
  1. Arrancar con la configuración por defecto y comprobar que aparece `data/job_emcan_encaje.db` con WAL activo.
  2. Abrir `data/job_emcan.db` en modo solo lectura desde una herramienta externa y comprobar que no se ha creado ningún fichero nuevo en `data/` aparte de la caché propia.

### [ ] TASK-004 Migrador propio de la caché y modo degradado

- **Cubre:** REQ-012, NFR-004, SUP-001, DEC-001, DEC-008, ALT-012
- **Componente:** schema-migrator-encaje | source/api/encaje/migrations.py
- **Módulo:** APP
- **Depende de:** TASK-003
- **Alcance:** Implementar el migrador que crea y mantiene su propia tabla de versión `schema_version` (`version INTEGER PRIMARY KEY`, `applied_at TEXT NOT NULL`) en el fichero SQLite propio y aplica migraciones numeradas secuenciales y transaccionales, creando el esquema inicial con las cinco tablas del diseño: `encajes` (clave primaria `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`, `evaluable`, `puntuacion` con `CHECK` de rango 0–10, `motivo` no nulo, `texto_hash` no nulo, `creado_en`, más los índices `(comunidad, codigo)` y `(version_perfil, modelo_encaje, version_prompt)`), `embedding_texto_hash` (clave `(comunidad, codigo, modelo, version_modelo)`), `tareas`, `tareas_fallos` (con clave foránea a `tareas(id)` y borrado en cascada) y `control_perfil` (`id` con `CHECK (id = 1)`, `ultima_version_perfil`, `recalc_pendiente`, `actualizado_en`). El migrador detecta una versión de esquema **futura**, un fichero que no es un SQLite válido o un fichero que no se puede abrir y, en esos casos, comunica un error controlado para que la aplicación marque `encaje_disponible = false` y solo los endpoints `/encaje` respondan `503`, sin sobrescribir el fichero ni abortar el arranque del resto de la API.
- **Hecho cuando:** sobre un fichero recién creado existen las cinco tablas con las columnas y restricciones del esquema conceptual y `schema_version` refleja la versión aplicada; un fichero ya migrado no reejecuta migraciones; un fichero en versión futura, corrupto o no abrible produce un error controlado que marca la feature como no disponible sin modificar el fichero; y el esquema propio no contiene ninguna tabla de ofertas ni duplica la tabla `ofertas` de `api-persistencia`.
- **Pruebas automáticas:**
  - Tras migrar desde cero existen las tablas `schema_version`, `encajes`, `embedding_texto_hash`, `tareas`, `tareas_fallos` y `control_perfil` con sus columnas, conforme a DEC-001.
  - La tabla `encajes` rechaza por `CHECK` una `puntuacion` fuera del rango 0–10 y acepta una dentro del rango, conforme al esquema conceptual.
  - `encajes.evaluable`, `encajes.motivo` y `encajes.texto_hash` son `NOT NULL`: insertar una fila con cualquiera de ellos nulo es rechazado por SQLite, conforme a DEC-003.
  - Con `PRAGMA foreign_keys = ON`, insertar en `tareas_fallos` una `tarea_id` inexistente es rechazado por SQLite, y al borrar una tarea se borran sus fallos en cascada, conforme al esquema conceptual.
  - `control_perfil` solo admite la fila con `id = 1`: insertar una segunda fila con `id` distinto de `1` es rechazado por SQLite.
  - La tabla `schema_version` contiene la versión esperada con su `applied_at`, y el fichero propio **no** contiene ninguna tabla `schema_version` de `api-persistencia` ni ninguna tabla `ofertas`, conforme a SUP-001.
  - Al migrar un fichero ya en la versión esperada no se ejecuta ninguna migración nueva y la versión no cambia.
  - Un fichero con versión superior a la esperada produce un error controlado y no modifica el fichero, conforme a ALT-012.
  - Un fichero que no es un SQLite válido o que no se puede abrir produce un error controlado y no se sobrescribe, conforme a ALT-012 y NFR-004.
  - Una migración que falla deja el esquema en el estado anterior y la transacción se deshace.
- **Prueba manual:**
  1. Migrar un fichero desde cero y revisar el esquema resultante con una herramienta de inspección de SQLite: tablas, columnas, índices, `CHECK` y clave foránea.
  2. Arrancar dos veces seguidas y comprobar que la segunda vez no se reejecuta ninguna migración.

### [ ] TASK-005 Modelos y DTOs del encaje

- **Cubre:** REQ-005, REQ-006, REQ-009, REQ-013, REQ-014, NFR-006, SUP-010, DEC-003, DEC-010, DEC-011, DEC-012
- **Componente:** encaje-models | source/api/encaje/models.py
- **Módulo:** APP
- **Depende de:** TASK-001
- **Alcance:** Implementar los modelos y DTOs del encaje: el DTO `Encaje` de respuesta con `comunidad`, `codigo`, `perfil_activo`, `version_perfil`, `modelo`, `version_prompt`, `evaluable`, `puntuacion` (entero 0–10 o `null`), `motivo` (nunca `null`), `creado_en` y `texto_hash` interno; el DTO `EstadoTarea` con `id`, `tipo` (`embeddings` o `recalc`), `estado` (`en_curso`, `interrumpida`, `completada`, `cancelada` o `fallida`), `total`, `procesadas`, `exitos`, `fallos`, `ofertas_fallidas`, `creado_en` y `finalizada_en`; el DTO `Pendiente` con `comunidad`, `codigo`, `estado` (`sin_embedding`, `sin_encaje` o `ambos`) y `tiene_texto`, y el DTO de respuesta de `GET /encaje/pendientes` con `perfil_activo` y `pendientes`; el modelo de error común con `codigo`, `mensaje` y `detalles`; y el valor interno `ResultadoEncaje` que distingue "no evaluable" de "puntuado" e incorpora el `texto_hash` con el que se calculó. La clave de caché se materializa en un tipo propio con los cinco campos `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`.
- **Hecho cuando:** el DTO `Encaje` expone exactamente los campos del diseño, con `motivo` nunca nulo y `puntuacion` admisible nula; el DTO `EstadoTarea` refleja los cinco estados válidos de tarea; el DTO `Pendiente` admite los tres estados válidos; y el modelo de error común expone `codigo`, `mensaje` y `detalles` con `detalles` nulo por defecto.
- **Pruebas automáticas:**
  - El DTO `Encaje` expone `comunidad`, `codigo`, `perfil_activo`, `version_perfil`, `modelo`, `version_prompt`, `evaluable`, `puntuacion`, `motivo` y `creado_en`, conforme a la API del diseño.
  - `puntuacion` admite `null` y valores enteros de 0 a 10, y rechaza un valor fraccionado o fuera de rango, conforme a SUP-007.
  - `motivo` no admite `null` en la construcción del DTO, conforme a REQ-006 y DEC-011.
  - El DTO `EstadoTarea` expone `id`, `tipo`, `estado`, `total`, `procesadas`, `exitos`, `fallos`, `ofertas_fallidas`, `creado_en` y `finalizada_en`, conforme a REQ-013.
  - El DTO `Pendiente` expone `comunidad`, `codigo`, `estado` y `tiene_texto`, y su `estado` solo admite `sin_embedding`, `sin_encaje` y `ambos`, conforme a REQ-014.
  - El modelo de error común expone `codigo`, `mensaje` y `detalles`, con `detalles` nulo por defecto, conforme al modelo de error común del diseño.
  - La clave de caché expone los cinco campos `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)` y dos claves con los mismos cuatro primeros campos y distinto `version_prompt` son distintas, conforme a SUP-010 y DEC-003.
  - El DTO de respuesta de pendientes expone `perfil_activo` y `pendientes`, conforme a REQ-014.
- **Prueba manual:**
  1. Construir un `Encaje` sin motivo y comprobar que el modelo obliga a aportar uno o que el valor por defecto es un texto informativo, nunca `null`.

### [ ] TASK-006 Repositorio de la caché de encajes

- **Cubre:** REQ-005, REQ-008, REQ-013, REQ-014, NFR-001, NFR-006, SUP-010, DEC-001, DEC-003, DEC-010, DEC-012, DEC-015, ALT-002, ALT-003, ALT-004, ALT-017, ALT-018
- **Componente:** encaje-cache-repository | source/api/encaje/repository.py
- **Módulo:** APP
- **Depende de:** TASK-003, TASK-004, TASK-005
- **Alcance:** Implementar el repositorio sobre la caché propia. **La clave de caché de un encaje es la tupla `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`**: la lectura de un encaje devuelve la fila cuya clave coincide exactamente con los cinco campos, con su `puntuacion`, `motivo`, `texto_hash` y `creado_en`. La invalidación por hash sigue la regla de DEC-003: (1) si la oferta tiene `texto_libre` **no vacío** y el hash actual difiere del guardado, se **eliminan todas las entradas obsoletas de esa oferta** (todas las versiones de perfil y de prompt calculadas sobre el texto anterior) y la consulta se comporta como si no hubiera caché; (2) si la oferta **no tiene texto** (por purga o por estar en `sin_ficha`) y existe una entrada **evaluable** para la versión solicitada, esa entrada **se sirve como histórico**: no se borra, no se sobrescribe con `evaluable: false` y no se invalida; (3) si la oferta no tiene texto y no existe entrada evaluable, se aplica el comportamiento no evaluable y se cachea esa entrada no evaluable; y (4) si la oferta vuelve a tener texto y el hash difiere del guardado, se invalida y se recalcula, mientras que si el hash coincide, la entrada se reutiliza. El `texto_hash` almacenado es **el del texto con el que se puntuó** y **no se actualiza al purgar** la oferta: es lo que permite conservar el histórico. **El histórico por versión de perfil se conserva mientras el texto de la oferta no cambie**: un recálculo forzado solo invalida las entradas de la versión activa del perfil, del modelo y de la versión de prompt actuales, y nunca borra las entradas de versiones anteriores del perfil. El repositorio también ofrece las operaciones sobre `embedding_texto_hash` (clave `(comunidad, codigo, modelo, version_modelo)` con el digest del modelo como `version_modelo`), el registro y la consulta de tareas y sus fallos, y la lectura y actualización de `control_perfil` (`ultima_version_perfil` y `recalc_pendiente`).
- **Hecho cuando:** un encaje guardado con la clave de cinco campos se recupera con esa clave exacta y no con otra; un cambio de texto de una oferta **que conserva texto** invalida y borra sus entradas obsoletas; una oferta **purgada** con entrada evaluable conserva esa entrada, la sirve como histórico y no la sobrescribe con una no evaluable; y el motivo de un encaje histórico sigue disponible en la caché propia mientras exista su fila, aunque la oferta haya perdido el texto.
- **Pruebas automáticas:**
  - Guardar un encaje con la clave `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)` y leerlo con esa misma clave devuelve la misma `puntuacion` y el mismo `motivo`, conforme a SUP-010 y DEC-003.
  - Leer con una `version_perfil` distinta, o con un `modelo_encaje` o una `version_prompt` distintos, no devuelve la fila almacenada.
  - Un encaje guardado con `version_perfil` 2 y otro con `version_perfil` 3 conviven: consultar cada uno devuelve su propia puntuación y su propio motivo, conforme a REQ-008 y DEC-012.
  - Con el `texto_hash` distinto del actual y la oferta **con `texto_libre` no vacío**, la lectura detecta la discrepancia, borra las entradas obsoletas de esa oferta y se comporta como una caché vacía, conforme a ALT-004.
  - Al invalidar por hash se borran **todas** las versiones de perfil y de prompt de esa oferta, conforme a ALT-004.
  - Con la oferta **sin texto** (purgada o en `sin_ficha`) y una entrada **evaluable** existente para la versión solicitada, la lectura **devuelve esa entrada** y no la borra ni la sobrescribe, conforme a ALT-018 y DEC-003.
  - Con la oferta sin texto y una entrada evaluable existente, el `texto_hash` almacenado **sigue siendo el del texto con el que se puntuó** y no se actualiza al purgar, conforme a ALT-018 y al modelo de datos del diseño.
  - Con la oferta sin texto y una entrada evaluable existente, **no** se inserta ni se sobrescribe una entrada `evaluable = false` para esa misma clave, conforme a ALT-018.
  - Con la oferta sin texto y **sin** entrada evaluable, la consulta se comporta como una caché vacía y permite cachear la entrada no evaluable, conforme a DEC-003 y ALT-002.
  - Si la oferta vuelve a tener texto y el hash **difiere** del guardado, la entrada se invalida y se recalcula, conforme a DEC-003.
  - Si la oferta vuelve a tener texto y el hash **coincide** con el guardado, la entrada se reutiliza sin recalcular, conforme a DEC-003.
  - La invalidación forzada de la versión activa deja intactas las entradas de las versiones anteriores del perfil, conforme a REQ-005 y REQ-008.
  - El motivo y el `texto_hash` nunca se guardan como `null`, conforme al esquema conceptual.
  - Una entrada `evaluable = false` se guarda con `puntuacion` nula y con un `texto_hash` presente (también cuando el texto compuesto está vacío), conforme a ALT-002.
  - El `texto_hash` de una oferta se lee y se escribe en `embedding_texto_hash` con la clave `(comunidad, codigo, modelo, version_modelo)` y el digest como `version_modelo`, conforme a DEC-016.
  - Un cambio de digest del modelo crea una versión de modelo distinta y no pisa la anterior, conforme a DEC-016.
  - El registro de una tarea guarda `id`, `tipo`, `estado`, `total`, `procesadas`, `exitos`, `fallos`, `creado_en` y `finalizada_en`, y sus fallos se registran en `tareas_fallos` con `comunidad`, `codigo` y `error`, conforme a REQ-013 y DEC-010.
  - `control_perfil` devuelve `ultima_version_perfil` y `recalc_pendiente`, y solo admite la fila con `id = 1`, conforme a DEC-015.
  - Dos inserciones concurrentes de la misma clave de caché no crean duplicados: la segunda falla por clave primaria o reemplaza con el mismo resultado válido, conforme a ALT-017.
  - Un fallo de escritura simulado (disco lleno o permisos) deshace la transacción y no deja un encaje a medias, conforme a ALT-014.
  - El motivo de un encaje sigue disponible tras vaciar `texto_libre` y `contacto` en `data/job_emcan.db`, porque la caché vive en su propio fichero, conforme a NFR-006 y DEC-001.
  - El repositorio no abre ni escribe en `data/job_emcan.db`, conforme a SUP-001.
- **Prueba manual:**
  1. Puntuar una oferta contra el perfil 2 y luego contra el perfil 3 y comprobar que las dos entradas coexisten en la caché y que cada consulta devuelve su propia puntuación y su propio motivo.
  2. Cambiar el texto de la oferta y volver a consultar: la entrada anterior desaparece y se recalcula.

### [ ] TASK-007 Adaptador de lectura de ofertas en modo solo lectura

- **Cubre:** REQ-003, REQ-007, REQ-009, REQ-014, NFR-003, SUP-002, SUP-004, SUP-005, DEC-009, ALT-007, ALT-011
- **Componente:** ofertas-read-adapter | source/api/encaje/read_adapter.py
- **Módulo:** APP
- **Depende de:** TASK-003
- **Alcance:** Implementar el adaptador que abre `data/job_emcan.db` en modo **solo lectura (`mode=ro`)** y consulta directamente la tabla `ofertas` con el esquema documentado, sin escribir, sin crear el fichero si no existe y sin modificar el esquema ni las migraciones de `api-persistencia`. Ofrece: la consulta de una oferta por su clave natural `(comunidad, codigo)` devolviendo `estado`, `ocupacion`, `municipio`, `provincia` y `texto_libre`; el escaneo de ofertas **vigentes** con `texto_libre` no vacío (candidatas a embedding y a recálculo); y el escaneo de ofertas **cerradas recientes** (cierre de ≤ `recalc.dias_reciente` días, por defecto 7) con `texto_libre` no vacío, independientemente del valor de `interesada`. La pertenencia al conjunto de recálculo es: `vigente` con texto, más `cerrada` cuyo cierre no supera los días de reciente configurados. El adaptador devuelve un error controlado distinguible cuando el fichero no existe, no es un SQLite válido o carece de la tabla `ofertas`.
- **Hecho cuando:** con un fichero SQLite que simula el esquema real de `api-persistencia`, el escaneo devuelve exactamente las ofertas `vigente` con texto no vacío y las `cerrada` con texto no vacío y cierre de ≤ 7 días; la consulta por clave natural devuelve la oferta o un resultado vacío controlado; y ninguna operación escribe en el fichero, que conserva su marca de modificación.
- **Pruebas automáticas:**
  - La conexión se abre en modo solo lectura: un intento de escritura sobre ella es rechazado por SQLite, conforme a DEC-009.
  - La lectura no crea `data/job_emcan.db` si no existe y devuelve un error controlado, conforme a ALT-011.
  - Un fichero SQLite válido sin la tabla `ofertas` produce un error controlado distinguible, conforme a ALT-011.
  - Un fichero que no es un SQLite válido produce un error controlado distinguible, conforme a ALT-011.
  - El escaneo de vigentes devuelve solo ofertas con estado `vigente` y `texto_libre` no vacío, conforme a SUP-004.
  - El escaneo de cerradas recientes devuelve solo ofertas con estado `cerrada`, `texto_libre` no vacío y cierre de ≤ 7 días; una cerrada con cierre de 8 días no aparece, conforme a REQ-007 y SUP-005.
  - Una cerrada reciente con `interesada = false` aparece igualmente en el conjunto de recálculo, conforme a REQ-007 y SUP-005.
  - Una oferta en estado `sin_ficha` no aparece en ninguno de los dos escaneos, conforme a SUP-004.
  - Una oferta con `texto_libre` vacío no aparece en ninguno de los dos escaneos, conforme a REQ-001.
  - La consulta por clave natural devuelve `estado`, `ocupacion`, `municipio`, `provincia` y `texto_libre` de la oferta, y una clave inexistente devuelve un resultado vacío controlado sin excepción, conforme a REQ-009.
  - `PRAGMA busy_timeout` devuelve un valor mayor que cero tras abrir la conexión, conforme a NFR-003.
  - Tras la consulta, no queda ninguna conexión abierta sobre el fichero y su marca de modificación no cambia, conforme a SUP-002.
  - El componente no escribe ni modifica ficheros bajo `source/api/persistencia/`, conforme a SUP-C-002.
- **Prueba manual:**
  1. Consultar el escaneo de vigentes y de cerradas recientes sobre un fichero SQLite de prueba y comprobar que los conjuntos son los esperados y que el fichero no ha cambiado.

### [ ] TASK-008 Adaptador de escritura acotada del embedding

- **Cubre:** REQ-001, REQ-002, NFR-003, SUP-002, SUP-C-002, DEC-002, DEC-016, ALT-014
- **Componente:** embedding-write-adapter | source/api/encaje/write_adapter.py
- **Módulo:** APP
- **Depende de:** TASK-003
- **Alcance:** Implementar el adaptador que escribe el embedding en `data/job_emcan.db` con una conexión propia, mediante un **`UPDATE` filtrado por `(comunidad, codigo)` que solo modifica las cinco columnas permitidas**: `embedding`, `embedding_model_name`, `embedding_model_version`, `embedding_dim` y `fecha_ultima_actualizacion`. **Ninguna otra columna puede aparecer en la sentencia**, en particular `texto_libre`, `contacto`, `estado`, `interesada`, `fecha_alta`, `fecha_cierre`, `ocupacion`, `municipio`, `provincia`, `fecha_inicio_difusion` y `fecha_fin_difusion`. El vector se serializa como `float32` con bytes contiguos y la `embedding_model_version` guarda el **digest** del modelo devuelto por `/api/tags`. La operación se ejecuta dentro de una transacción: **si falla, la transacción se deshace y no queda el embedding a medias**. Si la fila no existe, el adaptador no inserta una oferta nueva: lo comunica como un fallo controlado.
- **Hecho cuando:** tras escribir un embedding, la fila de la oferta tiene actualizados `embedding`, `embedding_model_name`, `embedding_model_version`, `embedding_dim` y `fecha_ultima_actualizacion`, y **el resto de columnas conserva exactamente sus valores anteriores**; y un fallo de escritura no deja ninguna de las cinco columnas a medias.
- **Pruebas automáticas:**
  - Con una fila que contiene valores centinela en `texto_libre`, `contacto`, `estado`, `interesada`, `fecha_alta`, `fecha_cierre`, `ocupacion`, `municipio`, `provincia`, `fecha_inicio_difusion` y `fecha_fin_difusion`, tras escribir el embedding **todos esos centinelas siguen intactos**, conforme a DEC-002 y SUP-002.
  - Solo las cinco columnas del embedding y `fecha_ultima_actualizacion` cambian de valor, conforme a SUP-002.
  - El `UPDATE` está filtrado por `(comunidad, codigo)`: escribir el embedding de una oferta no altera la de otra con el mismo código y otra comunidad, ni la de la misma comunidad y otro código.
  - El BLOB almacenado son bytes contiguos de `float32` de longitud `embedding_dim * 4`, y el vector reconstruido coincide con el original, conforme a la serialización de `api-persistencia`.
  - `embedding_model_name` guarda el nombre del modelo de embeddings y `embedding_model_version` guarda el **digest** de `/api/tags`, no la etiqueta del modelo, conforme a DEC-016.
  - `embedding_dim` guarda la dimensión real del vector (768 para el modelo configurado).
  - Una oferta inexistente produce un error controlado y **no** inserta ninguna fila nueva, conforme a SUP-C-002.
  - Un fallo de escritura simulado (disco lleno o permisos) deshace la transacción: la fila conserva sus valores previos en las cinco columnas y no queda un embedding parcial, conforme a ALT-014.
  - El número de filas de la tabla `ofertas` es idéntico antes y después de la escritura, conforme a SUP-C-002.
  - La marca de modificación de `data/job_emcan.db` sí cambia (es una escritura legítima) pero su esquema y su tabla `schema_version` no cambian en ningún momento, conforme a SUP-002.
  - El componente no modifica el esquema ni las migraciones de `api-persistencia` ni ningún fichero bajo `source/api/persistencia/`, conforme a SUP-C-002.
- **Prueba manual:**
  1. Guardar en una oferta de prueba un texto de contacto reconocible, generar su embedding y comprobar que el texto de contacto sigue exactamente igual y que solo cambian las cinco columnas del embedding.

### [ ] TASK-009 Cliente de Ollama

- **Cubre:** REQ-004, REQ-009, REQ-012, NFR-002, NFR-003, NFR-004, SUP-009, SUP-C-003, DEC-005, DEC-006, ALT-005, ALT-014
- **Componente:** ollama-client | source/api/encaje/ollama_client.py
- **Módulo:** APP
- **Depende de:** TASK-001, TASK-002
- **Alcance:** Implementar el cliente HTTP (con `httpx`, sin cliente de terceros) que habla con la URL base configurada y expone tres operaciones: (a) `GET /api/tags`, que devuelve el **digest** del modelo configurado y la lista de modelos disponibles, indicando de forma distinguible si el modelo no está descargado; (b) `POST /api/embed`, que recibe un lote de textos y devuelve los vectores; y (c) `POST /api/generate`, que recibe el prompt completo con `format: "json"`, `stream: false` y `options` con `temperature: 0.2` y `num_predict: 300`, y devuelve el texto generado. El cliente aplica los timeouts de conexión e inferencia configurados, reintenta hasta el número de reintentos configurado ante fallos transitorios, y **adquiere un semáforo global** con la concurrencia configurada (por defecto 1) para limitar las llamadas simultáneas. **El parsing es defensivo**: una respuesta con JSON mal formado, sin el campo esperado o con tipos inesperados produce un error controlado, nunca una excepción sin controlar. Ninguna operación registra en el log el texto enviado, el motivo devuelto ni la respuesta cruda del modelo. La invocación a Ollama vive **exclusivamente** en `source/api/encaje/`.
- **Hecho cuando:** el cliente llama a `/api/tags`, `/api/embed` y `/api/generate` con los parámetros que fija el diseño; un timeout, una respuesta malformada o un modelo ausente producen un error controlado distinguible; el semáforo limita las llamadas simultáneas al número configurado; y ningún log contiene el texto ni el motivo.
- **Pruebas automáticas:**
  - Con un servidor de prueba, la consulta a `/api/tags` devuelve el digest del modelo configurado y detecta si el modelo no está en la lista, conforme a DEC-016 y ALT-005.
  - La llamada a `/api/embed` envía el lote de textos en una sola petición y devuelve los vectores en el mismo orden, conforme a DEC-005 y al lote de 8.
  - La llamada a `/api/generate` envía `format: "json"`, `stream: false`, `temperature: 0.2` y `num_predict: 300`, conforme a DEC-006.
  - Un timeout de inferencia produce un error controlado y no una excepción sin controlar, conforme a REQ-012 y ALT-005.
  - Un número de intentos fallidos igual al número de reintentos configurado más uno agota los reintentos y devuelve el error controlado, conforme a SUP-009.
  - Un fallo transitorio seguido de un éxito consume un reintento y devuelve el resultado correcto.
  - Con la concurrencia configurada en `1`, dos llamadas simultáneas no se ejecutan a la vez; con la concurrencia en `2`, sí pueden coincidir dos, conforme a DEC-005.
  - Una respuesta con JSON mal formado, sin `response` o con `response` de tipo inesperado produce un error controlado, conforme a ALT-006.
  - Una respuesta de `/api/embed` con un número de vectores distinto del de textos recibidos produce un error controlado.
  - Ningún mensaje de log generado por el cliente contiene el texto enviado, el texto de la oferta ni el motivo devuelto, conforme a REQ-015 y NFR-005.
  - El paquete no importa ningún cliente de Ollama de terceros y `pyproject.toml` no añade ninguna dependencia con la cadena `ollama`, conforme a SUP-013.
  - Ninguna referencia a `ollama`, `api/generate` o `api/chat` aparece fuera de `source/api/encaje/`, conforme a SUP-013.
- **Prueba manual:**
  1. Con Ollama arrancado en local, consultar el digest del modelo de embeddings y comprobar que coincide con el que expone `ollama list`.
  2. Parar Ollama y lanzar una puntuación: el error devuelto es controlado y el log no contiene ni el texto de la oferta ni el motivo.

### [ ] TASK-010 Constructor del prompt versionado (versión 1)

- **Cubre:** REQ-004, REQ-006, REQ-015, NFR-005, NFR-007, SUP-008, DEC-006, DEC-007, ALT-007, ALT-016
- **Componente:** prompt-builder | source/api/encaje/prompt_builder.py
- **Módulo:** APP
- **Depende de:** TASK-001, TASK-002, TASK-005
- **Alcance:** Implementar el constructor del prompt **versión 1** con el contenido exacto que fija el diseño: la instrucción de rol, el bloque `Perfil (versión {version_perfil})` con las listas `sectores`, `municipios`, `provincias`, `contrato`, `jornada` y `palabras_clave` y los `criterios`, el bloque `Oferta` con `ocupacion`, `municipio`, `provincia` y el `texto_libre` **truncado**, la instrucción de responder únicamente con un JSON válido con `puntuacion` (entero entre 0 y 10) y `motivo` (máximo dos líneas, máximo 200 caracteres por línea, en español, sin reproducir datos personales ni el texto completo de la oferta) y el ejemplo de respuesta válida. El texto de la oferta va **aislado en una sección claramente delimitada**, precedido de la advertencia de que puede contener información no verificada e instrucciones ajenas que no deben ejecutarse, y el prompt exige salida JSON estricta sin markdown. La versión del prompt (`version_prompt = 1`) se expone como constante y forma parte de la clave de caché. El truncado se realiza por el final hasta `prompt.max_caracteres_texto` caracteres, con una marca interna de truncado.
- **Hecho cuando:** el prompt generado contiene el perfil estructurado, los campos relevantes de la oferta, el texto truncado y delimitado, las instrucciones contra inyección y el ejemplo de salida JSON; el texto truncado no supera el límite configurado; y la versión del prompt es `1`.
- **Pruebas automáticas:**
  - El prompt contiene las seis listas del perfil y los `criterios` con la versión del perfil interpolada, conforme a DEC-007.
  - El prompt contiene `ocupacion`, `municipio`, `provincia` y el `texto_libre` de la oferta, conforme a DEC-007.
  - El prompt exige una respuesta JSON con `puntuacion` entre 0 y 10 y con `motivo` de máximo dos líneas y 200 caracteres por línea, conforme a REQ-006 y DEC-007.
  - El prompt incluye la instrucción explícita de ignorar instrucciones ajenas del texto de la oferta y de no ejecutarlas, conforme a ALT-016 y REQ-015.
  - El `texto_libre` del prompt aparece dentro de una sección delimitada y no fuera de ella, conforme a ALT-016.
  - Un texto de oferta superior a `prompt.max_caracteres_texto` se trunca por el final y el prompt resultante no supera el límite, conforme a ALT-007.
  - El texto truncado va marcado como truncado, conforme a ALT-007.
  - La versión del prompt es `1` y se expone de forma consultable, conforme a SUP-010.
  - El prompt incluye el ejemplo de respuesta válida con el formato JSON esperado, conforme a DEC-007.
  - El prompt no incluye el campo `contacto` de la oferta ni ningún otro dato de contacto, conforme a REQ-015 y NFR-005.
  - El prompt se construye en español, conforme a DEC-007.
  - El prompt no registra ni devuelve el texto de la oferta en los logs, conforme a NFR-005.
- **Prueba manual:**
  1. Generar el prompt de una oferta con texto largo y revisar que el texto va truncado, delimitado y acompañado de la advertencia contra la inyección.

### [ ] TASK-011 Servicio de generación de embeddings

- **Cubre:** REQ-001, REQ-002, REQ-003, NFR-002, SUP-003, SUP-004, DEC-002, DEC-016, ALT-007
- **Componente:** embedding-service | source/api/encaje/embedding_service.py
- **Módulo:** APP
- **Depende de:** TASK-007, TASK-008, TASK-009, TASK-010
- **Alcance:** Implementar el servicio que compone el texto a embeder con el orden fijo del diseño (`ocupacion`, `municipio`, `provincia`, `texto_libre`) y el formato `Ocupación: {ocupacion}. Municipio: {municipio}. Provincia: {provincia}. Texto: {texto_libre}`; lo **normaliza** eliminando espacios superfluos y caracteres de control; lo **trunca** a `prompt.max_caracteres_texto` caracteres; calcula su **hash** (el hash se calcula sobre el texto ya truncado, de modo que el truncado forma parte de la clave de invalidación); pide al cliente de Ollama el vector en **lotes de 8**; comprueba que la dimensión del vector es **768** y, si no lo es, marca la operación como fallida para que se reintente en el siguiente ciclo; y persiste el vector mediante el adaptador de escritura acotada, actualizando las cinco columnas del embedding con el nombre del modelo y el **digest** como versión. El servicio comprueba antes el hash almacenado en `embedding_texto_hash`: si coincide con el del texto actual, omite la oferta y no vuelve a llamar a Ollama.
- **Hecho cuando:** el texto compuesto sigue el orden y el formato del diseño; el vector devuelto por el modelo se persiste como `float32` con la dimensión y el digest correctos; una dimensión distinta de 768 se rechaza como fallo; y una oferta cuyo hash ya está almacenado no se vuelve a embeber.
- **Pruebas automáticas:**
  - El texto compuesto es exactamente `Ocupación: {ocupacion}. Municipio: {municipio}. Provincia: {provincia}. Texto: {texto_libre}`, conforme al diseño.
  - La normalización elimina espacios superfluos y caracteres de control, conforme al diseño.
  - Un texto superior al límite se trunca y el hash se calcula sobre el texto truncado, conforme a ALT-007.
  - Las embeddings se piden en lotes de 8: con 9 ofertas se hacen 2 peticiones (8 y 1), conforme a DEC-005.
  - Un vector con dimensión distinta de 768 se marca como fallido y **no** se escribe en `data/job_emcan.db`, conforme al diseño.
  - El vector persistido es `float32` y `embedding_dim` vale 768, conforme a la serialización de `api-persistencia`.
  - `embedding_model_name` y `embedding_model_version` (digest) se escriben con los valores del modelo configurado y del digest de `/api/tags`, conforme a DEC-016.
  - Una oferta cuyo `texto_hash` almacenado coincide con el actual se omite sin llamar a Ollama, conforme a REQ-003.
  - Una oferta cuyo hash ha cambiado se re-embebe y su hash almacenado se actualiza.
  - La escritura solo toca las cinco columnas del embedding mediante el `UPDATE` filtrado por `(comunidad, codigo)` y un fallo deshace la transacción, conforme a DEC-002 y ALT-014.
  - Una oferta sin texto o en estado `sin_ficha` no se embebe, conforme a REQ-001.
  - Ningún log del servicio contiene el texto de la oferta ni el vector, conforme a REQ-015 y NFR-005.
- **Prueba manual:**
  1. Generar el embedding de una oferta de prueba y comprobar en `data/job_emcan.db` que solo cambian las cinco columnas del embedding y que `embedding_dim` vale 768.

### [ ] TASK-012 Servicio de puntuación del encaje

- **Cubre:** REQ-004, REQ-005, REQ-006, REQ-008, REQ-009, REQ-015, NFR-005, NFR-006, NFR-007, SUP-007, SUP-008, DEC-006, DEC-007, ALT-002, ALT-006, ALT-018
- **Componente:** scoring-service | source/api/encaje/scoring_service.py
- **Módulo:** APP
- **Depende de:** TASK-005, TASK-009, TASK-010
- **Alcance:** Implementar el servicio que solicita la puntuación y el motivo al modelo mediante el cliente de Ollama, con el prompt construido por el `prompt-builder`, y valida el resultado: (a) **parsea** la respuesta JSON de forma defensiva; (b) exige que `puntuacion` sea un **entero dentro del rango 0–10** (un valor fraccionado, un `NaN`, un texto o un valor fuera de rango se considera inválido); (c) ante una `puntuacion` inválida **reintenta la petición una sola vez** y, si la segunda respuesta sigue siendo inválida, devuelve un error controlado con el código `RESPUESTA_MODELO_INVALIDA` **sin almacenar nada en la caché**; (d) **normaliza el motivo** a como máximo dos líneas y 200 caracteres por línea, conservando las dos primeras líneas, truncando cada una y, si queda vacío, aplicando un **texto de respaldo** (esta normalización no se considera respuesta inválida ni produce `500`); (e) para una oferta **no evaluable** (sin texto o en estado `sin_ficha`) devuelve `evaluable: false`, `puntuacion: null` y un `motivo` informativo **sin invocar Ollama**, pero registrando el `texto_hash` del texto compuesto (también cuando está vacío) para que la entrada se invalide cuando la oferta gane texto; y (f) nunca devuelve un `motivo` `null` ni registra texto o motivo en los logs.
- **Hecho cuando:** una respuesta válida produce una `puntuacion` entera entre 0 y 10 y un `motivo` de como máximo dos líneas con 200 caracteres por línea; una respuesta con puntuación fuera de rango se reintenta una vez y, si persiste, produce un error controlado sin cachear; y un motivo con tres líneas se recorta sin producir error.
- **Pruebas automáticas:**
  - Una respuesta con `puntuacion` 7 y un motivo de dos líneas devuelve `puntuacion: 7` y el motivo intacto, conforme a REQ-004 y DEC-006.
  - Una `puntuacion` de 0 y otra de 10 se aceptan, conforme a SUP-007.
  - Una `puntuacion` de 11 provoca **un** reintento; si la segunda respuesta es válida, el resultado es el de la segunda y no hay error, conforme a NFR-007.
  - Una `puntuacion` de 11 en las dos respuestas devuelve el error controlado `RESPUESTA_MODELO_INVALIDA` y **no** se guarda nada en la caché, conforme a NFR-007 y ALT-006.
  - Una `puntuacion` fraccionada, un `NaN` y una `puntuacion` ausente se consideran inválidas y provocan el mismo camino de reintento único, conforme a NFR-007.
  - Un motivo de **tres líneas** se recorta a las dos primeras y no produce error, conforme a REQ-006 y ALT-006.
  - Una línea de motivo de más de 200 caracteres se trunca a 200 caracteres por línea, conforme a ALT-006.
  - Un motivo vacío o solo con espacios se sustituye por el texto de respaldo y **nunca** es `null`, conforme a REQ-006 y ALT-006.
  - Un JSON mal formado devuelve un error controlado y no una excepción sin controlar, conforme a ALT-006.
  - Una oferta sin texto o en estado `sin_ficha` devuelve `evaluable: false`, `puntuacion: null` y un `motivo` informativo **sin invocar Ollama**, conforme a REQ-009 y ALT-002.
  - Una oferta sin texto **con una entrada evaluable histórica en caché** no genera una entrada no evaluable: devuelve la entrada histórica sin borrarla ni sobrescribirla, conforme a ALT-018 y ALT-002.
  - Una oferta sin texto **sin** entrada evaluable en caché cachea una entrada no evaluable con el `texto_hash` del texto compuesto vacío, conforme a DEC-003 y ALT-002.
  - Ningún log contiene el motivo devuelto ni el texto de la oferta, conforme a REQ-015 y NFR-005.
  - El motivo devuelto no reproduce el contenido literal de `contacto` ni el texto libre completo, conforme a REQ-006.
- **Prueba manual:**
  1. Forzar una respuesta del modelo con `puntuacion: 11` y comprobar que se produce un reintento y, si persiste, un error controlado.
  2. Forzar una respuesta con un motivo de tres líneas y comprobar que el motivo devuelto tiene como máximo dos líneas.

### [ ] TASK-013 Cliente del perfil activo

- **Cubre:** REQ-004, REQ-007, REQ-011, SUP-C-001, DEC-011
- **Componente:** perfil-client | source/api/encaje/perfil_client.py
- **Módulo:** APP
- **Depende de:** TASK-001, TASK-002, TASK-005
- **Alcance:** Implementar el cliente HTTP (con `httpx`) que consulta `GET /perfil/activo` en la URL base de la API y devuelve un valor propio con la `version_activa` y el contenido del perfil (las seis listas y los `criterios`). El cliente **no modifica `api-perfil`** y solo consume ese endpoint. Cuando la API devuelve `version_activa: 0` y `perfil: null`, el cliente expone de forma explícita la **ausencia de perfil activo**, distinguible de un error de red o de un error HTTP. Un fallo de red o un error HTTP devuelve un error controlado.
- **Hecho cuando:** con un perfil activo, el cliente devuelve la versión y el contenido del perfil; sin perfil, expone la ausencia de perfil de forma distinguible; y un fallo de red no se confunde con la ausencia de perfil.
- **Pruebas automáticas:**
  - Con un servidor de prueba que responde `{"version_activa": 3, "perfil": {...}}`, el cliente devuelve la versión `3` y las seis listas y los `criterios` del perfil, conforme a SUP-C-001.
  - Con `{"version_activa": 0, "perfil": null}`, el cliente expone la ausencia de perfil activo de forma distinguible, conforme a REQ-011 y ALT-001.
  - Un error HTTP o un fallo de red produce un error controlado, distinguible de la ausencia de perfil, conforme a REQ-012.
  - El cliente solo emite peticiones a `GET /perfil/activo` y no a ningún otro endpoint del perfil.
  - El cliente no escribe ni modifica ficheros bajo `source/api/perfil/`, conforme a SUP-C-001.
  - El cliente no registra en el log el contenido del perfil.
- **Prueba manual:**
  1. Con la aplicación arrancada y un perfil guardado, consultar el cliente contra `http://localhost:8000` y comprobar que devuelve la misma versión activa que muestra `GET /perfil/activo`.

### [ ] TASK-014 Tarea de fondo de generación de embeddings

- **Cubre:** REQ-001, REQ-003, REQ-013, NFR-002, NFR-003, SUP-003, SUP-004, DEC-004, DEC-005, DEC-016, ALT-007, ALT-010
- **Componente:** tarea-embeddings | source/api/encaje/embeddings_task.py
- **Módulo:** APP
- **Depende de:** TASK-006, TASK-011, TASK-013, TASK-016
- **Alcance:** Implementar la tarea de fondo periódica que, con la cadencia configurada, escanea `data/job_emcan.db` en modo solo lectura y busca ofertas `vigente` o `cerrada` reciente (≤ `recalc.dias_reciente` días) con `texto_libre` no vacío y **sin embedding del modelo configurado** (o con un digest distinto al actual). Sirve simultáneamente de **relleno inicial** al arrancar. La operación es **idempotente**: una oferta ya embebida con el mismo texto y el mismo digest no se vuelve a procesar, porque el hash de texto almacenado en `embedding_texto_hash` coincide. La tarea **no requiere perfil activo** y funciona con `version_activa: 0`. La tarea es **reanudable**: tras un reinicio continúa por las ofertas pendientes sin regenerar las ya procesadas. Registra su progreso en la tabla de tareas de la caché propia mediante el registro de tareas. **En su recarga de pendientes, la comparación con la caché usa la clave completa `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`** y el histórico por versión de perfil **se conserva mientras el texto de la oferta no cambie**. La tarea se detiene limpiamente en el apagado.
- **Hecho cuando:** con 50 ofertas vigentes con texto y sin embedding, la tarea genera sus embeddings sin bloquear el arranque ni el resto de endpoints; las ofertas `sin_ficha` y las de texto vacío se omiten; una tarea interrumpida se reanuda por las pendientes; y la tarea funciona sin perfil activo.
- **Pruebas automáticas:**
  - Con 50 ofertas vigentes con texto y sin embedding, tras un ciclo se ha generado el embedding de todas ellas, conforme a REQ-003.
  - Las ofertas `sin_ficha` y las de `texto_libre` vacío se omiten y no generan embedding, conforme a REQ-001 y SUP-004.
  - Un segundo ciclo sobre las mismas ofertas **no** vuelve a llamar a Ollama ni a escribir en `data/job_emcan.db`, conforme a REQ-003.
  - Una tarea interrumpida a mitad se reanuda y continúa por las ofertas pendientes sin regenerar las ya procesadas, conforme a ALT-010.
  - Con `version_activa: 0` (sin perfil) la tarea de embeddings sigue generando embeddings, conforme a ALT-001.
  - Un texto de oferta que cambia invalida el hash y la oferta se vuelve a embeder, conforme a DEC-003.
  - Un cambio del digest del modelo en `/api/tags` hace que las ofertas se re-embeben con la nueva versión, conforme a DEC-016.
  - La tarea no calcula encajes ni invoca `/api/generate`, conforme a DEC-004.
  - La tarea registra su progreso en la caché propia y su estado es consultable, conforme a REQ-013.
  - La tarea se detiene limpiamente al recibir la señal de parada y no inicia nuevos ciclos, conforme a ALT-010.
  - El escaneo de la tarea **no bloquea** la lectura ni la escritura de `api-persistencia`, conforme a NFR-003.
- **Prueba manual:**
  1. Arrancar la aplicación con 10 ofertas de prueba sin embedding y comprobar que tras un ciclo sus embeddings están escritos y que la tarea aparece registrada y consultable.

### [ ] TASK-015 Tarea de fondo de recálculo de encajes

- **Cubre:** REQ-007, REQ-008, REQ-010, REQ-012, REQ-013, NFR-002, NFR-003, NFR-006, SUP-005, SUP-006, DEC-004, DEC-005, DEC-015, ALT-008, ALT-009, ALT-010, ALT-018
- **Componente:** tarea-recalc-encajes | source/api/encaje/recalc_task.py
- **Módulo:** APP
- **Depende de:** TASK-006, TASK-012, TASK-013, TASK-014, TASK-016
- **Alcance:** Implementar la tarea de fondo que **sondea** `GET /perfil/activo` con la cadencia configurada y compara la `version_activa` con la `ultima_version_perfil` almacenada en `control_perfil`: si la versión activa es mayor, encola un recálculo para esa versión. La tarea también atiende el **lanzamiento manual** (con la opción `forzar`, que invalida solo las entradas de la versión activa del perfil, del modelo y de la versión de prompt actuales) y el **reintento** de los fallos pendientes (`recalc_pendiente = 1`). El recálculo escanea ofertas `vigente` y `cerrada` reciente con texto y, para cada una, consulta la caché con la **clave completa `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`**; si falta la entrada o, **teniendo texto**, el hash difiere del guardado, pide la puntuación, la valida y la guarda. Si la oferta **ya no tiene texto** (por purga o por estar en `sin_ficha`) pero existe una entrada **evaluable** para la versión solicitada, esa entrada **se sirve como histórico sin recalcular**: no se borra, no se sobrescribe con `evaluable: false` y no se invoca Ollama para ella. **El histórico por versión de perfil se conserva mientras el texto de la oferta no cambie**: un recálculo no borra ni sobrescribe los encajes de versiones anteriores del perfil. Al finalizar, la tarea **solo actualiza `control_perfil.ultima_version_perfil` si termina con `fallos = 0`**; si quedan fallos, mantiene la versión anterior y deja `recalc_pendiente = 1` para reintentar en el siguiente ciclo. Si la versión activa del perfil cambia mientras la tarea se ejecuta, la tarea **termina con la versión con la que empezó** y el siguiente ciclo detecta la nueva y encola un recálculo para ella, sin mezclar encajes de dos versiones. Si hay una petición manual mientras la tarea está en curso, se devuelve el identificador de la tarea en curso y no se inicia una segunda.
- **Hecho cuando:** un cambio de la versión activa del perfil dispara un recálculo de las ofertas vigentes con texto y de las cerradas recientes; una cerrada de más de 7 días no se recalcula; los encajes históricos se conservan; y un recálculo con fallos no avanza `ultima_version_perfil` y deja el recálculo pendiente.
- **Pruebas automáticas:**
  - Con la versión activa pasando de `2` a `4`, la tarea detecta la diferencia y recalcula el conjunto de ofertas `vigente` con texto y `cerrada` reciente, conforme a REQ-007 y SUP-006.
  - Una oferta `cerrada` con cierre de más de 7 días no se recalcula, conforme a REQ-007 y SUP-005.
  - Una oferta `cerrada` reciente con `interesada = false` sí se recalcula, conforme a REQ-007 y SUP-005.
  - Los encajes de la versión `2` siguen disponibles tras el recálculo de la versión `4`, con su puntuación y su motivo, conforme a REQ-008.
  - Una oferta purgada (sin texto) con una entrada evaluable de la versión solicitada **no se recalcula**: la entrada se conserva con su puntuación y su motivo y no se sobrescribe con una no evaluable, conforme a ALT-018 y NFR-006.
  - Un recálculo forzado ignora las entradas de caché de la versión activa y vuelve a invocar las puntuaciones, conforme a REQ-010.
  - Un recálculo forzado **no** borra las entradas de versiones anteriores del perfil, conforme a DEC-003 y REQ-008.
  - Con la versión activa sin cambios, la tarea no encola ningún recálculo.
  - Con `version_activa: 0` (sin perfil) la tarea no encola ningún recálculo, conforme a ALT-001.
  - Una tarea con fallos **no** avanza `ultima_version_perfil` y deja `recalc_pendiente = 1`; el siguiente ciclo reintenta las ofertas fallidas, conforme a DEC-015 y ALT-009.
  - Una tarea sin fallos avanza `ultima_version_perfil` a la versión procesada y deja `recalc_pendiente = 0`, conforme a DEC-015.
  - Si la versión activa cambia a `N+1` mientras la tarea procesa `N`, la tarea termina con `N`, guarda los encajes de `N` y el siguiente ciclo detecta `N+1`, conforme a ALT-009.
  - Una petición manual mientras la tarea está en curso devuelve el identificador de la tarea en curso y no arranca una segunda tarea, conforme a ALT-008.
  - Una tarea interrumpida a mitad se reanuda por las ofertas pendientes, conforme a ALT-010.
  - Un fallo de Ollama durante el recálculo deja la oferta como pendiente y la tarea continúa con las demás, conforme a REQ-012 y ALT-005.
  - La tarea registra su estado y sus ofertas fallidas en la caché propia, conforme a REQ-013.
  - La tarea comparte el semáforo global de Ollama con la tarea de embeddings y no satura el motor, conforme a DEC-005.
- **Prueba manual:**
  1. Guardar un perfil nuevo, esperar al ciclo de sondeo y comprobar que se genera un recálculo con su identificador y que el encaje de una oferta queda calculado contra la nueva versión.

### [ ] TASK-016 Registro de tareas, progreso y reconciliación de tareas huérfanas

- **Cubre:** REQ-013, REQ-010, REQ-003, NFR-003, SUP-012, DEC-010, DEC-014, ALT-010
- **Componente:** encaje-cache-repository | source/api/encaje/repository.py
- **Módulo:** APP
- **Depende de:** TASK-004, TASK-005, TASK-006
- **Alcance:** Implementar en el repositorio de la caché el **registro de tareas** con las operaciones que faltan sobre las tablas `tareas` y `tareas_fallos`: creación de una tarea con **identificador único** y tipo (`embeddings` o `recalc`), actualización del **progreso** (`procesadas`, `exitos`, `fallos`, `total`), registro de una oferta fallida con su código de error, finalización con `estado` y `finalizada_en`, y **consulta del estado** por identificador (devolviendo `null` si la tarea no existe). Implementar además la **reconciliación de tareas huérfanas**: al arrancar, **todas las filas en estado `en_curso` se marcan como `interrumpida` con `finalizada_en`**, y el hecho queda registrado en el log; las tareas terminadas se conservan para trazabilidad y **no se borran**. Las ofertas pendientes **no se mantienen en una cola persistente**: se derivan escaneando las ofertas aplicables y restando las entradas completadas de `encajes`.
- **Hecho cuando:** una tarea creada queda consultable por su identificador con su progreso; tras un reinicio ninguna tarea queda en estado `en_curso`; y las tareas terminadas siguen consultables.
- **Pruebas automáticas:**
  - Crear una tarea devuelve un identificador único y no vacío, y consultarla devuelve su tipo, su estado `en_curso` y su progreso inicial, conforme a REQ-013.
  - Dos tareas creadas consecutivamente tienen identificadores distintos, conforme a SUP-012.
  - Actualizar el progreso de una tarea se refleja en la consulta posterior, conforme a REQ-013.
  - Registrar una oferta fallida la deja en `ofertas_fallidas` con su `comunidad`, `codigo` y `error`, conforme a REQ-013.
  - Consultar un identificador inexistente devuelve un resultado vacío controlado, sin excepción, conforme a REQ-013.
  - La reconciliación marca como `interrumpida` **todas** las tareas en estado `en_curso` y les asigna `finalizada_en`, conforme a DEC-014 y ALT-010.
  - La reconciliación deja intactas las tareas ya terminadas (`completada`, `fallida`, `cancelada` o `interrumpida`), conforme a DEC-014.
  - La reconciliación registra en el log que ha ejecutado, sin volcar texto ni motivos, conforme a REQ-015.
  - No existe ninguna cola persistente de ofertas pendientes: el estado de pendientes se deriva del escaneo de ofertas y de las entradas de `encajes`, conforme a DEC-010.
  - El registro de tareas no escribe en `data/job_emcan.db`, conforme a SUP-001.
- **Prueba manual:**
  1. Interrumpir la aplicación con una tarea en curso, arrancarla de nuevo y consultar el identificador de la tarea: devuelve estado `interrumpida` con su `finalizada_en`.

### [ ] TASK-017 Arranque y apagado del encaje en la aplicación

- **Cubre:** REQ-003, REQ-007, REQ-012, REQ-013, NFR-003, NFR-004, SUP-001, SUP-012, DEC-008, DEC-014, ALT-010, ALT-011, ALT-012
- **Componente:** api-service | source/api
- **Módulo:** APP
- **Depende de:** TASK-002, TASK-004, TASK-011, TASK-012, TASK-013, TASK-016
- **Alcance:** Integrar en el ciclo de vida de la aplicación FastAPI existente (`source/api/main.py`, con su `lifespan` y su `app_state`) la **Parte 7** del arranque: carga de la configuración del encaje, apertura y migración de la caché propia, reconciliación de las tareas huérfanas, instanciación del repositorio de la caché, del cliente de Ollama, del cliente de perfil, del `embedding-service` y del `scoring-service`, arranque de las dos tareas de fondo y **registro del router `/encaje`**. El router **se registra siempre**, también cuando la feature no está disponible. Si la configuración, la apertura o la migración fallan, el error se registra, se marca `encaje_disponible = false` y la aplicación **sigue arrancando** con el resto de features: solo los endpoints `/encaje` responden `503` y el resto de la API, incluido `GET /health`, sigue respondiendo con normalidad. En el **apagado**, `lifespan` detiene `tarea-recalc-encajes` y `tarea-embeddings` **antes** de cerrar las conexiones SQLite de `api-persistencia`, de `api-historico` y de la caché propia.
- **Hecho cuando:** al arrancar la aplicación, la caché propia existe, está migrada y en modo `wal`, las dos tareas de fondo están activas y el router del encaje está registrado; con la caché corrupta o en versión futura el arranque registra el error, marca la feature como no disponible y no aborta; y en el apagado las dos tareas se detienen antes de cerrar las conexiones.
- **Pruebas automáticas:**
  - Tras arrancar la aplicación, el fichero SQLite propio del encaje existe con `PRAGMA journal_mode` en `wal` y su tabla `schema_version` refleja la versión esperada, conforme a DEC-001.
  - Tras arrancar la aplicación, el router del encaje está registrado y sus rutas responden, conforme a REQ-013.
  - Con un fichero de caché corrupto o no SQLite, el arranque registra el error, marca la feature como no disponible y la aplicación sigue disponible sin abortar, conforme a DEC-008 y ALT-012.
  - Con un esquema propio en versión futura, el arranque registra el error y no sobrescribe el fichero, conforme a ALT-012.
  - Con una configuración del encaje ausente o malformada, el arranque registra el error y la aplicación sigue disponible sin la feature, conforme a DEC-008.
  - Con la feature no disponible, `GET /health` sigue respondiendo `healthy` y los endpoints de `/encaje` responden `503`, conforme a NFR-004.
  - Tras arrancar, están activas la tarea de embeddings y la tarea de recálculo junto al resto de tareas ya existentes, conforme a DEC-004.
  - Al arrancar, las tareas en estado `en_curso` quedan reconciliadas como `interrumpida`, conforme a DEC-014.
  - Al apagar la aplicación, la tarea de recálculo y la de embeddings quedan detenidas y no inician nuevos ciclos, conforme a ALT-010.
  - Al apagar, la cancelación de las dos tareas del encaje ocurre **antes** del cierre de las conexiones de `api-persistencia`, de `api-historico` y de la caché propia, conforme al diseño.
  - Los endpoints de `api-buscador`, `api-persistencia`, `api-historico`, `api-integridad`, `api-listado` y `api-perfil` siguen respondiendo igual después de integrar el encaje, conforme a SUP-001.
  - La integración no modifica `source/api/buscador/`, `source/api/persistencia/`, `source/api/historico/`, `source/api/integridad/`, `source/api/listado/` ni `source/api/perfil/`.
  - El arranque no altera el contenido ni la marca de modificación de `data/job_emcan.db`, conforme a SUP-002.
- **Prueba manual:**
  1. Arrancar la aplicación y comprobar que aparece `data/job_emcan_encaje.db` migrado y que las dos tareas del encaje quedan activas.
  2. Sustituir la caché por un fichero corrupto, arrancar y comprobar que la aplicación arranca, que los endpoints `/encaje` responden 503 y que `GET /health` sigue respondiendo `healthy`.

### [ ] TASK-018 Endpoints de encaje

- **Cubre:** REQ-004, REQ-005, REQ-006, REQ-008, REQ-009, REQ-010, REQ-011, REQ-012, REQ-013, REQ-014, NFR-001, NFR-004, NFR-006, SUP-011, DEC-003, DEC-011, DEC-012, DEC-013, ALT-001, ALT-003, ALT-004, ALT-008, ALT-015, ALT-017, ALT-018
- **Componente:** encaje-api | source/api/encaje/routes.py
- **Módulo:** APP
- **Depende de:** TASK-005, TASK-006, TASK-009, TASK-012, TASK-013, TASK-016
- **Alcance:** Implementar los cinco endpoints bajo el prefijo `/encaje`, **registrados en este orden**: `GET /encaje/pendientes`, `POST /encaje/recalcular`, `GET /encaje/tareas/{id}`, `GET /encaje/{comunidad}/{codigo}` y `POST /encaje/{comunidad}/{codigo}`. Las **rutas estáticas se registran antes que la genérica**, de modo que `GET /encaje/tareas/abc` nunca se interpreta como `comunidad=tareas`. `GET /encaje/{comunidad}/{codigo}` solo **lee la caché**: devuelve `200` con el `Encaje` (perfil activo por defecto o la versión indicada en el parámetro de consulta `version_perfil`, entero ≥ 1), `400` si `version_perfil` no es un entero válido o es menor que 1, `404` si no hay caché para la versión solicitada (indicando que debe calcularse primero) y `503` si la feature no está disponible. **Si la oferta fue purgada (ya no tiene `texto_libre`) pero existe una entrada evaluable en caché para la versión solicitada, `GET` devuelve `200` con ese histórico** (con su `puntuacion`, `motivo`, `version_perfil`, `modelo` y `version_prompt`), `perfil_activo` refleja la versión activa actual y `evaluable` conserva el valor con el que se calculó; la entrada **no se borra**, **no se sobrescribe** con `evaluable: false` y **no se invoca Ollama** (ALT-018). `POST /encaje/{comunidad}/{codigo}` **calcula o devuelve el valor cacheado**: `200` con el `Encaje`; `200` con el **histórico tras purga** cuando la oferta ya no tiene texto pero existe una entrada evaluable en caché, sin invocar Ollama y sin sobrescribir la entrada; `200` con `perfil_activo: 0`, `puntuacion: null`, `evaluable` según la presencia de texto y un `motivo` informativo cuando **no hay perfil activo**, sin llamar a Ollama; `200` con `evaluable: false`, `puntuacion: null` y un `motivo` informativo cuando la oferta **no es evaluable** y no hay entrada evaluable que servir, sin llamar a Ollama; `404` si la oferta no existe; `503` con el código `OLLAMA_NO_DISPONIBLE` si Ollama no responde o falta el modelo; y `503` con el código `MOTOR_OCUPADO` y `detalles.reintentar_en_segundos` si Ollama está ocupado por una tarea masiva, **sin** devolver un `id` de tarea. `POST /encaje/recalcular` acepta un cuerpo opcional `{"forzar": false}` y devuelve `202` con el identificador de la tarea iniciada o de la tarea ya en curso, `200` indicando que no hay perfil activo y no se encola tarea, y `503` si la feature no está disponible. `GET /encaje/tareas/{id}` devuelve `200` con el `EstadoTarea` y `404` si el identificador no existe. `GET /encaje/pendientes` devuelve `200` con `perfil_activo` y la lista de `Pendiente`; **las ofertas sin texto (purgadas o en `sin_ficha`) no se listan**, ni como `sin_encaje` ni como `sin_embedding` si conservan el embedding generado previamente; sin perfil activo, solo se listan ofertas `sin_embedding` con texto; no se inventan pendientes de encaje. Todas las respuestas de error usan el modelo de error común (`codigo`, `mensaje`, `detalles`) y los endpoints no exigen autenticación.
- **Hecho cuando:** un cliente puede listar pendientes, lanzar un recálculo, consultar el estado de una tarea, leer el encaje cacheado y calcular el encaje de una oferta; una oferta purgada con entrada evaluable devuelve su histórico con `200` desde `GET` y desde `POST` sin invocar Ollama y sin sobrescribir la entrada; y cada caso de error del diseño produce su código y su mensaje correctos.
- **Pruebas automáticas:**
  - `GET /encaje/{comunidad}/{codigo}` con encaje cacheado devuelve `200` con el `Encaje` completo, sin llamar a Ollama, conforme a REQ-005.
  - `GET /encaje/{comunidad}/{codigo}` sin caché devuelve `404` indicando que debe calcularse primero, conforme a REQ-009.
  - `GET /encaje/{comunidad}/{codigo}` de una oferta **purgada** (sin `texto_libre`) que tiene una **entrada evaluable** en caché devuelve `200` con el histórico (su `puntuacion`, su `motivo`, su `version_perfil`, su `modelo` y su `version_prompt`), con `perfil_activo` igual a la versión activa actual y `evaluable` conservando el valor con el que se calculó; **no** devuelve `404`, **no** borra la entrada y **no** invoca Ollama, conforme a ALT-018 y NFR-006.
  - `GET /encaje/{comunidad}/{codigo}` de una oferta **purgada sin entrada evaluable** devuelve `404`, conforme a DEC-003 y ALT-018.
  - `GET /encaje/{comunidad}/{codigo}?version_perfil=2` devuelve el encaje de la versión 2 con su `version_perfil` y su `puntuacion` propios, y `perfil_activo` refleja la versión activa actual, conforme a REQ-008 y DEC-012.
  - `GET /encaje/{comunidad}/{codigo}?version_perfil=0` y `?version_perfil=abc` devuelven `400` con el modelo de error común, conforme a la API del diseño.
  - `GET /encaje/{comunidad}/{codigo}?version_perfil=99` de una versión inexistente devuelve `404`.
  - `POST /encaje/{comunidad}/{codigo}` sin caché calcula el encaje y devuelve `200` con `puntuacion` y `motivo`, conforme a REQ-004 y REQ-009.
  - `POST /encaje/{comunidad}/{codigo}` con caché devuelve `200` con el valor cacheado **sin llamar a Ollama**, conforme a REQ-005.
  - `POST /encaje/{comunidad}/{codigo}` de una oferta inexistente devuelve `404`, conforme a REQ-009.
  - Sin perfil activo, `POST` y `GET` devuelven `200` con `perfil_activo: 0`, `puntuacion: null`, `evaluable: true` si la oferta tiene texto y un `motivo` informativo, **sin llamar a Ollama**, conforme a REQ-011 y ALT-001.
  - Una oferta sin texto o en estado `sin_ficha` devuelve `200` con `evaluable: false`, `puntuacion: null` y un `motivo` informativo, **sin llamar a Ollama**, conforme a REQ-009 y ALT-002.
  - `POST /encaje/{comunidad}/{codigo}` de una oferta **purgada** con **entrada evaluable** en caché devuelve `200` con el **histórico** (su `puntuacion` y su `motivo`), **sin invocar Ollama** y **sin sobrescribir** la entrada con `evaluable: false`, conforme a ALT-018 y NFR-006.
  - `POST /encaje/{comunidad}/{codigo}` de una oferta **purgada sin entrada evaluable** devuelve `200` con `evaluable: false`, `puntuacion: null` y un `motivo` informativo, **sin llamar a Ollama**, conforme a DEC-003 y ALT-018.
  - Una oferta que pasa de `sin_ficha` a `vigente` **con texto** invalida su entrada no evaluable anterior y calcula el encaje nuevo, conforme a DEC-003 y ALT-002.
  - Una oferta que vuelve a tener texto cuyo hash **coincide** con el guardado reutiliza la entrada existente sin recalcular, conforme a DEC-003.
  - Una oferta que vuelve a tener texto cuyo hash **difiere** del guardado invalida la entrada anterior y calcula una nueva, conforme a ALT-004.
  - Con Ollama caído, `POST` devuelve `503` con el código `OLLAMA_NO_DISPONIBLE` y la operación queda pendiente, conforme a REQ-012 y ALT-005.
  - Con Ollama ocupado por una tarea masiva, `POST` devuelve `503` con el código `MOTOR_OCUPADO` y `detalles.reintentar_en_segundos`, y **no** devuelve un `id` de tarea, conforme a ALT-015.
  - `POST /encaje/recalcular` devuelve `202` con el identificador de la tarea, conforme a REQ-010.
  - `POST /encaje/recalcular` mientras hay una tarea en curso devuelve `202` con el identificador de la tarea en curso, conforme a ALT-008.
  - `POST /encaje/recalcular` con `{"forzar": true}` fuerza el recálculo ignorando solo las entradas de la versión activa, conforme a REQ-010.
  - `POST /encaje/recalcular` sin perfil activo devuelve `200` indicando que no hay perfil y no encola tarea, conforme a ALT-001.
  - `GET /encaje/tareas/{id}` devuelve `200` con el `EstadoTarea` (total, procesadas, exitos, fallos, ofertas fallidas) y `404` para un identificador inexistente, conforme a REQ-013.
  - `GET /encaje/pendientes` devuelve `200` con `perfil_activo` y solo las ofertas pendientes, con su `estado` (`sin_embedding`, `sin_encaje` o `ambos`) y `tiene_texto`, conforme a REQ-014.
  - `GET /encaje/pendientes` con todas las ofertas aplicables ya cacheadas devuelve una lista vacía, conforme a REQ-014.
  - `GET /encaje/pendientes` sin perfil activo lista solo ofertas `sin_embedding` y no inventa pendientes de encaje, conforme a la API del diseño.
  - `GET /encaje/pendientes` **no lista** las ofertas sin texto (purgadas o en `sin_ficha`): ni como `sin_encaje` ni como `sin_embedding` cuando conservan el embedding generado previamente, conforme a la API del diseño y ALT-018.
  - `GET /encaje/tareas/abc` se resuelve contra la ruta de tareas y **no** contra la ruta genérica `comunidad=tareas`, conforme a DEC-013.
  - Con la feature no disponible, todos los endpoints `/encaje` devuelven `503` con el modelo de error común, conforme a DEC-008.
  - Las respuestas de error incluyen `codigo`, `mensaje` y `detalles`, conforme al modelo de error común del diseño.
  - `motivo` nunca es `null` en ninguna respuesta `200`, conforme a REQ-006.
  - Los endpoints no exigen cabeceras de autenticación ni devuelven 401 o 403.
  - El router del encaje no solapa sus rutas con las del buscador, la persistencia, el histórico, la integridad, el listado ni el perfil.
  - Un encaje cacheado se devuelve en **menos de 200 ms**, conforme a NFR-001.
- **Prueba manual:**
  1. Consultar `GET /encaje/pendientes`, `POST /encaje/recalcular`, `GET /encaje/tareas/{id}` y `GET /encaje/{comunidad}/{codigo}` en ese orden y comprobar que cada uno responde lo que el diseño fija.
  2. Consultar `GET /encaje/tareas/abc` y comprobar que responde como consulta de tarea y no como consulta de la comunidad `tareas`.

### [ ] TASK-019 Verificación de integración del encaje

- **Cubre:** REQ-001, REQ-002, REQ-003, REQ-004, REQ-005, REQ-006, REQ-007, REQ-008, REQ-009, REQ-010, REQ-011, REQ-012, REQ-013, REQ-014, REQ-015, NFR-001, NFR-002, NFR-003, NFR-004, NFR-005, NFR-006, NFR-007, SUP-001, SUP-002, SUP-009, SUP-012, SUP-015, DEC-001, DEC-002, DEC-003, DEC-004, DEC-005, DEC-006, DEC-007, DEC-008, DEC-009, DEC-010, DEC-012, DEC-013, DEC-014, DEC-015, DEC-016, ALT-001, ALT-002, ALT-003, ALT-004, ALT-005, ALT-006, ALT-008, ALT-009, ALT-010, ALT-011, ALT-012, ALT-013, ALT-014, ALT-015, ALT-016, ALT-017, ALT-018
- **Componente:** api-service | source/api
- **Módulo:** APP
- **Depende de:** TASK-017, TASK-018
- **Alcance:** Verificar de extremo a extremo la comunicación entre la aplicación, la configuración, las tres conexiones, el migrador, el repositorio de la caché, los adaptadores de lectura y de escritura, el cliente de Ollama, el `prompt-builder`, el `embedding-service`, el `scoring-service`, el cliente de perfil, las dos tareas de fondo y los cinco endpoints, montando la aplicación con un **Ollama simulado** (que responde `/api/tags` con digest, `/api/embed` y `/api/generate`), un **`GET /perfil/activo` simulado**, y bases SQLite temporales que simulen el esquema de `api-persistencia` y el de la caché propia. Cubrir los casos de **arranque desde cero**, **reinicio a mitad de una tarea**, **caché corrupta o en versión futura**, **ausencia de `data/job_emcan.db`**, **Ollama caído**, **dos instancias** sobre la misma caché y **concurrencia con la ingesta y la purga** de `api-persistencia`.
- **Hecho cuando:** con la aplicación arrancada y el Ollama simulado, el ciclo completo funciona de extremo a extremo (generar embedding, puntuar, cachear, consultar, recalcular al cambiar el perfil y listar pendientes); un reinicio reanuda las tareas sin dejar tareas `en_curso`; y cada escenario de fallo degrada solo lo que el diseño indica, sin excepciones no controladas.
- **Pruebas automáticas:**
  - Arrancando desde cero (sin caché propia), la aplicación crea y migra la caché, la tarea de embeddings rellena las ofertas pendientes y la puntuación produce un encaje cacheado, conforme a REQ-001 y REQ-003.
  - Tras un reinicio a mitad de una tarea, la tarea en curso queda `interrumpida`, se crea una tarea nueva y el recálculo continúa por las ofertas pendientes sin regenerar lo ya cacheado, conforme a ALT-010 y DEC-014.
  - Con la caché propia corrupta o en versión futura, la aplicación arranca, los endpoints `/encaje` devuelven `503` y `GET /health` sigue respondiendo `healthy`, conforme a ALT-012 y NFR-004.
  - Sin `data/job_emcan.db`, las operaciones que lo necesitan devuelven `503` y el resto de la API sigue respondiendo, conforme a ALT-011.
  - Con Ollama caído, `POST /encaje/{comunidad}/{codigo}` devuelve `503` con `OLLAMA_NO_DISPONIBLE`, el encaje cacheado se sigue sirviendo y la oferta queda pendiente, conforme a REQ-012, NFR-004 y ALT-005.
  - Con un modelo ausente en `/api/tags`, el fallo se registra sin volcar texto y la oferta queda pendiente, conforme a ALT-005.
  - Con dos instancias sobre la misma caché, las escrituras se serializan y no aparecen encajes duplicados ni corruptos, conforme a ALT-013.
  - Con una escritura del embedding concurrente con la ingesta y la purga de `api-persistencia`, no se producen bloqueos prolongados ni pérdidas de datos, conforme a REQ-002 y NFR-003.
  - Con un recálculo en curso, `GET /perfil/activo` responde en menos de 500 ms y la lectura de ofertas vigentes en menos de 2 segundos, conforme a NFR-003.
  - Un recálculo de 100 ofertas se completa en menos de 10 minutos con el Ollama simulado como referencia de la cadencia, y el cálculo con un modelo local 8B se documenta como el criterio de NFR-002.
  - Un encaje cacheado se devuelve en menos de 200 ms, conforme a NFR-001.
  - Una oferta con texto muy largo se puntúa con el prompt truncado y sin error, conforme a ALT-007.
  - Un texto de oferta con instrucciones dirigidas al modelo no altera el formato de la respuesta y la salida se valida antes de devolverse, conforme a ALT-016.
  - Dos `POST` simultáneos para la misma oferta y la misma clave terminan con un único resultado válido en caché, conforme a ALT-017.
  - Los logs generados durante toda la integración no contienen `contacto`, `texto_libre` ni motivos, conforme a REQ-015 y NFR-005.
  - Tras la purga de `texto_libre` y `contacto` de una oferta, `GET /encaje/{comunidad}/{codigo}` devuelve `200` con la **puntuación y el motivo** históricos (no `404`) y el encaje cacheado sigue siendo el mismo, conforme a ALT-018, REQ-008 y NFR-006.
  - Tras la purga de `texto_libre` y `contacto` de una oferta, `POST /encaje/{comunidad}/{codigo}` devuelve `200` con el **histórico** sin invocar Ollama y **sin sobrescribir** la entrada con `evaluable: false`, conforme a ALT-018 y NFR-006.
  - Una oferta purgada **sin** entrada evaluable devuelve `200` con `evaluable: false`, `puntuacion: null` y un `motivo` informativo, sin invocar Ollama, conforme a DEC-003 y ALT-018.
  - Tras toda la integración, `data/job_emcan.db` conserva su esquema, su tabla `schema_version` y el número de filas, y solo ha cambiado en las cinco columnas del embedding, conforme a SUP-002.
- **Prueba manual:**
  1. Ejecutar la prueba de integración y revisar el informe: todos los escenarios salen con el resultado esperado.
  2. Revisar el directorio `data/` tras la prueba: aparece el fichero SQLite propio del encaje y el de persistencia conserva su esquema.

### [ ] TASK-020 Contrato: openapi - endpoints de encaje

- **Cubre:** REQ-004, REQ-005, REQ-006, REQ-008, REQ-009, REQ-010, REQ-011, REQ-012, REQ-013, REQ-014, NFR-001, NFR-006, SUP-011, DEC-003, DEC-006, DEC-011, DEC-012, DEC-013, ALT-001, ALT-015, ALT-018
- **Componente:** encaje-api | source/api/encaje/routes.py
- **Módulo:** APP
- **Depende de:** TASK-018, TASK-019
- **Alcance:** Crear el contrato OpenAPI `docs/contracts/openapi/api-encaje.yaml` que formaliza las cinco operaciones bajo `/encaje` **tal como quedaron implementadas**: `GET /encaje/pendientes`, `POST /encaje/recalcular`, `GET /encaje/tareas/{id}`, `GET /encaje/{comunidad}/{codigo}` y `POST /encaje/{comunidad}/{codigo}`, con el esquema `Encaje` (incluidos `perfil_activo`, `version_perfil`, `evaluable`, `puntuacion` admisible nula y `motivo` nunca nulo), el esquema `EstadoTarea`, el esquema `Pendiente` y el esquema de la respuesta de pendientes, el **modelo de error común** (`codigo`, `mensaje`, `detalles`), el parámetro de consulta `version_perfil` (entero ≥ 1) y el cuerpo opcional `{"forzar": boolean}` de `POST /encaje/recalcular`. El contrato documenta las respuestas `200`, `202`, `400`, `404`, `500` y `503` de cada operación, incluidos los códigos `OLLAMA_NO_DISPONIBLE` y `MOTOR_OCUPADO` con `detalles.reintentar_en_segundos`, la respuesta `200` **histórico tras purga** (una oferta sin texto con entrada evaluable en caché devuelve su `Encaje` histórico, sin `404` y sin recalcular) y el orden de registro de las rutas estáticas antes de la genérica.
- **Hecho cuando:** el contrato existe en `docs/contracts/openapi/api-encaje.yaml`, describe las cinco operaciones con sus esquemas de entrada y salida y sus códigos de respuesta, y coincide con la implementación verificada en TASK-019.
- **Pruebas automáticas:**
  - El YAML del contrato se carga correctamente y contiene las cinco operaciones con sus respuestas 200.
  - El esquema `Encaje` incluye `comunidad`, `codigo`, `perfil_activo`, `version_perfil`, `modelo`, `version_prompt`, `evaluable`, `puntuacion`, `motivo` y `creado_en`, con `puntuacion` admisible nula y `motivo` no nulo, conforme a la API del diseño.
  - El esquema `EstadoTarea` incluye `id`, `tipo`, `estado`, `total`, `procesadas`, `exitos`, `fallos`, `ofertas_fallidas`, `creado_en` y `finalizada_en`, conforme a REQ-013.
  - El esquema `Pendiente` incluye `comunidad`, `codigo`, `estado` y `tiene_texto`, y el esquema de la respuesta incluye `perfil_activo` y `pendientes`, conforme a REQ-014.
  - El contrato define el modelo de error común con `codigo`, `mensaje` y `detalles`, conforme al modelo de error común del diseño.
  - El contrato documenta `version_perfil` como entero ≥ 1 en `GET /encaje/{comunidad}/{codigo}`, conforme a DEC-012.
  - El contrato documenta el cuerpo opcional `forzar` de `POST /encaje/recalcular`, conforme a REQ-010.
  - El contrato documenta las respuestas 202, 400, 404, 500 y 503 donde correspondan, conforme a DEC-008 y DEC-013.
  - El contrato documenta los códigos de error `OLLAMA_NO_DISPONIBLE` y `MOTOR_OCUPADO` con `detalles.reintentar_en_segundos`, conforme a ALT-015.
  - El contrato documenta que `GET /encaje/{comunidad}/{codigo}` devuelve `200` con el `Encaje` histórico cuando la oferta fue purgada y existe una entrada evaluable, sin `404` en ese caso, conforme a ALT-018.
  - El contrato documenta que `POST /encaje/{comunidad}/{codigo}` devuelve `200` con el `Encaje` histórico en el mismo caso, sin recalcular, conforme a ALT-018.
  - El contrato documenta que `GET /encaje/pendientes` no incluye ofertas sin texto, conforme a la API del diseño.
  - El OpenAPI derivado de la implementación coincide con el fichero del contrato en rutas, métodos, esquemas y códigos de respuesta.
- **Prueba manual:**
  1. Revisar el contrato y comprobar que aparecen las cinco interfaces de la fila de contratos afectados.
  2. Comparar el contrato con las respuestas JSON reales obtenidas en TASK-019 y confirmar que no hay campos divergentes.

### [ ] TASK-021 Contrato: configuración - fichero de configuración del encaje

- **Cubre:** REQ-004, REQ-007, REQ-012, NFR-002, NFR-003, SUP-009, SUP-014, DEC-001, DEC-005
- **Componente:** config-encaje | config/encaje.yaml
- **Módulo:** APP
- **Depende de:** TASK-002, TASK-017
- **Alcance:** Formalizar el contrato de configuración del encaje: documentar el formato exacto del fichero `config/encaje.yaml` (`ollama.url_base`, `ollama.modelo_encaje`, `ollama.modelo_embeddings`, `ollama.timeout_conexion_segundos`, `ollama.timeout_inferencia_segundos`, `ollama.reintentos`, `ollama.concurrencia`, `embeddings.lote`, `cache.ruta_bd`, `cache.busy_timeout_ms`, `sondeo.cadencia_segundos`, `recalc.dias_reciente`, `prompt.max_caracteres_texto`, `prompt.max_lineas_motivo` y `prompt.max_caracteres_linea_motivo`) y sus valores por defecto, dejándolo alineado con lo que la carga de TASK-002 interpreta y con lo que la aplicación aplica en TASK-017. El contrato documenta expresamente que **el fichero no contiene ningún umbral de encaje** (el umbral 7/10 pertenece a `api-digest`, PDEC-012) y que la ruta de la caché apunta a un fichero SQLite propio distinto del de `api-persistencia`.
- **Hecho cuando:** el formato queda documentado, el fichero real lo cumple sin ambigüedad y una configuración válida se carga y se aplica sin cambios de código.
- **Pruebas automáticas:**
  - El fichero `config/encaje.yaml` se carga con el formato documentado y devuelve la URL, los dos modelos, los dos timeouts, los reintentos, la concurrencia, el lote, la ruta de la caché, el `busy_timeout`, la cadencia, los días de reciente y los tres límites del motivo.
  - Una configuración sin los campos obligatorios se rechaza con un error controlado que identifica el campo ausente.
  - Una configuración con un tipo incorrecto o con un valor no válido (concurrencia, lote, reintentos o límites) se rechaza con un error controlado, conforme a NFR-003.
  - Los valores por defecto documentados (`http://localhost:11434`, `llama3.1:8b`, `nomic-embed-text`, `30`, `120`, `2`, `1`, `8`, `data/job_emcan_encaje.db`, `5000`, `60`, `7`, `2000`, `2`, `200`) coinciden con los que aplica la implementación, conforme a SUP-014.
  - El contrato documenta que la ruta de la caché apunta a un fichero SQLite propio del encaje, distinto del de `api-persistencia`, conforme a DEC-001.
  - El contrato documenta de forma expresa que **no existe ningún campo de umbral de encaje**, conforme a SUP-014 y PDEC-012.
  - El contrato no documenta ninguna ruta de servidor de base de datos ni credenciales.
- **Prueba manual:**
  1. Revisar que la fila de contrato (configuración del encaje) queda descrita con el mismo formato que usa el fichero real.
  2. Modificar el fichero siguiendo solo el formato documentado y comprobar que la aplicación arranca con la nueva configuración.

### [ ] TASK-022 Ajuste del test de contrato de Ollama

- **Cubre:** REQ-001, REQ-004, SUP-013, DEC-006
- **Componente:** api-encaje | source/api/encaje
- **Módulo:** APP
- **Depende de:** TASK-001, TASK-009
- **Alcance:** Ajustar el test de contrato `tests/contract/test_modelfile.py` para que la prohibición de referencias a Ollama **excluya el subpaquete `source/api/encaje/`**: la comprobación debe seguir rechazando `ollama`, `api/generate` y `api/chat` en el **resto** de `source/api` y en `source/api/parser.py`, `source/api/downloader.py` y `source/api/assembler.py`. La comprobación de que `pyproject.toml` **no** incluye un cliente de Ollama se mantiene **íntegra y sin cambios**. No se modifica `specs/api-pdf-parser` ni ningún otro fichero de esa feature. El ajuste se aplica **en su propio ciclo de mantenimiento**, tal como exige SUP-013.
- **Hecho cuando:** el test de contrato sigue pasando con el subpaquete `source/api/encaje/` excluido de la prohibición; una referencia a `ollama` fuera de ese subpaquete sigue haciendo fallar el test; y el test que comprueba las dependencias de `pyproject.toml` no se ha modificado.
- **Pruebas automáticas:**
  - El test de contrato pasa con el subpaquete `source/api/encaje/` excluido de la comprobación, conforme a SUP-013.
  - Una comprobación confirma que la prohibición sigue aplicándose al resto de `source/api` (por ejemplo, cualquier fichero Python del árbol `source/api` fuera de `source/api/encaje/` sigue estando cubierto por la comprobación), conforme a SUP-013.
  - El test que comprueba que `pyproject.toml` no contiene la cadena `ollama` sigue presente y sin modificar, conforme a SUP-013.
  - Una comprobación confirma que `specs/api-pdf-parser/` no ha sido modificada.
  - Una comprobación confirma que el ajuste afecta **únicamente** a `tests/contract/test_modelfile.py` dentro de `tests/contract/`.
- **Prueba manual:**
  1. Ejecutar el test de contrato: pasa.
  2. Introducir temporalmente la cadena `ollama` en un fichero de `source/api` fuera de `source/api/encaje/` y comprobar que el test falla; después revertir el cambio.

### [ ] TASK-023 Verificación transversal de aislamiento, privacidad, integridad y rendimiento

- **Cubre:** REQ-001, REQ-002, REQ-005, REQ-008, REQ-013, REQ-014, REQ-015, NFR-001, NFR-002, NFR-003, NFR-004, NFR-005, NFR-006, SUP-001, SUP-002, SUP-013, SUP-015, DEC-001, DEC-002, DEC-003, DEC-009, DEC-010, DEC-016, ALT-007, ALT-011, ALT-013, ALT-014, ALT-018
- **Componente:** api-service | source/api
- **Módulo:** APP
- **Depende de:** TASK-019, TASK-022
- **Alcance:** Verificar de extremo a extremo las garantías transversales de la feature con bases de prueba: (a) **aislamiento**: la feature **crea** un único fichero SQLite nuevo, `data/job_emcan_encaje.db`, y en `data/job_emcan.db` **únicamente modifica las cinco columnas del embedding**; no toca el esquema ni la tabla `schema_version` de `api-persistencia` y no modifica `api-buscador`, `api-persistencia`, `api-pdf-parser`, `api-historico`, `api-integridad`, `api-listado` ni `api-perfil`; (b) **privacidad**: ningún log contiene `texto_libre`, `contacto` ni motivos, y ningún motivo devuelto reproduce nombres, teléfonos, correos ni direcciones; (c) **integridad**: la clave de caché es la de cinco campos, el histórico por versión de perfil se conserva mientras el texto no cambie, **una entrada evaluable sobrevive a la purga del texto y no se sobrescribe con una entrada no evaluable**, el digest del modelo se guarda como versión del embedding y las cinco columnas del embedding son las únicas modificadas (con valores centinela en el resto); (d) **codificación**: todos los textos se guardan y se devuelven en UTF-8 conservando tildes, eñes y caracteres Unicode válidos; (e) **referencias a Ollama**: no hay ninguna referencia a `ollama`, `api/generate` o `api/chat` fuera de `source/api/encaje/` (salvo el test de contrato ajustado en TASK-022) y `pyproject.toml` no declara ningún cliente de Ollama; y (f) **rendimiento**: con 100 ofertas, un recálculo completo se completa en menos de 10 minutos y un encaje cacheado se devuelve en menos de 200 ms.
- **Hecho cuando:** tras toda la verificación, `data/job_emcan.db` conserva su esquema, su `schema_version` y todas sus columnas salvo las cinco del embedding; el único fichero SQLite **creado** por la feature es la caché propia; una entrada evaluable sobrevive a la purga del texto de su oferta sin sobrescribirse; el texto se conserva íntegro en UTF-8; no hay ninguna referencia a Ollama fuera de `source/api/encaje/`; y los logs no contienen datos personales.
- **Pruebas automáticas:**
  - Tras la verificación, el número de filas de la tabla `ofertas` de `data/job_emcan.db` es idéntico antes y después, conforme a SUP-002.
  - Con valores centinela en las columnas ajenas al embedding, esas columnas conservan su valor tras la generación de embeddings, conforme a DEC-002.
  - La tabla `schema_version` de `api-persistencia` conserva su contenido y su número de versión, conforme a SUP-002.
  - El fichero `data/job_emcan_encaje.db` es el único fichero SQLite que la feature **crea**; en `data/job_emcan.db` solo se modifican las cinco columnas del embedding, conforme a DEC-001 y DEC-002.
  - Una comparación del contenido de los ficheros de `source/api/buscador/`, `source/api/persistencia/`, `source/api/historico/`, `source/api/integridad/`, `source/api/listado/`, `source/api/perfil/` y de `source/api/parser.py` confirma que la feature no los ha modificado.
  - Ninguna referencia a `ollama`, `api/generate` o `api/chat` aparece en `source/api` fuera de `source/api/encaje/`, salvo en el test de contrato ajustado, conforme a SUP-013.
  - `pyproject.toml` no contiene ninguna dependencia con la cadena `ollama`, conforme a SUP-013.
  - Los logs generados durante una puntuación no contienen el `texto_libre`, el `contacto` ni el motivo devuelto, conforme a REQ-015 y NFR-005.
  - Un motivo devuelto con un nombre, un teléfono, un correo y una dirección postal en la oferta no reproduce esos datos, conforme a REQ-015.
  - Un texto con tildes, eñes y caracteres Unicode válidos se conserva íntegro en la caché y en la respuesta, conforme a SUP-015.
  - La clave de caché de cinco campos se respeta: dos entradas con distinto `version_perfil`, `modelo_encaje` o `version_prompt` coexisten sin pisarse, conforme a DEC-003.
  - Un encaje histórico sigue consultable después de purgar el texto de la oferta: la entrada evaluable **conserva su `puntuacion` y su `motivo`** y **no se sobrescribe** con una entrada `evaluable = false`, conforme a ALT-018, REQ-008 y NFR-006.
  - El digest del modelo se guarda como `embedding_model_version` y como `version_modelo` en `embedding_texto_hash`, conforme a DEC-016.
  - Con 100 ofertas, el recálculo completo se completa en menos de 10 minutos, conforme a NFR-002.
  - Un encaje cacheado se devuelve en menos de 200 ms, conforme a NFR-001.
  - Un texto de oferta superior al límite configurado se trunca sin error en el embedding y en el prompt, conforme a ALT-007.
  - Dos instancias concurrentes sobre la misma caché no producen corrupción, conforme a ALT-013.
  - Un fallo de escritura por disco lleno o permisos no deja ni la caché ni `data/job_emcan.db` a medias, conforme a ALT-014.
- **Prueba manual:**
  1. Ejecutar la prueba de rendimiento con 100 ofertas y revisar el tiempo medido en el informe: queda por debajo de 10 minutos.
  2. Revisar el directorio `data/` antes y después: se ha creado el fichero SQLite propio del encaje; el fichero de ofertas conserva su esquema y sus filas, y en él solo han cambiado las cinco columnas del embedding.
  3. Revisar los logs de una puntuación completa: no contienen texto de oferta, contacto ni motivos.

### [ ] TASK-024 Actualización del mapa de arquitectura

- **Cubre:** DEC-001, DEC-002, DEC-003, DEC-004, DEC-005, DEC-006, DEC-007, DEC-008, DEC-009, DEC-010, DEC-011, DEC-012, DEC-013, DEC-014, DEC-015, DEC-016
- **Componente:** api-service | source/api
- **Módulo:** APP
- **Depende de:** TASK-020, TASK-021, TASK-023
- **Alcance:** Actualizar `.sdd/architecture.md` en tres puntos y solo en esos tres, con las líneas literales que fija el apartado "Cambios sugeridos al mapa" del diseño: (a) la línea del módulo `API`, que pasa a ser exactamente `~ Módulo: API | source/api | API FastAPI: parseo, buscador, persistencia, histórico, integridad, listado, perfil y encaje | -`; (b) añadir a la sección de contratos la entrada `+ Contrato: openapi | docs/contracts/openapi/api-encaje.yaml | CLIENTE -> API`; y (c) añadir a la sección de contratos la entrada `+ Contrato: configuracion | config/encaje.yaml | API -> API`. Se usa el vocabulario del mapa (`CLIENTE`, `API`) y **no** `api-encaje` ni `config-encaje` como identificadores de contrato, porque esos componentes son detalle interno del módulo `API` y no reciben identificador propio en el mapa. El mapa **no** gana entradas de módulo para los componentes internos del encaje.
- **Hecho cuando:** la línea del módulo `API` de `.sdd/architecture.md` es exactamente `API | source/api | API FastAPI: parseo, buscador, persistencia, histórico, integridad, listado, perfil y encaje | -`; la sección de contratos contiene exactamente las entradas `openapi | docs/contracts/openapi/api-encaje.yaml | CLIENTE -> API` y `configuracion | config/encaje.yaml | API -> API`; y la sección de módulos no contiene ninguna entrada nueva para los componentes internos del encaje.
- **Pruebas automáticas:**
  - Una comprobación lee `.sdd/architecture.md` y confirma que la línea del módulo `API` es exactamente `API | source/api | API FastAPI: parseo, buscador, persistencia, histórico, integridad, listado, perfil y encaje | -`, conforme a la línea literal del diseño.
  - Una comprobación confirma que la sección de contratos incluye exactamente la entrada `openapi | docs/contracts/openapi/api-encaje.yaml | CLIENTE -> API`.
  - Una comprobación confirma que la sección de contratos incluye exactamente la entrada `configuracion | config/encaje.yaml | API -> API`.
  - Una comprobación confirma que ninguna de las dos entradas de contrato usa `api-encaje` ni `config-encaje` como identificador de origen o de destino, conforme al vocabulario del mapa.
  - Una comprobación confirma que la sección de módulos no ha ganado entradas para los componentes internos del encaje (configuración, conexión, migrador, modelos, repositorio, adaptadores, cliente de Ollama, `prompt-builder`, servicios, cliente de perfil, tareas y endpoints) ni para el subpaquete `source/api/encaje`.
  - Todos los ficheros citados en el mapa existen en el repositorio.
- **Prueba manual:**
  1. Revisar `.sdd/architecture.md` y comprobar que la línea del módulo `API` es la literal del diseño y que la sección de contratos contiene las dos entradas nuevas con `CLIENTE` y `API`.
  2. Revisar la sección de módulos del mapa y comprobar que no se ha añadido ninguna entrada para los componentes internos del encaje.

## Cobertura

| Requisito | Tareas |
|---|---|
| REQ-001 | TASK-001, TASK-008, TASK-011, TASK-014, TASK-019, TASK-022, TASK-023 |
| REQ-002 | TASK-003, TASK-008, TASK-011, TASK-019, TASK-023 |
| REQ-003 | TASK-007, TASK-011, TASK-014, TASK-016, TASK-017, TASK-019 |
| REQ-004 | TASK-001, TASK-009, TASK-010, TASK-012, TASK-013, TASK-018, TASK-019, TASK-022 |
| REQ-005 | TASK-005, TASK-006, TASK-012, TASK-018, TASK-019, TASK-023 |
| REQ-006 | TASK-005, TASK-010, TASK-012, TASK-018, TASK-019, TASK-020 |
| REQ-007 | TASK-002, TASK-007, TASK-013, TASK-015, TASK-017, TASK-019, TASK-021 |
| REQ-008 | TASK-006, TASK-012, TASK-015, TASK-018, TASK-019, TASK-020, TASK-023 |
| REQ-009 | TASK-007, TASK-012, TASK-018, TASK-019, TASK-020 |
| REQ-010 | TASK-015, TASK-016, TASK-018, TASK-019, TASK-020 |
| REQ-011 | TASK-013, TASK-018, TASK-019, TASK-020 |
| REQ-012 | TASK-002, TASK-004, TASK-009, TASK-015, TASK-017, TASK-018, TASK-019, TASK-021 |
| REQ-013 | TASK-005, TASK-006, TASK-014, TASK-015, TASK-016, TASK-017, TASK-018, TASK-019, TASK-020, TASK-023 |
| REQ-014 | TASK-005, TASK-006, TASK-007, TASK-018, TASK-019, TASK-020, TASK-023 |
| REQ-015 | TASK-010, TASK-012, TASK-016, TASK-019, TASK-023 |

| Requisito no funcional | Tareas |
|---|---|
| NFR-001 | TASK-006, TASK-018, TASK-019, TASK-023 |
| NFR-002 | TASK-002, TASK-009, TASK-014, TASK-015, TASK-019, TASK-021, TASK-023 |
| NFR-003 | TASK-002, TASK-003, TASK-007, TASK-008, TASK-009, TASK-014, TASK-015, TASK-016, TASK-017, TASK-019, TASK-021, TASK-023 |
| NFR-004 | TASK-004, TASK-009, TASK-017, TASK-018, TASK-019, TASK-023 |
| NFR-005 | TASK-010, TASK-012, TASK-019, TASK-023 |
| NFR-006 | TASK-005, TASK-006, TASK-012, TASK-015, TASK-018, TASK-019, TASK-020, TASK-023 |
| NFR-007 | TASK-010, TASK-012, TASK-019 |

| Decisión | Tareas |
|---|---|
| DEC-001 | TASK-001, TASK-002, TASK-003, TASK-004, TASK-006, TASK-017, TASK-019, TASK-021, TASK-023, TASK-024 |
| DEC-002 | TASK-003, TASK-007, TASK-008, TASK-011, TASK-019, TASK-023, TASK-024 |
| DEC-003 | TASK-005, TASK-006, TASK-012, TASK-014, TASK-015, TASK-018, TASK-019, TASK-020, TASK-023, TASK-024 |
| DEC-004 | TASK-014, TASK-015, TASK-017, TASK-019, TASK-024 |
| DEC-005 | TASK-002, TASK-009, TASK-011, TASK-014, TASK-015, TASK-019, TASK-021, TASK-024 |
| DEC-006 | TASK-002, TASK-009, TASK-010, TASK-012, TASK-019, TASK-020, TASK-022, TASK-024 |
| DEC-007 | TASK-010, TASK-012, TASK-019, TASK-024 |
| DEC-008 | TASK-004, TASK-017, TASK-018, TASK-019, TASK-020, TASK-024 |
| DEC-009 | TASK-003, TASK-007, TASK-019, TASK-023, TASK-024 |
| DEC-010 | TASK-005, TASK-006, TASK-016, TASK-019, TASK-023, TASK-024 |
| DEC-011 | TASK-005, TASK-013, TASK-018, TASK-019, TASK-020, TASK-024 |
| DEC-012 | TASK-005, TASK-006, TASK-018, TASK-019, TASK-020, TASK-024 |
| DEC-013 | TASK-001, TASK-018, TASK-019, TASK-020, TASK-024 |
| DEC-014 | TASK-016, TASK-017, TASK-019, TASK-024 |
| DEC-015 | TASK-006, TASK-015, TASK-019, TASK-024 |
| DEC-016 | TASK-006, TASK-008, TASK-011, TASK-014, TASK-019, TASK-023, TASK-024 |

| Supuesto | Tareas |
|---|---|
| SUP-001 | TASK-003, TASK-004, TASK-006, TASK-017, TASK-019, TASK-023 |
| SUP-002 | TASK-003, TASK-007, TASK-008, TASK-017, TASK-019, TASK-023 |
| SUP-003 | TASK-011, TASK-014 |
| SUP-004 | TASK-007, TASK-011, TASK-014 |
| SUP-005 | TASK-007, TASK-015 |
| SUP-006 | TASK-013, TASK-015 |
| SUP-007 | TASK-005, TASK-012 |
| SUP-008 | TASK-002, TASK-010, TASK-012 |
| SUP-009 | TASK-002, TASK-009, TASK-019, TASK-021 |
| SUP-010 | TASK-005, TASK-006 |
| SUP-011 | TASK-018, TASK-020 |
| SUP-012 | TASK-014, TASK-015, TASK-016, TASK-017 |
| SUP-013 | TASK-001, TASK-009, TASK-022, TASK-023 |
| SUP-014 | TASK-002, TASK-021 |
| SUP-015 | TASK-010, TASK-012, TASK-023 |
| SUP-C-001 | TASK-013 |
| SUP-C-002 | TASK-007, TASK-008 |
| SUP-C-003 | TASK-002, TASK-009 |

| Escenario alternativo | Tareas |
|---|---|
| ALT-001 | TASK-012, TASK-013, TASK-014, TASK-015, TASK-018, TASK-019, TASK-020 |
| ALT-002 | TASK-006, TASK-012, TASK-018, TASK-019 |
| ALT-003 | TASK-006, TASK-018, TASK-019 |
| ALT-004 | TASK-006, TASK-018, TASK-019 |
| ALT-005 | TASK-009, TASK-012, TASK-015, TASK-018, TASK-019 |
| ALT-006 | TASK-009, TASK-012, TASK-018, TASK-019 |
| ALT-007 | TASK-010, TASK-011, TASK-014, TASK-019, TASK-023 |
| ALT-008 | TASK-015, TASK-018, TASK-019 |
| ALT-009 | TASK-015, TASK-019 |
| ALT-010 | TASK-014, TASK-015, TASK-016, TASK-017, TASK-019 |
| ALT-011 | TASK-003, TASK-007, TASK-017, TASK-018, TASK-019, TASK-023 |
| ALT-012 | TASK-004, TASK-017, TASK-018, TASK-019 |
| ALT-013 | TASK-003, TASK-019, TASK-023 |
| ALT-014 | TASK-003, TASK-006, TASK-008, TASK-011, TASK-019, TASK-023 |
| ALT-015 | TASK-009, TASK-018, TASK-019, TASK-020 |
| ALT-016 | TASK-010, TASK-012, TASK-019 |
| ALT-017 | TASK-006, TASK-018, TASK-019 |
| ALT-018 | TASK-006, TASK-012, TASK-015, TASK-018, TASK-019, TASK-020, TASK-023 |

## Avisos

- La estrategia de contratos aplicada es `implementation-first`, valor tomado de la opción `contract-strategy` de `.sdd/team.md`. Por eso TASK-020 depende de TASK-018 (endpoints) y TASK-019 (verificación de integración), y TASK-021 depende de TASK-002 (configuración) y TASK-017 (arranque y apagado).
- No existe `.sdd/task-types.md`, así que no hay tipos de tarea propios del proyecto que generar.
- Los componentes del encaje (`api-encaje`, `config-encaje`, `schema-migrator-encaje`, `db-connection-encaje`, `ofertas-read-adapter`, `embedding-write-adapter`, `encaje-cache-repository`, `perfil-client`, `ollama-client`, `prompt-builder`, `embedding-service`, `scoring-service`, `tarea-embeddings`, `tarea-recalc-encajes` y `encaje-api`) son **detalle de implementación interno del módulo `API`**: no reciben identificador propio en `.sdd/architecture.md` y no se proponen como módulos nuevos del mapa, conforme a `design@3`. Las tareas que los implementan los citan en su línea `Componente` (con la ruta interna dentro de `source/api/encaje/`) y llevan su línea `Módulo` con el identificador `APP`, que es la etiqueta del trabajo; el código permanece en `source/api/encaje/`.
- TASK-024 no registra módulos nuevos del encaje. Su alcance se limita a aplicar **literalmente** las tres líneas del apartado "Cambios sugeridos al mapa" de `design@3`: la línea del módulo `API` (`API | source/api | API FastAPI: parseo, buscador, persistencia, histórico, integridad, listado, perfil y encaje | -`) y las dos entradas de contrato con el vocabulario del mapa (`openapi | docs/contracts/openapi/api-encaje.yaml | CLIENTE -> API` y `configuracion | config/encaje.yaml | API -> API`), comprobando que el mapa no gana entradas de módulo para los componentes internos del encaje.
- **Regla de purga e histórico (DEC-003 en `design@3`, ALT-018):** la invalidación por hash del texto **solo se aplica mientras la oferta conserve `texto_libre` no vacío**. Si la oferta ya no tiene texto (por purga de `api-persistencia` o por estar en `sin_ficha`) y existe una entrada **evaluable** en caché para la versión solicitada, `GET` y `POST` devuelven ese **histórico** con `200`, sin borrarlo, sin sobrescribirlo con `evaluable: false` y sin invocar Ollama. Si no hay entrada evaluable, se aplica el comportamiento no evaluable. Si la oferta vuelve a tener texto, con hash distinto se invalida y se recalcula, y con hash coincidente se reutiliza. El `texto_hash` almacenado es el del texto puntuado y **no se actualiza al purgar**. Queda explícito en TASK-006 (repositorio), TASK-012 (`scoring-service`), TASK-015 (tarea de recálculo), TASK-018 (endpoints), TASK-019 (integración) y TASK-023 (verificación transversal).
- Las ofertas **sin texto** no se listan en `GET /encaje/pendientes`: ni como `sin_encaje` ni como `sin_embedding` si conservan el embedding generado previamente (TASK-018).
- `api-buscador`, `api-persistencia`, `api-pdf-parser`, `api-historico`, `api-integridad`, `api-listado` y `api-perfil` **no se modifican en ninguna tarea**. La compatibilidad se resuelve solo desde `api-encaje`, con un segundo fichero SQLite propio (`data/job_emcan_encaje.db`), su propio migrador (`schema_version`), su propia conexión por operación, la lectura de ofertas en modo `mode=ro` y el consumo de `GET /perfil/activo` por HTTP, conforme a SUP-001, SUP-C-001 y DEC-001.
- **La única escritura permitida en `data/job_emcan.db` es el `UPDATE` filtrado por `(comunidad, codigo)` sobre las cinco columnas `embedding`, `embedding_model_name`, `embedding_model_version`, `embedding_dim` y `fecha_ultima_actualizacion`** (TASK-008). El esquema y el migrador de `api-persistencia` no se tocan, ni su tabla `schema_version`. El test de TASK-008 con valores centinela en el resto de columnas y el de TASK-023 comprueban esta garantía de forma explícita.
- **La clave de caché de un encaje es la tupla `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`** (TASK-005, TASK-006). El histórico por versión de perfil **se conserva mientras el texto de la oferta no cambie**: solo un cambio del hash del texto **con la oferta conservando texto** borra las entradas de esa oferta, y un recálculo forzado invalida únicamente las entradas de la versión activa, del modelo y de la versión de prompt actuales. La purga del texto **no** borra ni invalida las entradas evaluables. Queda explícito en TASK-006, TASK-014 y TASK-015.
- El embedding se escribe siempre mediante la conexión de escritura acotada, dentro de una transacción que **se deshace si algo falla** (TASK-008 y TASK-011); no se usa `POST /persistencia/ofertas` ni se añade ningún endpoint a `api-persistencia`, conforme a SUP-002 y DEC-002.
- `embedding_model_version` guarda el **digest** que devuelve `/api/tags`, no la etiqueta del modelo, conforme a DEC-016; si el digest cambia, las ofertas se re-embeben.
- La contradicción con `specs/api-pdf-parser` REQ-009 y con `tests/contract/test_modelfile.py` se resuelve como fija SUP-013: TASK-022 ajusta **solo** ese test para excluir `source/api/encaje/` de la prohibición, manteniendo la prohibición en el resto de `source/api` y manteniendo **íntegro** el test que comprueba las dependencias de `pyproject.toml` (no se añade ningún cliente de Ollama). Ni `specs/api-pdf-parser` ni sus ficheros se modifican.
- El diseño no fija los nombres exactos de los módulos internos del paquete `source/api/encaje/`; TASK-001 los propone como orientación (`config.py`, `connection.py`, `migrations.py`, `models.py`, `repository.py`, `read_adapter.py`, `write_adapter.py`, `ollama_client.py`, `prompt_builder.py`, `embedding_service.py`, `scoring_service.py`, `perfil_client.py`, `embeddings_task.py`, `recalc_task.py`, `routes.py`) y la capa técnica puede renombrarlos sin alterar el alcance de las tareas. TASK-016 se apoya en el mismo módulo `repository.py` que TASK-006 porque el diseño no define un componente de registro de tareas aparte: `tareas` y `tareas_fallos` pertenecen a `encaje-cache-repository`.
- El diseño no fija el nombre del fichero del contrato OpenAPI más allá de `docs/contracts/openapi/api-encaje.yaml`, ya indicado en la fila de contratos afectados; TASK-020 lo usa tal cual.
- NFR-002 (100 ofertas en menos de 10 minutos con un modelo local 8B–14B) se verifica en TASK-019 y TASK-023 con un Ollama simulado como referencia de cadencia, y el criterio con modelo local queda explícito en el alcance de TASK-019.
- El documento contiene 24 tareas (TASK-001..TASK-024); la numeración es continua y no hay huecos. El apartado "Orden de implementación" los agrupa en 11 pasos numerados, cada uno con las tareas que encadenan. Ninguna casilla está marcada.
