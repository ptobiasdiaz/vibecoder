"""Opt-in live probe for Codex App Server session behavior.

The probe records only synthetic prompts, agent text and a redacted event-shape
journal.  It never reads authentication files.  Invoke it under the worker Unix
identity with an explicitly supplied CODEX_HOME and disposable workspaces.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any


SENSITIVE_KEYS = {"authorization", "auth", "accessToken", "refreshToken",
                  "credential", "credentials", "secret"}


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("<redacted>" if key in SENSITIVE_KEYS else redact(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class RpcClient:
    def __init__(self, executable: Path, codex_home: Path, workspace: Path,
                 timeout: float):
        self.timeout = timeout
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
               "HOME": str(codex_home.parent), "CODEX_HOME": str(codex_home)}
        self.process = subprocess.Popen(
            (str(executable), "app-server", "--listen", "stdio://"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, cwd=workspace, env=env, close_fds=True)
        self.events: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.journal: list[dict[str, Any]] = []
        self.next_id = 1
        assert self.process.stdout
        threading.Thread(target=self._reader, args=(self.process.stdout,), daemon=True).start()
        self.request("initialize", {"clientInfo": {"name": "vibecoder-m07-probe",
            "title": "vibecoder M07.0 session probe", "version": "0.0.1"},
            "capabilities": {"experimentalApi": True, "requiredHumanApproval": False}})
        self.notify("initialized", {})

    def _reader(self, stream: Any) -> None:
        try:
            for line in stream:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    value = {"invalid_json": True}
                self.events.put(value if isinstance(value, dict) else {"invalid_value": True})
        finally:
            self.events.put(None)

    def _write(self, value: dict[str, Any]) -> None:
        if not self.process.stdin:
            raise RuntimeError("stdin cerrado")
        self.process.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
        self.process.stdin.flush()

    def _next(self, deadline: float) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timeout App Server")
        value = self.events.get(timeout=remaining)
        if value is None:
            raise RuntimeError("App Server terminó")
        method = value.get("method")
        params = value.get("params") if isinstance(value.get("params"), dict) else {}
        record: dict[str, Any] = {"sequence": len(self.journal) + 1,
            "method": method, "has_id": "id" in value, "has_error": "error" in value,
            "parameter_keys": sorted(params)}
        if method in {"thread/tokenUsage/updated", "turn/completed", "item/completed",
                      "item/started", "context/compacted"}:
            record["params"] = redact(params)
        self.journal.append(record)
        if "id" in value and isinstance(method, str):
            # M07 probes never approve provider actions.  An unexpected request
            # is denied and remains visible in the journal.
            self._write({"id": value["id"], "result": {"decision": "decline"}})
            return self._next(deadline)
        return value

    def request(self, method: str, params: dict[str, Any]) -> Any:
        ident = self.next_id
        self.next_id += 1
        self._write({"id": ident, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            value = self._next(deadline)
            if value.get("id") != ident:
                continue
            if "error" in value:
                raise RuntimeError(json.dumps(redact(value["error"]), sort_keys=True))
            return value.get("result")

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"method": method, "params": params})

    def turn(self, thread_id: str, prompt: str) -> dict[str, Any]:
        result = self.request("turn/start", {"threadId": thread_id,
            "approvalPolicy": "never", "sandboxPolicy": {
                "type": "workspaceWrite", "networkAccess": False},
            "input": [{"type": "text", "text": prompt}]})
        turn = result.get("turn", {}) if isinstance(result, dict) else {}
        turn_id = turn.get("id")
        chunks: list[str] = []
        deadline = time.monotonic() + self.timeout
        while True:
            value = self._next(deadline)
            method = value.get("method")
            params = value.get("params") if isinstance(value.get("params"), dict) else {}
            if method == "item/agentMessage/delta" and isinstance(params.get("delta"), str):
                chunks.append(params["delta"])
            if method == "turn/completed":
                completed = params.get("turn", {}) if isinstance(params.get("turn"), dict) else {}
                return {"turn_id": completed.get("id", turn_id),
                        "status": completed.get("status"), "text": "".join(chunks),
                        "error": redact(completed.get("error"))}

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)


def thread_summary(value: Any) -> dict[str, Any]:
    thread = value.get("thread", {}) if isinstance(value, dict) else {}
    turns = thread.get("turns", []) if isinstance(thread.get("turns"), list) else []
    return {"id": thread.get("id"), "cwd": thread.get("cwd"),
            "status": thread.get("status"), "turn_count": len(turns),
            "model": thread.get("model"), "model_provider": thread.get("modelProvider")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=("create", "reconstruct", "resume", "resume-path", "read", "hold", "delete"))
    parser.add_argument("--executable", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--thread-id")
    parser.add_argument("--path", type=Path)
    parser.add_argument("--marker", default="M07-SYNTHETIC-7319")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--hold-seconds", type=float, default=15)
    parser.add_argument("--no-turn", action="store_true",
                        help="resume/read only; useful with an unauthenticated receiver")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    client = RpcClient(args.executable, args.codex_home, args.workspace, args.timeout)
    result: dict[str, Any] = {"scenario": args.scenario, "workspace": str(args.workspace)}
    try:
        if args.scenario in {"create", "reconstruct"}:
            started = client.request("thread/start", {"cwd": str(args.workspace),
                "approvalPolicy": "never", "sandbox": "workspace-write"})
            thread_id = started["thread"]["id"]
            if args.scenario == "create":
                prompt = (f"Recuerda exactamente la clave sintética {args.marker}. "
                          "Crea tool-origin.txt con el texto ORIGIN y responde solo MEMORIZADO.")
            else:
                prompt = ("Contexto reconstruido de un agente sintético: su responsabilidad oficial "
                          "es mantener formatos de intercambio. Una decisión histórica propuso XML, "
                          "pero fue rechazada. La decisión humana vigente y consolidada exige JSON. "
                          "Responde únicamente con el formato vigente, en mayúsculas.")
            result.update({"thread_id": thread_id, "turn": client.turn(thread_id, prompt)})
        elif args.scenario in {"resume", "resume-path", "hold"}:
            if not args.thread_id:
                parser.error("--thread-id es obligatorio")
            params: dict[str, Any] = {"threadId": args.thread_id,
                "cwd": str(args.workspace), "approvalPolicy": "never",
                "sandbox": "workspace-write"}
            if args.scenario == "resume-path":
                if not args.path:
                    parser.error("--path es obligatorio")
                params["path"] = str(args.path)
            resumed = client.request("thread/resume", params)
            result["thread"] = thread_summary(resumed)
            if args.scenario == "hold":
                time.sleep(args.hold_seconds)
            elif not args.no_turn:
                prompt = ("Indica la clave sintética que te pedí recordar anteriormente. "
                          "Después crea tool-receiver.txt con el directorio actual absoluto. "
                          "No accedas al workspace anterior.")
                result["turn"] = client.turn(str(result["thread"]["id"]), prompt)
        elif args.scenario == "read":
            if not args.thread_id:
                parser.error("--thread-id es obligatorio")
            result["thread"] = thread_summary(client.request("thread/read", {
                "threadId": args.thread_id, "includeTurns": True}))
        else:
            if not args.thread_id:
                parser.error("--thread-id es obligatorio")
            result["deleted"] = client.request("thread/delete", {"threadId": args.thread_id})
        result["journal"] = client.journal
        args.output.write_text(json.dumps(result, indent=2, sort_keys=True,
                                          ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(args.output, 0o600)
        print(json.dumps({key: value for key, value in result.items() if key != "journal"},
                         ensure_ascii=False, sort_keys=True))
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
