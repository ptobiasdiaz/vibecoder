# Recuperación operativa

Diagnóstico seguro:

```bash
vibecoder status
vibecoder doctor
vibecoder job list --json
vibecoder attempt list --json
vibecoder maintenance status
vibecoder maintenance reconcile
```

Los fallos de cuota confirmados quedan `WAITING_RETRY`; `eligible_at` y
`next_retry_at` sobreviven al reinicio. Los fallos funcionales pueden
recuperarse explícitamente:

```bash
vibecoder plan retry PROJECT ISSUE
vibecoder task retry TASK_ID
```

Un reintento crea otra ejecución e idempotency key, preserva el intento anterior
y no repite publicaciones ya confirmadas. Los estados `UNKNOWN` o efectos
externos inciertos no admiten reintento: deben reconciliarse y mantienen una
barrera cuando corresponde.

Después de un restore, la barrera de recuperación tampoco se levanta mediante
`resume`. Verifique el estado externo y utilice exclusivamente los comandos de
mantenimiento. No edite SQLite ni elimine journals o barreras manualmente.
# Recuperación controlada de UNKNOWN en v10

Empiece siempre por `vibecoder task inspect TASK --json`. `CONFIRMED`,
`NOT_CONFIRMED`, `UNKNOWN` y `NOT_APPLICABLE` tienen significado probatorio; una
fila ausente no es evidencia de ausencia. `task reconcile` solo actúa cuando
puede demostrar un fallo pre-proveedor o consolidar efectos mediante el
reconciliador existente.

Si permanece incertidumbre histórica pero la ejecución ya no puede producir
efectos y no hay publicaciones ambiguas, un administrador puede adoptar
`retry`, `fail` o `cancel`. `retry` conserva tarea/número/DAG y agenda un intento
nuevo; `fail` conserva el outcome UNKNOWN histórico; `cancel` afecta al plan.

Para sesiones independientes use `session inspect` y `session reconcile`. Si
la reconciliación probatoria no basta, `session resolve --reason ...` invalida
la continuidad anterior únicamente cuando el launcher raíz confirma que el UID
dedicado no conserva procesos ni unidades activas. La incertidumbre histórica
queda en la auditoría y la retirada del worker sólo continúa después de
revalidar todos sus impedimentos.

Está prohibido editar SQLite, despejar barreras aisladamente, reutilizar tokens
o sesiones inciertas, declarar éxito administrativo, ignorar una publicación
UNKNOWN o usar force-push. Si `actions` explica que la terminación no está
confirmada, el bloqueo es el resultado seguro esperado.
# Evidencia de ejecución v15

`task inspect --json` incluye, cuando exista,
`runtime_result_handoff`, `workspace_restoration` y `execution_phases`. Un
outcome runtime conocido no autoriza por sí solo retry, éxito o consolidación.
Una restauración pendiente/fallida conserva el intento original bloqueado y
debe reconciliarse sin repetir inferencia; si el resultado original no existe,
se mantienen `UNKNOWN` y las comprobaciones de ADR-0034.
