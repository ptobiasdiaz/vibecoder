# Compatibilidad y actualización de 0.0.2

## Estado y migración

El runtime actual acepta únicamente schema v9/product line
`vibecoder-0.0.2`; no existe todavía un runner de migraciones desde una versión
anterior de la misma línea. M08 debe preservar instalaciones 0.0.2, a diferencia
del corte M06→M07.

M08.1 probablemente necesita schema v10 aditivo para resoluciones y auditoría;
M08.5 puede requerir otra migración para incidentes/outbox. Se diseñará un
runner secuencial y transaccional que:

- clasifique v9 como origen soportado;
- compruebe integridad/FK y ausencia de operación activa incompatible;
- cree backup pre-migración fuera del árbol intercambiado;
- aplique scripts versionados con journal e idempotencia;
- actualice metadata solo al final;
- preserve UUID, historia, numeración, estados, UNKNOWN, ledger y barreras;
- no interprete la migración como reconciliación.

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
