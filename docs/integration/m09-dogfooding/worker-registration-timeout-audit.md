# Auditoría del timeout de alta de workers

## Flujo y causa

`vibecoder worker add` usa `ControlClient(timeout=15)`. El daemon recibe la
petición por AF_UNIX, resuelve/verifica o instala el ejecutable, solicita al
launcher root la identidad Unix, persiste worker/política/identidad, ejecuta el
probe y completa `worker_registration_operations`. El cliente desconectado no
cancela este flujo.

El caso observado duró 22,416 s y acabó `COMPLETED/SUCCEEDED`; el worker quedó
`READY`. Una reproducción con demora controlada confirmó timeout del cliente,
continuación del servidor y respuesta tardía sobre socket cerrado. El código 5
describe un fallo de operación local, pero no distingue resultado remoto
desconocido. La instrumentación no permite atribuir el tramo lento a una
subfase concreta.

## Diseño M09.3

Se reutiliza `worker_registration_operations`; no se crea una cola nueva.

1. `worker.add` crea o recupera la identidad determinista
   `worker-add:<nombre-normalizado>:<hash-de-solicitud>` y devuelve su identidad
   durable. El hash incluye plugin/versión, política y configuración.
2. La CLI aplica una espera específica compatible con los límites internos de
   instalación/provisión/probe, manteniendo `--timeout` como override explícito.
3. Si pierde comunicación, informa «resultado desconocido; consulte la
   operación», no «alta fallida».
4. La consulta de solo lectura `worker.registration-status` devuelve
   `PENDING`, `UNKNOWN`, `SUCCEEDED` o `FAILED`
   y el worker correlacionado, sin secretos.
5. Repetir el alta consulta la operación existente: `SUCCEEDED` devuelve el
   mismo worker sin mutación; `PENDING`/`UNKNOWN` no inician otra; `FAILED`
   informa el fallo confirmado y nunca reintenta ciegamente.

Códigos implementados: 0 solo para éxito confirmado; 5 para fallo confirmado;
6 para operación pendiente o resultado no confirmado; 3 si no pudo contactarse
al daemon antes de entregar la solicitud. La espera específica es 240 s (dos
descargas de 60 s, provisión y probe de 30 s, más 60 s de margen); el
timeout general continúa en 15 s y `--timeout` conserva precedencia. Un reinicio
marca `RECONCILIATION_REQUIRED` salvo que el worker persistido demuestre que el
alta ya terminó.

M09.3 no añade esquema ni scheduler: reutiliza la tabla v15. Las fases acotadas
permiten distinguir duración de negocio de pérdida de conexión. La validación
offline demuestra que una respuesta tardía a un socket cerrado no revierte el
resultado durable; la prueba Debian real queda reservada a M09.4.
