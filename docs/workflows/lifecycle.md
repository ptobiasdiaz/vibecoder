# Estados y eventos

## Proyecto

`UNINITIALIZED → BOOTSTRAPPING → DESIGNING → READY → ACTIVE`.

## Issue

`NEW → DISCUSSION → APPROVED → IMPLEMENTING → REVIEW → MERGED`.

Estados auxiliares: `WAITING_HUMAN`, `WAITING_AGENT`, `WAITING_QUOTA`, `BLOCKED`, `FAILED`, `CANCELLED`. Una revisión puede devolver el trabajo a implementación. No inferir `MERGED` por un PR cerrado sin merge.

En la línea M07.6 la habilitación conversacional es una dimensión independiente
del plan. Un evento autorizado de `vibecoder:active` abre un periodo; su retirada
lo cierra sin detener trabajo aprobado. `vibecoder:approve` y
`vibecoder:cancel` son acciones consumibles vinculadas al ciclo y revisión
observables en el momento del evento. SQLite, no el snapshot de labels, conserva
la transición y su evidencia.

## Eventos relevantes

- `issues.opened`: encolar análisis principal.
- `issue_comment.created`: procesar comentarios humanos o respuestas correlacionadas; filtrar ecos del bot.
- `issues.labeled`/`unlabeled`: ingerir el evento real, autorizar por ID numérico,
  deduplicar y aplicar activación, aprobación o cancelación exactas.
- `pull_request`/`pull_request_review`/`pull_request_review_comment`: actualizar revisión, comentarios técnicos y merge.

## Autorización

Solo un humano con permisos suficientes puede activar la etiqueta de aprobación. El principal selecciona especialistas; el orquestador valida el registro activo. Merge solo humano conforme a protección de ramas.

## Ejecución

Bloquear sesión, registrar intención, publicar prompt, ejecutar turno, publicar resultado, reconciliar IDs y liberar bloqueo. Si falla en medio de efectos externos, consultar GitHub y estado persistido antes de repetir. No iniciar dos turnos simultáneos de una misma sesión.

En el worker local de M02, el intento se crea antes de llamar a Codex; thread y turn se
persisten en cuanto se conocen. Un reinicio deja el intento `UNKNOWN` y la tarea
`WAITING`. Solo la consulta de historial o una decisión explícita puede cerrarlo; el
prompt no se reenvía automáticamente.

En M03.2, un comentario pasa por `RECEIVED → QUEUED → RUNNING → RESPONSE_PENDING →
COMPLETED`. `IGNORED` representa ecos del bot; `REJECTED`, actor no autorizado o directiva inválida;
`BLOCKED` conserva una ejecución fallida o incierta. La publicación se reintenta desde
`RESPONSE_PENDING` sin volver a ejecutar Codex.

En M03.3, una generación pasa por `PREPARING_WORKSPACE → PENDING → GENERATING →
VALIDATING → READY_TO_PUBLISH`. Un fallo de validación o ejecución incierta conserva
el workspace en `BLOCKED`; nunca reenvía automáticamente el prompt ni crea un segundo
commit.
