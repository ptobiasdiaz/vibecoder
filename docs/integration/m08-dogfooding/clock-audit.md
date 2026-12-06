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

## Diseño M08.6

- Documentar NTP sincronizado como requisito, sin imponer proveedor ni ajustar
  el reloj desde vibecoder.
- `doctor` mostrará estado de sincronización disponible y skew estimado. Las
  respuestas HTTP `Date` y timestamps GitHub aportan muestras complementarias,
  nunca autoridad infalible; se registran rango, RTT y fuente.
- La causalidad publicación→acción se apoyará preferentemente en IDs/eventos y
  evidencia remota persistida. Cuando solo haya tiempo, se aplicará tolerancia
  documentada y se mantendrá acción `HELD/CLOCK_UNCERTAIN`, no se rechazará ni
  aprobará silenciosamente.
- Eventos aparentemente futuros se persisten y retienen; antiguos se deduplican
  por ID y se procesan si no existen, conservando controles de revisión exacta.
- Un salto hacia atrás no reabre eventos procesados; uno hacia delante no vence
  por sí solo UNKNOWN o leases con posibles efectos. Reinicio conserva muestras
  y acciones retenidas.
- Al recuperar sincronización, una reconciliación vuelve a observar la secuencia
  remota y procesa de manera idempotente. Si no puede establecer causalidad,
  mantiene bloqueo explícito.

## Casos offline

Fixtures con reloj ±5 min, saltos en ambas direcciones, timestamps iguales,
eventos fuera de orden/duplicados, reinicio durante skew, aprobación obsoleta,
cancelación concurrente y recuperación NTP. AC08-20 exige no perder una acción;
AC08-21 conserva la protección contra revisión obsoleta; AC08-22 demuestra
recuperación sin duplicados.
