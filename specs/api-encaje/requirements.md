# Requisitos: api-encaje

Estado: aprobado
Revisión: 3
Verificación: correcta

## Contexto

Esta feature especifica la puntuación de encaje de cada oferta contra el perfil de búsqueda versionado, cubriendo **FUN-010** (encaje explicado, puntuación y motivo en dos líneas, cacheado por oferta y versión de perfil, modelo local vía Ollama) y dejando lista la base de **FUN-011** (embeddings generados al entrar la oferta y conservados tras la purga, según **PDEC-019**). También cubre el recálculo de encajes al cambiar el perfil descrito en **FUN-012** y **PDEC-009**.

`api-encaje` es la primera consumidora de la versión activa de `api-perfil` y la primera feature del proyecto que invoca un modelo local de Ollama. Esto contradice la restricción de `specs/api-pdf-parser` **REQ-009** y el test `tests/contract/test_modelfile.py`, que prohíben referencias a Ollama en la API. Esa contradicción se declara como un cambio legítimo de alcance de una feature posterior: `api-pdf-parser` entregó un `Modelfile` de referencia para uso futuro, y `api-encaje` es ese uso futuro. La gestión concreta del test y de la restricción aprobada se recoge en **SUP-013**.

## Fuera de alcance

- Interfaz de usuario (`app-interfaz`).
- Digest diario por Telegram y avisos por oferta (**FUN-004**, **PDEC-004**, **PDEC-010**); queda para `api-digest`.
- Estados de candidatura (`me interesa`, `inscrito`, `entrevista`, `descartada`), notas y recordatorios (`api-candidaturas`).
- Búsqueda semántica propiamente dicha: esta feature solo genera y conserva embeddings; no expone endpoint de búsqueda por similitud (**FUN-011** es futuro).
- Modificación de `api-perfil`, `api-persistencia` ni de sus especificaciones aprobadas.
- Autenticación y autorización.
- Uso comercial, despliegue en red o servicios externos de IA.

## Requisitos funcionales

### REQ-001 Generar embedding de una oferta al entrar

- **Requisito:** Cuando una oferta con `texto_libre` no vacío pasa a estado `vigente`, el sistema deberá generar su embedding con el modelo de embeddings configurado.
- **Criterios de aceptación:**
  - Dada una oferta recién ingerida con `texto_libre` no vacío, cuando se procesa, entonces se genera un vector de embedding y se almacena junto con el nombre y la versión del modelo.
  - Dada una oferta en estado `sin_ficha`, cuando se consulta su embedding, entonces permanece nulo y no se intenta generar.
  - Dada una oferta con `texto_libre` vacío, cuando se procesa, entonces el embedding permanece nulo.

### REQ-002 Almacenar el embedding en la oferta

- **Requisito:** El sistema deberá persistir el embedding generado en el registro de la oferta, actualizando únicamente las columnas de embedding y sus metadatos mediante una conexión propia a `data/job_emcan.db`.
- **Criterios de aceptación:**
  - Dado un embedding generado para una oferta, cuando se persiste, entonces se actualizan en la fila correspondiente de `data/job_emcan.db` los campos `embedding`, `embedding_model_name`, `embedding_model_version` y `embedding_dim`, filtrando por `(comunidad, codigo)`, sin modificar el resto de columnas.
  - Dada una oferta ya con embedding, cuando se vuelve a generar con el mismo modelo y versión, entonces no se duplica el registro.
  - Dada una ingesta concurrente sobre la misma oferta, cuando se escribe el embedding, entonces el `UPDATE` acotado y la configuración WAL con `busy_timeout` evitan bloqueos o pérdidas de datos de `api-persistencia`.

### REQ-003 Relleno inicial de embeddings

- **Requisito:** Al activarse la feature, el sistema deberá ofrecer un relleno idempotente y reanudable de embeddings para las ofertas `vigente` y `cerrada` recientes que tengan `texto_libre` no vacío y aún no tengan embedding.
- **Criterios de aceptación:**
  - Dada una base con 50 ofertas vigentes con texto y sin embedding, cuando se lanza el relleno, entonces se generan los embeddings sin bloquear el arranque ni el resto de endpoints.
  - Dado un relleno interrumpido por reinicio, cuando se reanuda, entonces continúa por las ofertas pendientes sin regenerar las ya procesadas.
  - Dadas ofertas en estado `sin_ficha` o con `texto_libre` vacío, cuando se lanza el relleno, entonces se omiten.

### REQ-004 Puntuar el encaje de una oferta contra el perfil

- **Requisito:** Cuando se solicita el encaje de una oferta, el sistema deberá consultar el perfil activo de `api-perfil` y, para las ofertas evaluables, devolver una puntuación numérica que mida el grado de encaje.
- **Criterios de aceptación:**
  - Dada una oferta vigente con texto y un perfil activo, cuando se solicita su encaje, entonces se devuelve una puntuación dentro de la escala 0–10.
  - Dada una oferta sin texto o en estado `sin_ficha`, cuando se solicita su encaje, entonces se devuelve `evaluable: false`, `puntuacion: null` y un motivo informativo indicando que no hay texto evaluable, sin invocar Ollama.
  - Dado un perfil activo en versión `3`, cuando se puntuó previamente con la versión `2`, entonces se recalcula con la versión `3`.

### REQ-005 Cachear el resultado de encaje

- **Requisito:** El sistema deberá almacenar el resultado de cada puntuación de encaje de forma que, para la misma oferta, la misma versión de perfil, el mismo modelo de encaje y la misma versión de prompt, no sea necesario volver a invocar Ollama.
- **Criterios de aceptación:**
  - Dada una oferta puntuada contra la versión `3` del perfil, cuando se vuelve a consultar su encaje sin cambios, entonces se devuelve el resultado cacheado sin llamar a Ollama.
  - Dado un cambio de la versión activa del perfil a `4`, cuando se solicita el cálculo mediante `POST /encaje/{comunidad}/{codigo}`, entonces se genera el encaje contra la versión `4` sin eliminar el resultado de la versión anterior.

### REQ-006 Generar el motivo del encaje en dos líneas

- **Requisito:** Cuando el sistema puntúa el encaje de una oferta, deberá generar un motivo explicativo breve, limitado a dos líneas de texto, que justifique la puntuación sin reproducir datos personales.
- **Criterios de aceptación:**
  - Dada una oferta puntuada, cuando se revisa el motivo, entonces contiene como máximo dos saltos de línea o dos frases separadas por salto de línea.
  - Dado un motivo generado, cuando se revisa, entonces no incluye el contenido literal del campo `contacto` ni de `texto_libre` completo.
  - Dado un motivo con más de dos líneas, cuando se recibe de Ollama, entonces el sistema lo recorta o reformatea a dos líneas antes de devolverlo.

### REQ-007 Recalcular encajes al cambiar el perfil

- **Requisito:** Cuando la versión activa del perfil cambia, el sistema deberá recalcular el encaje de las ofertas vigentes con texto y de las cerradas recientes, dejando intactos los encajes históricos calculados con versiones anteriores.
- **Criterios de aceptación:**
  - Dado un cambio de perfil a la versión `4`, cuando finaliza el recálculo, entonces todas las ofertas vigentes con texto tienen encaje contra la versión `4`.
  - Dada una oferta cerrada hace más de 7 días, cuando cambia el perfil, entonces no se recalcula su encaje.
  - Dado un encaje antiguo de una oferta contra la versión `2`, cuando se consulta el histórico, entonces se conserva la puntuación y el motivo de la versión `2`.
  - Dada una oferta `cerrada` reciente con texto, independientemente del valor de `interesada`, cuando cambia el perfil, entonces se recalcula su encaje.

### REQ-008 Conservar el encaje histórico con la versión del perfil

- **Requisito:** El sistema deberá conservar los resultados de encaje anteriores asociados a la versión del perfil con la que se puntuaron, incluso cuando se generan nuevos encajes para versiones posteriores.
- **Criterios de aceptación:**
  - Dada una oferta puntuada con las versiones `2` y `3` del perfil, cuando se consultan ambas versiones, entonces se devuelve la puntuación y el motivo correspondiente a cada una.
  - Dado un recálculo por cambio de perfil, cuando finaliza, entonces los encajes antiguos no se sobrescriben ni se eliminan.

### REQ-009 Consultar el encaje de una oferta

- **Requisito:** El sistema deberá exponer una operación para consultar el encaje cacheado de una oferta identificada por `(comunidad, codigo)`, y una operación para calcular el encaje cuando no existe en caché para la versión activa del perfil.
- **Criterios de aceptación:**
  - Dada una oferta sin encaje cacheado para la versión activa, cuando se solicita el cálculo mediante `POST /encaje/{comunidad}/{codigo}`, entonces el sistema genera la puntuación y el motivo y los devuelve.
  - Dado un encaje ya cacheado, cuando se consulta mediante `GET /encaje/{comunidad}/{codigo}` o se solicita el cálculo mediante `POST`, entonces se devuelve inmediatamente sin llamar a Ollama.
  - Dada una oferta sin encaje cacheado, cuando se consulta mediante `GET /encaje/{comunidad}/{codigo}`, entonces se devuelve `404` con una indicación de que debe calcularse primero.
  - Dada una oferta inexistente, cuando se consulta, entonces se devuelve un error controlado indicando que no se encontró.
  - Dado un Ollama caído durante el cálculo, cuando se solicita `POST /encaje/{comunidad}/{codigo}`, entonces se devuelve `503` y la operación queda pendiente.
  - Dada una oferta sin texto o en estado `sin_ficha`, cuando se solicita el cálculo mediante `POST`, entonces se devuelve `evaluable: false`, `puntuacion: null` y un motivo informativo sin invocar Ollama.

### REQ-010 Lanzar recálculo manual de encajes

- **Requisito:** El sistema deberá exponer una operación para lanzar manualmente el recálculo de encajes pendientes o forzar el recálculo de todas las ofertas aplicables.
- **Criterios de aceptación:**
  - Dado un recálculo manual solicitado, cuando hay cambios pendientes, entonces se encola una tarea de segundo plano y se devuelve un identificador de operación consultable.
  - Dado un recálculo manual solicitado mientras otro está en curso, cuando se resuelve, entonces se devuelve `202` con el identificador de la tarea en curso.
  - Dado un recálculo forzado, cuando finaliza, entonces se ignoran las entradas de caché existentes y se vuelven a invocar las puntuaciones.

### REQ-011 Manejar la ausencia de perfil activo

- **Requisito:** Cuando no existe perfil activo (`version_activa: 0`), el sistema deberá responder a las consultas de encaje indicando que no hay perfil disponible, sin invocar Ollama.
- **Criterios de aceptación:**
  - Dado un entorno sin perfil guardado, cuando se solicita el cálculo mediante `POST` o se consulta mediante `GET`, entonces se devuelve una respuesta que indica explícitamente la ausencia de perfil.
  - Dado un entorno sin perfil, cuando se solicita el cálculo mediante `POST` o se consulta mediante `GET`, entonces no se llama a Ollama ni se genera embedding.

### REQ-012 Manejar la indisponibilidad de Ollama

- **Requisito:** Si Ollama no responde, si el modelo no está disponible o si la inferencia supera el timeout configurado, el sistema deberá marcar la operación como pendiente y permitir que el resto de la API siga funcionando.
- **Criterios de aceptación:**
  - Dado un Ollama caído, cuando se solicita el cálculo mediante `POST /encaje/{comunidad}/{codigo}` de una oferta no cacheada, entonces se devuelve `503` y la operación queda pendiente.
  - Dado un modelo no descargado, cuando se intenta puntuar, entonces se registra el error y se marca la oferta como pendiente.
  - Dado un timeout de inferencia, cuando se supera, entonces se cancela la petición y se deja la entrada de caché como pendiente o fallida.

### REQ-013 Exponer estado y progreso de las tareas de encaje

- **Requisito:** El sistema deberá exponer una operación para consultar el estado y el progreso de las tareas de generación de embeddings y de recálculo de encajes en segundo plano.
- **Criterios de aceptación:**
  - Dado un relleno o recálculo en curso, cuando se consulta el estado, entonces se devuelve el porcentaje de ofertas procesadas y el número de pendientes.
  - Dada una tarea finalizada, cuando se consulta el estado, entonces se indica que ha terminado junto con el recuento de éxitos y fallos.
  - Dada una tarea con errores parciales, cuando se consulta el estado, entonces se listan las ofertas que no se pudieron procesar.

### REQ-014 Listar ofertas con encaje pendiente

- **Requisito:** El sistema deberá exponer una operación que devuelva las ofertas que tienen `texto_libre` no vacío pero aún no tienen embedding o no tienen encaje calculado para la versión activa del perfil.
- **Criterios de aceptación:**
  - Dada una base con ofertas vigentes sin embedding, cuando se consultan las pendientes, entonces se devuelven solo esas ofertas.
  - Dada una base donde todas las ofertas aplicables tienen encaje cacheado, cuando se consultan las pendientes, entonces se devuelve una lista vacía.

### REQ-015 Respetar la privacidad en logs y motivos

- **Requisito:** El sistema no deberá volcar en logs el contenido completo de `texto_libre`, `contacto` ni el motivo generado que pueda reproducir datos personales.
- **Criterios de aceptación:**
  - Dado un log del sistema, cuando se revisa, entonces no aparece el campo `contacto` ni el texto libre completo de ninguna oferta.
  - Dado un motivo generado, cuando se revisa, entonces no reproduce nombres, teléfonos, correos ni direcciones postales de la oferta.

## Requisitos no funcionales

### NFR-001 Tiempo de respuesta de encaje cacheado

- **Requisito:** El sistema deberá devolver un encaje cacheado en menos de 200 ms en condiciones normales.
- **Criterios de aceptación:**
  - Dada una oferta con encaje cacheado, cuando se consulta, entonces la respuesta llega en menos de 200 ms.

### NFR-002 Tiempo de recálculo completo

- **Requisito:** El sistema deberá ser capaz de recalcular los encajes de hasta 100 ofertas en menos de 10 minutos con un modelo local de 8B–14B en hardware objetivo.
- **Criterios de aceptación:**
  - Dado un recálculo de 100 ofertas vigentes, cuando se mide el tiempo total, entonces finaliza en menos de 10 minutos.

### NFR-003 Concurrencia con persistencia y perfil

- **Requisito:** El sistema no deberá bloquear las operaciones de lectura ni escritura de `api-persistencia` o `api-perfil` mientras calcula encajes o embeddings.
- **Criterios de aceptación:**
  - Dado un recálculo en curso, cuando se consulta `GET /perfil/activo`, entonces la respuesta llega en menos de 500 ms.
  - Dado un recálculo en curso, cuando se consulta `GET /persistencia/ofertas/vigentes`, entonces la respuesta llega en menos de 2 segundos.

### NFR-004 Degradación sin Ollama

- **Requisito:** Si Ollama no está disponible, el sistema deberá seguir sirviendo encajes cacheados y el resto de endpoints de la API sin caída global.
- **Criterios de aceptación:**
  - Dado Ollama caído, cuando se consulta un encaje cacheado, entonces se devuelve correctamente.
  - Dado Ollama caído, cuando se consulta `GET /health`, entonces la API responde `healthy`.

### NFR-005 Privacidad en logs

- **Requisito:** Ningún log del sistema de `api-encaje` deberá contener texto libre de ofertas, datos de contacto ni motivos generados.
- **Criterios de aceptación:**
  - Dado el conjunto de logs generados durante una puntuación, cuando se buscan datos personales, entonces no se encuentran coincidencias con `contacto` ni con `texto_libre`.

### NFR-006 Retención del motivo

- **Requisito:** El motivo de encaje se conservará mientras exista su entrada en la caché propia de `api-encaje`; la purga de `texto_libre` y `contacto` en `api-persistencia` no lo elimina.
- **Criterios de aceptación:**
  - Dada una oferta reducida a registro mínimo, cuando se consulta el encaje histórico, entonces el motivo sigue disponible en la caché propia mientras exista la entrada de caché.

### NFR-007 Determinismo y validación de la puntuación

- **Requisito:** El sistema deberá validar que la puntuación devuelta por el modelo esté dentro de la escala 0–10 y, si no lo está, reintentar una vez antes de devolver un error controlado.
- **Criterios de aceptación:**
  - Dada una respuesta de Ollama con puntuación 11 en escala 0–10, cuando se procesa, entonces se intenta regenerar una vez.
  - Dada una segunda respuesta también fuera de rango, cuando se procesa, entonces se devuelve un error controlado indicando que la respuesta del modelo es inválida.
  - Dada una respuesta válida, cuando se procesa, entonces se acepta sin reintentos.

## Supuestos

### SUP-001 Dónde vive la caché de encajes

- **Tipo:** decisional
- **Descripción:** La caché de encajes vivirá en un fichero SQLite propio de `api-encaje` (`data/job_emcan_encaje.db`), con su propio migrador, WAL y `busy_timeout`, siguiendo el precedente de `api-historico` y `api-perfil`. Esto evita compartir `schema_version` con `api-persistencia` y no obliga a revisar una feature aprobada. La alternativa (a) de añadir tablas en `data/job_emcan.db` con un migrador propio se descarta porque compartiría el fichero con dos migradores independientes. La alternativa (c) de ampliar `api-persistencia` se descarta porque obligaría a revisar una feature aprobada.
- **Impacto:** REQ-005, REQ-008, NFR-006, NFR-003; define que la caché sobrevive a la purga de texto de `api-persistencia`.
- **Estado:** validado

### SUP-002 Escritura de embeddings en `ofertas`

- **Tipo:** decisional
- **Descripción:** `api-encaje` escribirá el embedding directamente en `data/job_emcan.db` mediante una conexión propia, usando una sentencia `UPDATE` que modifica únicamente `embedding`, `embedding_model_name`, `embedding_model_version`, `embedding_dim` y, si procede, `fecha_ultima_actualizacion`, filtrando por `(comunidad, codigo)`. No utilizará `POST /persistencia/ofertas` porque el `UPDATE` de ese endpoint sobrescribe provincia, ocupación, municipio, fechas, estado, texto, contacto e `interesada`. Esta escritura directa es una excepción documentada y acotada a la propiedad de `api-persistencia`; no se modifica el esquema ni el migrador de `api-persistencia`. El riesgo de escritura concurrente con la ingesta se mitiga con WAL y `busy_timeout` configurados en la conexión propia. La alternativa de escribir a través de `POST /persistencia/ofertas` se descarta por el riesgo de sobrescribir campos ajenos al embedding. La alternativa de añadir un endpoint nuevo en `api-persistencia` se descarta porque obligaría a revisar una feature aprobada.
- **Impacto:** REQ-001, REQ-002, REQ-003; condiciona cómo se evita la modificación de `api-persistencia`.
- **Estado:** validado

### SUP-003 Disparo de la generación de embedding

- **Tipo:** decisional
- **Descripción:** `api-encaje` ejecutará una tarea periódica que sondee ofertas `vigente` con `texto_libre` no vacío y `embedding` nulo, y les generará el embedding de forma idempotente. La tarea también servirá de relleno inicial. La alternativa de suscribirse a eventos de `api-persistencia` se descarta porque no hay bus de eventos. La alternativa de modificar `api-persistencia` para que notifique a `api-encaje` se descarta porque obligaría a revisar una feature aprobada.
- **Impacto:** REQ-001, REQ-003; define la latencia máxima entre la ingesta de una oferta y la generación de su embedding.
- **Estado:** validado

### SUP-004 Relleno inicial de embeddings

- **Tipo:** decisional
- **Descripción:** El relleno será acotado y reanudable: al arrancar `api-encaje` se encola una tarea de fondo que genera embeddings para todas las ofertas `vigente` y `cerrada` recientes (≤ 7 días) con `texto_libre` no vacío y sin embedding. Las ofertas `sin_ficha` y las que tienen `texto_libre` vacío se omiten. El relleno no bloquea el arranque ni las consultas. La alternativa de generar embeddings para todas las ofertas históricas, incluidas las cerradas antiguas sin texto, se descarta porque no aporta valor a FUN-010 y sobrecargaría Ollama.
- **Impacto:** REQ-003, NFR-002.
- **Estado:** validado

### SUP-005 Qué se recalcula al cambiar el perfil

- **Tipo:** decisional
- **Descripción:** Al cambiar la versión activa del perfil, se recalculará el encaje de todas las ofertas en estado `vigente` con `texto_libre` no vacío, más todas las ofertas `cerrada` cuyo cierre sea reciente (≤ 7 días), independientemente del valor de `interesada`. El histórico antiguo (cerradas hace más de 7 días) conserva la versión con la que se puntuó. Esta aproximación cubre el concepto de "descartadas recientes" de **PDEC-009** mientras no exista `api-candidaturas`. La alternativa de recalcular todo el histórico se descarta por coste y por contradicción con **PDEC-009**. La alternativa de recalcular solo vigentes se descarta porque dejaría sin actualizar ofertas recientes que aún pueden interesar.
- **Impacto:** REQ-007, REQ-008, FUN-012, PDEC-009.
- **Estado:** validado

### SUP-006 Detección del cambio de perfil

- **Tipo:** decisional
- **Descripción:** `api-encaje` detectará el cambio de perfil mediante una tarea periódica que compare la `version_activa` consultada a `GET /perfil/activo` con la última versión para la que se han puntuado encajes. Cuando detecta una versión nueva, lanzará el recálculo. Se añade además un endpoint manual para forzar el recálculo inmediato. La alternativa de modificar `api-perfil` para notificar eventos se descarta porque obligaría a revisar una feature aprobada y no hay bus de eventos.
- **Impacto:** REQ-007, REQ-010.
- **Estado:** validado

### SUP-007 Escala de puntuación y formato del motivo

- **Tipo:** decisional
- **Descripción:** La escala de puntuación será de 0 a 10 con valores enteros, donde 0 significa "ningún encaje" y 10 "encaje excelente". El motivo será un texto de como máximo dos líneas (dos saltos de línea como máximo) y 200 caracteres por línea. Si el modelo devuelve un formato inválido, se aplica un reintento único; si persiste inválido, se devuelve un error controlado coherente con **NFR-007**. La alternativa de escala 0–1 o 0–100 se descarta porque **PDEC-012** habla explícitamente de 7/10.
- **Impacto:** REQ-004, REQ-006, NFR-007, PDEC-012.
- **Estado:** validado

### SUP-008 Determinismo y calidad de la respuesta

- **Tipo:** decisional
- **Descripción:** Se usará temperatura 0,2 (valor del `Modelfile`) para maximizar la reproducibilidad. El prompt se construirá a partir de la versión concreta del perfil y se almacenarán la versión del prompt y del modelo en la caché. La expectativa verificable será que, en 10 repeticiones sobre la misma oferta y perfil, la puntuación no varíe más de ±1 punto. La alternativa de exigir determinismo exacto se descarta porque los LLM locales no lo garantizan.
- **Impacto:** REQ-005, REQ-004, NFR-007.
- **Estado:** validado

### SUP-009 Modelo y conexión con Ollama

- **Tipo:** decisional
- **Descripción:** La conexión con Ollama será `http://localhost:11434`. El modelo de encaje será `llama3.1:8b` y el modelo de embeddings `nomic-embed-text`. Se configurarán timeouts de conexión (30 s) e inferencia (120 s), un máximo de 2 reintentos globales por petición y un tamaño de lote de 8 para embeddings. Si Ollama no responde, falta el modelo o se supera el timeout, la operación quedará pendiente y se reintentará en la siguiente pasada. La alternativa de usar un cliente de Ollama de terceros en `pyproject.toml` se descarta porque el test `tests/contract/test_modelfile.py` prohíbe incluir dependencias con la cadena "ollama".
- **Impacto:** REQ-001, REQ-004, REQ-012, NFR-004; condiciona la implementación del cliente HTTP.
- **Estado:** validado

### SUP-010 Caché e idempotencia del encaje

- **Tipo:** decisional
- **Descripción:** La clave de caché de encaje será la tupla `(comunidad, codigo, version_perfil, modelo_encaje, version_prompt)`. Se guardarán puntuación, motivo, modelo, versión del prompt y fecha de cálculo. La consulta normal no permitirá forzar el recálculo; el recálculo forzado se hará mediante la operación manual. Para una oferta sin texto o en estado `sin_ficha`, no se devolverá puntuación mínima: se devolverá `evaluable: false` y `puntuacion: null` con un motivo informativo, sin invocar Ollama. La alternativa de incluir la fecha de cálculo en la clave se descarta porque invalidaría la caché innecesariamente. La alternativa de devolver 0 como puntuación para ofertas no evaluables se descarta porque confunde con una puntuación válida.
- **Impacto:** REQ-005, REQ-009, REQ-010, REQ-011.
- **Estado:** validado

### SUP-011 API de `api-encaje`

- **Tipo:** decisional
- **Descripción:** Las operaciones se expondrán bajo el prefijo `/encaje`: `POST /encaje/{comunidad}/{codigo}` calculará el encaje o devolverá el valor cacheado; `GET /encaje/{comunidad}/{codigo}` solo leerá la caché (si falta, devolverá `404` con indicación de que debe calcularse primero). Se mantienen `POST /encaje/recalcular`, `GET /encaje/tareas/{id}` y `GET /encaje/pendientes`. Cuando no hay perfil activo se devolverá una respuesta que lo indique sin llamar a Ollama. Cuando Ollama no responde durante el cálculo se devolverá `503` controlado y la operación quedará pendiente. No habrá autenticación. La alternativa de que `GET` calcule si falta se descarta porque mezcla lectura y escritura. La alternativa de consultar encaje solo desde caché se descarta porque obligaría a un paso previo explícito.
- **Impacto:** REQ-009, REQ-010, REQ-013, REQ-014.
- **Estado:** validado

### SUP-012 Ejecución en segundo plano

- **Tipo:** decisional
- **Descripción:** El recálculo masivo y el relleno de embeddings se ejecutarán en una tarea de segundo plano con identificador consultable, siguiendo el patrón de `TareaIngesta`, `TareaPurga`, `TareaHistorico` y `TareaIntegridad`. El endpoint de recálculo devolverá inmediatamente un identificador de tarea. Si se pide un recálculo mientras hay otro en curso, se devolverá `202` con el identificador de la tarea en curso; no se rechaza. Tras un reinicio, la tarea se reanuda por las ofertas pendientes. La alternativa de petición síncrona se descarta porque un recálculo de ~100 ofertas con un modelo de 8B–14B puede durar minutos y superaría cualquier timeout HTTP razonable.
- **Impacto:** REQ-003, REQ-007, REQ-010, REQ-013, NFR-002, NFR-003.
- **Estado:** validado

### SUP-013 Contradicción con restricciones vigentes de Ollama

- **Tipo:** decisional
- **Descripción:** `specs/api-pdf-parser` **REQ-009** y `tests/contract/test_modelfile.py` prohíben que la API referencie Ollama, contenga `api/generate` o `api/chat` o incluya un cliente de Ollama en `pyproject.toml`. `api-encaje` requiere necesariamente invocar Ollama, por lo que estas restricciones se gestionan como válidas para la fase en que se aprobaron (`api-pdf-parser`) y se resuelve la contradicción de forma explícita: (1) se permite invocar Ollama únicamente desde `source/api/encaje/`; (2) el test `tests/contract/test_modelfile.py` se ajustará en su propio ciclo de mantenimiento para excluir ese subpaquete de la prohibición, manteniéndose en el resto de `source/api`; (3) no se añade un cliente de terceros a `pyproject.toml`: se utiliza `httpx`; (4) el cliente interno de `api-encaje` llamará a los endpoints HTTP de Ollama que correspondan (`/api/embed` y `/api/generate` o `/api/chat`). No se modifica `specs/api-pdf-parser` ni su test desde este requisito.
- **Impacto:** REQ-001, REQ-004, REQ-009; define la relación con restricciones aprobadas anteriores.
- **Estado:** validado

### SUP-014 Configuración de `api-encaje`

- **Tipo:** decisional
- **Descripción:** Se creará `config/encaje.yaml` con los siguientes campos configurables: URL base de Ollama, nombre y versión del modelo de encaje, nombre y versión del modelo de embeddings, timeouts de conexión e inferencia, reintentos, tamaño de lote de embeddings, ruta del fichero SQLite de caché, cadencia del sondeo de embeddings y criterio de "reciente" para recálculo (días). No incluirá umbral de encaje: el umbral 7/10 pertenece a `api-digest` (**PDEC-012**). Lo fijo será el uso de SQLite para caché, el modelo de embeddings `nomic-embed-text` y la escala 0–10. La alternativa de dejar todos los valores fijos se descarta porque estos parámetros de `api-encaje` deben poder ajustarse; el umbral de encaje no forma parte de esta configuración.
- **Impacto:** REQ-004, REQ-007, REQ-012, SUP-009, SUP-010, PDEC-012.
- **Estado:** validado

### SUP-015 Privacidad y retención del motivo

- **Tipo:** decisional
- **Descripción:** Todo el procesamiento será local, sin enviar texto a servicios externos. Los logs no incluirán `texto_libre`, `contacto` ni el motivo generado. El motivo se almacenará en la caché propia de `api-encaje` y se conservará tras la purga del texto de la oferta, porque la caché vive en un fichero propio. La alternativa de enviar embeddings o texto a un servicio remoto se descarta por privacidad y alcance local.
- **Impacto:** REQ-015, NFR-005, NFR-006.
- **Estado:** validado

### SUP-C-001 Perfil activo publicado por `api-perfil`

- **Tipo:** contextual
- **Descripción:** `api-perfil` expone `GET /perfil/activo` con `version_activa` y los campos del perfil; si no hay perfil devuelve `version_activa: 0` y `perfil: null`. `api-encaje` consume ese endpoint sin modificar `api-perfil`.
- **Impacto:** REQ-004, REQ-007, REQ-011.
- **Estado:** validado

### SUP-C-002 Persistencia de ofertas y embeddings por `api-persistencia`

- **Tipo:** contextual
- **Descripción:** `api-persistencia` es dueño de `data/job_emcan.db`, la tabla `ofertas`, sus migraciones y `schema_version`. La tabla `ofertas` ya tiene columnas para `embedding`, `embedding_model_name`, `embedding_model_version` y `embedding_dim`. `api-encaje` lee ofertas a través de los endpoints de `api-persistencia` y escribe los campos de embedding mencionados mediante una conexión propia y acotada, sin modificar `api-persistencia` ni su esquema.
- **Impacto:** REQ-001, REQ-002, REQ-003, REQ-009.
- **Estado:** validado

### SUP-C-003 Uso local de Ollama sin RAG

- **Tipo:** contextual
- **Descripción:** El proyecto usa Ollama en local con un modelo de 8B–14B para encaje y `nomic-embed-text` para embeddings, sin RAG, según `.sdd/project.md` y **PDEC-006**/**PDEC-007**.
- **Impacto:** REQ-001, REQ-004, SUP-009.
- **Estado:** validado

## Preguntas abiertas

Ninguna.

## Trazabilidad

| Requisito / Supuesto | Funcionalidad de producto | Decisión de producto |
|---|---|---|
| REQ-001 | FUN-011 | PDEC-019 |
| REQ-002 | FUN-011 | PDEC-019 |
| REQ-003 | FUN-011 | PDEC-019, SUP-004 |
| REQ-004 | FUN-010 | PDEC-006, PDEC-008, PDEC-012 |
| REQ-005 | FUN-010 | PDEC-009 |
| REQ-006 | FUN-010 | PDEC-008, PDEC-012 |
| REQ-007 | FUN-012 | PDEC-009, SUP-005, SUP-006 |
| REQ-008 | FUN-012 | PDEC-009 |
| REQ-009 | FUN-010 | SUP-011 |
| REQ-010 | FUN-012 | SUP-012 |
| REQ-011 | FUN-010 | SUP-C-001 |
| REQ-012 | FUN-010 | SUP-009 |
| REQ-013 | FUN-010 | SUP-012 |
| REQ-014 | FUN-010, FUN-011 | SUP-003 |
| REQ-015 | FUN-010 | PDEC-005, SUP-015 |
| NFR-001 | FUN-010 | SUP-010 |
| NFR-002 | FUN-010, FUN-011 | SUP-009, SUP-012 |
| NFR-003 | FUN-010 | SUP-001, SUP-012 |
| NFR-004 | FUN-010 | SUP-009 |
| NFR-005 | FUN-010 | SUP-015 |
| NFR-006 | FUN-011 | SUP-001, SUP-015 |
| NFR-007 | FUN-010 | SUP-007, SUP-008 |
| SUP-001 | FUN-010, FUN-011 | PDEC-003 |
| SUP-002 | FUN-011 | PDEC-019 |
| SUP-003 | FUN-011 | PDEC-019 |
| SUP-004 | FUN-011 | PDEC-019 |
| SUP-005 | FUN-010, FUN-012 | PDEC-009 |
| SUP-006 | FUN-012 | PDEC-009 |
| SUP-007 | FUN-010 | PDEC-012 |
| SUP-008 | FUN-010 | PDEC-006 |
| SUP-009 | FUN-010, FUN-011 | PDEC-006, PDEC-019 |
| SUP-010 | FUN-010 | PDEC-009 |
| SUP-011 | FUN-010 | - |
| SUP-012 | FUN-010, FUN-012 | PDEC-009 |
| SUP-013 | FUN-010 | PDEC-006 |
| SUP-014 | FUN-010 | PDEC-012 |
| SUP-015 | FUN-010 | PDEC-005 |
| SUP-C-001 | FUN-010, FUN-012 | - |
| SUP-C-002 | FUN-010, FUN-011 | PDEC-019 |
| SUP-C-003 | FUN-010, FUN-011 | PDEC-006, PDEC-007 |

## Avisos

- **Cobertura parcial de FUN-010:** esta feature define la puntuación de encaje, el motivo en dos líneas, el cacheado por oferta y versión de perfil, y el recálculo al cambiar el perfil. No incluye la interfaz de usuario ni el digest de Telegram.
- **Cobertura parcial de FUN-011:** esta feature genera y conserva embeddings al entrar la oferta y deja listo el índice para búsqueda semántica futura, pero no expone endpoint de búsqueda por similitud.
- **Cobertura parcial de FUN-012:** esta feature recalcula encajes de ofertas vigentes y cerradas recientes al cambiar el perfil, pero no implementa estados de candidatura ni el concepto de "descartada", que no existe todavía.
- **Digest y Telegram:** quedan fuera del alcance para `api-digest`.
- **Interfaz de usuario:** `app-interfaz` no existe; esta feature es puramente de API y modelo de datos.
- **Contradicción con restricciones anteriores:** `specs/api-pdf-parser` **REQ-009** y `tests/contract/test_modelfile.py` prohíben Ollama en la API. `api-encaje` lo requiere como uso futuro previsto en el `Modelfile` de referencia. La gestión de ese cambio de alcance se recoge en **SUP-013**: se permite la invocación solo desde `source/api/encaje/`, se actualizará el test en su ciclo de mantenimiento y no se modifica `specs/api-pdf-parser`.
