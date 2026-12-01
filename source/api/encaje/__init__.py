"""Subpaquete del encaje de ofertas contra el perfil activo.

Reúne la configuración propia del encaje, las tres conexiones por operación
(caché SQLite propia, lectura de solo consulta del fichero compartido y
escritura acotada del embedding), el migrador del esquema de la caché, los
modelos y DTOs, el repositorio de encajes y tareas, los adaptadores de ofertas,
el cliente del modelo local, el constructor del prompt, los servicios de
embeddings y puntuación, el cliente del perfil activo, las dos tareas de fondo
y los endpoints bajo ``/encaje``.

Importar el paquete no abre ninguna base de datos, no arranca tareas ni
mantiene estado global compartido: cada operación abre y cierra su propia
conexión y la caché de encajes vive en su propio fichero SQLite.
"""
