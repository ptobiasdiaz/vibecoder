# vibecoder 0.0.2

Vibecoder es un orquestador persistente para desarrollo multiagente. Convierte conversaciones naturales en GitHub Issues en planes revisables, exige una aprobación humana exacta, ejecuta tareas con workers aislados y publica ramas y Pull Requests trazables. Los merges siguen siendo exclusivamente humanos.

## Capacidades

- agentes `main` y especialistas permanentes, con definiciones versionadas;
- historial neutral y sesiones híbridas reconstruibles entre workers;
- planificación multiagente, DAG, paralelismo y exclusión mutua por agente;
- conversación natural, delegación y seguimiento mediante Issues;
- activación, aprobación y cancelación mediante labels verificables;
- tareas numeradas acumulativamente por Issue (`issue25-t4`);
- ramas `vibecoder/issue25-p2-t4` y PR `issue25-t4: Descripción`;
- reintentos, fencing, `UNKNOWN`, ledger e idempotencia conservadora;
- retirada durable de workers mediante `DRAINING` y `RETIRED`;
- backup/restore con barreras de recuperación;
- handoff durable del resultado antes de restaurar workspaces con `venv`.

SQLite es la autoridad operativa. El daemon posee la persistencia y el PAT de GitHub; la CLI solo utiliza el socket administrativo. Los workers no reciben el PAT, no abren SQLite y no comparten usuario Unix, credenciales ni `CODEX_HOME`.

## Requisitos y compatibilidad

La revisión Debian es `0.0.2-2`, arquitectura `amd64`, y requiere systemd,
Python 3.11+, Git y HTTPS. La campaña integral se ejecutó en Debian Sid. No se
afirma validación real en otras distribuciones. 0.0.2 no migra datos de 0.0.1;
sí actualiza instalaciones 0.0.2-1 conservando sus datos y migrando v14→v15.

## Inicio rápido

```bash
sudo apt install ./vibecoder_0.0.2-2_amd64.deb
sudo usermod -aG vibecoder-admin "$USER"
# cerrar la sesión Linux y volver a entrar

vibecoder --version
vibecoder status
vibecoder github login
vibecoder worker add codex --name codex-1
vibecoder worker codex-1 login
vibecoder worker codex-1 verify
cd ~/dev/mi-proyecto
vibecoder project add
```

Una instalación nueva empieza en `STANDBY/OFFLINE`; GitHub configurado produce `STANDBY/ONLINE`, y al menos un worker `READY` permite `READY/ONLINE`.

En GitHub, añada `vibecoder:active` a una Issue y converse normalmente. Una frase como «adelante» no aprueba un plan: la aprobación operativa requiere `vibecoder:approve`. `vibecoder:cancel` cancela el plan vigente sin revertir commits o merges previos.

## Documentación

- [Tutorial integral](docs/tutorial.md)
- [Instalación Debian](docs/installation/debian.md)
- [Referencia CLI](docs/administration/cli-0.0.2.md)
- [Fine-grained PAT](docs/github/fine-grained-pat.md)
- [Agentes](docs/architecture/agents.md)
- [Aislamiento de workers](docs/security/worker-isolation.md)
- [Backup y restore](docs/operations/backup-restore.md)
- [Seguridad y diagnóstico](docs/administration/security.md)
- [Notas de release](docs/releases/v0.0.2.md)
- [Roadmap](docs/milestones/roadmap.md)

## Estado y limitaciones

0.0.2-2 superó 442 pruebas offline y la campaña integrada M09. La aceptación
real cubrió virtualenvs, handoff durable, actualización v14→v15, alta de
workers y una tarea hasta PR. Las respuestas perdidas se validaron mediante
interrupciones controladas. No existe interfaz web, Telegram, merge automático
ni transferencia de credenciales entre workers. Cualquier operación `UNKNOWN`
se bloquea hasta obtener evidencia; nunca se reintenta a ciegas.
