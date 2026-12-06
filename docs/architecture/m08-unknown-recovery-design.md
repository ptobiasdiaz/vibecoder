# Diseño M08 — inspección y recuperación de UNKNOWN

Este documento concreta ADR-0034 sin implementar M08.1.

## Inventario de incertidumbre

| Entidad | Representación actual | Entrada en incertidumbre | Evidencia y bloqueo actuales | Carencia |
|---|---|---|---|---|
| Intento de plan/tarea | `workflow_attempts.status=UNKNOWN` | resultado ambiguo, reinicio | ejecución enlazada, categoría y barrera; impide retry | vista correlacionada y resolución atómica |
| Run de tarea | `task_runs.status=UNKNOWN`; tarea `BLOCKED` | ejecución sin terminal confirmado | workspace, sesión, ejecución y base | no hay inspección administrativa completa |
| Ejecución de proveedor | `provider_executions.outcome=UNKNOWN` | transporte, runtime o reinicio | referencia del proveedor, eventos e historial | `reconcile-no-effect` cubre solo un subconjunto pre-proveedor |
| Lease de agente | `agent_execution_leases.status=UNKNOWN` | ejecución ambigua o reinicio | token, generación, worker y ejecución | salida excepcional segura insuficiente |
| Sesión/handle | sesión `CREATING/UNKNOWN`, handle invalidado o no | creación/reanudación interrumpida | worker, referencia nativa, manifiesto | falta inspección y resolución conjunta |
| Job | `scheduled_jobs.state=UNKNOWN` | lease vencido con efecto posible | job lease y entidad fuente | correlación débil con barreras y efectos |
| Git/GitHub | `external_operations.status=UNKNOWN` | push, PR, comentario, label | idempotency key, payload hash, marker, SHA y ref | cobertura desigual por tipo de efecto |
| Publicación | publication `UNKNOWN` | respuesta perdida | marcador durable y operación externa | diagnóstico disperso |
| Aprobación runtime | `runtime_approval_requests.status=UNKNOWN` | entrega no confirmada | actor, decisión, request provider | no debe reproducirse automáticamente |
| Retirada de worker | step `UNKNOWN`, worker `DRAINING` | launcher/limpieza ambigua | pasos, blockers, propiedad Unix | no hay resolución común por evidencia |
| Restore | barrera activa y journal | snapshot potencialmente antiguo/interrupción | manifest, rollback y estado remoto | barrera es global y poco explicativa |
| Materialización | `CONFLICT/FAILED` y aprobación conservada | transacción fallida | revisión/digest/materialization | normalmente no es UNKNOWN; no mezclar |

Los `UNKNOWN` de ejecución, sesión, publicación e identidad no son
intercambiables. Una barrera global es una proyección de seguridad, no la fuente
de verdad ni una entidad que deba borrarse aisladamente.

## Inspección administrativa

Sintaxis propuesta, coherente con la CLI daemon-owned:

```text
vibecoder task inspect TASK [--json]
vibecoder maintenance inspect execution|session|worker ID [--json]
```

`TASK` conserva la resolución actual: UUID inequívoco; una referencia visible
ambigua se rechaza salvo contexto explícito de proyecto. La respuesta incluye:

- proyecto, Issue, plan, revisión y digest;
- UUID, referencia visible, agente y revisión;
- dependencias y dependientes;
- intentos, runs, worker, lease, fencing, sesión y handle;
- último punto confirmado y evidencia de posible inicio del proveedor;
- procesos/unidades observables sin ejecutar inferencia;
- workspace, base, commits, rama, PR, marker y ledger;
- barreras correlacionadas, efectos ambiguos y evidencia faltante;
- acciones actualmente admisibles y razones de rechazo.

Cada hecho usa uno de cuatro estados: `CONFIRMED`, `NOT_CONFIRMED`, `UNKNOWN` o
`NOT_APPLICABLE`. `NOT_CONFIRMED` significa que una fuente autoritativa negó el
hecho; nunca es sinónimo de «no se encontró una fila».

## Reconciliación automática

```text
vibecoder task reconcile TASK [--json]
vibecoder maintenance reconcile ENTITY ID [--json]
```

La reconciliación observa sin repetir efectos: runtime/launcher, procesos,
sesión, historial, workspace, Git remoto, GitHub, markers y ledger. Resultados:

- `RESOLVED_CONFIRMED`: estado terminal probado;
- `RESUME_CONFIRMED_PHASE`: existe una fase local idempotente posterior;
- `RETRY_ALLOWED`: se probó que el proveedor no comenzó y no hubo efectos;
- `ADMIN_RESOLUTION_REQUIRED`: terminó la ejecución pero queda incertidumbre;
- `BLOCKED_AMBIGUOUS_EFFECT`: existe publicación o efecto no identificable;
- `UNCHANGED_UNKNOWN`: evidencia insuficiente.

Una rama solo se atribuye por nombre canónico más marcador/ledger/SHA y
ancestría. Un PR nunca se identifica solo por título. No se repiten pushes,
comentarios o PR con resultado ambiguo.

## Resolución excepcional

Sintaxis propuesta:

```text
vibecoder task resolve TASK --resolution retry|fail|cancel \
  --reason "explicación obligatoria" [--json]
```

- `retry`: invalida persistentemente el intento anterior, incrementa fencing y
  crea después un intento e idempotency key nuevos; conserva UUID, número,
  agente, DAG e historia.
- `fail`: deja la incertidumbre histórica y registra que el estado operativo
  fue cerrado administrativamente; no simula un terminal del proveedor.
- `cancel`: solo aplica la cancelación durable del plan existente; no altera el
  DAG ni revive planes cancelados.

No existe `completed`. Una tarea satisfactoria exige resultado verificable.

## Atomicidad y carreras

La resolución efectiva usa `BEGIN IMMEDIATE` y compare-and-swap sobre estado,
generación y revisión de evidencia. Dentro de la transacción se crea primero
una intención `PENDING`, se vuelven a comprobar plan/cancelación/operaciones y
se invalida el fencing. Las observaciones externas se recopilan antes, pero se
revalidan mediante identificadores/etags/SHA inmediatamente antes de aplicar.
Una fase posterior idempotente concluye el registro `APPLIED` o lo deja
`UNKNOWN` recuperable.

Scheduler, reconciliador, administrador, retirada y restore deben reconocer la
intención de resolución como exclusión persistente. Resultados tardíos pasan
por `assert_fence`; una generación invalidada no puede modificar tarea, run,
publicación ni ledger.

## Persistencia implementada en M08.1

La migración v9→v10 añade:

- `administrative_resolutions` (intención, actor, razón, estado y CAS);
- `administrative_resolution_checks` (hecho, resultado y evidencia redactada);
- correlación conservadora de barreras históricas mediante su identidad de
  ejecución; las barreras que no puedan atribuirse no se despejan.

La migración no cambia ningún UNKNOWN existente ni limpia barreras. Los JSON de
evidencia se versionan, se limitan y se redactan. Resoluciones rechazadas también
son auditoría inmutable. Backup/restore incluye las tablas nuevas.

La implementación efectiva expone `task inspect|reconcile|resolve`, `session
inspect|reconcile|resolve` y `recovery list|show`. La invalidación excepcional
de sesión exige terminación observada por el launcher privilegiado; `cancel`
aplica el alcance completo del plan. No existe resolución administrativa de
éxito.

## Evidencia necesaria para las dos tareas reales

M08.0 no dispone de autorización para el servidor de trabajo y no inventa UUID.
M08.7 deberá obtener, mediante la CLI instalada: `workflow status`, intentos,
jobs, inspección nueva, worker/retirement, maintenance, historial y observación
Git/GitHub. Para cada tarea se exige correlacionar intento, run, lease,
generación, sesión, worker, posible referencia del proveedor, workspace,
commit/rama/PR y ledger. Solo entonces podrá clasificarse como pre-proveedor
recuperable, resolución administrativa candidata o efecto externo bloqueante.

## Caso histórico m079-c

El mismo modelo puede inspeccionar sus sesiones y pasos de retirada. Resolver
una sesión no implica retirar el worker: la máquina DRAINING continúa únicamente
cuando todos sus blockers quedan confirmadamente resueltos. La ausencia de
evidencia concluyente conserva `UNKNOWN` y los recursos privados.
