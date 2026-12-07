# Agentes permanentes en vibecoder 0.0.2

Cada proyecto tiene exactamente un `main` activo y puede tener especialistas permanentes. El UUID, identificador visible, revisiones, responsabilidades, exclusiones e historial pertenecen a vibecoder, no a un worker ni a una sesión del proveedor.

`main` es el único planificador oficial. Interpreta lenguaje natural, responde, delega consultas y propone operaciones sobre agentes y tareas. Un especialista responde bajo su identidad lógica y ejecuta las tareas aprobadas que se le asignen; no aprueba su propio trabajo.

## Ciclo de vida

Las definiciones son revisiones inmutables y los estados operativos son `ACTIVE` y `ARCHIVED`. Crear, actualizar, archivar o reactivar se solicita en lenguaje natural, pero solo se materializa desde una revisión de plan exacta y aprobada por una persona. `main` no puede archivarse. El archivado no borra UUID, revisiones, historial, tareas o resultados y queda bloqueado ante trabajo o leases incompatibles.

Un plan exclusivamente administrativo no crea tareas, workspaces, ramas ni PR ficticios. El conocimiento propuesto por un agente solo se vuelve oficial al integrarse humanamente en Git; no se confunde con identidad SQLite ni con historial conversacional.

El identificador técnico cumple `[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?`
con coincidencia completa y 1–64 caracteres. No es el nombre visible, que sí
puede contener Unicode. Una propuesta inválida recibe como máximo una
corrección completa de main; el daemon nunca normaliza identificadores.

## Historial y sesiones híbridas

El historial neutral persiste prompts observables, respuestas, herramientas, resultados, errores, métricas, lease, fencing y procedencia, con redacción previa. Los handles nativos son optimizaciones locales de un worker:

1. se adquiere el lease exclusivo del agente;
2. se selecciona neutralmente un worker compatible;
3. se evalúa un handle local compatible;
4. se reanuda si es válido o se reconstruye contexto determinísticamente;
5. se ejecuta con una nueva identidad de intento.

No se transfieren rollouts, sesiones o credenciales entre workers. La reconstrucción conserva continuidad lógica, pero no promete reproducir el estado privado interno del proveedor.

La exclusión mutua es por agente: un agente no tiene dos ejecuciones simultáneas. Agentes distintos sí pueden progresar en paralelo sobre workers y workspaces independientes, respetando el DAG aprobado.

## Tres fuentes distintas

1. **Identidad oficial:** agentes y revisiones persistidos en SQLite mediante aprobación.
2. **Conocimiento consolidado:** documentos y código presentes en Git tras merge humano.
3. **Historial:** evidencia neutral de conversaciones y ejecuciones, consultable aunque se retire el worker.
## Sesiones inciertas y retirada

Schema v10 permite inspeccionar y reconciliar una sesión pre-proveedor
demostrable. La reconciliación invalida sus handles y fencing; nunca transfiere
rollouts ni credenciales. Resolver una sesión solo elimina ese impedimento: un
worker DRAINING continúa bloqueado mientras queden otras sesiones, ejecuciones,
leases, aprobaciones u operaciones inciertas. La limpieza sigue perteneciendo a
la máquina durable de retirada.
