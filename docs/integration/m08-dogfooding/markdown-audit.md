# Auditoría de Markdown y Unicode

## Capas

1. **Canónica:** `canonical_json(... ensure_ascii=False, sort_keys=True,
   separators=...)` alimenta digest, aprobación e idempotencia y no se cambia.
2. **Transporte:** JSON de plugin/API se serializa según protocolo, sin usarse
   como presentación.
3. **Presentación:** plantillas Markdown reciben valores tipados y escapan solo
   el contexto correspondiente.

La causa visible confirmada está en materialización:
`json.dumps(task.acceptance)` usa por defecto `ensure_ascii=True`; después el
cuerpo del PR imprime `acceptance_json` como texto. El resultado combina array
JSON y secuencias `\uXXXX`. El render del plan omite criterios/dependencias y
también necesita una presentación estructurada. Metadatos de PR sí deben seguir
como bloque JSON legible y separado.

## Diseño M08.4

Crear renderizadores puros para plan, tarea, aceptación, operaciones de agente,
errores e historial Markdown. Criterios y decisiones son listas `- elemento`;
diccionarios de presentación usan etiquetas estables. Unicode se emite como
UTF-8 real. No se aplica `unicode_escape` ni se decodifican cadenas, porque
alteraría barras, regex y texto literal `\uXXXX`.

Se escapan caracteres capaces de romper la estructura Markdown solo cuando el
campo es texto, y se preservan bloques de código explícitos. Marcadores HTML,
JSON canónico, hashes y cuerpos históricos no se reescriben, por lo que digest
y aprobaciones permanecen idénticos.

Pruebas: tildes, ñ, apertura, alfabetos no latinos, emoji, comillas, barras,
saltos, listas/diccionarios, código Markdown, HTML/marker y texto literal
`\u00f1`. Se comparará el plan_json/hash antes y después del render.
