# Evidencia M07.9-2026-12-01

## Punto de continuación

Campaña `RUNNING`. La VM fue identificada como Debian forky/sid, kernel
`7.3.3+deb14-amd64`. Antes de modificarla ejecutaba el paquete `vibecoder
0.0.1`, daemon systemd activo, esquema histórico, un worker READY y otro en
`AUTHENTICATION_REQUIRED`. La conectividad GitHub estaba `AUTH_FAILED`; no se
ha reutilizado ni expuesto el secreto antiguo.

Las regresiones de `M079-D01/D02` pasan dentro de una suite de 260 pruebas. Se
construyó `0.0.2~acceptance1` en `/tmp` con SHA-256
`3988af37e85ebb38dc9f35cd5368d2aceb819f9b7a22d27a09e903c4a0d3f3d2`.
El artefacto contiene esquema v9 y todos los módulos productivos M07; sus
entrypoints importan desde el árbol extraído. Siguiente acción segura: respaldar
la instalación histórica antes de cualquier limpieza.

## Estimación de inferencia

Objetivo inicial: 12–20 turnos reales, agrupando conversación, planificación,
dos especialistas, ejecución, continuidad, corrección y planes sucesivos. Las
consultas administrativas, labels, reconciliación y notificaciones no consumen
turnos. La estimación se revisará si aparecen retries del proveedor.

## Matriz

| Escenario | Estado | Evidencia prevista |
| --- | --- | --- |
| AC-01–AC-05 | RUNNING | LIVE / INSPECTION |
| AC-06–AC-16 | PENDING | LIVE |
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

Ninguna solicitada todavía.

## Evidencia sensible

Los tokens, secretos, códigos de dispositivo y contenido completo de prompts
no se registran. Los extractos futuros se redactarán antes de versionarse.
