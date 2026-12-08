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

## Consolidación M08.2

El scheduler v11 reserva capacidad antes del intento y persiste un único
episodio de espera. Conserva la ruta de `47496b2` sólo para la carrera posterior
a la reserva. El heartbeat de `ee0a310` permanece y la recuperación no interpreta
su ausencia como terminación.

La simulación de 24 horas produjo 294 reevaluaciones, una fila de espera y cero
intentos/runs/workspaces/sesiones/leases/inferencias. La recuperación de
capacidad creó un único intento. Las carreras de agente, worker no READY,
reinicio y ejecución larga están cubiertas offline. La evidencia live se reserva
a M08.7.

## Evidencia live M08.7

`issue9-t1` esperó 900 segundos reales con cero workers READY. El job y episodio
conservaron identidad durante nueve reevaluaciones y un reinicio. Antes de
recuperar capacidad no existieron intentos, runs, sesiones, workspaces, leases o
reservas. Al habilitar el worker se consumió una reserva y se creó exactamente
un intento efectivo, que terminó correctamente y abrió el PR #10.

La campaña detectó además starvation potencial de jobs con prioridad inferior a
las notificaciones. Una cuota durable de ocho `PUBLISH_NOTIFICATION` completados
fuerza después progreso no-notificación. Las pruebas deterministas cubren todas
las familias operativas relevantes, sin alterar sus prioridades relativas.
