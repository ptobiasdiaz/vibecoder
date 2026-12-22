# Matriz de aceptación M09

M09.4 completó la campaña integrada. `PASS_LIMITED` identifica evidencia que
no puede obtenerse sin una carrera privilegiada artificial o información que
0.0.2-1 nunca persistió; no se convierte esa ausencia en certeza.

Contabilización completa: 16 `PASS`, 11 `PASS_OFFLINE` y 3 `PASS_LIMITED`;
total 30. El informe inicial de M09.4 agrupó erróneamente 26 escenarios
satisfactorios en lugar de 27, pero no omitió ninguna fila de la matriz.

| AC | Criterio verificable | Entorno/hito | Estado M09.4 |
|---|---|---|---|
| AC09-01 | timeout de alta reproducido y operación posterior confirmada | servidor+VM / M09.3 | PASS: evidencia histórica y demora controlada |
| AC09-02 | `venv` real reproduce restore actual | VM / M09.1 | PASS: defecto original reproducido |
| AC09-03 | fallo post-runtime sustituye hoy resultado | VM / M09.2 | PASS: defecto original reproducido |
| AC09-04 | symlinks internos conservados literalmente | offline+Debian / M09.1 | PASS: offline, Debian y live |
| AC09-05 | symlinks externos/rotos/circulares no se siguen | offline+Debian / M09.1 | PASS: destino centinela inmutable |
| AC09-06 | `venv` real prepara/restaura correctamente | Debian / M09.1 | PASS: `.venv` y `.venv-check`, incluido live |
| AC09-07 | centinelas externos conservan contenido/metadata/inode | Debian / M09.1 | PASS |
| AC09-08 | cadenas, directorios y Unicode confinados | offline / M09.1 | PASS_OFFLINE |
| AC09-09 | sustitución concurrente de archivo/directorio falla segura | Linux / M09.1 | PASS_LIMITED: recorrido por descriptor y `O_NOFOLLOW`; no se forzó una carrera privilegiada live |
| AC09-10 | componentes intermedios no permiten escape | Linux / M09.1 | PASS_OFFLINE: componentes abiertos por descriptor y sin seguimiento |
| AC09-11 | hardlinks, mounts y especiales obedecen política | Linux / M09.1 | PASS_LIMITED: hardlink y FIFO rechazados; no se creó mount privilegiado |
| AC09-12 | restore parcial se reanuda idempotentemente | offline+Debian / M09.1 | PASS: repetición offline y Debian |
| AC09-13 | fallo pre-runtime conserva `PRELAUNCH_REJECTED` | offline / M09.2 | PASS_OFFLINE |
| AC09-14 | fallo post-runtime nunca es prelaunch | offline / M09.2 | PASS_OFFLINE |
| AC09-15 | resultado conocido sobrevive a restore fallido | offline / M09.2 | PASS_OFFLINE |
| AC09-16 | handoff sobrevive reinicio/pérdida de respuesta | Debian / M09.2 | PASS: spool, replay, reinicio y pérdida de acuse |
| AC09-17 | importación repetida es idempotente y hash inmutable | offline / M09.2 | PASS_OFFLINE |
| AC09-18 | resultado ausente conserva incertidumbre | offline / M09.2 | PASS_OFFLINE |
| AC09-19 | intento original continúa sin inferencia repetida | offline+Debian / M09.2 | PASS: consolidación efectiva del intento original |
| AC09-20 | fencing/resultados tardíos siguen protegidos | offline / M09.2 | PASS_OFFLINE |
| AC09-21 | efectos externos ambiguos bloquean recuperación | offline / M09.2 | PASS_OFFLINE |
| AC09-22 | históricos no se reclasifican automáticamente | migration / M09.2 | PASS_OFFLINE |
| AC09-23 | alta >15 s comunica éxito confirmado | Debian / M09.3 | PASS: demora controlada >15 s; alta natural terminó en 4 s |
| AC09-24 | desconexión consulta resultado sin duplicar worker | offline+Debian / M09.3 | PASS: protocolo real y reconciliación controlada |
| AC09-25 | alta fallida mantiene código/diagnóstico correctos | offline / M09.3 | PASS_OFFLINE |
| AC09-26 | actualización 0.0.2-1 conserva datos/workspaces | Debian / M09.4 | PASS: VM y servidor, v14→v15 |
| AC09-27 | backup/restore preserva handoffs y barreras | Debian / M09.4 | PASS: backup oficial v15 verificado y restore VM |
| AC09-28 | tarea nueva con `venv` llega a PR sin regresión | servidor/GitHub / M09.4 | PASS: intento único, dos venv, commit, push y PR |
| AC09-29 | caso histórico se recupera solo con evidencia | servidor / M09.4 | PASS_LIMITED: recuperación bloqueada correctamente; resultado original ausente de forma irreversible |
| AC09-30 | suite, instalación, update y garantías M08 | offline+Debian / M09.4 | PASS: 442 pruebas, instalación/update y regresión |

GitHub real se usó solo para el plan, aprobación humana y tarea de AC09-28. No
se hizo merge. AC09-29 demuestra la barrera exigida: el workspace histórico se
conserva, pero sus cambios no sustituyen un resultado semántico inexistente.

### Alcance de las limitaciones

- AC09-09 exige que una sustitución concurrente de archivo o directorio falle
  de forma segura. Se verificaron raíz por descriptor, `O_NOFOLLOW`, identidad
  de componentes, operaciones sobre el enlace y centinelas inmutables; no se
  orquestó una carrera privilegiada live. Riesgo residual: defecto específico
  del kernel o de una intercalación no reproducida. Impacto estimado bajo y sin
  ampliación de permisos del worker.
- AC09-11 exige política explícita para hardlinks, mounts y archivos
  especiales. Hardlinks externos y FIFO fueron rechazados y los destinos
  permanecieron intactos; no se creó un mount privilegiado. La implementación
  rechaza dispositivos y sockets y no cruza sistemas de archivos durante el
  recorrido ordinario. Riesgo residual: mount concurrente no reproducido;
  impacto bajo bajo el aislamiento systemd y los permisos existentes.

La aceptación de release no presenta estas comprobaciones como ejecutadas. Son
limitaciones de evidencia, no relajaciones de la política implementada.
El propietario aceptó conjuntamente ambos riesgos residuales bajos para la
release 0.0.2-2 antes de construir el artefacto definitivo y mover el tag.

M09.5 añade una excepción distinta: el camino interno
`0.0.2-1m09.4.7/v15`→`0.0.2-2/v15` no se ejecutó por un bloqueo del entorno.
El propietario aceptó expresamente esa ausencia de evidencia por tratarse de
una revisión no distribuida y existir evidencia independiente de instalación,
v14→v15, orden Debian y regresión. No se registra como `PASS` ni como prueba
ejecutada.
