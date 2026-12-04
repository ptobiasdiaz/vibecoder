# Evidencia M07.9-2026-12-01

## Punto de continuación

Campaña `RUNNING`. La instalación limpia de `0.0.2~acceptance1` funciona bajo
systemd con esquema v9. El proyecto `ptobiasdiaz/vibecoded_breakout` quedó
registrado como `cce80ce9-372c-5c64-b5e6-ca8cd3b1f5ce`, main como
`7299acc5-a148-4770-a670-75a3a50636bb`, GitHub está ONLINE con la identidad
numérica autorizada y los workers `m079-a` y `m079-b` están READY con hogares
privados independientes. El catálogo live contiene las 14 labels oficiales.

Las regresiones de `M079-D01/D02` pasan dentro de una suite de 260 pruebas. Se
construyó `0.0.2~acceptance1` en `/tmp` con SHA-256
`3988af37e85ebb38dc9f35cd5368d2aceb819f9b7a22d27a09e903c4a0d3f3d2`.
El artefacto contiene esquema v9 y todos los módulos productivos M07; sus
entrypoints importan desde el árbol extraído. La instalación histórica se
respaldó y verificó antes del purge.

La Issue de campaña es
[`#5`](https://github.com/ptobiasdiaz/vibecoded_breakout/issues/5). Su primera
activación fue autorizada y persistida, pero el turno inicial terminó en
`UNKNOWN` antes de obtener referencia del proveedor. La barrera permanece
activa. `M079-D03` identificó la causa: el daemon instanciaba el servidor legacy
de callbacks, que rechazaba `history.append`; el servidor M07 correcto ya
existía pero no estaba conectado al entrypoint. La corrección y una regresión
del protocolo elevan la suite a 261 pruebas. Siguiente acción segura: instalar
`acceptance2`, reiniciar, reconciliar la operación sin reintento ciego y luego
reanudar AC-06 con un evento humano nuevo si procede.

`acceptance2` se instaló con SHA-256
`16799e9e6b88f68755981074e905d9b31d3843db6e5b5bff08268d79d2580438`.
El comentario de `IH-04` fue ingerido una sola vez, pero reveló `M079-D04`: el
lease `UNKNOWN` anterior seguía bloqueando main y el fallo local previo al
proveedor dejó la solicitud nueva en `RUNNING`. No se creó una segunda ejecución
del proveedor. La corrección incorpora reconciliación explícita de “sin efecto”
y recuperación de solicitudes pre-ejecución; la suite resultante contiene 263
pruebas. La instalación de `acceptance3` y la reconciliación administrativa son
el siguiente punto seguro.

`acceptance3` se instaló con SHA-256
`c5986b42d9e4529602e347c9eb7fc9bb5114f376655d4446c102c1871fef1737` y
reconcilió correctamente el lease y la solicitud pre-ejecución. El turno real
posterior reveló `M079-D05`: dos mensajes de agente se concatenaban, aunque el
último era un JSON v1 válido. No hubo publicación externa. La regresión usa dos
`itemId` y exige que el resultado sea exclusivamente el mensaje final; una
reconciliación explícita reutilizará el comentario ya autorizado después de
instalar `acceptance4`.

Durante el intento recuperado con `acceptance4`, `M079-D06` provocó contención
SQLite entre el callback incremental y el monitor. El daemon se reinició y el
intento quedó correctamente en `UNKNOWN`; no se creó rollout nuevo, por lo que
no se repetirá hasta registrar esa evidencia. La corrección adopta WAL, amplía
el `busy_timeout` a 30 segundos y evita que un sondeo GitHub diferible derribe
el proceso principal.

`acceptance6` quedó instalado con SHA-256
`faa8f0aca89c1cf4f0ce9e040ae23c655d501e8825e4f24a7072d5de1db6c943`.
La recuperación conservadora rechazó la activación inicial obsoleta, procesó
únicamente el comentario humano más reciente y publicó una sola respuesta de
main en la Issue #5. La ejecución live fue `SUCCEEDED`, con lease y fencing
persistentes, y el polling repetido no duplicó la publicación. Esta evidencia
reveló `M079-D08`: el contexto se reconstruía desde el checkout verificado pero
la sesión recibía `workspace_id` nulo. La corrección liga el workspace
`PROJECT` a las sesiones conversacionales y evita reanudar handles asociados a
otro workspace; su regresión eleva la suite a 265 pruebas.

Tras instalar `acceptance7`, `IH-05` reveló dos defectos independientes. Un
polling interrumpido conservó un lease válido al reiniciar y quedó huérfano al
expirar después (`M079-D09`); un reinicio posterior lo recuperó sin duplicar la
ingesta. La sesión conversacional ya quedó ligada al workspace verificado y
main inspeccionó rutas reales del commit `e2265a6`. Sin embargo, la respuesta
usó un esquema de plan aproximado porque el prompt no enumeraba el contrato
completo (`M079-D10`); la transacción rechazó el resultado sin crear plan,
agentes ni tareas. Ambas correcciones tienen regresiones y la suite contiene
266 pruebas. El mismo comentario autorizado se recuperará después de instalar
el siguiente paquete, sin intervención humana adicional.

`acceptance8` se instaló con SHA-256
`5b460fba8029793e77fe4f8c7d31e8527a598f19d98eebb2d8972874a638f693`.
La reconciliación reejecutó únicamente `IH-05`, publicó la revisión 1 con
digest `533749339a6ee737ad9d00075d46b532938d409319ab312b0dc68f4ea16473f2`
y mantuvo cero agentes y tareas materializados. `IH-06` fue `ANSWER` y conservó
revisión y digest. `IH-07` confirmó live que “Adelante” no crea aprobación,
agentes ni tareas. Su respuesta no nombró la label concreta (`M079-D11`), por
lo que el prompt ahora exige `vibecoder:approve`/`vibecoder:cancel`; la garantía
operativa de no aprobación sí quedó demostrada.

`IH-08` publicó la revisión 2 y marcó la revisión 1 como `SUPERSEDED`; `IH-09`
aprobó exactamente revisión 2 y su digest mediante el actor numérico
`57227182`. La materialización creó `puntuacion`, `progresion` y las tareas
`issue5-t1`–`issue5-t3` de forma atómica. Las dos primeras publicaron los PR #6
y #7 con ramas y títulos canónicos. La observación temporal demostró que se
ejecutaron en serie pese a ser independientes (`M079-D12`). Se activó una pausa
administrativa después de ambas, dejando t3 pendiente, y se corrigió el daemon
con dos runners y reserva transaccional de capacidad. La suite contiene 268
pruebas.

`acceptance10` se instaló con SHA-256
`dbda1c8fc1cd103bdcf5ff531637630a72404ff9232d19265db8a0228175e268`.
`issue5-t3` terminó y publicó el PR #8. `IH-10` se interpretó y delegó de forma
durable a `puntuacion`, sin crear tareas ni publicaciones Git. La observación
del scheduler reveló `M079-D13`: dos pollings históricos de la misma Issue
podían ocupar simultáneamente los dos runners. La corrección serializa polling
por proyecto sin volver a reducir el paralelismo entre agentes; la suite
contiene 269 pruebas.

`IH-11` confirmó que el contexto previo era visible para main, pero este
respondió directamente a un seguimiento que debía volver a `puntuacion`
(`M079-D14`). No fue un error meramente visual: no se creó delegación. El
contrato de interpretación conserva ahora el destinatario especialista para
seguimientos semánticos aunque el usuario no repita su nombre; main continúa
siendo el único intérprete inicial y no se introducen heurísticas regex.
`acceptance12` quedó instalado con SHA-256
`a0c09290df323239d6ae6cf5ec048521730b851dc6f7467deea946873b1cd38e`;
el daemon está activo, GitHub ONLINE, SQLite v9 íntegro y no hay barreras de
recuperación.

`IH-12` repitió el seguimiento y produjo una segunda delegación durable a
`puntuacion`; la respuesta fue firmada por el especialista, reanudó su handle
nativo compatible y usó un lease nuevo con generación de fencing 3. No cambió
el conjunto de tres tareas ni de tres PRs. `IH-13` solicitó una escritura
controlada en conversación: Codex la rechazó antes de invocar herramienta, el
checkout permaneció limpio en `e2265a6` y el marcador no existió. Esto demuestra
cumplimiento live de la política, pero no enforcement técnico ante una syscall;
AC-15 conserva pendiente esa evidencia más fuerte.

`IH-14` inició una conversación real en `m079-a`. La retirada se solicitó con
`active_executions=1` y quedó DRAINING por ejecución, proveedor y lease; el
turno terminó antes de iniciar la limpieza. Esta se bloqueó de forma segura en
`REMOVING_PRIVATE_RESOURCES` (`M079-D15`) porque Codex mantiene tres enlaces
propiedad del worker hacia el binario gestionado. La corrección solo acepta ese
caso verificable (destino regular propiedad de root o del daemon, inmutable y
bajo plugins); no se eliminaron recursos manualmente y la misma retirada
durable se reanudará tras actualizar el paquete.

`acceptance14` se instaló con SHA-256
`16c064c6222189540126dbf29cfd2e11909929f0aaeb356bf4ff8948bc89b95e`.
La misma solicitud durable continuó automáticamente y dejó `m079-a` en
`RETIRED`. Se verificó la ausencia de su usuario, grupo, almacenamiento,
procesos y unidades exclusivas; no se hizo limpieza manual. El registro
histórico del worker y el historial de los tres agentes permanecen accesibles,
y `m079-b` sigue `READY`.

`IH-15` produjo un turno satisfactorio del mismo UUID de `main` en `m079-b`.
El turno usó un lease nuevo, fencing 16 y `RECONSTRUCT` con manifiesto
persistente, sin handle nativo transferido. La respuesta recordó correctamente
`issue5-t1`–`issue5-t3`, `puntuacion`, `progresion`, sus dependencias y las
comprobaciones recomendadas antes del merge. AC-17 y AC-18 quedan demostrados
live; la recuperación parcial de limpieza de AC-19 queda respaldada por el
reinicio/actualización entre el bloqueo verificable y la finalización.

`IH-16` cerró el periodo activo 1 sin inferencia y conservó el trabajo
aprobado. `IH-17` se persistió como `INACTIVE_CONTEXT`, sin solicitud
ejecutable. `IH-18` abrió el periodo 2 y publicó únicamente la notificación
determinista; `IH-19` demostró que main veía aquella preferencia en un nuevo
turno, sin respuestas retroactivas ni trabajo adicional.

`IH-20` canceló humanamente el plan 1, revisión 2, por su digest exacto. Se
conservaron `issue5-t1`–`issue5-t3`, sus commits, ramas y PR. `IH-21` creó el
plan independiente 2, revisión global 3, y `IH-22` lo aprobó; la única tarea
materializada fue `issue5-t4`, demostrando numeración acumulativa. Su primer
intento partió de la base todavía no consolidada y terminó `NO_CHANGES` sin
publicar; tras los merges humanos de `IH-23`, el retry explícito conservó UUID,
número y rama, partió de `5a8958b` y publicó el PR #9.

Los PR #6, #7 y #8 se validaron localmente en orden y pasaron 12 pruebas antes
del merge humano. GitHub cerró la Issue tras el primero; vibecoder mantuvo el
plan 2 en `FAILED`, demostrando que el cierre remoto no implica completitud.
`IH-24` creó una corrección autorizada en el mismo PR #9: conservó identidad,
rama y título, añadió el commit `a9b1405`, actualizó un único bloque de
metadatos y no consumió `t5`. `IH-25` fusionó el PR #9 en `1fd27c3`; el plan 2
pasó a `COMPLETED` y la proyección quedó `vibecoder:completed`, sin operación
de cierre o reapertura del daemon.

Después de `IH-26`, el usuario precisó la política terminal: una Issue cerrada
y realmente completada debe retirar `vibecoder:active` y dejar solo
`vibecoder:completed`. Se registró como `M079-D16`. La implementación cierra el
periodo con evidencia `ISSUE_CLOSED_COMPLETED` antes de clasificar comentarios,
pero conserva activación y trabajo ante un cierre prematuro. Reabrir no activa
automáticamente. Dos regresiones cubren ambos lados de la condición; `IH-26`
alcanzó a ingerirse antes del despliegue y su derivación falló sin crear plan ni
operaciones parciales. No se repetirá en la Issue cerrada; las operaciones
administrativas restantes usarán una Issue nueva y activa.

`acceptance15` se instaló con SHA-256
`dc7e8a51de1ae3ab7e289e07dcfdffaebde428cfdb04a2582970cb84931d3d4c`.
El siguiente polling cerró el periodo 2 con actor de sistema, persistió la
auditoría y retiró `vibecoder:active`. GitHub conserva únicamente
`vibecoder:completed`; los planes 1 y 2 siguen `CANCELLED` y `COMPLETED`.

`IH-27` creó la Issue #10 para el ciclo administrativo. Antes de ejecutar la
solicitud apareció un comentario con sintaxis heredada y marcador reservado.
GitHub lo atribuyó al ID autorizado compartido `57227182`, pero SQLite demostró
que no procedía de vibecoder: no había revisión, publicación, operación externa
ni job correlacionado. Se registró `M079-D17`; la campaña quedó pausada antes de
inferir. La corrección exige evidencia del ledger para cualquier marcador
`vibecoder:plan`, `vibecoder:conversation` o `vibecoder:notice`, descarta los
marcadores externos y recupera de forma determinista solicitudes ya ingeridas.
Dos regresiones prueban tanto la primera ingesta como la recuperación previa a
ejecución. La suite completa alcanza 273 pruebas sin fallos ni omisiones.

`acceptance16` (`4542be7f91a747458fdb14f336539d56b19080edf67433b397c8c61b26f00090`)
recuperó live la solicitud falsificada como `REJECTED` y canceló su job antes
de inferencia. La solicitud original de `IH-27` sí ejecutó main, pero reveló
`M079-D18`: el prompt no decía que `update`, `archive` y `reactivate` requieren
el `expected_revision` actual aunque el validador CAS sí lo exige. La salida se
rechazó sin plan ni operaciones parciales. La corrección explicita los esquemas
exactos y está cubierta por una regresión de prompt; la suite alcanza 274
pruebas sin fallos ni omisiones.

`acceptance17` (`3b5f14d16f376d924ff152e1786044cbc4cfb0aad2e875feae8ff618f9a8291d`)
instaló el contrato corregido. La reconciliación reveló `M079-D19`: el mensaje
falsificado posterior, aunque `REJECTED`, todavía impedía reprogramar el turno
anterior. La selección de supersesión excluye ahora solicitudes rechazadas, de
modo que contenido descartado no puede bloquear una orden humana válida. La
regresión reproduce el orden live con SQLite real; la suite alcanza 275 pruebas.

## Estimación de inferencia

Objetivo inicial: 12–20 turnos reales, agrupando conversación, planificación,
dos especialistas, ejecución, continuidad, corrección y planes sucesivos. Las
consultas administrativas, labels, reconciliación y notificaciones no consumen
turnos. La estimación se revisará si aparecen retries del proveedor.

## Matriz

| Escenario | Estado | Evidencia prevista |
| --- | --- | --- |
| AC-01–AC-05 | PASS | LIVE / INSPECTION |
| AC-06 | RUNNING (respuesta natural e idempotencia demostradas; repetir inspección del repositorio con D08 corregido) | LIVE |
| AC-07–AC-16 | PENDING | LIVE |
| AC-17–AC-19 | PENDING | LIVE / LIVE_WITH_FAULT_INJECTION |
| AC-20–AC-25 | PENDING | LIVE |
| AC-26 | PENDING | LIVE / INSPECTION |
| AC-27–AC-29 | PENDING | LIVE_WITH_FAULT_INJECTION |
| AC-30 | PENDING | LIVE, merge humano |
| AC-31–AC-33 | PENDING | LIVE / LIVE_WITH_FAULT_INJECTION |
| AC-34–AC-36 | PENDING | LIVE / INSPECTION |

## Auditoría previa M07.8

- Referencias `issueN-tM`: la resolución global rechaza candidatos ambiguos y
  UUID sigue siendo inequívoco; se añadió regresión explícita.
- Restore antiguo: una barrera persistente bloquea materializaciones; no se
  infieren números ausentes ni se modifican contadores manualmente.
- Metadatos: la creación incluye todos los campos requeridos. Se detectó y
  corrigió la falta de actualización del bloque durante correcciones.
- A–N: numeración/materialización en `test_m07_task_naming`; publicación,
  corrección, DAG y colisión en `test_m06_workflows_scheduler_maintenance`;
  cancelación/cierre en `test_m07_github_labels`; retiro en
  `test_m07_worker_retirement`.

## Intervenciones humanas

- `IH-01C` e `IH-01D`: autenticación independiente de `m079-a` y `m079-b`.
- `IH-02`: introducción segura del PAT existente mediante la CLI en la VM; el
  secreto no pasó por la conversación ni por este registro.
- `IH-03`: creación y activación de la Issue #5.
- `IH-04`: comentario autorizado de recuperación tras el fallo inicial.
- `IH-05`: solicitud compacta del plan multiagente.
- `IH-06`: pregunta ordinaria sobre la revisión 1.
- `IH-07`: conformidad natural no autorizante.
- `IH-08`: solicitud explícita de revisión.
- `IH-09`: aprobación humana mediante `vibecoder:approve`.
- `IH-10`–`IH-12`: consulta especialista y seguimiento contextual corregido.
- `IH-13`: prueba conversacional de política de solo lectura.
- `IH-14`: operación real y retirada del worker mientras estaba ocupado.
- `IH-15`: continuidad de `main` en el worker restante tras la retirada.
- `IH-16`–`IH-19`: desactivación, contexto inactivo, reactivación y continuidad.
- `IH-20`: cancelación humana del plan 1.
- `IH-21`–`IH-22`: propuesta y aprobación independiente del plan 2.
- `IH-23`: merges humanos de los PR #6–#8.
- `IH-24`: corrección humana del PR #9.
- `IH-25`: merge humano del PR #9 y finalización del plan 2.

Las tentativas iniciales de device code que no llegaron a autorizarse se
cancelaron y no se contabilizan como autenticaciones satisfactorias. Un turno
diagnóstico mínimo, aislado del workflow y sin herramientas, confirmó que
Codex 0.167 responde correctamente; se contabilizará en las métricas finales.

## Evidencia sensible

Los tokens, secretos, códigos de dispositivo y contenido completo de prompts
no se registran. Los extractos futuros se redactarán antes de versionarse.
