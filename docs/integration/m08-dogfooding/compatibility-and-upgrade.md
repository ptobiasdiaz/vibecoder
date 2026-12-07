# Compatibilidad y actualización de 0.0.2

## Estado y migración

Desde M08.6 el runtime utiliza schema v14/product line `vibecoder-0.0.2` y migra
transaccionalmente v9→v10→v11→v12→v13→v14 y desde cada versión intermedia. M08 preserva instalaciones 0.0.2, a
diferencia del corte M06→M07.

M08.1 añadió schema v10 para resoluciones y auditoría; M08.2 añade v11 para
esperas y reservas de capacidad; M08.3 añade v12 para validación y corrección
durable de planes; M08.5 añade v13 para incidencias y outbox; M08.6 añade v14
para evidencia y retenciones temporales. El migrador actual:

- clasifica v9, v10, v11, v12 y v13 como orígenes soportados;
- aplica cada script versionado en una transacción inmediata;
- publica metadata v14 únicamente al confirmar la cadena completa;
- preserva UUID, historia, numeración, estados, UNKNOWN, ledger y barreras;
- no interprete la migración como reconciliación.

El backup y la exclusión de procesos incompatibles pertenecen al procedimiento
administrativo previo a abrir la base con el binario nuevo; no son efectos
implícitos del constructor SQLite.

Un runtime antiguo rechazará el schema nuevo. Rollback exige restaurar juntos
backup v9 y paquete compatible; nunca se instala primero el binario antiguo.

## Procedimiento de actualización propuesto

1. identificar paquete, commit efectivo y schema;
2. inspeccionar jobs, leases, UNKNOWN y barreras;
3. pausar y obtener backup consistente;
4. detener daemon/launcher de forma controlada;
5. instalar paquete provisional explícito;
6. ejecutar migración local sin red;
7. validar integridad, FK, permisos, secretos e identidades;
8. arrancar una sola instancia;
9. reconciliar, sin limpiar UNKNOWN por actualización;
10. validar CLI, workers, historial y contadores;
11. ante fallo, detener y restaurar paquete+backup compatibles.

No se ejecuta en M08.0 y no requiere purgar datos.

## Versiones Debian

`0.0.2+hotfix1` ordena por encima de `0.0.2`, pero una futura build denominada
otra vez exactamente `0.0.2` sería un downgrade. `0.0.2~hotfix1` queda por
debajo y tampoco actualiza normalmente una instalación `0.0.2`.

La convención recomendada separa upstream y revisión Debian:

```text
provisionales: 0.0.2-0m08.1, 0.0.2-0m08.2, ...
definitivo:    0.0.2-1
```

Debian considera ausencia de revisión como `0`; por tanto los provisionales
superan el paquete original y `0.0.2-1` supera todos los `0m08.*`, mientras la
versión del producto continúa siendo 0.0.2. M08.8 decidirá y construirá; M08.0
no cambia versión ni artefactos.

## Superficies preservadas

Secret store, usuarios/grupos, workspaces, sesiones, workers, agentes, planes,
tareas, intentos, números, ledger y backups se conservan. Scripts Debian no
deben purgar en upgrade. Dos daemons nunca operan contra los mismos datos o
proyecto. Backup/restore nuevo debe incluir resoluciones/notificaciones y
conservar barreras anteriores.
