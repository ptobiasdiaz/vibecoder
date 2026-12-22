# Roadmap — vibecoder

M00–M05 document the retired 0.4.0 product line. M06 is an intentional clean
break and does not provide data, API, CLI, or package compatibility.

| Milestone | Scope | State |
|---|---|---|
| M06.1 | Neutral domain, plugin contracts, schema v1, state and resolution | Implemented offline |
| M06.2 | Daemon, Unix control socket and unified CLI | Implemented offline |
| M06.3 | Global GitHub identity and PAT diagnostics | Implemented offline |
| M06.4 | Read-only local discovery and project registration | Implemented offline |
| M06.5 | Plugin registry and generic workers | Implemented offline |
| M06.6 | Codex plugin, managed runtime and authentication | Implemented; M06.6.1 live validated on Debian Sid |
| M06.6.2 | Codex runtime approvals and live mediation | Implemented and live validated on Debian Sid |
| M06.7 | Provider-neutral Issues, plans, tasks, PRs and reviews | Implemented offline |
| M06.8 | Supervisor integration, recovery and maintenance | Implemented offline |
| M06.9 | Debian package 0.0.1 | Implemented and validated |
| M06.10 | Opt-in Breakout live acceptance | Complete: package-to-PR, review, recovery and dependent DAG live validated |
| M06.11 | Autonomous/manual Codex action policies | Complete: autonomous PR and manual regression live validated |
| M06.12 | User tutorial and local 0.0.1 release | Complete: documented, tested, packaged and tagged locally |
| M06.13 | Fix 0.0.1: retry, quota recovery and fresh Git bases | Implemented and live validated |

The installed package produced real PRs, processed a human review correction,
observed a human merge and completed a fresh human-approved dependent DAG
without duplicating effects.

M06.6.1 validó daemon, AF_UNIX, aislamiento systemd por UID, Codex 0.167.0,
Device Code y continuidad real. GitHub live y la mediación humana de
aprobaciones de ejecución Codex quedaron validadas en M06.6.2. Las aprobaciones
de planes multiagente siguen perteneciendo a M06.7.
# M06.11 / 0.0.1 closure

M06.11 adds configurable autonomous/manual worker action policies while
preserving human plan approval, human merge and systemd isolation. Telegram is
explicitly deferred to 0.0.2. The channel design remains in
`docs/roadmap/telegram-approvals-0.0.2.md`.

## M07 — Agentes permanentes (0.0.2)

M07.0 concluyó que Codex 0.167.0 no ofrece un contrato estable de export/import
entre workers. ADR-0033 acepta una arquitectura híbrida: historial neutral y
reconstrucción como garantía portable, con reanudación nativa local y vigente
como optimización posterior a una selección de worker sin afinidad.

| Milestone | Scope | State |
|---|---|---|
| M07.0 | Auditoría y viabilidad técnica; aprobación de ADR-0033 | Completado |
| M07.1 | Modelo de dominio y persistencia de agentes | Completado |
| M07.2 | Historial conversacional neutral, exportación y CLI | Completado |
| M07.3 | Reconstrucción de contexto, sesiones híbridas e independencia de workers | Completado |
| M07.4 | Planificación multiagente, ciclo de vida y conocimiento | Completado |
| M07.5 | Conversación natural mediante GitHub Issues | Completado |
| M07.6 | Labels, aprobación, cancelación y reconciliación | Completado |
| M07.7 | Eliminación diferida de workers | Completado |
| M07.8 | Nomenclatura de PRs y numeración acumulativa de tareas | Completado |
| M07.9 | Única campaña de validación integral manual de 0.0.2 | Completado; 34 PASS y 2 PASS con limitaciones aceptadas |
| M07.10 | Documentación, paquete Debian y release 0.0.2 | Completado; release local preparada, publicación remota pendiente |

## Metodología M07

M07.1–M07.8 se validan y corrigen automáticamente con tests unitarios, de
integración, regresión y seguridad, además de documentación y actualización del
roadmap. Las pruebas live solo se usan en entornos autorizados y minimizando
cuota. No se requieren campañas manuales por hito; M07.9 concentra la única
aceptación manual integral. La intervención humana previa queda reservada para
bloqueos, autorizaciones imprescindibles o decisiones funcionales nuevas.

0.0.2 no tiene requisito de retrocompatibilidad con instalaciones, esquemas,
interfaces o configuración de 0.0.1.

## M08 — Estabilización por dogfooding de 0.0.2

M08 mantiene la versión funcional 0.0.2 y, a diferencia del corte M07, preserva
datos de instalaciones existentes. Los tipos explícitos y las tareas
independientes de verificación quedan reservados para una futura 0.0.3, todavía
no iniciada.

| Milestone | Scope | State |
|---|---|---|
| M08.0 | Auditoría DF02-01–07, hotfix, diseño, ADR y aceptación | Completado |
| M08.1 | Inspección, reconciliación y resolución administrativa controlada de UNKNOWN | Completado offline |
| M08.2 | Capacidad, clasificación, backoff y consolidación del scheduler | Completado offline |
| M08.3 | Validación/corrección de planes y capacidades de tareas 0.0.2 | Completado offline |
| M08.4 | Renderizado Markdown y Unicode | Completado offline |
| M08.5 | Notificaciones deterministas, persistentes e idempotentes | Completado offline |
| M08.6 | Robustez temporal y recuperación de discrepancias | Completado offline |
| M08.7 | Actualización compatible, aceptación focal y recuperación real | Completado y aceptado; AC08-30 no aplicable por declaración del propietario, sin atribuir recuperación histórica |
| M08.8 | Documentación, paquete definitivo y consolidación de 0.0.2 | Completado; release Debian `0.0.2-1`, esquema v14 |

Orden previsto: M08.1–M08.6 se desarrollan principalmente offline; M08.7
concentra actualización y evidencia real sin repetir toda M07.9; M08.8 consolida
artefacto y tag de forma controlada. El registro y matriz están en
`docs/integration/m08-dogfooding/`.

## M09 — Segunda estabilización de 0.0.2

M09 conserva versión funcional 0.0.2 y compatibilidad de datos, con revisión
Debian definitiva `0.0.2-2`. No inicia 0.0.3.

| Milestone | Scope | State |
|---|---|---|
| M09.0 | Auditoría DF02B-01–03, reproducción, seguridad acotada y diseño | Completado; sin cambios funcionales |
| M09.1 | Symlinks y operaciones seguras/idempotentes de workspace | Completado y aceptado en Debian/live |
| M09.2 | Clasificación por fases, handoff durable y recuperación | Completado y aceptado para ejecuciones nuevas; schema v15 |
| M09.3 | Timeout, consulta e idempotencia del alta de workers | Completado y aceptado en Debian |
| M09.4 | Aceptación integrada, actualización y recuperación histórica | Completado; servidor actualizado, histórico bloqueado de forma segura por evidencia irreversible ausente |
| M09.5 | Consolidación definitiva Debian 0.0.2-2 | Completado; excepción `.7` aceptada, artefacto y tag sujetos a verificación final |

Las pruebas automatizadas acompañan M09.1–M09.3; M09.4 concentra la campaña
real. Registro, diseños y AC09 están en `docs/integration/m09-dogfooding/`.
