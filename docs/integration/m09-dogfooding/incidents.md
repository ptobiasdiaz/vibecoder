# Registro DF02B — segunda campaña de dogfooding

## DF02B-01 — Falso timeout al crear un worker

- **Severidad:** baja.
- **Observado:** `worker add` terminó en la CLI con código 5 y «tiempo de espera
  agotado», pero el worker se creó y quedó operativo.
- **Causa confirmada:** `ControlClient` aplica 15 segundos a `worker.add`; el
  alta real observada duró 22,416 segundos. El daemon ejecuta síncronamente la
  operación y no la cancela cuando el cliente cierra el socket.
- **Evidencia durable:** `worker_registration_operations` terminó
  `COMPLETED/SUCCEEDED`; el worker terminó `READY`.
- **Limitación de evidencia:** la operación no conserva tiempos por subfase, de
  modo que no puede atribuirse con certeza el tramo lento a detección,
  verificación, instalación, provisión o probe.
- **Corrección implementada en M09.3:** identidad durable por solicitud,
  repetición idempotente, consulta `worker.registration-status`, timeout
  específico de 240 s y código 6 para resultado pendiente/no confirmado. Una
  desconexión no revierte ni repite el alta; reinicios inciertos conservan
  `RECONCILIATION_REQUIRED`. SQLite permanece en v15. Aceptación Debian real
  validada en M09.4 con alta real, repetición equivalente, UUID estable y
  retirada ordinaria; las demoras y desconexiones se validaron de forma
  controlada en Debian sin duplicar recursos.
- **Commits y regresión:** `eeb3c6a` implementa reconciliación; las pruebas
  `test_m09_worker_registration` cubren timeout, desconexión, repetición,
  conflicto, reinicio y códigos. M09.4 confirmó alta y retirada reales.
- **Limitación residual:** la demora natural de aceptación fue 4 segundos; el
  caso superior a 15 segundos se produjo con demora controlada en Debian.

## DF02B-02 — Restore incompatible con symlinks de `venv`

- **Severidad:** alta.
- **Observado:** `restore_workspace()` rechazó `python3 -> /usr/bin/python3`
  con `ValueError: symlink fuera del workspace`.
- **Causa confirmada:** `prepare_workspace()` y `restore_workspace()` llaman a
  `Path.resolve()` y exigen que el destino resuelto quede dentro del workspace,
  aunque el recorrido usa `followlinks=False` y solo necesita operar sobre el
  enlace.
- **Reproducción:** un `python3 -m venv` real generó el enlace y reprodujo la
  excepción exacta en la VM, sin dependencias descargadas.
- **Consecuencia adicional:** restore es incremental; antes de fallar cambió la
  raíz y parte del árbol a `vibecoder`, dejando `.git`, tests y partes de
  `.venv`/`.venv-check` bajo el UID del worker.
- **Corrección prevista:** M09.1 conservará el texto de los enlaces y cambiará
  únicamente el enlace, nunca su destino, mediante un recorrido confinado y
  sin seguimiento.
- **Corrección implementada en M09.1:** recorrido común relativo a descriptores,
  raíz/directorios con `O_NOFOLLOW`, symlinks fijados con `O_PATH` y
  `fchownat(AT_EMPTY_PATH|AT_SYMLINK_NOFOLLOW)`, tipos permitidos cerrados y
  operación repetible. Dos `venv` reales fueron preparados/restaurados en
  Debian sin modificar sus destinos. M09.4 confirmó el mismo comportamiento en
  una ejecución live que creó simultáneamente `.venv` y `.venv-check`.
- **Commits y regresión:** `5b0964a` implementa el recorrido seguro y
  repetible; `test_m09_workspace_transfer` cubre venv real, enlaces, Unicode,
  restore parcial, hardlinks y especiales. AC09-09/11 conservan las
  limitaciones de carrera privilegiada y mount documentadas en la matriz.

## DF02B-03 — Fallo post-runtime clasificado como prelaunch

- **Severidad:** crítica.
- **Observado:** una tarea con cambios locales terminó como
  `FAILED/FUNCTIONAL`, categoría `PRELAUNCH_REJECTED`.
- **Causa confirmada:** el resultado de `launcher.invoke()` queda solo en
  memoria; `restore_workspace()` se ejecuta en `finally`; el `ValueError` llega
  al capturador exterior, que clasifica cualquier `ValueError` o
  `PermissionError` como `PRELAUNCH_REJECTED` y sustituye el resultado.
- **Reproducción:** un runtime falso devolvió `SUCCEEDED` con referencia y
  resultado estructurado; el restore posterior falló y la respuesta solo
  conservó `PRELAUNCH_REJECTED`.
- **Corrección implementada en M09.2:** el launcher persiste un envelope
  inmutable antes del restore; SQLite v15 conserva por separado handoff,
  evidencia de fases y restauración. Un restore fallido bloquea con
  `WORKSPACE_RESTORE_FAILED` sin sustituir el resultado runtime ni convertirlo
  en prelaunch. Import, replay y acuse son idempotentes por identidad/hash.
- **Aceptación:** M09.4 confirmó handoff previo al restore, importación,
  reconocimiento, restauración y consolidación del intento original hasta
  commit, push y PR, sin duplicar ejecución ni inferencia.
- **Commits y regresión:** `4bee88a` implementa ADR-0035 y SQLite v15;
  `a654910`, `5f8a448` y `511560f` completan continuación, capacidad e
  historial descubiertos en aceptación. Las suites de handoff y workflow
  cubren replay, hash, fencing, reinicio y continuación del intento original.
- **Limitación residual:** la ejecución live validó el flujo ordinario; las
  interrupciones se inyectaron offline y en Debian, no durante la inferencia
  live.

## Ejecución histórica `issue1-t1`

Hechos confirmados: intento `9a4194b0-deda-4990-8c78-16f749e5c6cd`, ejecución
`21323c3d-fe99-4fa2-9ad8-7785595562df`, sesión
`5e51b257-2b2b-4f21-b852-2ccf93f043d2`, workspace
`d9f7dbb4-2ec1-58e1-a3f6-86adcde5b613`, lease generación 1 liberado como
`PROVIDER_FAILED`, ausencia de operaciones externas ambiguas y cambios Git sin
commit (`README.md`, `pyproject.toml`, `src/`, `tests/`). La raíz y parte del
árbol pertenecen al daemon y el resto al worker. La sesión persiste `ACTIVE` y
la inspección administrativa no autoriza reconcile, retry, fail ni cancel.

No están disponibles el resultado semántico original, la referencia nativa del
proveedor ni turnos neutrales correlacionados. Los cambios locales no demuestran
cumplimiento del contrato. El intento no se declara recuperable; M09.4 volverá
a inspeccionarlo después de actualizar, sin alterar evidencias ni repetir la
inferencia salvo decisión administrativa válida bajo ADR-0034. M09.4 confirmó
esta limitación después de la actualización: v15 no reclasificó ni fabricó
evidencia y la CLI siguió bloqueando todas las resoluciones incompatibles.
