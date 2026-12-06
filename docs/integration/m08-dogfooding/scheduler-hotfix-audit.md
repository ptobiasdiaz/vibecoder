# Auditoría del scheduler posterior a 0.0.2

## Commit 47496b2

El diff captura específicamente `WorkerUnavailableError` alrededor de
`execute_agent`. La selección ya había creado intento/run/workspace y reservado
un lease de agente, pero no había ligado una ejecución del proveedor. La ruta:

1. `WorkerService.execute_agent` traduce únicamente el `ConflictError` de
   selección a `WorkerUnavailableError`; otros errores se relanzan.
2. El lease `RESERVED` se libera como `WORKER_SELECTION_FAILED`.
3. Workflow cierra intento `FAILED/TRANSIENT/WORKER_UNAVAILABLE`, run `FAILED`,
   devuelve tarea a `PENDING` y lanza `RetryDeferred`.
4. Scheduler conserva el job con `eligible_at`; el próximo paso crea un intento
   e idempotency key nuevos.

No se liga `provider_execution_id`, no se genera UNKNOWN y se conservan agente,
UUID/número de tarea, fencing y política de cancelación. La prueba añadida
demuestra recuperación posterior y separación de intentos.

## Límites y carreras

- El backoff actual es fijo de cinco segundos y crea intento, run y workspace
  antes de saber si hay capacidad. Una indisponibilidad prolongada produce
  crecimiento lineal y ruido; debe corregirse en M08.2 sin perder historia de
  intentos que realmente alcancen selección.
- Dos tareas con un worker generan contención legítima. Debe existir una espera
  de capacidad durable que sobreviva reinicio y cancelación, y excluir DRAINING.
- Una desaparición después de asignar worker no es equivalente a ausencia de
  capacidad; si el proveedor pudo comenzar, se conserva UNKNOWN.
- Error de preparación, launcher, runtime o excepción interna no debe traducirse
  a `WORKER_UNAVAILABLE`.
- Cancelar durante espera no puede abrir un intento; recuperar capacidad debe
  revalidar plan y dependencias.

## Commit ee0a310

El estado real incluye una corrección posterior: un job largo tenía lease de
120 segundos sin heartbeat. Otro runner lo recuperaba como UNKNOWN aunque la
ejecución siguiera viva. `ee0a310` renueva el lease con una conexión SQLite
independiente y prueba que otro runner no crea barrera tras el vencimiento
original. M08.2 debe consolidar esta corrección junto al hotfix; no es una
implementación realizada por M08.0.

## Cobertura pendiente para M08.2

- dos tareas/un worker y varios runners;
- cero READY y todos ocupados;
- transición a DRAINING y desaparición durante selección;
- reinicio y cancelación durante espera;
- recuperación de capacidad sin duplicar intento;
- indisponibilidad prolongada con cota de filas/notificaciones;
- errores internos, preparación, launcher y post-bind;
- heartbeat fallido, fencing tardío y job concluido concurrentemente;
- backup/restore de espera y regresiones de AC-11, UNKNOWN y retirada.

Hasta completar esa matriz, `47496b2` se considera hotfix correcto pero no
consolidación definitiva.
