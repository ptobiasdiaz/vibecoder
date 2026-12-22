# ADR-0035 — Handoff durable del resultado del runtime

Estado: implementada en M09.2 y aceptada de forma integrada en M09.4.

## Contexto

El launcher obtiene el resultado del plugin antes de devolver el workspace al
daemon. En 0.0.2-1 ese resultado solo vive en memoria. Si restore o el envío de
la respuesta falla, el daemon recibe un error sin resultado; además, un
`ValueError` tardío se etiqueta como prelaunch. SQLite v14 no representa fases,
restore ni un resultado capturado pendiente de importación.

## Decisión

El launcher consolidará un envelope acotado y redactado inmediatamente después
de validar el resultado del runtime y antes de restore. Lo escribirá en un spool
root-owned mediante temporal, `fsync`, rename atómico y `fsync` de directorio.
La identidad correlaciona attempt, execution, session, worker, workspace,
lease/generación y request. Payload y hash son inmutables.

El daemon importará el envelope transaccional e idempotentemente en schema v15
y acusará recibo después del commit. La pérdida de respuesta deja el envelope
reconciliable. Un contenido diferente bajo la misma identidad produce conflicto
y barrera; nunca se elige uno silenciosamente. El spool no contiene secretos,
entornos, prompts privados ni logs completos y aplica tamaño/esquema cerrados.

Resultado del runtime, restore, entrega y tarea permanecen estados separados.
`PRELAUNCH_REJECTED` requiere evidencia de no inicio. Un resultado runtime
conocido nunca se sobrescribe por un fallo posterior, pero tampoco autoriza el
éxito final sin restore, fencing, contrato Git y ledger válidos.

## Persistencia y compatibilidad

Se aprueba una migración aditiva v14→v15 para evidencias de fase, handoffs y
restauraciones. No se backfillean resultados ni se reclasifican ejecuciones
históricas. La actualización conserva workspaces, sesiones, leases, barreras y
filas originales. Backup/restore incluye SQLite y spool o impone una barrera si
no puede demostrar su correspondencia.

## Recuperación

Un resultado importado permite repetir únicamente restore y continuar la
consolidación del intento original después de revalidar terminación, generación,
plan, Git y efectos externos. Sin resultado o con efecto ambiguo se mantiene el
bloqueo y ADR-0034. Nunca se repite automáticamente la inferencia.

## Alternativas descartadas

- devolver resultado solo en memoria: no sobrevive a crash/respuesta perdida;
- persistir en SQLite desde el launcher root: rompe autoridad y acopla capas;
- considerar el workspace como resultado: no demuestra contrato semántico;
- convertir todo fallo tardío en `UNKNOWN`: pierde resultados conocidos;
- reclasificar históricos por migración: inventa evidencia.

## Consecuencias

Se añade un pequeño ledger local y schema v15, con limpieza condicionada a
acuse. M09.2 debe probar límites, redacción, fsync, reinicio, duplicados,
conflictos, backup y fencing. El spool es evidencia de handoff, no un segundo
ledger de efectos Git/GitHub.
