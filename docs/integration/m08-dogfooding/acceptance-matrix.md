# Matriz preliminar de aceptación M08

Ningún escenario está superado en M08.0.

| AC | Incidencia/requisito | Componente e hito | Evidencia offline | Live M08.7 | Garantía M07 afectada |
|---|---|---|---|---|---|
| AC08-01 | plan con agente inválido no elegible | planner, M08.3 | PASS offline: dominio/schema/rutas de plan | PASS live: revisión válida sin corrección | aprobación exacta |
| AC08-02 | corrección sin duplicados/referencias rotas | planner, M08.3 | PASS offline: diagnóstico + corrección completa acotada | no imprescindible | atomicidad |
| AC08-03 | Unicode Markdown correcto | render, M08.4 | PASS offline: valores tipados, listas, multilínea y escapes literales | PASS: comentario y PR #8 confirmados visualmente | conversación/PR |
| AC08-04 | render no cambia digest | render, M08.4 | PASS offline: hash conocido, revisión y payload histórico protegidos | no | revisión inmutable |
| AC08-05 | fallo notificado sin inferencia | outbox, M08.5 | PASS offline: plantilla daemon-owned y recursos invariantes | sí | identidad main |
| AC08-06 | deduplicación tras reinicio/ambigüedad | ledger, M08.5 | PASS offline: episodio, payload/hash/marker y respuesta perdida | focalizada | idempotencia/UNKNOWN |
| AC08-07 | recuperación comunicada | outbox, M08.5 | PASS offline: recuperación causal o supersesión silenciosa | sí | historial |
| AC08-08 | capacidad no crea UNKNOWN | scheduler, M08.2 | PASS offline: espera pre-intento | sí | retries/fencing |
| AC08-09 | capacidad recuperada continúa | scheduler, M08.2 | PASS offline: reserva + intento único | sí | neutralidad worker |
| AC08-10 | espera prolongada acotada | scheduler, M08.2 | PASS offline: 24 h/294 checks/1 episodio/0 intentos | no | persistencia |
| AC08-11 | inspección de tarea UNKNOWN | recovery, M08.1 | PASS offline: DB sintética/redacción | tareas reales | observabilidad |
| AC08-12 | pre-proveedor demostrado recuperable | recovery, M08.1 | PASS offline: categoría y ausencia de referencia | focalizada | no retry ciego |
| AC08-13 | resolución excepcional segura | recovery, M08.1 | PASS offline: retry/fail/cancel | sí | autorización |
| AC08-14 | publicación ambigua bloquea | recovery, M08.1 | PASS offline: ledger UNKNOWN | focalizada | ledger |
| AC08-15 | impide doble ejecución | recovery, M08.1 | PASS offline: transacción/CAS | sí | exclusión |
| AC08-16 | resultado tardío rechazado | recovery, M08.1 | PASS offline: generación obsoleta | focalizada | fencing |
| AC08-17 | auditoría inmutable | recovery, M08.1 | PASS offline: tablas/triggers | sí | historial neutral |
| AC08-18 | resolución interrumpida recuperable | recovery, M08.1 | PASS offline: atomicidad/request key | focalizada | idempotencia |
| AC08-19 | sesión/retirada inspeccionable | recovery, M08.1 | PASS offline: sesión pre-proveedor | focalizada | retirada durable |
| AC08-20 | skew no pierde acción | clock, M08.6 | PASS offline: publicación remota causal pese a UTC local adelantado | PASS live sin skew: aprobación remota aplicada | labels autorizadas |
| AC08-21 | skew no aprueba obsoleta | clock, M08.6 | PASS offline: evento prematuro/empate retenido; supersesión revalidada | PASS live revisión/digest exactos | aprobación exacta |
| AC08-22 | sincronía recupera procesamiento | clock, M08.6 | PASS offline: evidencia ausente retenida y liberada por marker sin duplicado | sí | polling |
| AC08-23 | no propone verificación incompatible | planner, M08.3 | PASS offline: prompts de todas las rutas | PASS live: verificaciones integradas en una tarea con cambios | contrato v2 |
| AC08-24 | implementación sin cambios falla | workflow, M08.3 | PASS offline: `NO_CHANGES` conservado | no | resultado Git |
| AC08-25 | actualización conserva v9 | migration, M08.1–7 | PASS: paquete original y hotfixes actualizados en Debian v9→v14 | PASS VM; servidor de trabajo pendiente | SQLite autoridad |
| AC08-26 | identidades/historia/números/ledger | migration, M08.1–7 | PASS: inventarios pre/post idénticos, integridad/FK correctas | PASS VM | M07.1–M07.8 |
| AC08-27 | update no limpia UNKNOWN | migration, M08.1–7 | PASS: tarea, intento, run, sesión, lease, publicación y barrera preservados | PASS VM; tareas reales pendientes | barreras |
| AC08-28 | backup preserva resoluciones | recovery, M08.1 | PASS: backups oficiales v9 y v14 creados; v9 verificado | PASS VM focal | recuperación |
| AC08-29 | regresión completa | todos, M08.7 | PASS fase A: 407 pruebas, 0 fallos, 0 omisiones | PASS_LIMITED live: planificación/tarea/PR; notificación pendiente | todas |

Focal M08.7 heredado de M08.5: la evidencia durable del intento conserva
incidencias breves sin obligar a publicar avisos obsoletos; una cola finita de
`PUBLISH_NOTIFICATION` prioridad 5 no desplaza tareas de prioridad 20; y desde
`22a1d71` un `Retry-After` válido mayor que 60 segundos prevalece. Rate limit
real permanece `PASS_LIMITED`: se valida con adaptadores para no provocar abuso.
| AC08-30 | tareas reales recuperables si es seguro | recovery, M08.7 | evidencia sintética complementaria | BLOCKED: servidor de trabajo no identificado/autorizado; tareas no consultadas | UNKNOWN/fencing |

## Cobertura transversal

Cada hito debe incluir seguridad, concurrencia, reinicio, persistencia,
backup/restore, migración, actualización, idempotencia, fencing, autorización,
cancelación y retirada cuando su superficie cambie. La aceptación no repetirá
AC-01–AC-36 completos: revalida únicamente garantías tocadas y conserva las
limitaciones aceptadas AC-07/AC-29.
