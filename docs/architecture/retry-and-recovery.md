# Reintentos y recuperación

Desde v13, los estados persistidos alimentan incidencias daemon-owned. Esto no
modifica su autoridad: un comentario no libera leases, elimina barreras,
autoriza retries ni resuelve UNKNOWN. Las resoluciones M08.1 se observan después
de consolidarse y solo entonces pueden cerrar el episodio y comunicar su
resultado público seguro.

Una entrega ambigua de notificación permanece `UNKNOWN`; mantenimiento puede
reconciliar el marker remoto, pero nunca repite el POST a ciegas.

El fix M06.13 de vibecoder 0.0.1 separa la operación lógica (plan o tarea) de sus intentos de
proveedor. Cada intento posee número, ejecución, clasificación de fallo, base
Git y fechas propias. Los registros terminales nunca se sobrescriben.

## Clasificación

- `TRANSIENT`: cuota o rate limit confirmados. Se programa otro intento con
  backoff persistente de 15 minutos, 30 minutos, 1, 2, 4 y hasta 6 horas, con
  jitter determinista.
- `FUNCTIONAL`: el proveedor terminó, pero el trabajo no satisface el contrato.
  Requiere `task retry`.
- `PERMANENT`: autenticación, capacidad o configuración inválida.
- `AMBIGUOUS`: desconexión o efecto externo incierto. Permanece `UNKNOWN`, crea
  barrera y nunca genera otro intento hasta reconciliarse.

Las esperas sobreviven a reinicios mediante `eligible_at` y `next_retry_at`.

## Espera de capacidad (M08.2)

La falta de un worker compatible y reservable no es un intento ni un fallo.
El job queda `PENDING` con un episodio persistente `capacity_waits`; el backoff
crece 5, 10, 20, 40, 80, 160 y hasta un máximo de 300 segundos. La aparición o
liberación de capacidad adelanta la reevaluación. Sólo después de reservar
transaccionalmente worker y agente se crea un intento efectivo.

Una carrera posterior a la reserva conserva el intento y usa la clasificación
pre-proveedor. La falta de heartbeat o la expiración de un lease nunca prueban
por sí solas que una ejecución terminó; si pudo comenzar el proveedor se
mantienen UNKNOWN, barrera y fencing.

```bash
vibecoder attempt list --json
vibecoder plan retry propietario/proyecto 16
vibecoder task retry UUID-DE-TAREA
```

Los reintentos requieren administración local, conservan la aprobación del
plan y se auditan. Una petición repetida mientras existe un job pendiente es
idempotente. No se aceptan reintentos de `UNKNOWN`.

Antes de una tarea independiente se verifica el SHA actual de la rama base en
GitHub y se persiste como base inmutable del intento. Las tareas dependientes
parten del `result_sha` confirmado de sus predecesoras, no del HEAD remoto.

Con varias predecesoras, vibecoder no inventa una integración cuando sus resultados
no forman una base inequívoca.

## Identidad estable de tarea en M07.8

Los intentos no crean identidades visibles nuevas. UUID, `issueN-tM`, rama
`vibecoder/issueN-pP-tM` y título canónico del PR pertenecen a la tarea
materializada. Cada intento conserva sus propios ID, workspace, lease, base y
clave de idempotencia. Una corrección mantiene igualmente la tarea y PR.

Restore activa una barrera antes de permitir nuevas materializaciones: así un
contador antiguo no reutiliza números que pudieran tener ramas o PR posteriores
al snapshot. Los efectos remotos `UNKNOWN` se reconcilian mediante ledger, UUID,
rama y SHA, nunca únicamente por el título visible.
