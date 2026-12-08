# Actualización y rollback de vibecoder 0.0.2

La release Debian definitiva es `0.0.2-1`, mantiene la versión funcional
`0.0.2` y actualiza esquemas v9–v13 de forma encadenada hasta v14. No purgue la
instalación: proyectos, agentes, historial, tareas, credenciales referenciadas,
`UNKNOWN`, ledger y barreras deben conservarse.

## Preparación

```bash
dpkg-query -W -f='${Version}\n' vibecoder
sudo vibecoder status --json
sudo vibecoder job list --json
sudo vibecoder pause
sudo vibecoder backup create --json
sudo vibecoder backup list --json
sudo vibecoder backup verify BACKUP_ID --json
```

No continúe mientras exista un job `RUNNING`, un lease activo o una operación
externa cuyo resultado deba determinarse. Pausar impide trabajo nuevo, pero no
demuestra terminación efectiva.

## Instalación sin purga

```bash
sha256sum vibecoder_0.0.2-1_amd64.deb
dpkg-deb -f vibecoder_0.0.2-1_amd64.deb Version Architecture
sudo apt install ./vibecoder_0.0.2-1_amd64.deb
sudo vibecoder doctor --json
sudo vibecoder maintenance status --json
sudo vibecoder workflow status --json
sudo vibecoder clock status --json
```

`doctor` debe informar esquema 14, integridad correcta y cero errores de claves
foráneas. Compare las identidades y estados con el inventario previo. La
migración nunca resuelve automáticamente una incertidumbre.

## Rollback compatible

Instalar un binario antiguo sobre una base v14 no es un rollback. Se necesita
el paquete anterior y un backup oficial con esquema compatible. Primero
verifique y restaure ese backup con el runtime actual; instale después el
paquete anterior:

```bash
sudo vibecoder pause
sudo vibecoder backup verify BACKUP_ID --json
sudo vibecoder backup restore BACKUP_ID --json
sudo vibecoder maintenance status --json
sudo dpkg -i ./paquete-anterior-compatible.deb
sudo vibecoder doctor --json
```

El restore crea una barrera. No la elimine ni reanude trabajo hasta reconciliar
los posibles efectos posteriores al snapshot. Nunca edite SQLite, borre
cursores o repita publicaciones ambiguas.

El [procedimiento provisional M08.7](m08.7-manual-upgrade.md) se conserva como
evidencia histórica de aceptación; para instalaciones nuevas use la release
definitiva.
