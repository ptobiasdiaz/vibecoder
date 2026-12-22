# Defectos encontrados durante M09.4

| ID | Escenario | Causa | Corrección y regresión | Commit |
|---|---|---|---|---|
| M09A-01 | backup previo con workspace histórico | el daemon no podía recorrer un árbol de propiedad mixta | snapshot/restore privilegiado, literal y verificable; tests de hardlinks, especiales y symlinks | `bd3bc50` |
| M09A-02 | handoff durable importado | la finalización temprana omitía continuar la tarea original | consolidación idempotente del intento original sin nueva ejecución | `a654910` |
| M09A-03 | capacidad tras importar handoff | el retorno temprano omitía recalcular ejecuciones activas | recálculo durable y regresión de capacidad | `5f8a448` |
| M09A-04 | historial neutral tras importar handoff | la ruta temprana omitía `history.finish` | finalización idempotente del historial y regresión | `511560f` |

Los cuatro defectos están cerrados. M09.4 validó el paquete que los contiene en
instalación limpia, actualización v14→v15, backup/restore y ejecución live.

Una petición conversacional de revisión en la Issue #2 produjo
`DERIVED_OPERATION_INVALID`. El contrato la rechazó sin interpretación,
revisión ni efectos parciales. La aceptación continuó con una Issue nueva y
una solicitud inicial inequívoca; no se relajó el contrato ni se repitió
ciegamente la operación.
