# Auditoría del planificador v2

## Identificadores

La gramática autoritativa actual es:

```text
[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?
```

Admite una letra minúscula inicial, interiores minúsculos/dígitos/guion, máximo
64 caracteres y final alfanumérico. Rechaza `_`, mayúsculas, espacios, vacío,
Unicode, `/`, `..`, guion inicial/final y colisiones por proyecto. La ruta de
instrucciones se deriva únicamente tras validar:
`.vibecoder/agents/IDENTIFIER/AGENTS.md`.

`MultiAgentPlanService.validate` valida operaciones y referencias de tareas
antes de persistir `plan_revisions`, publicar o solicitar aprobación. Por ello
un identificador inválido no llega a materialización ni consume numeración,
pero sí desperdicia la inferencia y deja el workflow sin propuesta. SQLite
refuerza unicidad/inmutabilidad, no la gramática completa.

M08.3 debe añadir la gramática textual al prompt y `pattern/maxLength` al schema
estructurado cuando el plugin lo soporte. La validación de dominio permanece
definitiva. Ante propuesta inválida, main podrá recibir como máximo un número
pequeño y configurable de correcciones (propuesta: una corrección automática);
cada intento tendrá identidad nueva. La corrección recibe errores estructurados
y debe devolver el plan completo. Si vuelve a fallar, se clasifica como fallo
funcional y M08.5 notifica. Nunca se normaliza `_` a `-`, porque rompería
referencias y podría colisionar.

Pruebas: válido; `_`; mayúscula; espacio; vacío; 65 caracteres; Unicode;
separador/traversal; duplicado; tarea que referencia agente inválido; operación
válida pero referencia discordante. Ninguna propuesta inválida será elegible.

## Capacidad de tareas en 0.0.2

Toda tarea de desarrollo exige un cambio legítimo, commit descendiente de base,
rama y PR. `NO_CHANGES` continúa siendo fallo funcional. M08.3 debe explicar en
prompt y validación que verificaciones asociadas son criterios de aceptación de
una tarea productora. No se usará un filtro por palabras: pruebas, documentación
y herramientas de verificación pueden producir cambios legítimos.

Si una solicitud solo pide una auditoría sin cambios, main debe responder como
conversación o solicitar reformulación; no crear una tarea ficticia. Operaciones
administrativas de agentes conservan planes sin tareas. Un plan ya aprobado no
se reescribe: una verificación `NO_CHANGES` se conserva fallida; el usuario puede
cancelar conforme a las reglas actuales y aprobar un plan sucesivo adecuado.

## Reservado para 0.0.3

Tipos explícitos de tarea, verificación independiente, resultado estructurado
sin Git, evidencia de verificación, dependencias sin PR, planes mixtos,
permisos temporales y cierre con resultados no Git quedan deliberadamente sin
contrato definitivo.
