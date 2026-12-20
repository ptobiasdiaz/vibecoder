# CLI de desarrollo 0.0.2

M07 conserva los comandos operativos de la línea validada y añade consultas de
agentes permanentes. Las operaciones siguientes atraviesan el socket AF_UNIX
del daemon; la CLI nunca abre SQLite.

## Incidencias y notificaciones

```bash
vibecoder incident list --state OPEN --json
vibecoder incident show INCIDENT_UUID --json
vibecoder notification list --state UNKNOWN --json
vibecoder notification show NOTIFICATION_UUID --json
```

Son consultas locales. No publican, borran ni resuelven entidades y no existe
una opción para ignorar una publicación ambigua.

## Diagnóstico temporal

```bash
vibecoder clock status
vibecoder clock status --json
```

Devuelve `UNKNOWN`, `HEALTHY`, `DEGRADED` o `UNSAFE`, fuente, observación,
offset estimado, incertidumbre y última discontinuidad. Es observabilidad, no
una orden para ajustar el reloj ni una vía para forzar aprobaciones. Las
retenciones aparecen en `workflow status --json` como acciones `HELD` con
`PUBLICATION_EVIDENCE_MISSING` o `CAUSAL_ORDER_AMBIGUOUS`.

```bash
vibecoder agent list PROJECT [--status ACTIVE|ARCHIVED] [--json]
vibecoder agent show PROJECT AGENT [--revision N] [--json]
vibecoder agent history PROJECT AGENT [--issue N] [--task ID] [--attempt ID]
vibecoder agent history PROJECT AGENT [--conversation ID] [--turn ID]
vibecoder agent history PROJECT AGENT [--limit N] [--before TURN_ID] [--verbose]
vibecoder agent history PROJECT AGENT [--json|--format markdown] [--all]
```

`agent show` incluye el último lease y generación, worker de la ejecución
actual, handles nativos históricos y última decisión `INITIAL`, `RESUME` o
`RECONSTRUCT`. No expresa afinidad: el worker se elige antes de consultar
handles. Los turnos históricos incluyen lease, fencing, modo, handle y
manifiesto cuando existan.

`--limit` selecciona entre 1 y 100 turnos completos. `--before` continúa desde
un turno anterior y `--all` recorre todas las páginas con el cursor máximo de
la primera consulta. JSON emite el formato versionado sin diagnósticos en
stdout; Markdown es apto para redirección a un archivo.

Consultar un agente archivado está permitido. Un agente sin turnos devuelve un
historial vacío y no inicia una inferencia. No existen comandos públicos de
creación, modificación, archivado o eliminación: esas mutaciones solo proceden
de planes aprobados.

Desde M07.4, `workflow status` muestra además las operaciones permanentes del
plan, el resultado de su materialización y el agente/revisión asignados a cada
tarea. `agent show` incluye asignaciones, operaciones aprobadas y eventos de
ciclo de vida. Estas vistas son solo de consulta: no modifican agentes, no
acceden directamente a SQLite y no inician inferencia.

Desde M08.3, `workflow status --json` incluye `planning_validations`: identidad
de la operación, estado, correcciones usadas/máximas, diagnósticos, categoría
de fallo y revisión válida resultante. Permite distinguir una propuesta
inválida, una corrección pendiente y el agotamiento del presupuesto sin abrir
SQLite ni iniciar otra inferencia.

M07.5 añade a `workflow status` dos colecciones de diagnóstico de solo lectura:
`conversations` muestra Issue, estado, destinatario, intentos y error; y
`delegations` conserva la correlación main→especialista. La conversación se
produce naturalmente en una Issue ya incorporada al workflow; no existe un
comando `ask`, ni una mutación administrativa alternativa.

M07.6 añade periodos de activación, ciclos históricos de planes, acciones de
etiqueta y proyección deseada/observada a `workflow status`. Son vistas locales
de solo lectura. La activación, aprobación y cancelación solo proceden de los
eventos GitHub autorizados `vibecoder:active`, `vibecoder:approve` y
`vibecoder:cancel`; la CLI no ofrece una vía alternativa.

M07.7 añade:

```text
vibecoder worker remove WORKER_ID
```

La operación registra DRAINING inmediatamente. Si el worker está libre devuelve
RETIRED después de limpiar sus recursos privados; si tiene ejecuciones, leases,
aprobaciones o UNKNOWN muestra WAITING/BLOCKED, fase e impedimentos, y continúa
automáticamente. `worker list --long` y `worker status` presentan este estado
sin secretos. No existen `--force` ni cancelación de retirada. Nombre y UUID de
un worker RETIRED quedan reservados como identidad histórica.

M07.8 añade identidades humanas permanentes a las consultas existentes. Por
ejemplo, `workflow status`, `agent show`, `attempt list` y `task retry` muestran
`issue25-t4`, su UUID, plan `pN`, rama canónica y PR. `task retry issue25-t4`
es válido; `t4` aislado no se acepta como referencia global. JSON conserva los
UUID y agrega `visible_number`, `visible_ref`, `canonical_branch` y
`canonical_pr_title`. Ninguna consulta reserva números ni llama a GitHub.

El historial es privado incluso después de la redacción. Requiere acceso al
socket administrativo y nunca accede a GitHub, `CODEX_HOME` ni consume cuota.

## Catálogo público 0.0.2

Las opciones globales son `--version`, `--socket PATH` y `--timeout SEGUNDOS`.
Las consultas que admiten `--json` conservan UUID y campos de auditoría.

```text
vibecoder status [--json]
vibecoder doctor [--json]
vibecoder clock status [--json]
vibecoder pause | resume
vibecoder github login | status [--json]
vibecoder project add [RUTA] [--branch RAMA] [--ignore-dirty]
vibecoder project list [--long] [--json]
vibecoder project status PROYECTO [--json]
vibecoder project PROYECTO users|authorize LOGIN|deauthorize LOGIN
vibecoder plugin list | show PLUGIN
vibecoder worker add PLUGIN [--name NOMBRE] [--approval-policy autonomous|manual]
vibecoder worker list [--long] [--json]
vibecoder worker status WORKER [--json]
vibecoder worker WORKER login|verify|logout|enable|disable
vibecoder worker set WORKER --approval-policy autonomous|manual
vibecoder worker remove WORKER [--json]
vibecoder approval list [--pending] [--worker WORKER] [--json]
vibecoder approval show|approve|deny ID [--json]
vibecoder workflow status | poll PROYECTO [--json]
vibecoder job list [--json]
vibecoder attempt list [--kind PLAN|TASK] [--operation-id ID] [--json]
vibecoder plan retry PROYECTO ISSUE [--json]
vibecoder task retry UUID_O_ISSUE_TAREA [--json]
vibecoder maintenance status|check|reconcile [--json]
vibecoder maintenance reconcile-no-effect EXECUTION_ID [--json]
vibecoder maintenance clear-barrier BARRIER_ID [--json]
vibecoder backup create|list [--json]
vibecoder backup verify|restore BACKUP_ID [--json]
```

`github login` y las decisiones de runtime requieren TTY. `backup create` y
`backup restore` amplían automáticamente el timeout. `pause` no detiene los
servicios ni elimina barreras: solo impide trabajo nuevo.

`worker add` aplica por defecto un timeout específico de 240 segundos (el resto
de operaciones conserva 15 segundos). `--timeout` lo sustituye explícitamente.
Una pérdida de respuesta con `--name` provoca una consulta acotada de la misma
operación durable; repetir exactamente el comando también la consulta y no
crea otro worker.

Estados y códigos de salida de `worker add`:

| Resultado | Código | Significado |
|---|---:|---|
| worker devuelto / `SUCCEEDED` | 0 | éxito confirmado |
| `FAILED` | 5 | fallo confirmado |
| `PENDING` | 6 | el daemon aún procesa el alta |
| `UNKNOWN` | 6 | resultado no confirmado; requiere consulta/reconciliación |
| daemon inaccesible antes de entregar | 3 | no se confirmó la entrega |
| solicitud inválida/incompatible | 2/5 | error local o conflicto remoto confirmado |

En salida humana, `PENDING` y `UNKNOWN` incluyen la identidad de operación y
recomiendan repetir el mismo comando. En JSON se conservan
`registration_operation.id`, `status`, `phase`, `error_category` y fechas. Un
nombre retirado permanece reservado y parámetros distintos para el mismo
nombre se rechazan.

Una referencia `issue25-t4` solo es inequívoca si existe un único candidato en
los proyectos registrados. Ante colisión se rechaza la resolución; use el UUID
que muestra `workflow status --json`.
# Recuperación administrativa de UNKNOWN (introducida en schema v10; runtime actual v15)

```bash
sudo vibecoder task inspect TASK
sudo vibecoder task inspect TASK --json
sudo vibecoder task reconcile TASK --json
sudo vibecoder task resolve TASK --resolution retry --reason "motivo" --yes
sudo vibecoder task resolve TASK --resolution fail --reason "motivo" --yes
sudo vibecoder task resolve TASK --resolution cancel --reason "motivo" --yes
sudo vibecoder session inspect SESSION --json
sudo vibecoder session reconcile SESSION --json
sudo vibecoder session resolve SESSION --reason "motivo administrativo" --yes
sudo vibecoder recovery list --task TASK --json
sudo vibecoder recovery show RESOLUTION --json
```

`cancel` cancela el plan completo conforme a su máquina durable. Sin `--yes`,
`task resolve` presenta la inspección y exige escribir la acción exacta. La
confirmación no sustituye autorización ni comprobaciones de seguridad.
`session resolve` exige `INVALIDAR SESION` y sólo invalida la continuidad; no
declara que la ejecución histórica terminase normalmente. En modo
no interactivo `--yes` es obligatorio; `--request-key UUID` permite reintentar
idempotentemente una petición cuya respuesta se perdió.

Códigos: 0 operación/inspección satisfactoria; 2 uso; 3 daemon inaccesible; 4
autorización; 5 error remoto/interno; 6 resolución rechazada o incertidumbre que
persiste. No existen `completed`, `force`, `delete` ni `ignore`.

`vibecoder status --json`, `vibecoder workflow status --json` y
`vibecoder job list --json` distinguen la espera de capacidad mediante
`capacity_wait_count`, `wait_category`, `wait_reason`, `wait_started_at`,
`next_check_at` y `reevaluation_count`. Esperar capacidad no crea un intento.
