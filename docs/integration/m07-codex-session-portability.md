# M07.0 — Pruebas de portabilidad de sesiones Codex

Fecha: 29 de noviembre de 2026. Entorno live: Debian Sid, systemd 262, kernel
7.3.3, dos UIDs de worker independientes y `codex-cli 0.167.0`. Los prompts,
archivos y claves fueron sintéticos. No se usó GitHub ni se copiaron
credenciales.

Los scripts reproducibles están en
[`experiments/m07_codex_sessions`](../../experiments/m07_codex_sessions/).
Las pruebas live son deliberadamente opt-in y requieren un home de worker ya
autenticado; las unitarias no usan red ni Codex.

## Matriz

| POC | Estado | Tipo | Resultado observado |
|---|---|---|---|
| POC-01 Reanudación básica | PASS | live | Un App Server creó un thread y otro proceso lo reanudó; recordó `M07-SYNTHETIC-7319`. |
| POC-02 Otro workspace | PASS | live | Resume informó el nuevo cwd, escribió solo allí y el origen fue inaccesible. |
| POC-03 Otro `CODEX_HOME` | BLOCKED | live parcial | Un home sin auth cargó 2 turnos copiando solo el rollout; no pudo demostrarse un nuevo turno sin autenticarlo. |
| POC-04 Otro UID | BLOCKED | live parcial | Otro UID bajo systemd cargó los 2 turnos y no accedió al origen; continuación inferencial bloqueada por auth independiente ausente. |
| POC-05 Otra cuenta | BLOCKED | no ejecutada | No había una segunda cuenta autorizada; no se solicitaron credenciales ni se eludió identidad. |
| POC-06 Herramientas/archivos | PASS | live | Se capturaron mensajes, comandos, resultados y archivos; tras resume las herramientas actuaron en el receptor. |
| POC-07 Eliminar origen | BLOCKED | live parcial | Tras borrar solo el rollout sintético original, el receptor reiniciado leyó 2 turnos; no hubo nuevo turno por falta de auth. |
| POC-08 Exclusión mutua | PASS | live sin inferencia | El segundo escritor recibió error RPC -32600 `already has an active writer`. |
| POC-09 Interrupciones | PASS | offline | La publicación atómica no dejó bundle visible/parcial; checksum y manipulación se detectan. |
| POC-10 Historial propio | PASS | live + offline | Se capturaron eventos ordenados, herramientas, errores/estados, modelo y tokens; lectura posterior devolvió 2 turnos. |
| Reconstrucción de contexto | PASS | live | Una sesión nueva eligió `JSON`, decisión vigente, frente a la propuesta histórica rechazada `XML`. |

`BLOCKED` significa que el objetivo completo no se demostró. Las observaciones
parciales no se presentan como portabilidad conversacional completa.

## Procedimiento live resumido

### POC-01, POC-02, POC-06 y POC-10

1. Se crearon dos workspaces privados en el storage de `codex-1`.
2. Un proceso App Server bajo el UID real recibió una clave sintética y creó
   `tool-origin.txt`.
3. El proceso terminó con `turn/completed/status=completed`.
4. El workspace A pasó a ser `root:root 0700`.
5. Otro proceso reanudó el thread con `cwd=workspace-b`.
6. Codex recordó la clave y creó `tool-receiver.txt` en B.
7. Un acceso real del UID a A devolvió `ACCESS_DENIED`.

Ambos procesos usaron las propiedades systemd de producción. El segundo
`thread/read` informó dos turnos, modelo `gpt-6.2-sol` y provider `openai`.

### POC-03, POC-04 y POC-07

El bundle experimental incluyó exactamente `manifest.json` y el rollout JSONL,
con permisos privados y SHA-256. Se copió mediante root al storage de
`codex-2`, se cambió la propiedad al segundo UID y se materializó atómicamente.
No se copiaron `auth.json`, configuración, bases SQLite, caches ni locks.

Resume por el campo `path` experimental falló con `no rollout found`. Al colocar
el rollout bajo la convención interna `sessions/YYYY/MM/DD`, resume por ID cargó
dos turnos, aun con el receptor no autenticado. Después se eliminó únicamente
el rollout sintético de origen. Un proceso receptor nuevo siguió obteniendo dos
turnos con estado `notLoaded`.

Esta evidencia prueba que el rollout contiene historial suficiente para carga
local en este caso. No prueba que el proveedor permita continuar la inferencia
con otra cuenta, ni que un rollout aislado sea suficiente después de cualquier
compactación o cambio de versión.

### POC-08

Un App Server mantuvo el thread reanudado durante 12 segundos. Otro proceso,
mismo UID/home/thread, intentó reanudarlo y fue rechazado. No hubo inferencia.
El núcleo futuro debe añadir un lease con fencing; no debe desactivar este lock.

### POC-09

`session_bundle.py` valida la cabecera `session_meta`, el ID, JSONL, tipo de
archivo, número de links y checksum. Publica staging mediante `os.replace` y
`fsync`. Un hook de fallo después de copiar el rollout dejó cero destino y cero
staging residual. Esto demuestra una primitiva de copia, no aprueba el formato
interno para producción.

### Reconstrucción

Se inició un thread nuevo con identidad/responsabilidad, una decisión histórica
rechazada y la decisión consolidada vigente. La respuesta exacta fue `JSON`.
La prueba demuestra continuidad funcional básica por contexto explícito, no
equivalencia semántica con un thread nativo.

## Eventos y consumo

Se ejecutaron exactamente **3 turnos live**: dos en el thread portable y uno de
reconstrucción. El thread de dos turnos terminó con métricas acumuladas de
70.947 tokens (65.024 cached input, 70.686 input contabilizados por Codex, 261
output); la prueba reconstruida informó 16.463 tokens totales (13.696 cached,
16.458 input y 5 output). Son métricas notificadas por App Server, no facturación.

El elevado input incluye el contexto/instrucciones del runtime aun usando
prompts breves; por eso no se repitieron inferencias concluyentes.

## Seguridad y limpieza

- El origen real histórico del usuario no se leyó ni movió.
- Solo se borró el rollout sintético creado por esta prueba.
- El receptor nunca pudo leer el storage del emisor.
- No se copiaron credenciales ni se autenticó `codex-2`.
- No quedaron unidades `vibecoder-m07-*` activas.
- Tras extraer el resumen redactado, `thread/delete` eliminó los dos threads
  sintéticos y se borraron únicamente los árboles `m07-poc` creados para la
  auditoría. No quedaron rollouts ni unidades experimentales.

## Reproducción offline

```bash
python3 -m unittest -v tests.test_m07_session_experiments
```

La ejecución live exige adaptar rutas a un worker desechable autorizado y usar
`app_server_probe.py` bajo su UID. No existe un modo que copie autenticación.

## Decisión de producción

Estas pruebas preservan evidencia sobre Codex 0.167.0, pero no autorizan la
transferencia de rollouts. [ADR-0033](../decisions/ADR-0033-agent-owned-history-and-hybrid-sessions.md)
excluye esa ruta de 0.0.2: la continuidad se apoya en historial neutral y
reconstrucción; una sesión nativa solo se reutiliza localmente cuando está
vigente y el mecanismo es soportado.
