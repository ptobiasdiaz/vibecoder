# Instalación Debian de vibecoder 0.0.2

## Plataforma verificada

La campaña real verificó `vibecoder_0.0.2-2_amd64.deb` en Debian Sid, systemd
262 y Python 3.14. El paquete requiere Python 3.11+, systemd como PID 1, Git,
certificados CA y HTTPS. Otras distribuciones y arquitecturas no están
validadas para esta release.

## Instalación limpia y actualizaciones compatibles

0.0.2 no migra SQLite, configuración, identidades ni sesiones de 0.0.1. Antes de retirar una instalación anterior, detenga trabajo, cree un backup histórico y expórtelo cifrado. Instale 0.0.2 sobre un estado limpio.

Una instalación existente de la arquitectura 0.0.2 con esquema v9–v14 sí se
actualiza hasta v15 sin purga. Siga [actualización y rollback](../operations/upgrade.md),
incluido el backup oficial previo.

```bash
sudo apt install ./vibecoder_0.0.2-2_amd64.deb
vibecoder --version
sudo systemctl status vibecoder.service vibecoder-worker-launcher.service
sudo vibecoder status
sudo vibecoder doctor
```

El resultado inicial esperado es `vibecoder 0.0.2` y `STANDBY/OFFLINE`, sin proyectos, agentes, workers, planes, tareas, leases u operaciones `UNKNOWN`.

## Sincronización temporal

El host debe mantener UTC correctamente sincronizado. Vibecoder diagnostica,
pero nunca ajusta el reloj ni instala un proveedor NTP. Compruebe lo disponible:

```bash
timedatectl status
timedatectl show -p NTPSynchronized
date -u
timedatectl timesync-status                 # systemd-timesyncd
systemctl status systemd-timesyncd          # systemd-timesyncd
chronyc tracking                            # chrony
chronyc sources -v                          # chrony
sudo vibecoder clock status --json
```

No todos los comandos aplican simultáneamente. En sistemas configurados para
systemd puede ser apropiado `sudo timedatectl set-ntp true`; no sustituya el
servicio temporal sin revisar la política del host. Tras restablecer NTP,
compruebe de nuevo el diagnóstico y las retenciones. NTP sano no inventa la
cronología histórica que falte: una operación puede seguir esperando evidencia
remota o reconciliación.

El paquete crea el usuario `vibecoder`, los grupos `vibecoder`, `vibecoder-admin` y `vibecoder-runtime`, habilita ambos servicios y prepara:

| Ruta | Propiedad/modo | Contenido |
| --- | --- | --- |
| `/var/lib/vibecoder` | `vibecoder`, `0711` | SQLite y estado |
| `/var/lib/vibecoder/secrets` | `vibecoder`, `0700` | PAT y secretos; ficheros `0600` |
| `/var/lib/vibecoder/workers` | raíz gestionada | recursos privados por UID |
| `/var/lib/vibecoder/workspaces` | acceso asignado | workspaces operativos |
| `/var/lib/vibecoder/backups` | `vibecoder`, `0700` | backups sensibles |
| `/var/lib/vibecoder/runtime-handoffs` | `root`, `0700` | resultados pendientes de importación |
| `/run/vibecoder/control.sock` | grupo admin, `0660` | CLI administrativa |
| `/run/vibecoder/worker-launch.sock` | grupo runtime, `0660` | launcher privilegiado |

Autorice administradores locales explícitamente:

```bash
sudo usermod -aG vibecoder-admin "$USER"
# cierre la sesión y vuelva a entrar
vibecoder status
```

## Configuración inicial

```bash
vibecoder github login
vibecoder worker add codex --name codex-1
vibecoder worker codex-1 login
vibecoder worker codex-1 verify
cd ~/dev/proyecto
vibecoder project add
```

El PAT se introduce en un prompt oculto y nunca en argv. Cada worker obtiene UID, unidad transitoria, storage y `CODEX_HOME` propios.

## Remove, reinstalación y purga

`apt remove vibecoder` detiene y deshabilita servicios, pero conserva `/var/lib/vibecoder`, configuración, secretos y recursos persistentes. Una reinstalación vuelve a usar esos datos. `apt purge vibecoder` es destructivo: elimina el estado, secretos, recursos privados y cuentas gestionadas. Los backups exportados fuera de `/var/lib/vibecoder` no pertenecen al paquete.

```bash
sudo apt remove vibecoder
sudo apt install ./vibecoder_0.0.2-2_amd64.deb
# solo después de conservar lo necesario:
sudo apt purge vibecoder
```

Nunca purgue una instalación con operaciones activas o `UNKNOWN`.

## Construcción

La release se construye desde un checkout Git limpio y separado:

```bash
VIBECODER_PACKAGE_OUTPUT=/tmp/vibecoder_0.0.2-2_amd64.deb \
  python3 tools/build_deb.py
dpkg-deb --info /tmp/vibecoder_0.0.2-2_amd64.deb
dpkg-deb --contents /tmp/vibecoder_0.0.2-2_amd64.deb
```
