# Auditoría temporal

## Causa confirmada

Los eventos label se ordenan por `created_at` remoto e ID remoto y se deduplican
por ID, pero `_published_plan_at` asocia una acción mediante:

```sql
workflow_publications.created_at <= github_label_event.created_at
```

`workflow_publications.created_at` usa el reloj local tras publicar; el evento
usa el timestamp de GitHub. Si el reloj local está adelantado, una aprobación
remotamente posterior puede parecer anterior y terminar
`NO_ELIGIBLE_PUBLISHED_PLAN`. La misma mezcla aparece al comparar mensajes
remotos con acciones, aunque allí ambos timestamps suelen ser remotos. Leases,
backoff y polling usan UTC local y necesitan un reloj razonablemente estable;
timeouts dentro de un proceso deben usar monotónico cuando no se persistan.

## Implementación M08.6

- Se conserva `remote_created_at` del comentario confirmado o reconciliado. La
  causalidad publicación→acción exige orden remoto estricto, nunca tolerancia.
- La evidencia ausente queda `HELD/PUBLICATION_EVIDENCE_MISSING`; un empate o
  evento prematuro queda `HELD/CAUSAL_ORDER_AMBIGUOUS`.
- `vibecoder clock status --json` expone diagnóstico, fuente, offset,
  incertidumbre y discontinuidad. HTTP Date puede aportar una muestra con RTT,
  pero nunca autoridad de aprobación.
- Eventos aparentemente futuros se persisten y retienen; antiguos se deduplican
  por ID y se procesan si no existen, conservando controles de revisión exacta.
- Un salto hacia atrás no reabre eventos procesados; uno hacia delante no vence
  por sí solo UNKNOWN o leases con posibles efectos. Reinicio conserva muestras
  y acciones retenidas.
- Al recuperar sincronización, el polling vuelve a observar la secuencia
  remota y procesa de manera idempotente. Si no puede establecer causalidad,
  mantiene bloqueo explícito.

El inventario confirmó UTC persistente para auditoría, jobs, leases, backoff y
outbox; monotónico para timeouts internos y duración de capacidad. Un salto
`UNSAFE` suspende la recuperación por expiración, pero no invalida fencing. El
polling usa IDs persistentes y solapamiento natural de la API, no el reloj local
como cursor.

## Casos offline

Fixtures con reloj local adelantado, timestamps iguales, evidencia ausente,
reconciliación y saltos UTC/monotónico independientes. La regresión existente
cubre duplicados, orden incompatible, supersesión, cancelación, heartbeat,
capacidad, UNKNOWN y restore.
