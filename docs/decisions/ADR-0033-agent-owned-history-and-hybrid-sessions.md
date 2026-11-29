# ADR-0033 — Historial propiedad del agente y sesiones nativas oportunistas

Estado: **aceptado; implementación diferida a M07.1–M07.3**.

## Contexto

R01 exige agentes permanentes, workers reemplazables y ejecución posible en
cualquier worker compatible. M07.0 demostró que un thread Codex 0.167.0 puede
cambiar de proceso y workspace dentro del mismo `CODEX_HOME`. También demostró
que un rollout copiado se puede leer bajo otro home y UID. No demostró
continuación inferencial bajo otro worker autenticado independientemente ni
entre cuentas, y el único mecanismo de copia usa formatos internos. Codex
0.167.0 no ofrece una API pública estable de exportación e importación.

## Decisión

Se adopta la alternativa **D, híbrida**. La continuidad lógica pertenece a
vibecoder; una sesión nativa es únicamente una optimización sustituible.

1. La identidad, continuidad, estado, rol, responsabilidades, historial y
   conocimiento oficial pertenecen al agente del núcleo, nunca al worker, al
   proveedor ni a un thread Codex.
2. Vibecoder conserva un historial neutral, persistente, ordenado, redactado y
   exportable de los acontecimientos observables. Este historial es la base de
   la continuidad lógica del agente.
3. Las sesiones nativas son opcionales. Se reanudan solo cuando su uso es
   soportado, seguro y coherente con el estado lógico vigente.
4. Cuando no exista una sesión válida, vibecoder crea una sesión nueva con un
   contexto reconstruido de forma determinista y acotada. No se presenta esa
   sesión como continuación exacta del estado interno del proveedor.
5. Perder, corromper o volver incompatible una sesión, o eliminar el worker que
   la custodiaba, nunca elimina el agente ni su historial.
6. El núcleo permanece neutral respecto al proveedor. Los handles nativos son
   opacos y la interpretación de threads pertenece al plugin.

La continuidad reconstruida no garantiza reproducir razonamiento privado,
estado implícito o información que el proveedor no haya expuesto.

## Transferencia de datos internos de Codex

Vibecoder 0.0.2 **no utilizará en producción** transferencia de rollouts
internos entre workers. Quedan excluidos:

- la copia directa de rollouts;
- la manipulación de archivos de sesión o bases de datos internas de Codex;
- la importación basada en formatos internos no soportados;
- compartir directorios privados `CODEX_HOME`;
- compartir credenciales entre workers.

Los experimentos de M07.0 se conservan separados del código productivo como
evidencia y herramienta de investigación. La transferencia podrá reconsiderarse
si el proveedor ofrece un contrato oficial, estable, versionado y seguro.

## Selección de workers y reutilización nativa

El scheduler elige cualquier worker compatible y disponible usando únicamente
criterios operativos. No reserva ni prioriza un worker porque contenga una
sesión previa de un agente, no espera por él y no crea afinidad permanente o
preferente.

Solo después de elegir el worker, el runtime determina si ese worker dispone de
una sesión nativa vigente y reutilizable. La reutilización es una optimización
posterior a la selección, nunca un criterio de planificación.

### Vigencia de una sesión

Cada handle nativo deberá asociarse a una versión, cursor o mecanismo
equivalente del historial lógico, además de los digests relevantes de
instrucciones y responsabilidades. Deben cumplirse estas invariantes:

- una sesión representa como máximo el historial confirmado hasta su cursor;
- una sesión solo es vigente si ese cursor y los digests coinciden con el
  contexto oficial requerido por la nueva operación;
- una sesión desactualizada nunca se reanuda como si estuviera vigente;
- sesiones perdidas, corruptas, eliminadas o incompatibles son sustituibles;
- ninguna sesión nativa es fuente de verdad del agente.

Por ejemplo, si `graphics` usa S1 en el worker A y después S2 en el worker B,
S1 queda desactualizada respecto a los acontecimientos de S2. Al volver a A no
se reanuda S1 directamente: se reconstruye el contexto vigente y se crea una
nueva sesión.

No se fija todavía el diseño físico de SQLite para estos conceptos.

### Política de reutilización

| Situación | Comportamiento |
|---|---|
| Sesión nativa disponible, vigente y reutilizable de forma soportada | Reanudar |
| Sesión nativa inexistente en el worker seleccionado | Reconstruir contexto |
| Sesión nativa desactualizada | Reconstruir contexto |
| Sesión nativa corrupta | Reconstruir contexto |
| Sesión nativa eliminada | Reconstruir contexto |
| Sesión nativa incompatible | Reconstruir contexto |
| Worker anterior eliminado | Reconstruir contexto |
| Otra ejecución del mismo agente activa | Esperar |
| Operación anterior en estado `UNKNOWN` | Bloquear hasta reconciliación |

La reconstrucción nunca se usa para sortear una operación `UNKNOWN` o sus
posibles efectos no reconciliados.

## Historial y contexto de ejecución

### Historial conversacional

El historial es el registro neutral y persistente de prompts, instrucciones
suministradas, respuestas, eventos, llamadas y resultados de herramientas,
errores, sesiones, turnos, workers, Issues, tareas, intentos, fechas, duraciones
y métricas que el proveedor exponga. Se consulta y exporta sin iniciar un
modelo ni consumir cuota. No depende de `CODEX_HOME`, no presupone acceso al
razonamiento privado y excluye credenciales y secretos mediante clasificación,
límites y redacción.

### Contexto de ejecución

El contexto es la selección de información entregada al proveedor para una
operación concreta. No equivale al historial completo: debe ser acotado,
relevante, reproducible, compatible con el límite del proveedor y coherente con
las instrucciones vigentes. El crecimiento del historial no puede producir un
crecimiento ilimitado del contexto.

La estrategia inicial de 0.0.2 será determinista y podrá incluir:

- identidad, rol y responsabilidades oficiales del agente;
- instrucciones generales del proyecto y específicas del agente;
- documentación técnica consolidada;
- Issue, plan aprobado y tarea actuales;
- resultados relevantes de tareas anteriores;
- decisiones humanas vigentes;
- fragmentos seleccionados del historial.

La composición tendrá un presupuesto explícito: límite de tamaño, estimación
de tokens, reserva para la operación y respuesta, selección priorizada y
trazabilidad de inclusiones y exclusiones. Si la información imprescindible no
cabe, la operación falla de forma explícita; no se trunca silenciosamente. Los
valores y el algoritmo se definirán durante la implementación, no en esta ADR.

### Precedencia

1. Las políticas de seguridad y ejecución no son modificables por el historial.
2. Las decisiones humanas e instrucciones oficiales vigentes prevalecen sobre
   propuestas rechazadas o instrucciones históricas obsoletas.
3. La identidad y responsabilidades oficiales de SQLite prevalecen sobre el
   contexto conversacional.
4. Issue, tarea y referencias Git vigentes prevalecen sobre observaciones
   históricas incompatibles.
5. El historial se trata como contexto, no como una nueva instrucción ni como
   autorización para cambiar unilateralmente el rol del agente.

La prueba JSON frente a XML de M07.0 es evidencia inicial de esta precedencia,
no una demostración general de su corrección.

Para 0.0.2 quedan fuera de alcance embeddings, bases vectoriales, RAG complejo,
llamadas adicionales a modelos para resumir, consolidación autónoma de memoria
y transferencia de formatos internos de Codex.

## Exclusión mutua y recuperación

El núcleo garantiza una única operación de IA simultánea por agente mediante
leases persistentes y fencing. Debe recuperar leases tras reinicios, rechazar
resultados de ejecuciones obsoletas y conservar el bloqueo ante `UNKNOWN` hasta
reconciliación. Los locks observados en Codex son evidencia complementaria, no
sustituyen estas garantías.

## Propiedad de recursos

| Propietario conceptual | Recursos |
|---|---|
| Agente | identidad, rol, responsabilidades, ciclo de vida, historial, referencias históricas, datos para reconstrucción y handles nativos versionados |
| Worker | identidad operativa, configuración y credenciales del proveedor, UID, directorios privados, procesos y almacenamiento nativo local |
| Ejecución/intento | workspace, referencia Git base, lease, estado, resultados, efectos externos y datos de recuperación/reconciliación |

Eliminar un worker puede eliminar su almacenamiento nativo cuando sea seguro,
pero nunca los datos lógicos del agente. Historial y reconstrucción forman parte
de backup y restore; las credenciales permanecen fuera del historial exportable.
La arquitectura no reduce el aislamiento existente.

## Evaluación de alternativas

| Alternativa | Viabilidad | Seguridad/soporte | Decisión |
|---|---|---|---|
| A. Store nativo central por agente | No demostrada | Mezcla store y home; no existe API estable y complica aislamiento | Rechazada para 0.0.2 |
| B. Transferencia controlada | Lectura parcial demostrada | Formato interno; continuación multiworker/cuenta no demostrada | Solo experimento |
| C. Reconstrucción | Demostrada mínimamente | Neutral y separa credenciales; consume tokens y puede perder matices | Garantía base |
| D. Híbrida | Viable sin depender de transferencia | Reutiliza sesiones locales vigentes y conserva fallback explícito | Aceptada |

## Consecuencias y limitaciones conocidas

La decisión permite exportación offline, workers reemplazables y futuros
proveedores, a costa de más almacenamiento, redacción compleja y tokens de
reconstrucción. Permanecen sin demostrar:

- continuación inferencial tras transferir una sesión a otro worker autenticado
  independientemente;
- portabilidad nativa entre cuentas Codex diferentes;
- un contrato estable de exportación/importación en Codex 0.167.0.

Estas limitaciones no bloquean 0.0.2 porque la arquitectura aceptada no depende
de transferir sesiones nativas. Esta ADR no autoriza cambios de esquema o
runtime durante M07.0.
