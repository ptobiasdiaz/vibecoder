# Migración SQLite v13 → v14

La migración es aditiva, transaccional y encadenada desde v9. Añade
`workflow_publications.remote_created_at`, `temporal_event_holds` y
`temporal_diagnostics`. No rellena el timestamp remoto con hora local, no
reprocesa aprobaciones y no resuelve UNKNOWN. Las instalaciones antiguas se
enriquecen únicamente al reconciliar el comentario remoto mediante su marker.

Un binario anterior no debe abrir v14. Backup y restore conservan evidencia,
retenciones y diagnóstico; un reloj distinto tras restore no despeja barreras.
