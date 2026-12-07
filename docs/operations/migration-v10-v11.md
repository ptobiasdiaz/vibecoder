# Migración SQLite v10 a v11

M08.2 añade `0011_scheduler_capacity.sql`. La migración es aditiva,
transaccional y encadenable desde v9: v9→v10→v11. No reclasifica intentos,
UNKNOWN, barreras ni resoluciones administrativas.

Nuevas entidades:

- `capacity_waits`: un episodio estable de espera por job, con categoría,
  primera/última observación, próxima reevaluación y contador;
- `worker_capacity_reservations`: reserva transaccional de job, tarea, agente y
  worker, con token y estados `RESERVED`, `CONSUMED`, `RELEASED` o `CANCELLED`.

Los índices parciales impiden dos reservas activas del mismo job o agente. La
capacidad del worker se calcula sumando ejecuciones activas y reservas activas.
Un binario anterior que no reconozca v11 debe rechazar la base; el rollback
requiere restaurar conjuntamente el backup v10 y su binario compatible.

Backup y restore incluyen ambas tablas como parte de SQLite. Restaurar una
reserva o espera no autoriza repetir trabajo: el scheduler revalida job, tarea,
worker, agente, lease, fencing y barreras antes de continuar.
