# M07.0 Codex session experiments

These tools are research artifacts, not production code. They are never
imported by `vibecoderd` and live inference is opt-in.

- `app_server_probe.py` creates only synthetic threads and writes a redacted
  event-shape journal. Run it under a dedicated worker UID with an explicit
  executable, `CODEX_HOME`, disposable workspace and private output path.
- `session_bundle.py` demonstrates atomic preservation of one rollout JSONL.
  It deliberately excludes authentication, configuration, SQLite projections,
  caches and every other `CODEX_HOME` file. Codex 0.167.0 treats path/history
  resume as experimental, so a successful bundle is not a supported migration
  contract.

Never point the probe at a personal `~/.codex`, copy `auth.json`, or publish a
bundle: rollout history can contain prompts, tool output and source code.
