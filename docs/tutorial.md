# Tutorial integral de vibecoder 0.0.2

Este recorrido parte de una instalación limpia y termina con desarrollo multiagente, PR, administración y backup. Las acciones indicadas como **humano** se realizan en GitHub; el resto son operaciones locales o automáticas del daemon.

## 1. Instalación

1. Instale el paquete:

   ```bash
   sudo apt install ./vibecoder_0.0.2-2_amd64.deb
   sudo usermod -aG vibecoder-admin "$USER"
   ```

2. Cierre la sesión Linux, vuelva a entrar y compruebe:

   ```bash
   vibecoder --version
   vibecoder status
   vibecoder doctor
   systemctl status vibecoder.service vibecoder-worker-launcher.service
   ```

   Debe ver `0.0.2`, ambos servicios activos y `STANDBY/OFFLINE`.

0.0.2 no migra una instalación 0.0.1. Conserve cualquier backup histórico fuera del nuevo estado.

## 2. GitHub

1. Cree un Fine-grained PAT limitado a los repositorios necesarios con Metadata (read), Contents, Issues y Pull requests (read/write). Workflows (write) solo es necesario si una tarea autorizada cambia `.github/workflows`.
2. Configure el token mediante el prompt oculto:

   ```bash
   vibecoder github login
   vibecoder github status
   ```

3. Registre el checkout local. Solo se usa para descubrir el remoto y el SHA publicado; no será un workspace operativo:

   ```bash
   cd ~/dev/mi-proyecto
   vibecoder project add
   vibecoder project list --long
   vibecoder project owner/repo authorize mi-login
   vibecoder project owner/repo users
   ```

La autorización usa el ID numérico resuelto por GitHub. El texto de usuarios no autorizados no entra en el contexto de los agentes.

## 3. Dos workers

1. Cree dos identidades aisladas:

   ```bash
   vibecoder worker add codex --name codex-1
   vibecoder worker add codex --name codex-2
   ```

2. Autentique cada una por Device Code, sin copiar credenciales ni `CODEX_HOME`:

   ```bash
   vibecoder worker codex-1 login
   vibecoder worker codex-2 login
   vibecoder worker codex-1 verify
   vibecoder worker codex-2 verify
   vibecoder worker list --long
   ```

Con GitHub online y ambos workers `READY`, el servicio muestra `READY/ONLINE`. Los agentes no tienen afinidad con un worker.

`worker add` espera hasta 240 segundos. Si se pierde la respuesta, código 6
significa resultado pendiente o no confirmado, no fallo: repita exactamente el
mismo comando con el mismo `--name`. El daemon consultará la operación durable
y no creará un segundo worker. Código 0 significa éxito confirmado y 5 fallo
confirmado.

## 4. Primera Issue y plan

1. **Humano:** cree una Issue describiendo el objetivo y añada `vibecoder:active`.
2. Converse normalmente con main. No existen comandos slash obligatorios:

   ```text
   Analiza esta necesidad y dime qué información falta antes de proponer cambios.
   ```

3. Solicite un plan multiagente:

   ```text
   Propón un plan pequeño. Separa dos tareas independientes y una tarea final dependiente. Si faltan especialistas, incluye su creación en el plan.
   ```

4. Pregunte o solicite revisiones. Una pregunta ordinaria no invalida el plan; una modificación genera una revisión y digest nuevos.
5. **Humano:** cuando la revisión sea correcta, añada exactamente `vibecoder:approve`. Escribir «adelante» no aprueba nada.

El daemon verifica actor, evento y revisión, consume la label y materializa atómicamente agentes, tareas y dependencias. Los especialistas no existen oficialmente antes de esa aprobación.

## 5. Desarrollo multiagente

Las tareas nuevas reciben UUID y números visibles acumulativos por Issue:

```text
Plan p1: issue25-t1, issue25-t2, issue25-t3
Plan p2: issue25-t4, issue25-t5
```

Los números no son dependencias: `t2` puede terminar antes que `t1`. Agentes distintos pueden ejecutar en paralelo; un mismo agente mantiene exclusión mutua. Las ramas y títulos son deterministas:

```text
vibecoder/issue25-p1-t2
issue25-t2: Implementar validación de puntuación
```

El cuerpo del PR contiene metadatos de Issue, plan, revisión, digest, tarea, agente, dependencias, base e intento. Revise y fusione el PR manualmente. Vibecoder nunca hace merge ni force-push automático.

Para pedir una corrección, comente en el PR dentro del alcance aprobado. La corrección conserva tarea, número, rama, título y PR; crea un intento distinto.

## 6. Conversaciones e historial

Puede dirigirse a main o mencionar naturalmente un especialista:

```text
Pregunta a puntuacion si el contrato documenta los límites enteros.
```

Un seguimiento puede conservar ese destinatario. Main registra la delegación y el especialista firma su respuesta lógica. Estas conversaciones son de solo lectura: no crean commits, aprueban planes ni cancelan trabajo.

```bash
vibecoder agent list owner/repo
vibecoder agent show owner/repo puntuacion
vibecoder agent history owner/repo puntuacion --limit 20
vibecoder agent history owner/repo puntuacion --format markdown --all
```

Una sesión nativa compatible puede reanudarse en el mismo worker. En otro worker se reconstruye contexto determinísticamente desde definiciones, historial y resultados; no se transfiere el estado privado del proveedor.

## 7. Ciclo de vida del proyecto

- Para revisar un plan pendiente, escriba la modificación en lenguaje natural y apruebe después la nueva revisión.
- Para desactivar conversación, retire `vibecoder:active`. El trabajo aprobado continúa; los comentarios inactivos solo podrán aportar contexto al reactivar.
- Para cancelar, **humano:** añada `vibecoder:cancel`. Se bloquean tareas y retries nuevos, pero no se revierten commits, ramas, PR o merges.
- Para continuar después, solicite otro plan y apruébelo independientemente; los números no se reutilizan.
- Creación, actualización, archivado y reactivación de especialistas se solicitan naturalmente y requieren un plan aprobado. Un plan exclusivamente administrativo no crea tareas, ramas ni PR ficticios.

## 8. Administración y recuperación

Consulte workflow, scheduler e intentos sin consumir inferencia:

```bash
vibecoder workflow status --json
vibecoder job list --json
vibecoder attempt list --json
vibecoder incident list --state OPEN --json
vibecoder notification list --state UNKNOWN --json
vibecoder clock status --json
```

Un retry funcional explícito de un fallo conocido conserva la tarea; use UUID
si una referencia visible es ambigua entre proyectos:

```bash
vibecoder task retry issue25-t4
vibecoder task retry 00000000-0000-0000-0000-000000000000
```

Una tarea `UNKNOWN` no usa ese retry. Primero inspeccione y reconcilie evidencia:

```bash
vibecoder task inspect TASK --json
vibecoder task reconcile TASK --json
vibecoder session inspect SESSION --json
vibecoder session reconcile SESSION --json
vibecoder recovery list --task TASK --json
```

Sólo un administrador autorizado, después de las comprobaciones obligatorias,
puede aplicar `task resolve --resolution retry|fail|cancel`. `cancel` afecta al
plan completo. Nunca edite SQLite ni use una resolución para declarar éxito.

Retire un worker de forma durable:

```bash
vibecoder worker remove codex-1
vibecoder worker status codex-1
```

`DRAINING` excluye trabajo nuevo y conserva recursos necesarios para operaciones activas o `UNKNOWN`. `RETIRED` conserva el tombstone y todo el historial; no existe `--force`.

Cree y restaure backups solo desde puntos coherentes:

```bash
vibecoder pause
vibecoder backup create
vibecoder backup list
vibecoder backup verify BACKUP_ID
vibecoder backup restore BACKUP_ID
vibecoder maintenance status
vibecoder maintenance reconcile
vibecoder maintenance clear-barrier BARRIER_ID
vibecoder resume
```

Un restore instala una barrera que `resume` no puede eludir. Ante `UNKNOWN`, una publicación ambigua o un snapshot antiguo, conserve el bloqueo hasta obtener evidencia o restaure un backup posterior consistente. Nunca modifique SQLite manualmente.
