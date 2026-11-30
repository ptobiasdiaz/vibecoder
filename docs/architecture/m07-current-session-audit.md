# M07.0 — Auditoría de sesiones, workers y aislamiento

> Actualización M07.3: `AgentExecutionProfile`, pinning y preferencia por una
> sesión local fueron eliminados del runtime productivo. Véase
> [M07.3](../milestones/M07.3.md). Este documento conserva la evidencia
> histórica observada durante M07.0.

Estado de la auditoría: completada el 29 de noviembre de 2026 sobre el código
`46ef68d` y una instalación Debian Sid de vibecoder 0.0.1.

## Implementación real de vibecoder 0.0.1

El descriptor [`codex.json`](../../vibecoder/plugin_descriptors/codex.json)
fija `codex-cli 0.167.0`, el adaptador `1.1.0` y las capacidades
`PERSISTENT_SESSIONS` y `SESSION_CONTINUATION`. El binario live declaró
`codex-cli 0.167.0` y su SHA-256 fue
`cdcb45aaa01d0f14e298985e09465aebccd47f64ecd298aea44814af7b62bbda`.

El flujo concreto es:

1. [`WorkerService.create_session`](../../vibecoder/workers.py) inserta una
   `provider_session` en `CREATING`; Codex materializa el thread perezosamente
   durante el primer turno.
2. [`CodexAppServer.execute`](../../vibecoder/codex_app_server.py) usa
   `thread/start` o `thread/resume`, luego `turn/start`, y solo acepta
   `turn/completed` con estado terminal.
3. La referencia de thread vuelve al núcleo como un valor opaco y se guarda en
   `provider_sessions.provider_reference`.
4. `WorkerService.continue_session` selecciona siempre
   `provider_sessions.worker_id`; no existe handoff.

El acoplamiento no es meramente incidental. El esquema actual contiene:

- `ProviderSession.worker_id` obligatorio en el dominio;
- `provider_sessions.worker_id NOT NULL` y `UNIQUE(id, worker_id)`;
- una FK compuesta desde `provider_executions(session_id, worker_id)`;
- `ProviderExecution.worker_id` obligatorio;
- una ruta de storage, UID y `CODEX_HOME` privados por worker.

Por tanto, eliminar un worker en 0.0.1 elimina de hecho la única custodia nativa
de sus threads aunque la identidad lógica del agente siga en SQLite.

## Persistencia nativa observada

El `CODEX_HOME` autenticado contiene, con modo privado:

- autenticación y configuración propias del worker;
- `sessions/YYYY/MM/DD/rollout-...-<thread-id>.jsonl`;
- `state_5.sqlite` y `thread_history_1.sqlite`, con sus WAL;
- `thread-writer-locks/` para exclusión de escritores;
- bases auxiliares de memoria, goals, logs y queue;
- caches, plugins, skills y snapshots de shell.

Las credenciales y el historial viven bajo el mismo árbol, pero no en el mismo
archivo. La prueba transfirió únicamente el rollout sintético, nunca archivos
de autenticación. El backup actual, en cambio, captura el árbol completo
`workers/` mediante el helper privilegiado, por lo que incluye tanto credenciales
como sesiones y lo restaura devolviendo cada árbol a su UID original. Es útil
para disaster recovery, no para reasignar sesiones entre workers.

El rollout contiene la cabecera de sesión y el registro de eventos. En la
versión observada también hay proyecciones SQLite. La copia de un solo rollout
fue suficiente para descubrir y leer dos turnos, pero el propio `thread/resume`
del receptor modificó el rollout receptor. Una futura preservación exige
versionado, checksums, staging y propiedad exclusiva; no puede tratar el archivo
como una copia inmutable mientras está abierto.

## App Server 0.167.0

Se generó el esquema directamente con el ejecutable instalado. El SHA-256 de
`codex_app_server_protocol.v2.schemas.json` fue
`f2576ca5d46be4cfb159906264fbc173efcfcc917ea8fdc38323770e7b657b5a`.
Los métodos relevantes expuestos incluyen `thread/start`, `thread/resume`,
`thread/read`, `thread/fork`, paginación de turns/items y `turn/start`.

El código fuente oficial etiquetado `rust-v0.167.0` (commit de checkout
`086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a`) describe tres entradas a resume:
ID, historial y path. Sin embargo:

- resume por ID es la ruta preferida y carga desde el `CODEX_HOME` local;
- `history` está marcado `UNSTABLE` y “FOR CODEX CLOUD — DO NOT USE”;
- `path` está marcado experimental;
- el esquema generado por el binario instalado no publicó `history` ni `path`;
- una llamada live con `path` devolvió `no rollout found`.

No existe en 0.167.0 una API pública y estable de exportación/importación de
threads locales. Copiar rollouts es un uso de formato interno.

`thread/resume` sí acepta un `cwd`, sandbox, modelo e instrucciones nuevos. La
prueba live cambió correctamente de workspace: la respuesta informó el nuevo
`cwd`, las herramientas escribieron allí y el workspace anterior, convertido
en inaccesible para el UID, produjo `ACCESS_DENIED`.

## Concurrencia y ciclo de vida

Codex implementa locks de escritor por thread dentro de un home. Dos App Server
intentando reanudar el mismo thread produjeron realmente:

```text
thread <id> already has an active writer
```

Es una protección útil frente a corrupción local, pero no sustituye la
exclusión mutua persistente de vibecoder: homes distintos no comparten ese
namespace de locks, un crash puede dejar una operación ambigua y futuros
proveedores pueden no ofrecer lock alguno.

Cada invocación productiva actual se ejecuta con un UID de worker, systemd,
`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=yes`, storage y workspace
en `ReadWritePaths`, y rutas de SQLite, PAT y socket administrativo inaccesibles.
El App Server dura una operación acotada; no hay un daemon Codex compartido.

## Historial observable

En tres turnos sintéticos, App Server expuso de forma estructurada:

- mensajes de usuario y del agente;
- inicio/final de items y turnos;
- comando, cwd, salida agregada, exit code y duración;
- cambios de archivo y errores cuando existen;
- IDs de thread, turn e item;
- estado y duración terminal;
- modelo (`gpt-6.2-sol`) y proveedor (`openai`) mediante `thread/read`;
- uso total/del último turno, tokens de entrada, cache, salida y razonamiento;
- notificaciones de compactación previstas por el protocolo.

No se expone razonamiento privado. Algunos eventos pueden contener prompts,
código, paths, variables o resultados sensibles; el historial neutral futuro
debe usar tipos permitidos, límites, clasificación de sensibilidad y redacción
antes de persistir o exportar. Los blobs cifrados internos y los formatos de
compaction no deben convertirse en contrato del núcleo.

## Bloqueos para agentes independientes

Antes de R01.1 deberán cambiar:

- las FK que hacen al worker propietario de la sesión;
- la selección que fuerza el worker de la sesión;
- el contrato runtime para emitir eventos neutrales durables;
- la ausencia de mutex/lease persistente por agente;
- la custodia del contexto nativo dentro del árbol eliminable del worker;
- el backup, que mezcla credenciales del worker y contexto del agente;
- la falta de un contexto reconstruible y exportable del núcleo.

No se modificó ninguno de estos componentes durante M07.0.

## Decisión posterior a la auditoría

[ADR-0033](../decisions/ADR-0033-agent-owned-history-and-hybrid-sessions.md)
acepta historial neutral propiedad del agente y reconstrucción acotada como
garantía de continuidad. La copia de rollouts observada aquí no se incorporará
al runtime productivo de 0.0.2. La selección de workers tampoco usará afinidad
por sesiones: una posible reanudación nativa local se evalúa únicamente después
de seleccionar el worker y de comprobar la vigencia de su cursor lógico.

## Fuentes primarias

- [Codex App Server](https://developers.openai.com/codex/app-server)
- [Fuente oficial `ThreadResumeParams` 0.167.0](https://github.com/openai/codex/blob/rust-v0.167.0/codex-rs/app-server-protocol/src/protocol/v2/thread.rs)
- [Thread store oficial 0.167.0](https://github.com/openai/codex/tree/rust-v0.167.0/codex-rs/thread-store)
- [Limitaciones de App Server y persistencia local](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
