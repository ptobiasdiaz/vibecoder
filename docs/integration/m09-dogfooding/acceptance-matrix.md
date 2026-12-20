# Matriz de aceptación M09

Estados iniciales de M09.0: `PASS_AUDIT` solo confirma reproducción o diseño;
ninguna corrección está aceptada todavía.

| AC | Criterio verificable | Entorno/hito | Estado M09.0 |
|---|---|---|---|
| AC09-01 | timeout de alta reproducido y operación posterior confirmada | servidor+VM / M09.3 | PASS_AUDIT |
| AC09-02 | `venv` real reproduce restore actual | VM / M09.1 | PASS_AUDIT |
| AC09-03 | fallo post-runtime sustituye hoy resultado | VM / M09.2 | PASS_AUDIT |
| AC09-04 | symlinks internos conservados literalmente | offline+Debian / M09.1 | PASS_IMPLEMENTATION; aceptación M09.4 pendiente |
| AC09-05 | symlinks externos/rotos/circulares no se siguen | offline+Debian / M09.1 | PASS_OFFLINE; destino externo inmutable |
| AC09-06 | `venv` real prepara/restaura correctamente | Debian / M09.1 | PASS_DEBIAN: `.venv` y `.venv-check` |
| AC09-07 | centinelas externos conservan contenido/metadata/inode | Debian / M09.1 | PASS_OFFLINE; repetición Debian validada |
| AC09-08 | cadenas, directorios y Unicode confinados | offline / M09.1 | PASS_OFFLINE |
| AC09-09 | sustitución concurrente de archivo/directorio falla segura | Linux / M09.1 | PENDING |
| AC09-10 | componentes intermedios no permiten escape | Linux / M09.1 | PENDING |
| AC09-11 | hardlinks, mounts y especiales obedecen política | Linux / M09.1 | PASS_LIMITED: hardlink/FIFO; mount pendiente |
| AC09-12 | restore parcial se reanuda idempotentemente | offline+Debian / M09.1 | PASS_OFFLINE; aceptación integrada pendiente |
| AC09-13 | fallo pre-runtime conserva `PRELAUNCH_REJECTED` | offline / M09.2 | PASS_OFFLINE |
| AC09-14 | fallo post-runtime nunca es prelaunch | offline / M09.2 | PASS_OFFLINE |
| AC09-15 | resultado conocido sobrevive a restore fallido | offline / M09.2 | PASS_OFFLINE |
| AC09-16 | handoff sobrevive reinicio/pérdida de respuesta | Debian / M09.2 | PASS_LIMITED: spool/replay offline; aceptación Debian M09.4 |
| AC09-17 | importación repetida es idempotente y hash inmutable | offline / M09.2 | PASS_OFFLINE |
| AC09-18 | resultado ausente conserva incertidumbre | offline / M09.2 | PASS_OFFLINE |
| AC09-19 | intento original continúa sin inferencia repetida | offline+Debian / M09.2 | PASS_LIMITED: resultado/import conservados; consolidación integrada M09.4 |
| AC09-20 | fencing/resultados tardíos siguen protegidos | offline / M09.2 | PASS_OFFLINE |
| AC09-21 | efectos externos ambiguos bloquean recuperación | offline / M09.2 | PENDING |
| AC09-22 | históricos no se reclasifican automáticamente | migration / M09.2 | PASS_OFFLINE |
| AC09-23 | alta >15 s comunica éxito confirmado | Debian / M09.3 | PASS_OFFLINE: timeout específico simulado; Debian M09.4 pendiente |
| AC09-24 | desconexión consulta resultado sin duplicar worker | offline+Debian / M09.3 | PASS_OFFLINE: protocolo, consulta y repetición; Debian pendiente |
| AC09-25 | alta fallida mantiene código/diagnóstico correctos | offline / M09.3 | PASS_OFFLINE |
| AC09-26 | actualización 0.0.2-1 conserva datos/workspaces | Debian / M09.4 | PENDING |
| AC09-27 | backup/restore preserva handoffs y barreras | Debian / M09.4 | PENDING |
| AC09-28 | tarea nueva con `venv` llega a PR sin regresión | servidor/GitHub / M09.4 | PENDING |
| AC09-29 | caso histórico se recupera solo con evidencia | servidor / M09.4 | PENDING |
| AC09-30 | suite, instalación, update y garantías M08 | offline+Debian / M09.4 | PENDING |

GitHub real solo se usa en M09.4 cuando el escenario lo exige. AC09-29 puede
terminar bloqueado legítimamente si el resultado original se perdió; la
aceptación exige conservar seguridad, no fabricar recuperación.
