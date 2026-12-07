# M08 — auditoría de dogfooding de 0.0.2

Este directorio contiene diseño y evidencia offline para estabilizar 0.0.2. No
es evidencia live ni autoriza acceso al servidor de trabajo. M08.0 no modifica
datos reales, GitHub, paquetes instalados ni tags.

- [Registro de incidencias](incidents.md)
- [Auditoría del scheduler](scheduler-hotfix-audit.md)
- [Planificador y tareas](planner-audit.md)
- [Notificaciones](notifications-design.md)
- [Reloj y eventos](clock-audit.md)
- [Markdown y Unicode](markdown-audit.md)
- [Compatibilidad y actualización](compatibility-and-upgrade.md)
- [Matriz de aceptación](acceptance-matrix.md)
- [Diseño de UNKNOWN](../../architecture/m08-unknown-recovery-design.md)
- [ADR-0034](../../decisions/ADR-0034-controlled-administrative-unknown-resolution.md)

Estado de partida comprobado: HEAD `ee0a310`, release original en `977d3fc`,
tag anotado `v0.0.2` apuntando a `1c2d517` (objeto tag cuyo commit pelado es
`977d3fc`), schema v9 y 278 pruebas offline. El total supera la referencia de
277 porque `ee0a310` añadió la regresión del heartbeat posterior al hotfix.

Estado actual tras M08.5: schema v13, 335 pruebas offline, espera de capacidad,
heartbeat, corrección acotada de planes y outbox de incidencias consolidados. M08.1–M08.5 están completados offline;
la validación sobre el servidor de trabajo continúa reservada a M08.7.
