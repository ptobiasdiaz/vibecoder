# Diseño de notificaciones deterministas de incidencias

M08.5 añadirá incidentes persistentes separados de intentos y una outbox de
comentarios. El daemon renderiza plantillas; no hay inferencia ni requisito de
worker. La Issue del plan/tarea es el destino incluso si está inactiva o cerrada
cuando el aviso se refiere a trabajo previamente aprobado.

| Evento | Condición inicial | Política y contenido |
|---|---|---|
| fallo transitorio | primera categoría relevante de una tarea | un aviso por incidente/categoría; estado, efecto y retry |
| cuota | transición a `WAITING_RETRY/QUOTA` | próximo retry y ausencia de acción inmediata |
| capacidad | espera supera umbral propuesto de 2 minutos | agentes/tareas afectados, sin crear aviso por intento |
| capacidad prolongada | sigue sin capacidad a 15 min y luego cada 6 h | actualización acotada del incidente |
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

Los umbrales son propuestas para M08.5 y deberán quedar configurados y probados;
no son comportamiento de M08.0.
