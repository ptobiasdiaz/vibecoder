# Diseño de fases, conservación y recuperación de resultados

## Resultados independientes

- **Runtime:** respuesta original del plugin y evidencia de inicio/terminación.
- **Restore:** transferencia segura del workspace al daemon.
- **Operación:** combinación de runtime, restore y entrega al daemon.
- **Tarea:** validación posterior de contrato Git, cancelación, dependencias,
  fencing y efectos externos.

Un runtime `SUCCEEDED` con restore fallido no es una tarea completada; tampoco
es un prelaunch. El resultado conocido se conserva y la consolidación queda
bloqueada hasta restaurar y revalidar.

## Fases y clasificación

| Fase/evidencia | Clasificación permitida |
|---|---|
| `VALIDATION`, runtime no iniciado confirmado | `PRELAUNCH_REJECTED` |
| `WORKSPACE_PREPARE`, runtime no iniciado confirmado | `WORKSPACE_PREPARE_FAILED` |
| `LAUNCH_REQUESTED`, inicio no confirmado | `UNKNOWN`/`START_UNCONFIRMED` |
| `RUNTIME_STARTED` | nunca `PRELAUNCH_REJECTED` |
| `RUNTIME_COMPLETED`, resultado conocido | conservar outcome original |
| `RUNTIME_COMPLETED`, resultado ausente | `RUNTIME_RESULT_UNAVAILABLE`, bloqueado |
| `RESULT_CAPTURED`, restore fallido | `WORKSPACE_RESTORE_FAILED`, resultado intacto |
| `RESULT_DELIVERY`, respuesta perdida | reconciliar handoff; no retry ciego |
| `DAEMON_CONSOLIDATION` | revalidar fence, Git, plan y ledger |

## Handoff durable del launcher

ADR-0035 establece un spool root-owned acotado. Tras validar el envelope del
runtime y antes de restaurar, el launcher escribe un registro correlacionado con
attempt, execution, worker, session, lease/generación y workspace mediante
archivo temporal, `fsync`, rename atómico y `fsync` del directorio. Solo incluye
el resultado protocolario permitido y diagnósticos redactados.

El daemon importa por identidad estable dentro de una transacción v15. Una
repetición compara hash y contenido inmutable: mismo contenido es idempotente;
contenido distinto bloquea como conflicto. El acuse se emite únicamente después
de persistir. Un registro no acusado se conserva para reconciliación tras
reinicio o pérdida de respuesta. Su retirada exige acuse durable; backup y
restore preservan los registros importados y las barreras.

## SQLite v15 implementado

M09.2 requiere una migración aditiva v14→v15 porque v14 solo conserva el
resultado final de `provider_executions` y no puede representar por separado la
fase, el resultado original y restore. Se diseñan:

- `execution_phase_evidence`: eventos append-only, secuencia, fase, estado,
  categoría, hash y timestamps;
- `runtime_result_handoffs`: identidad única, correlaciones, payload redactado,
  hash, estado de importación y acuse;
- `workspace_restorations`: operación idempotente, workspace/ejecución,
  generación, estado, intento y diagnóstico.

Los nombres finales se conservaron. La migración no reclasifica filas
históricas, no inventa resultados y mantiene v9→…→v14→v15. Los registros v14
afectados se descubren por evidencia explícita y quedan bloqueados si falta.

El launcher expone inventario y acuse mediante su protocolo privilegiado. El
daemon importa antes de ejecutar la recuperación genérica de reinicio. Los
payloads contienen únicamente outcome, categoría, referencias protocolarias y
resultado estructurado; no incluyen prompts, entornos, logs completos ni
razonamiento privado.

## Recuperación

Con handoff conocido, fence válido o invalidado de forma segura, terminación
confirmada y ausencia de efectos ambiguos, se reintenta solo restore y después
se continúa la consolidación del intento original. No se repite inferencia. Si
falta resultado, terminación o coherencia, se conserva `UNKNOWN`/bloqueo y se
aplica ADR-0034. Archivos modificados nunca sustituyen el resultado contractual.
