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
   `worker-add:<nombre-normalizado>` y devuelve su identidad durable.
2. La CLI aplica una espera específica compatible con los límites internos de
   instalación/provisión/probe, manteniendo `--timeout` como override explícito.
3. Si pierde comunicación, informa «resultado desconocido; consulte la
   operación», no «alta fallida».
4. Una consulta por nombre/operación devuelve `RUNNING`, `SUCCEEDED` o `FAILED`
   y el worker correlacionado, sin secretos.
5. Repetir el alta consulta la operación existente: `SUCCEEDED` devuelve el
   mismo worker sin mutación; `RUNNING` no inicia otra; `FAILED` solo reanuda
   conforme a la fase durable y no reemplaza silenciosamente un worker.

Códigos: 0 solo para éxito confirmado; 5 para fallo confirmado; pérdida de
comunicación conserva un código no cero y un diagnóstico explícitamente
ambiguo. M09.3 decidirá si reutiliza 5 con código estructurado o asigna uno ya
compatible, sin romper los errores actuales. Reinicio marca/interpreta la
operación según evidencia persistida y reconcilia recursos antes de reanudar.
