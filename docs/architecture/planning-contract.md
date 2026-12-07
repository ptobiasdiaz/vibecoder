# Contrato de planificación de 0.0.2

`main` interpreta la solicitud y devuelve un plan v2 completo. El daemon no
interpreta lenguaje natural: valida estructura, catálogo proyectado,
identificadores, revisiones, referencias y DAG. Sólo una revisión válida puede
publicarse y recibir aprobación exacta.

## Identidad de agentes

El identificador técnico cumple, con coincidencia completa:

```text
[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?
```

Tiene 1–64 caracteres, comienza con letra ASCII minúscula, admite minúsculas,
dígitos y guiones internos, y termina en alfanumérico. `_`, mayúsculas,
espacios, Unicode, barras, traversal y guiones extremos son inválidos. `main`
es reservado. El identificador es distinto del nombre visible: `game-engine`
puede llamarse «Motor gráfico».

El daemon no convierte `game_engine` en `game-engine`, no trunca ni
translitera. También valida unicidad, ciclo de vida, revisiones y todas las
referencias de tareas contra el catálogo resultante de las operaciones.

## Diagnóstico y corrección

Los rechazos corregibles contienen `code`, `path`, `category`, `constraint`,
valor acotado y mensaje. Entre los códigos se encuentran
`INVALID_AGENT_IDENTIFIER`, `DUPLICATE_AGENT_IDENTIFIER`,
`UNKNOWN_AGENT_REFERENCE`, `ARCHIVED_AGENT_ASSIGNMENT`,
`INVALID_TASK_DEPENDENCY`, `CYCLIC_TASK_DEPENDENCY` e
`INVALID_PLAN_CONTRACT`.

Una operación lógica admite una generación y, como máximo, una corrección. La
corrección recibe la propuesta previa, diagnósticos, solicitud y catálogo, y
debe devolver el plan completo. Todo el resultado se valida de nuevo. El
presupuesto persiste en SQLite y no se reinicia por cuota o reinicio. Errores
de infraestructura, proveedor ambiguo o conflicto de estado no se convierten
en correcciones semánticas.

Las propuestas inválidas no son revisiones: no tienen digest aprobable, no se
publican, no materializan y no consumen numeración. Una corrección válida crea
una revisión normal y exige aprobación nueva; los digests históricos no
cambian.

## Semántica Git

En 0.0.2 una tarea de desarrollo produce cambios legítimos, commit, rama y PR.
Las comprobaciones pertenecen a los criterios de aceptación de la tarea que
produce el cambio. Añadir pruebas, validadores, documentación o infraestructura
de testing puede ser trabajo legítimo. Una verificación independiente sin
resultado Git no es representable: se atiende conversacionalmente si es de
solo lectura o se explica la limitación.

No se decide por palabras clave, no se reescribe el DAG y `NO_CHANGES` continúa
siendo fallo funcional. Tipos explícitos y resultados sin Git quedan fuera de
0.0.2 y pendientes de diseño para 0.0.3.
