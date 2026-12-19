# Backup y restauración en vibecoder 0.0.2

Los backups oficiales conservan SQLite v15, configuración, secret store, agentes, historial, planes, diagnósticos y correcciones de propuestas, tareas, contadores, ledger, resoluciones administrativas, evidencias, retenciones y diagnóstico temporal, esperas y reservas de capacidad, incidencias, outbox, handoffs runtime ya importados, restauraciones, workspaces y storages de workers. Contienen credenciales sin cifrar: el directorio local es `0700` y cualquier exportación debe cifrarse y custodiarse como el original.

El backup se rechaza mientras el launcher conserve un handoff pendiente de
importación o acuse. Así, un snapshot nunca omite el único resultado conocido
de una ejecución. Tras el acuse, la evidencia autoritativa está en SQLite.

Una restauración no entrega automáticamente una notificación pendiente. Las
barreras de restore tienen prioridad y una publicación remota se reconcilia
mediante su marker antes de repetir cualquier efecto.

## Crear y verificar

```bash
vibecoder pause
vibecoder backup create
vibecoder backup list
vibecoder backup verify BACKUP_ID
vibecoder resume
```

La creación rechaza ejecuciones o leases incompatibles. El manifiesto registra componentes, permisos, tamaños y SHA-256, nunca valores de secretos.

## Restaurar

```bash
vibecoder pause
vibecoder backup verify BACKUP_ID
vibecoder backup restore BACKUP_ID
vibecoder maintenance status
vibecoder maintenance check
vibecoder maintenance reconcile
vibecoder maintenance clear-barrier BARRIER_ID
vibecoder resume
vibecoder doctor
```

El restore usa staging y crea siempre una barrera persistente. `resume` no la elimina. No edite SQLite ni borre ficheros para atravesar la barrera. Workers `DRAINING`/`RETIRED`, tombstones, handles históricos, numeración y operaciones `UNKNOWN` se preservan; los recursos Unix deben reconciliarse con observación.

## Snapshots antiguos

AC-33 verificó este caso real:

```text
Backup A: contador 0
Actividad posterior: t1, t2, ramas y PR
Backup B: contador 2 y evidencia completa
Restore A: estado local antiguo + efectos remotos posteriores + barrera
Restore B: UUID y números originales recuperados
```

GitHub no es una copia de SQLite. Una rama o PR puede probar un efecto remoto, pero no reconstruye necesariamente UUID, aprobaciones, digests o intentos. La ausencia de ramas tampoco prueba que nunca se asignaran números. Si las fuentes autorizadas no contienen evidencia suficiente, mantenga la barrera y restaure un backup posterior consistente; nunca invente registros ni reduzca contadores.

Una resolución restaurada conserva su valor histórico, pero no demuestra que el
entorno externo actual continúe igual. Las intenciones no concluidas y barreras
se revalidan; restore nunca las aplica ni despeja automáticamente.
