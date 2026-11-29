"""Subpaquete del perfil de búsqueda único y versionado.

Reúne la configuración propia del perfil, la conexión SQLite por operación
sobre el fichero independiente ``data/job_emcan_perfil.db``, el migrador de su
esquema, los modelos y DTOs, el normalizador de listas, el validador, el
repositorio de versiones y los endpoints bajo ``/perfil``. Importar el paquete
no abre ninguna base de datos ni mantiene estado global compartido: cada
operación abre y cierra su propia conexión.
"""
