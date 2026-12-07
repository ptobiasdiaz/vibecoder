# Seguridad y diagnóstico de vibecoder 0.0.2

## Modelo de confianza

- SQLite y el daemon son la autoridad operativa; la CLI usa credenciales del socket y nunca abre la base.
- El PAT global vive como secreto referenciado, no como valor en SQLite, argumentos, logs o contratos de plugins.
- La autorización GitHub usa ID numérico y eventos concretos. Texto, firmas o snapshots de labels no autorizan.
- Planes, aprobaciones, cancelaciones y merges requieren acciones humanas verificables. El proveedor nunca los autoriza.
- Las notificaciones son plantillas del daemon. Persisten códigos públicos
  acotados, referencias y estados confirmados; nunca excepciones completas,
  PAT, credenciales, tokens, rutas privadas, entornos, prompts o rollouts.
  Ledger y marker, no la firma visible, identifican comentarios propios.
- Cada worker usa UID, storage, `CODEX_HOME` y unidad systemd propios. No existe afinidad con agentes ni transferencia de credenciales/sesiones.
- Conversación y planificación usan sandbox de solo lectura; implementación usa `workspace-write` confinado. Ningún worker recibe PAT, SQLite o socket administrativo.
- Leases, generaciones de fencing y `UNKNOWN` impiden resultados tardíos, dobles ejecuciones y retries ciegos.
- Retirar un worker es conservador: cualquier recurso o efecto no verificable conserva `DRAINING` y la evidencia.

## Diagnóstico

Empiece siempre por comandos sin inferencia:

```bash
vibecoder status
vibecoder doctor
vibecoder maintenance status --json
vibecoder workflow status --json
vibecoder job list --json
journalctl -u vibecoder -u vibecoder-worker-launcher --since today
```

| Síntoma | Interpretación y actuación |
| --- | --- |
| `STANDBY/OFFLINE` | Configure/renueve el PAT con `github login`; compruebe red y alcance. |
| `401`, `403`, `404` GitHub | Token inválido, permiso insuficiente o repositorio fuera de alcance; un 404 es ambiguo. |
| Sin workers | El daemon y polling continúan; autentique o añada capacidad, no altere tareas. |
| Worker no autenticado | Ejecute `worker WORKER login` y `verify`; no copie otro `CODEX_HOME`. |
| Cuota agotada | El intento confirmado espera backoff persistente; no repita manualmente una operación ambigua. |
| `WORKSPACE_PREPARE_FAILED` | Fallo local antes de preparar el aislamiento; revise permisos/propiedad por categoría y `errno`. |
| `WORKER_LAUNCH_FAILED` | No pudo iniciarse el runtime aislado; revise systemd y launcher sin asumir que fue cuota. |
| `WORKSPACE_RESTORE_FAILED` | La restauración de propiedad/permisos falló; preserve el workspace para investigar. |
| Conflicto Git o rama ajena | No sobrescriba, borre ni force-push; reconcilie SHA, base, ancestría y ledger. |
| Tarea `BLOCKED`/`UNKNOWN` | Obtenga evidencia mediante `maintenance check/reconcile`; no libere leases por caducidad. |
| Publicación ambigua | Verifique efecto remoto, marcador, SHA y ledger; no seleccione por título solamente. |
| Worker `DRAINING` | Consulte `worker status`; ejecuciones/UNKNOWN/propiedad incierta impiden la limpieza. |
| Sesión `UNKNOWN` | Ausencia de referencia no prueba ausencia de inicio; conserve recursos si no hay evidencia concluyente. |
| Barrera de recovery | Reconcile estado local/remoto y despeje solo el ID concreto; `resume` no la elimina. |
| Resolución administrativa UNKNOWN | Use `task/session inspect`; requiere terminación efectiva, fencing, Git/ledger no ambiguos, motivo y auditoría. Nunca edite SQLite. |

D20 clasifica las tres fases locales sin incluir rutas privadas. Los errores y
salidas administrativas no deben contener tokens, credenciales, prompts
privados ni contenido de ficheros de autenticación.

## Límites

La observabilidad solo incluye eventos que el proveedor expone. Reconstruir
contexto mantiene continuidad lógica, no reproduce el estado interno privado de
una sesión nativa. La eliminación local de credenciales de un worker no revoca
la cuenta remota; hágalo separadamente en el proveedor cuando corresponda.
