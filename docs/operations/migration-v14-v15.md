# Migración SQLite v14 → v15

La migración `0015_execution_handoffs.sql` es aditiva y transaccional. Añade
evidencia de fases, handoffs de resultados runtime y restauraciones de
workspace. No modifica filas históricas de ejecuciones, intentos, tareas,
sesiones, leases, incidencias, outbox o ledger.

Una instalación v14 puede contener `PRELAUNCH_REJECTED` históricos que en
realidad ocurrieron después del runtime. La migración no los reinterpreta ni
fabrica un resultado. Solo los handoffs generados y verificados por la nueva
versión habilitan la recuperación basada en resultado conocido.

La actualización conserva la cadena v9→v10→v11→v12→v13→v14→v15. Un binario
anterior debe rechazar v15; rollback operativo requiere el backup y el paquete
compatibles, no un downgrade del binario sobre la base migrada.
