# Registro DF02 — incidencias de dogfooding

## DF02-01 — Identificadores inválidos de agentes

- **Observado/esperado:** main produjo `_`; solo deben admitirse identificadores
  del dominio y una propuesta inválida no debe publicarse como elegible.
- **Causa confirmada:** `validate_identifier` impone
  `[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?`; el prompt no comunica esa gramática y el
  esquema del proveedor no la expresa. `MultiAgentPlanService.validate` sí
  rechaza antes de persistir/publicar, por lo que no hay efecto parcial, pero el
  intento de inferencia se consume y no existe corrección acotada.
- **Componentes/impacto:** prompts, contrato v2, validación y UX; bloqueo
  funcional, sin corrupción ni relajación de seguridad.
- **Persistencia/evidencia:** SQLite solo restringe unicidad y `main`; la
  autoridad léxica está en Python. Reproducción offline posible para `_`,
  mayúsculas, espacios, vacío, >64, Unicode, traversal, colisión y referencias.
- **Corrección:** M08.3 comparte la gramática entre dominio, schema e
  instrucciones, emite diagnósticos estructurados y permite una sola corrección
  durable del plan completo. Una propuesta inválida nunca crea revisión.
- **Aceptación/estado:** AC08-01/02 PASS; proveedor real produjo un plan válido
  y la corrección acotada conserva cobertura determinista.

## DF02-02 — Ausencia de notificaciones de incidencias

- **Observado/esperado:** etiquetas y CLI muestran estado, pero GitHub no explica
  muchos fallos, UNKNOWN, capacidad o acciones disponibles.
- **Causa confirmada:** `_publish_notice` cubre activación, aprobación,
  cancelación y rechazos; las ramas de `execute_task`, scheduler, cuota,
  conflictos Git y barreras normalmente solo persisten estado/label/audit.
- **Componentes/impacto:** workflow, scheduler, ledger, comentarios y label
  projection; pérdida de operabilidad, no de datos.
- **Solución/prioridad/hito:** incidencias, outbox determinista, ledger y
  reconciliación por marcador en esquema v13; M08.5, alta.
- **Aceptación/estado:** AC08-05–07 PASS. M08.7 publicó en GitHub una incidencia
  real de capacidad tras 900 segundos y su recuperación correlacionada, sin
  worker READY ni inferencia, con deduplicación comprobada tras reinicios.

## DF02-03 — Sincronización horaria

- **Observado/esperado:** reloj local desviado impidió asociar una acción label;
  acciones autorizadas no deben perderse silenciosamente ni aprobar revisiones
  obsoletas.
- **Causa confirmada en código:** `_published_plan_at` exige
  `workflow_publications.created_at <= github_event.created_at`. El primer valor
  procede del reloj local después del POST; el segundo de GitHub. Un reloj local
  adelantado hace invisible una publicación que remotamente precedió al label.
  Ordenación posterior usa tiempo remoto más ID, que es correcta como evidencia
  remota pero no elimina la comparación cruzada.
- **Impacto:** aprobación/cancelación rechazada o retenida; no corrompe datos y
  la comprobación evita aprobación obsoleta, por lo que no debe eliminarse.
- **Corrección/prioridad/hito:** esquema v14 conserva timestamp remoto del
  comentario; orden causal estricto, retención durable, diagnóstico UTC frente
  a monotónico y recuperación por marker. M08.6, alta.
- **Aceptación/estado:** AC08-20–22 PASS; aprobación remota exacta live y skew,
  empate, retención y recuperación cubiertos determinísticamente.

## DF02-04 — Unicode y Markdown

- **Observado/esperado:** arrays JSON y `\uXXXX` aparecen en contenido humano;
  se esperan listas Markdown Unicode.
- **Causa confirmada:** materialización guarda `acceptance_json` mediante
  `json.dumps` con `ensure_ascii=True`; `pull_request_body` interpola esa cadena
  directamente. Otros renderizadores también mezclan datos y presentación,
  aunque el JSON canónico usa correctamente `ensure_ascii=False`.
- **Impacto:** presentación deficiente; no afecta digest, autorización ni datos.
- **Solución/prioridad/hito:** renderizadores Markdown tipados y listas;
  decodificación exclusiva de contratos JSON conocidos; serialización
  canónica intacta; M08.4, media.
- **Aceptación/estado:** AC08-03/04 PASS; Unicode, escapes literales, digest e
  idempotencia cubiertos, con comentario y PR confirmados en GitHub real.

## DF02-05 — Falta temporal de capacidad

- **Observado/esperado:** una tarea quedó terminal por worker ocupado; debe
  esperar y continuar con identidad de intento nueva sin UNKNOWN.
- **Causa/corrección:** confirmada y corregida en `47496b2`; selección sin
  capacidad se clasifica pre-proveedor, libera lease, cierra run/intento y
  devuelve tarea/job a espera. `ee0a310` corrige además leases de jobs largos
  sin heartbeat, descubiertos después de la release.
- **Riesgo resuelto:** el backoff fijo creaba numerosos intentos, runs y
  workspaces; se observaron 35 intentos en dogfooding.
- **Corrección consolidada:** M08.2 reserva capacidad antes del intento, persiste
  un episodio estable y aplica backoff 5–300 s con reactivación por capacidad.
- **Aceptación/estado:** AC08-08–10 PASS; 24 horas simuladas y 900 segundos
  reales sin intentos artificiales, seguidos de un único intento efectivo.

## DF02-06 — Recuperación administrativa de UNKNOWN

- **Observado/esperado:** UNKNOWN reales carecen de inspección y salida oficial
  suficiente. Se requiere reconciliación preferente y resolución excepcional
  segura, no edición SQLite.
- **Causa confirmada:** los estados y evidencias están dispersos; existen
  `maintenance reconcile`, `clear-barrier` y un `reconcile-no-effect` limitado,
  pero no correlación integral ni CAS/fencing/auditoría de una decisión.
- **Impacto:** indisponibilidad global conservadora; preservar bloqueo evita
  duplicar efectos, pero puede inmovilizar tareas y retiradas.
- **Propuesta/prioridad/hito:** ADR-0034 y diseño M08.1; crítica. Probable
  migración aditiva compatible desde v9.
- **Aceptación/estado:** AC08-11–19, 27 y 28 cubiertos por escenarios
  controlados. AC08-30 se acepta como histórico no aplicable porque el
  propietario comunicó que ya no existen tareas `UNKNOWN`; no se atribuye una
  recuperación de las dos tareas originales.

## DF02-07 — Verificación sin commit

- **Observado/esperado:** verificación exitosa sin cambios terminó
  `FAILED/FUNCTIONAL/NO_CHANGES`; para 0.0.2 no deben planificarse verificaciones
  independientes incompatibles con su modelo Git.
- **Causa confirmada:** toda tarea materializada exige commit descendiente,
  rama y PR. El contrato/prompt no expresa esa capacidad y permite que main
  proponga verificación pura.
- **Impacto:** plan/label `failed`, sin corrupción. Convertir globalmente
  `NO_CHANGES` en éxito rompería trazabilidad Git.
- **Corrección:** M08.3 comunica la semántica Git en todas las rutas de plan y
  dirige verificaciones de solo lectura al flujo conversacional. No usa
  palabras clave ni altera `NO_CHANGES`. Planes existentes se cancelan o
  reemplazan mediante un nuevo plan, sin reescritura.
- **Aceptación/estado:** AC08-23/24 PASS; comportamiento real y casos
  deterministas cubiertos. Tipos de tarea se reservan a 0.0.3.
