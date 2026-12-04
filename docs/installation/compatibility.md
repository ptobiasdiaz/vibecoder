# Compatibilidad de distribuciones

- **Debian sid amd64 — verificada.** M07.9 validó una instalación real en
  diciembre de 2026 (`forky/sid`, systemd 262, Python 3.14). Unstable no implica
  garantía para snapshots futuros.
- **Debian 13 trixie amd64 — compatible esperada, no validada en M07.9.** El
  paquete requiere Python 3.11+ y systemd.
- **Ubuntu 24.04 LTS — histórico/experimental.** La validación corresponde a
  0.4.0; el paquete 0.0.2 no se declara validado ni soportado allí.
- **Ubuntu 26.04 LTS — futura.** No evaluada ni soportada.

No mezcle repositorios entre distribuciones ni instale dependencias Python con
`pip --break-system-packages`.
