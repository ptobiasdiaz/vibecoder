# ADR-0034 — Resolución administrativa controlada de UNKNOWN

Estado: aceptada e implementada offline en M08.1.

## Contexto

La política anterior es deliberadamente conservadora: un efecto `UNKNOWN`
bloquea operaciones incompatibles hasta que la reconciliación obtiene evidencia
concluyente. Esa política evitó reintentos ciegos, pero el dogfooding mostró
casos sin una salida administrativa suficientemente expresiva. La expiración de
un lease, la desaparición de un worker o la ausencia de respuesta no prueban que
el proveedor no se iniciara ni que no existan efectos externos.

## Decisión

La reconciliación automática basada en evidencia sigue siendo la primera vía.
Cuando quede incertidumbre residual, un administrador autenticado por el socket
Unix podrá solicitar una resolución excepcional `retry`, `fail` o, cuando sea
coherente con la cancelación aprobada, `cancel`. No existirá una resolución
administrativa `completed`.

La operación tendrá dos fases durables:

1. inspección de solo lectura, que presenta hechos como `CONFIRMED`,
   `NOT_CONFIRMED`, `UNKNOWN` o `NOT_APPLICABLE`;
2. resolución transaccional, que vuelve a obtener y revalida toda evidencia,
   registra la intención y aplica compare-and-swap sobre estado y generación.

Una inspección anterior nunca autoriza por sí sola una resolución posterior.

## Comprobaciones obligatorias

Antes de resolver deben verificarse conjuntamente:

- la ejecución anterior ya no puede seguir produciendo efectos: procesos,
  unidad, runtime, worker, lease, sesión y recursos privados;
- se incrementa o invalida persistentemente el fencing antes de permitir un
  intento nuevo, y cualquier resultado tardío será rechazado;
- workspace, commits, ramas, PR, marcadores y ledger no contienen una
  publicación remota ambigua;
- se inventarían cero hechos: ausencia de evidencia continúa siendo `UNKNOWN`;
- plan, revisión, agente, dependencias, cancelación y barreras siguen siendo
  compatibles con la resolución;
- no existe otra ejecución, reconciliación, retirada o restauración concurrente;
- el actor está autorizado por credenciales de peer del socket administrativo.

Si una publicación remota conserva identidad o resultado ambiguos, `retry` no
está permitido. La aceptación administrativa de riesgo residual no sustituye
estas comprobaciones.

## Persistencia y auditoría

M08.1 añade una migración aditiva compatible desde schema v9. El registro
inmutable de resoluciones conservará: identidad, entidad, proyecto, tarea,
intento, sesión, lease, worker, actor, motivo obligatorio, resolución,
evidencias redactadas, resultado de cada comprobación, incertidumbre residual,
estados anterior y posterior, generación de fencing y resultado final.

Las resoluciones repetidas usan una identidad e idempotency key estables. M08.1
no mantiene una transacción abierta durante observaciones: observa, revalida y
consolida intención, fencing, estados y auditoría en una única transacción. Una
interrupción anterior no deja mutación; una posterior se recupera mediante la
request key. Backup y restore preservan tanto decisiones aplicadas como
rechazadas. La historia distingue un resultado confirmado de una decisión
administrativa.

## Sesiones, workers y cancelación

La inspección común aceptará entidades de tarea, ejecución, sesión y worker.
Los comandos de conveniencia podrán especializar la vista, pero utilizarán el
mismo servicio de evidencia. Resolver una sesión no elimina un worker ni libera
otras incertidumbres. La retirada continuará mediante su máquina durable.

`cancel` no crea cancelación individual arbitraria: se limita a aplicar o
continuar la política existente del plan. Un plan cancelado no se reactiva y
ninguna resolución elude aprobación humana.

## Alternativas descartadas

- reintento ciego;
- eliminación de tareas o historia;
- modificación directa de SQLite;
- opción `--force` genérica;
- liberación basada solamente en expiración;
- declaración arbitraria de éxito;
- ignorar publicaciones remotas ambiguas.

## Consecuencias y riesgos residuales

La recuperación será más operable sin debilitar fencing ni idempotencia, a
costa de una migración, una máquina de estados adicional y más evidencia
administrativa. Algunos efectos externos ajenos a Git/GitHub pueden no ser
observables; en esos casos la operación seguirá bloqueada. Los detalles de
terminación comprobable por cada plugin se implementarán y probarán en M08.1,
no se presuponen en este ADR.

## Aclaración de implementación

Schema v10 conserva dos tablas: `administrative_resolutions` para intención y
resultado, y `administrative_resolution_checks` para evidencias inmutables.
La confirmación CLI es una protección de operador; la autorización real procede
de credenciales Unix del socket y todas las comprobaciones se repiten en el
servicio. El launcher raíz sólo devuelve un recuento redactado de unidades y
procesos del UID dedicado; no expone argumentos o entorno. La cancelación
administrativa tiene alcance de plan, no de tarea.
