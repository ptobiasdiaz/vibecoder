# Auditoría del ciclo de vida de workspaces

## Flujo efectivo

| Etapa | Implementación | Identidad/límite | Evidencia y fallo |
|---|---|---|---|
| selección de base | `WorkflowService.execute_task` | daemon `vibecoder`; Git remoto verificado | base SHA y origen en intento/run |
| creación | `git clone --no-hardlinks`, checkout/switch | daemon, bajo raíz gestionada | fila `workspaces`; conflicto pre-provider |
| preparación | `prepare_workspace` en launcher | root transfiere árbol al UID fijo | no hay checkpoint durable; puede quedar parcial |
| ejecución | `SystemdWorkerLauncher.invoke` | UID del worker, systemd y rutas RW explícitas | ejecución RUNNING, lease y fencing |
| captura | runtime devuelve un objeto al launcher | protocolo privado en memoria | se pierde si falla restore o la entrega |
| restauración | `restore_workspace` en launcher | root devuelve propiedad al daemon | hoy incremental y no durable |
| consolidación | `execute_task` | daemon revalida resultado, Git, cancelación y fence | commit/push/PR mediante ledger |
| inspección | `RecoveryService` | daemon; Git subprocess | puede fallar si restore quedó parcial |
| backup | `MaintenanceService._copy_tree` | daemon/launcher, pausa obligatoria | backup rechaza enlaces persistentes tras copiar |
| limpieza/retirada | launcher y máquinas durables | root solo para identidad fija | no se elimina evidencia incierta |

## Hallazgos

`os.walk(..., followlinks=False)` evita descender por symlinks, pero las
operaciones posteriores son path-based. `resolve()` mezcla confinamiento de la
ubicación con el destino del enlace. `stat`, `chown` y `chmod` separados dejan
ventanas TOCTOU. No existe política explícita para hardlinks, cruces de
dispositivo, FIFO, sockets o dispositivos. Un fallo intermedio no registra qué
entradas fueron restauradas.

La creación Git usa `--no-hardlinks`, pero el runtime puede crear objetos nuevos
en dos raíces escribibles propias. La corrección debe rechazar tipos especiales,
cruces de filesystem y enlaces duros no confinables antes de mutar; no debe
presuponer que el sandbox sustituye la validación privilegiada.

Backup/restore de mantenimiento es un contrato distinto: opera en pausa y
produce copias. M09.1 no cambiará su política por analogía con la transferencia
de propiedad de un workspace operativo.

## Concurrencia

La transferencia se ejecuta mientras el launcher contabiliza una operación
privilegiada, pero un proceso del UID podría cambiar componentes si siguiera
vivo. El diseño exige ausencia de procesos/unidades capaces de mutar para una
recuperación administrativa y un recorrido relativo a descriptores que rechace
cambios de `(st_dev, st_ino, type)` observados durante la operación.

## Implementación M09.1

La transferencia dejó de usar `os.walk`, `Path.resolve`, `stat/chown/chmod` por
ruta. `_transfer_workspace()` abre la raíz, y
`_transfer_workspace_directory()` recorre nombres relativos a descriptores. Un
descriptor `O_PATH|O_NOFOLLOW` fija cada symlink antes de `fchownat`; archivos y
directorios se mutan por su descriptor abierto. La interfaz pública conserva
sus argumentos y añade únicamente `workspace_root` keyword-only como seam de
prueba; producción usa la raíz fija original.
