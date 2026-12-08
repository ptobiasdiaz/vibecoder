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

## Implementación M08.4

Se incorporaron renderizadores puros para planes, criterios y listas de
presentación. Criterios y decisiones son listas `- elemento`; los campos del
plan utilizan etiquetas estables. Unicode se conserva como valor lógico real.
No se aplica `unicode_escape` ni se reinterpretan cadenas, porque alteraría
barras, regex, rutas y texto literal `\uXXXX`.

Los saltos de línea de elementos se indentan dentro de la lista, preservando
Markdown legítimo y bloques de código. Marcadores HTML, JSON canónico, hashes y
cuerpos históricos no se reescriben, por lo que digest y aprobaciones
permanecen idénticos.

La identidad externa incorpora el hash del payload consolidado: un render
nuevo no puede reutilizar una clave existente con otro cuerpo. Las operaciones
`UNKNOWN` solo se confirman mediante su marcador remoto; nunca se reintentan
ciegamente. La cobertura compara `plan_json` y hashes antes/después e incluye
tildes, ñ, apertura, alfabetos no latinos, emoji, no BMP, combinantes,
comillas, barras, saltos, código Markdown, HTML/marker y texto literal
`\u00f1`.

Estado: **corregido offline**. La comprobación de presentación real en GitHub
fue confirmada durante M08.7 mediante comentario y cuerpo de PR reales.
