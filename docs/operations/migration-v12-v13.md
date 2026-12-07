# Migración SQLite v12 → v13

La apertura normal de una base v12 ejecuta
`0013_incident_notifications.sql` en una transacción inmediata. Añade
`operational_incidents` y `notification_outbox` y actualiza
`schema_metadata` a 13.

La migración no interpreta estados históricos ni crea comentarios. Las
incidencias vigentes se descubren posteriormente de manera idempotente. Un
binario anterior no debe abrir una base v13; el rollback requiere restaurar
conjuntamente el backup v12 y el binario compatible.
