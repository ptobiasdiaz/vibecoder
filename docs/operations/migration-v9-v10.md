# Migración SQLite v9 → v10

El daemon migra automáticamente una base 0.0.2 v9 al abrirla. La migración usa
`BEGIN IMMEDIATE`, recrea únicamente `schema_metadata`, añade las tablas de
resolución y actualiza la versión al final de la misma transacción. Versiones
distintas de v9/v10 se rechazan.

La migración no altera proyectos, identidades, planes, tareas, intentos,
sesiones, leases, números, ledger, barreras ni estados UNKNOWN. No necesita
workers o red. Antes de actualizar una instalación real debe crearse un backup
v9 consistente. Un binario antiguo no puede abrir v10; rollback significa
restaurar conjuntamente el paquete anterior y aquel backup v9.
