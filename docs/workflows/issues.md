# Workflow de GitHub Issues en vibecoder 0.0.2

## Conversación y acciones

Una persona autorizada activa una Issue con `vibecoder:active` y conversa en lenguaje natural. Main interpreta la intención, responde o delega a un especialista permanente. Los seguimientos pueden conservar destinatario. Las conversaciones se ejecutan en solo lectura y nunca autorizan commits, planes o cancelaciones.

Las únicas labels de acción son:

- `vibecoder:active`: periodo conversacional persistente; retirarla no cancela trabajo aprobado.
- `vibecoder:approve`: consume un evento humano autorizado y aprueba exactamente la revisión publicada elegible.
- `vibecoder:cancel`: cancela el plan vigente sin revertir resultados anteriores.

Las acciones approve/cancel son incompatibles, consumibles e idempotentes. Un snapshot no autoriza. Eventos propios, no autorizados, prematuros u obsoletos no producen transiciones. Una frase como «adelante» sigue siendo texto, no aprobación.

## Proyección de estado

SQLite determina el estado; GitHub solo lo representa. El daemon reconcilia estas labels si alguien las modifica manualmente:

| Label | Significado |
| --- | --- |
| `vibecoder:planning` | main elabora una propuesta |
| `vibecoder:awaiting-approval` | revisión publicada elegible |
| `vibecoder:queued` | trabajo aprobado pendiente |
| `vibecoder:working` | alguna tarea ejecutándose |
| `vibecoder:awaiting-merge` | espera integración humana |
| `vibecoder:waiting-retry` | espera backoff persistente |
| `vibecoder:blocked` | existe una barrera operativa |
| `vibecoder:failed` | fallo terminal |
| `vibecoder:cancelling` | cancelación espera operaciones previas |
| `vibecoder:cancelled` | cancelación completada |
| `vibecoder:completed` | todo el trabajo requerido está completado |

## Planes, tareas y Git

Main publica revisiones inmutables con digest, agentes, tareas, asignaciones, dependencias y criterios. Preguntas ordinarias no invalidan; una solicitud de cambio crea otra revisión. Tras `vibecoder:approve`, la materialización transaccional crea agentes/definiciones, tareas y DAG una sola vez.

La revisión visible usa Markdown para listas y conserva nombres, descripciones
y criterios Unicode. Esta presentación no forma parte del cálculo del digest:
la fuente aprobable continúa siendo el contrato canónico inmutable. Un payload
de publicación ya consolidado no se regenera bajo la misma identidad.

Cada tarea conserva UUID interno, ID local de propuesta y número visible acumulativo por Issue. Propuestas, revisiones, planes administrativos, retries y correcciones no consumen números. Los números confirmados nunca se reutilizan ni determinan dependencias.

```text
Issue #25, plan p2, tarea 4
Referencia: issue25-t4
Rama: vibecoder/issue25-p2-t4
PR: issue25-t4: Objetivo aprobado
```

Tareas independientes parten del HEAD remoto verificado; dependientes heredan resultados de predecesores. Una colisión de rama se bloquea salvo que ledger, SHA, base y marcadores demuestren propiedad. No hay force-push, merge o cierre explícito automático.

GitHub puede cerrar la Issue al fusionar humanamente un PR con referencia de cierre. Ese cierre no prueba que el plan esté completo: vibecoder sigue tareas pendientes y solo proyecta `completed` al satisfacer su estado real. Una Issue cerrada cuyo último plan ya terminó se desactiva conversacionalmente.

## Incidencias automáticas

El daemon puede publicar fallos, bloqueos, esperas de capacidad superiores a
900 segundos y recuperaciones aunque `vibecoder:active` se haya retirado o la
Issue esté cerrada. Esos avisos no reactivan ni reabren la Issue, no aprueban o
cancelan planes y no son respuestas inferidas. Una incidencia estable genera
como máximo un aviso inicial y, si este se confirmó, uno de recuperación.
