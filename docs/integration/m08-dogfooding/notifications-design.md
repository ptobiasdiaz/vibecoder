# Diseño de notificaciones deterministas de incidencias

M08.5 añade incidentes persistentes separados de intentos y una outbox de
comentarios. El daemon renderiza plantillas; no hay inferencia ni requisito de
worker. La Issue del plan/tarea es el destino incluso si está inactiva o cerrada
cuando el aviso se refiere a trabajo previamente aprobado.

| Evento | Condición inicial | Política y contenido |
|---|---|---|
| fallo transitorio | primera categoría relevante de una tarea | un aviso por incidente/categoría; estado, efecto y retry |
| cuota | transición a `WAITING_RETRY/QUOTA` | próximo retry y ausencia de acción inmediata |
| capacidad | `capacity_waits` supera 900 segundos continuos | tarea/agente afectados, sin crear aviso por intento |
| fallo definitivo | transición terminal funcional/permanente | categoría, consecuencias y comandos realmente disponibles |
| conflicto Git | rama/ancestría/propiedad no demostrable | bloqueo, no force-push, intervención requerida |
| dependencia bloqueada | prerequisito terminal impide progreso | una vez por conjunto estable de blockers |
| UNKNOWN | primera barrera correlacionada | último punto confirmado, prohibición de retry ciego y `inspect/reconcile` |
| resolución administrativa requerida | reconciliación no concluyente | acción y controles disponibles |
| resolución/recuperación | incidente cambia a resuelto | evidencia/resolución, tarea que continuará o estado terminal |

## Identidad, persistencia e idempotencia

Un incidente tiene clave estable `(project, issue, entity, category,
generation)`. Sus intentos actualizan contadores y timestamps, no crean nuevos
comentarios. Cada publicación posee marker no falsificable por contexto,
payload hash e idempotency key. Antes de POST se registra intención; una
respuesta perdida se reconcilia buscando marker y autoría propia. Reinicios
continúan la outbox. GitHub inaccesible deja publicación `UNKNOWN` y no genera
otra.

La plantilla mínima contiene referencia visible/UUID redactable, agente,
estado, categoría comprensible, consecuencia para el plan, próximo retry y si
requiere intervención. Nunca incluye token, ruta privada, prompt, traceback,
lease token, sesión privada ni contenido no autorizado. La firma usa la
identidad lógica responsable (`main` para avisos de coordinación), no worker.

## Ruido y ciclos

- transición, no polling, crea el incidente;
- misma categoría agrega intentos;
- recordatorios usan ventanas durables, no sleeps;
- resolución produce como máximo una comunicación final;
- comentarios propios se excluyen del contexto mediante publicación/marker;
- cambios de Issue activa/cerrada no eliminan avisos de trabajo aprobado;
- no se sugieren `retry` o resolución si inspección los rechaza.

El umbral efectivo es constante, centralizado y probado con reloj controlado:
900 segundos. No hay recordatorios periódicos: un episodio genera como máximo
un aviso inicial y, si fue publicado, uno de recuperación.

## Implementación

`operational_incidents` conserva identidad, episodio, categoría, severidad y
estado. `notification_outbox` conserva payload, hash, marker, entrega y enlace
al ledger. Triggers protegen payload e identidades. Los jobs
`PUBLISH_NOTIFICATION` usan prioridad 5 y no consumen capacidad de agente. Las
barreras de ejecución permiten informar de su propia incidencia; una pausa,
GitHub offline o una barrera de restore impiden el envío.

Una cuota persistente limita a ocho las publicaciones completadas consecutivas
cuando existe otro job elegible. Después progresa el job no-notificación más
prioritario, aunque su prioridad sea inferior a 5. Así una llegada sostenida no
produce starvation de polling, conversaciones, planificación, tareas,
reconciliaciones, PR, correcciones o cancelaciones; el historial de jobs hace
que el límite sobreviva a reinicios.

## Evidencia live M08.7

La Issue #9 confirmó el umbral real de 900 segundos, una apertura y una
recuperación publicadas, correlacionadas y deduplicadas. Nueve reevaluaciones de
capacidad produjeron cero intentos/runs/sesiones/workspaces. Un reinicio antes de
recuperar y otro posterior conservaron exactamente dos comentarios, una entrega
por transición, sus markers y hashes. La publicación funcionó sin worker READY
y sin inferencia.
