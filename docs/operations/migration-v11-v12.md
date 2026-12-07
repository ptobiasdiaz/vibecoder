# Migración SQLite v11 → v12

M08.3 añade `0012_plan_validation.sql`. La migración es aditiva, transaccional
y se encadena después de v9→v10→v11.

Añade `planning_validation_operations` y
`planning_validation_proposals` para correlacionar propuesta, diagnóstico,
presupuesto de una corrección y revisión válida. Las solicitudes
conversacionales reciben cuatro campos aditivos para reanudar una corrección
sin repetir la interpretación inicial. No se alteran planes, digests,
aprobaciones, tareas, números, UNKNOWN, auditoría de recuperación ni esperas de
capacidad existentes.

La migración no valida ni corrige retrospectivamente propuestas y no ejecuta
inferencias. El número de esquema sólo cambia dentro de la transacción. Tras la
actualización se verifican `PRAGMA integrity_check` y
`PRAGMA foreign_key_check`. Un binario antiguo no debe abrir una base v12; el
rollback operativo requiere restaurar conjuntamente el backup v11 y el binario
compatible.
