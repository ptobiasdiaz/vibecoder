"""Unified vibecoder CLI. It never opens SQLite directly."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import stat
import sys
import uuid
import time
from pathlib import Path
from typing import Any, Mapping

from . import __version__
from .control_protocol import (
    MAX_MESSAGE_SIZE, PROTOCOL_VERSION, ProtocolError, ProtocolTimeout,
    receive_frame, send_frame,
)
from .daemon import DEFAULT_SOCKET
from .git_local import LocalGitInspector

DEFAULT_ADMIN_TIMEOUT = 15.0
WORKER_ADD_TIMEOUT = 240.0


class DaemonUnavailable(RuntimeError):
    pass


class OperationResultUnconfirmed(RuntimeError):
    def __init__(self, operation: str, request_id: str, reason: BaseException):
        self.operation, self.request_id = operation, request_id
        super().__init__(f"resultado no confirmado para {operation}: {reason}")


class DaemonPermissionDenied(RuntimeError):
    pass


class RemoteError(RuntimeError):
    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None):
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


class ControlClient:
    def __init__(self, socket_path: Path = DEFAULT_SOCKET, *, timeout: float = 15.0,
                 max_message_size: int = MAX_MESSAGE_SIZE):
        self.socket_path = Path(socket_path)
        self.timeout = timeout
        self.max_message_size = max_message_size

    def request(self, operation: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        submitted = False
        try:
            connection.connect(str(self.socket_path))
            submitted = True
            send_frame(connection, {"version": PROTOCOL_VERSION, "request_id": request_id,
                "operation": operation, "arguments": dict(arguments or {})},
                max_size=self.max_message_size)
            response = receive_frame(connection, max_size=self.max_message_size)
        except PermissionError as exc:
            raise DaemonPermissionDenied(
                "acceso denegado al socket; solicite pertenencia a vibecoder-admin "
                "con: sudo usermod -aG vibecoder-admin \"$USER\" y vuelva a iniciar sesión") from exc
        except (socket.timeout, ProtocolTimeout, EOFError, OSError) as exc:
            if submitted and operation == "worker.add":
                raise OperationResultUnconfirmed(operation, request_id, exc) from exc
            raise DaemonUnavailable(f"daemon no disponible en {self.socket_path}: {exc}") from exc
        finally:
            connection.close()
        if not isinstance(response, dict) or response.get("request_id") != request_id:
            raise DaemonUnavailable("respuesta inválida o no correlacionada del daemon")
        if response.get("version") != PROTOCOL_VERSION:
            raise DaemonUnavailable("versión de protocolo incompatible en la respuesta")
        if not response.get("ok"):
            error = response.get("error", {})
            raise RemoteError(str(error.get("code", "REMOTE_ERROR")),
                              str(error.get("message", "error remoto")), error.get("details"))
        result = response.get("result")
        if not isinstance(result, dict):
            raise DaemonUnavailable("resultado inválido del daemon")
        return result


def socket_diagnostic(path: Path) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"path": str(path), "exists": False, "status": "ERROR"}
    mode = stat.S_IMODE(info.st_mode)
    return {"path": str(path), "exists": True,
            "is_socket": stat.S_ISSOCK(info.st_mode), "mode": f"{mode:04o}",
            "uid": info.st_uid, "gid": info.st_gid,
            "status": "OK" if stat.S_ISSOCK(info.st_mode) and mode == 0o660 else "ERROR"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vibecoder", description="control local de vibecoder")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--socket", type=Path,
                        default=Path(os.environ.get("VIBECODER_SOCKET", DEFAULT_SOCKET)))
    parser.add_argument("--timeout", type=float)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("status", "muestra el estado operativo"),
                            ("doctor", "diagnostica daemon y persistencia")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", dest="as_json")
    clock=commands.add_parser("clock",help="consulta el diagnóstico temporal")
    clock.add_argument("clock_args",nargs="+");clock.add_argument("--json",action="store_true",dest="as_json")
    commands.add_parser("pause", help="activa la pausa administrativa global")
    commands.add_parser("resume", help="levanta únicamente la pausa administrativa global")
    github = commands.add_parser("github", help="gestiona la identidad GitHub global")
    github_commands = github.add_subparsers(dest="github_command", required=True)
    github_commands.add_parser("login", help="valida y almacena un Fine-grained PAT")
    github_status = github_commands.add_parser("status", help="muestra identidad y conectividad")
    github_status.add_argument("--json", action="store_true", dest="as_json")
    project = commands.add_parser("project", help="registra y administra proyectos")
    project.add_argument("project_args", nargs="+")
    project.add_argument("--ignore-dirty", action="store_true")
    project.add_argument("--branch")
    project.add_argument("--long", action="store_true", dest="long_output")
    project.add_argument("--json", action="store_true", dest="as_json")
    plugin = commands.add_parser("plugin", help="consulta plugins confiables")
    plugin.add_argument("plugin_args", nargs="+")
    plugin.add_argument("--json", action="store_true", dest="as_json")
    worker = commands.add_parser("worker", help="administra workers")
    worker.add_argument("worker_args", nargs="+")
    worker.add_argument("--name")
    worker.add_argument("--approval-policy", choices=("autonomous", "manual"))
    worker.add_argument("--long", action="store_true", dest="long_output")
    worker.add_argument("--json", action="store_true", dest="as_json")
    approval = commands.add_parser("approval", help="gestiona aprobaciones de ejecución")
    approval.add_argument("approval_args", nargs="+")
    approval.add_argument("--json", action="store_true", dest="as_json")
    approval.add_argument("--pending", action="store_true")
    approval.add_argument("--worker")
    workflow = commands.add_parser("workflow", help="consulta y sondea el workflow Issues a PR")
    workflow.add_argument("workflow_args", nargs="+"); workflow.add_argument("--json", action="store_true", dest="as_json")
    jobs = commands.add_parser("job", help="consulta el scheduler persistente")
    jobs.add_argument("job_args", nargs="+"); jobs.add_argument("--json", action="store_true", dest="as_json")
    maintenance = commands.add_parser("maintenance", help="diagnóstico y reconciliación conservadora")
    maintenance.add_argument("maintenance_args", nargs="+"); maintenance.add_argument("--json", action="store_true", dest="as_json")
    backup = commands.add_parser("backup", help="crea, verifica y restaura backups locales")
    backup.add_argument("backup_args", nargs="+"); backup.add_argument("--json", action="store_true", dest="as_json")
    plan = commands.add_parser("plan", help="recupera operaciones de planificación")
    plan.add_argument("plan_args", nargs="+"); plan.add_argument("--json", action="store_true", dest="as_json")
    task = commands.add_parser("task", help="recupera tareas fallidas")
    task.add_argument("task_args", nargs="+"); task.add_argument("--json", action="store_true", dest="as_json")
    task.add_argument("--resolution", choices=("retry","fail","cancel")); task.add_argument("--reason")
    task.add_argument("--request-key"); task.add_argument("--yes", action="store_true")
    session = commands.add_parser("session", help="inspecciona y reconcilia sesiones inciertas")
    session.add_argument("session_args", nargs="+"); session.add_argument("--reason"); session.add_argument("--request-key"); session.add_argument("--yes",action="store_true"); session.add_argument("--json", action="store_true", dest="as_json")
    recovery = commands.add_parser("recovery", help="consulta auditoría de recuperación")
    recovery.add_argument("recovery_args", nargs="+"); recovery.add_argument("--task"); recovery.add_argument("--json", action="store_true", dest="as_json")
    attempt = commands.add_parser("attempt", help="consulta intentos inmutables")
    attempt.add_argument("attempt_args", nargs="+"); attempt.add_argument("--kind", choices=("PLAN","TASK")); attempt.add_argument("--operation-id"); attempt.add_argument("--json", action="store_true", dest="as_json")
    for name,label in (("incident","incidencias"),("notification","notificaciones")):
        command=commands.add_parser(name,help=f"consulta {label} operativas")
        setattr(command,"_vibecoder_resource",name);command.add_argument(f"{name}_args",nargs="+");command.add_argument("--state");command.add_argument("--json",action="store_true",dest="as_json")
    agent = commands.add_parser("agent", help="consulta agentes e historial local")
    agent.add_argument("agent_args", nargs="+"); agent.add_argument("--status", choices=("ACTIVE","ARCHIVED"))
    agent.add_argument("--revision", type=int); agent.add_argument("--issue", type=int)
    agent.add_argument("--task"); agent.add_argument("--attempt"); agent.add_argument("--conversation"); agent.add_argument("--turn")
    agent.add_argument("--limit", type=int, default=10); agent.add_argument("--before")
    agent.add_argument("--all", action="store_true", dest="all_history"); agent.add_argument("--verbose", action="store_true")
    agent.add_argument("--format", choices=("terminal","markdown"), default="terminal")
    agent.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _print_status(result: Mapping[str, Any]) -> None:
    print(f"Estado: {result['operational_state']}")
    print(f"GitHub: {result['connectivity']}")
    print(f"Capacidad de ejecución: {result['execution_capacity']}")
    print(f"Pausa administrativa: {'sí' if result['administratively_paused'] else 'no'}")
    print(f"Barrera de recuperación: {'sí' if result['recovery_barrier'] else 'no'}")
    print(f"Proyectos: {result['project_count']}")
    print(f"Workers operativos: {result['ready_worker_count']}")
    print("Daemon: disponible")


def _print_doctor(result: Mapping[str, Any]) -> None:
    for check in result["checks"]:
        detail = f" — {check['detail']}" if check.get("detail") else ""
        print(f"{check['status']}: {check['name']}{detail}")
    sock = result["socket"]
    print(f"{sock['status']}: socket — {sock['path']} mode={sock.get('mode', 'n/a')}")


def _print_github_status(result: Mapping[str, Any]) -> None:
    if not result["configured"]:
        print("GitHub: no configurado")
        return
    print(f"GitHub: {result['login']} (ID {result['github_user_id']})")
    print(f"Conectividad: {result['connectivity']}")
    print(f"Configurado: {result['configured_at']}")
    print(f"Última comprobación: {result['checked_at']}")
    diagnostic = result.get("diagnostic") or {}
    if diagnostic.get("message"):
        print(f"Diagnóstico: {diagnostic['message']}")


def _read_pat() -> str:
    if not sys.stdin.isatty():
        raise RuntimeError("github login requiere un terminal interactivo; el PAT no se acepta por argumentos")
    print("Se requiere un Fine-grained Personal Access Token con acceso a los repositorios elegidos.")
    print("Permisos previstos: Metadata (read), Contents, Issues y Pull requests (read/write).")
    print("La comprobación de identidad no demuestra permisos de escritura.")
    return getpass.getpass("Fine-grained PAT: ")


def _project_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    values = args.project_args
    if values[0] == "add":
        if len(values) > 2:
            raise RuntimeError("uso: vibecoder project add [ruta]")
        path = Path(values[1]) if len(values) == 2 else Path.cwd()
        observation = LocalGitInspector().inspect(path).to_payload()
        if args.ignore_dirty:
            print("WARNING: se ignorarán cambios y commits locales; el workspace partirá del SHA publicado.", file=sys.stderr)
        return "project.add", {"observation": observation, "branch": args.branch,
                               "ignore_dirty": args.ignore_dirty}
    if values == ["list"]:
        return "project.list", {}
    if len(values) == 2 and values[0] == "status":
        return "project.status", {"project": values[1]}
    if len(values) < 2:
        raise RuntimeError("indique una acción: status, authorize, deauthorize o users")
    project, action = values[0], values[1]
    if action in {"status", "users"} and len(values) == 2:
        return f"project.{action}", {"project": project}
    if action in {"authorize", "deauthorize"} and len(values) == 3:
        return f"project.{action}", {"project": project, "login": values[2]}
    raise RuntimeError("acción o argumentos de proyecto no válidos")


def _print_project(args: argparse.Namespace, result: Mapping[str, Any]) -> None:
    values = args.project_args
    if values[0] == "list":
        projects = result["projects"]
        if not projects:
            print("No hay proyectos registrados")
        for item in projects:
            if args.long_output:
                print(f"{item['canonical_name']}  {item['id']}  {item['base_branch']}@{item['remote_sha']}")
            else:
                print(f"{item['name']}  {item['canonical_name']}")
    elif len(values) >= 2 and values[1] == "users":
        for user in result["users"]:
            print(f"{user['login']} (ID {user['github_user_id']})")
    elif values[0] == "add" or (len(values) >= 2 and values[1] == "status"):
        print(f"Proyecto: {result['canonical_name']}")
        print(f"Rama base: {result['base_branch']}")
        print(f"SHA remoto: {result['remote_sha']}")
        if "changed" in result: print("Registrado" if result["changed"] else "Ya estaba registrado")
    else:
        print("Autorización actualizada" if result["changed"] else "Sin cambios")


def _plugin_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if args.plugin_args == ["list"]: return "plugin.list", {}
    if len(args.plugin_args) == 2 and args.plugin_args[0] == "show": return "plugin.show", {"plugin": args.plugin_args[1]}
    raise RuntimeError("uso: vibecoder plugin list | plugin show PLUGIN")


def _worker_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    values = args.worker_args
    if values == ["list"]: return "worker.list", {}
    if len(values) == 2 and values[0] == "add": return "worker.add", {"plugin": values[1], "name": args.name, "approval_policy": args.approval_policy}
    if len(values) == 2 and values[0] == "set":
        if args.approval_policy is None: raise RuntimeError("worker set requiere --approval-policy")
        return "worker.set-policy", {"worker": values[1], "approval_policy": args.approval_policy}
    if len(values) == 2 and values[0] == "status":
        return "worker.status", {"worker": values[1]}
    if len(values) == 2 and values[0] == "remove":
        return "worker.remove", {"worker": values[1]}
    if len(values) == 2 and values[1] in {"status", "enable", "disable", "login", "logout", "verify"}:
        return f"worker.{values[1]}", {"worker": values[0]}
    raise RuntimeError("acción o argumentos de worker no válidos")


def _print_plugin(args: argparse.Namespace, result: Mapping[str, Any]) -> None:
    items = result["plugins"] if args.plugin_args == ["list"] else [result]
    for item in items:
        state = "disponible" if item["available"] and item["compatible"] else "no disponible"
        print(f"{item['id']} {item['version']} ({item['provider']}) — {state}")
        if item.get("diagnostic"): print(f"  {item['diagnostic']}")


def _print_worker(args: argparse.Namespace, result: Mapping[str, Any]) -> None:
    if "worker" in result:
        display = result.get("display")
        if display: print(str(display), end="" if str(display).endswith("\n") else "\n")
        print(f"Autenticación: {result.get('outcome', 'UNKNOWN')}")
        result = result["worker"]
    items = result["workers"] if args.worker_args == ["list"] else [result]
    if not items: print("No hay workers configurados")
    for item in items:
        registration = item.get("registration_operation")
        if registration and registration.get("status") in {"PENDING", "UNKNOWN", "FAILED"}:
            print(f"Alta de worker {item['name']}: {registration['status']}")
            print(f"  Operación: {registration['id']}")
            print(f"  Fase: {registration['phase']}")
            if registration.get("error_category"):
                print(f"  Diagnóstico: {registration['error_category']}")
            if registration["status"] in {"PENDING", "UNKNOWN"}:
                print("  El daemon puede continuar la operación; repita el mismo comando para consultar el resultado.")
            continue
        if args.long_output or args.worker_args != ["list"]:
            print(f"{item['name']}  {item['id']}  {item['plugin_id']}@{item['plugin_version']}  {item['status']}")
            print(f"  Estado administrativo: {item.get('administrative_state', 'ACTIVE')}")
            print(f"  Política de aprobación: {item.get('approval_policy', 'manual')}")
            if item.get("retirement_state"):
                print(f"  Retirada: {item['retirement_state']} — fase {item.get('retirement_phase')}")
                if item.get("retirement_blockers"): print("  Impedimentos: " + json.dumps(item["retirement_blockers"],ensure_ascii=False,sort_keys=True))
                if item.get("retirement_error"): print(f"  Error de retirada: {item['retirement_error']}")
            if item.get("last_error"): print(f"  Diagnóstico: {item['last_error']}")
        else: print(f"{item['name']}  {item['status']}")


def _approval_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    values = args.approval_args
    if values == ["list"]:
        return "approval.list", {"pending": args.pending, "worker": args.worker}
    if len(values) == 2 and values[0] in {"show", "approve", "deny"}:
        return f"approval.{values[0]}", {"approval": values[1]}
    raise RuntimeError("uso: vibecoder approval list|show ID|approve ID|deny ID")


def _print_approval(args: argparse.Namespace, result: Mapping[str, Any]) -> None:
    items = result["approvals"] if args.approval_args == ["list"] else [result]
    if not items: print("No hay solicitudes de aprobación")
    for item in items:
        print(f"{item['id']}  {item['status']}  {item['kind']}  worker={item['worker_id']}")
        print(f"  {item['summary']}")
        if args.approval_args != ["list"]:
            print("  Detalles: " + json.dumps(item["details"], ensure_ascii=False, sort_keys=True))
            print("  Decisiones: " + ", ".join(item["allowed_decisions"]))

def _generic_request(command: str, values: list[str], args: argparse.Namespace | None = None) -> tuple[str, dict[str, Any]]:
    if command == "clock" and values == ["status"]:return "clock.status",{}
    if command == "workflow" and values == ["status"]: return "workflow.status", {}
    if command == "workflow" and len(values)==2 and values[0]=="poll": return "workflow.poll", {"project":values[1]}
    if command == "job" and values == ["list"]: return "job.list", {}
    if command == "maintenance" and values in (["status"],["check"],["reconcile"]): return f"maintenance.{values[0]}", {}
    if command == "maintenance" and len(values)==2 and values[0]=="clear-barrier": return "maintenance.clear-barrier", {"barrier":values[1]}
    if command == "maintenance" and len(values)==2 and values[0]=="reconcile-no-effect": return "maintenance.reconcile-no-effect", {"execution":values[1]}
    if command == "backup" and values in (["create"],["list"]): return f"backup.{values[0]}", {}
    if command == "backup" and len(values)==2 and values[0] in {"verify","restore"}: return f"backup.{values[0]}", {"backup":values[1]}
    if command == "plan" and len(values)==3 and values[0]=="retry":
        try: issue=int(values[2])
        except ValueError as exc: raise RuntimeError("ISSUE debe ser un número") from exc
        return "plan.retry", {"project":values[1],"issue":issue}
    if command == "task" and len(values)==2 and values[0] in {"retry","inspect","reconcile"}: return f"task.{values[0]}", {"task":values[1]}
    if command == "task" and len(values)==2 and values[0]=="resolve":
        if args is None or not args.resolution or not args.reason: raise RuntimeError("task resolve requiere --resolution y --reason")
        return "task.resolve", {"task":values[1],"resolution":args.resolution,"reason":args.reason,
            "request_key":args.request_key or str(uuid.uuid4())}
    if command == "session" and len(values)==2 and values[0] in {"inspect","reconcile","resolve"}:
        result={"session":values[1]}
        if values[0] in {"reconcile","resolve"}:result["request_key"]=(args.request_key if args else None) or str(uuid.uuid4())
        if values[0]=="resolve":
            if args is None or not args.reason:raise RuntimeError("session resolve requiere --reason")
            result["reason"]=args.reason
        return f"session.{values[0]}",result
    if command == "recovery" and values==["list"]: return "recovery.list",{"task":args.task if args else None}
    if command == "recovery" and len(values)==2 and values[0]=="show": return "recovery.show",{"resolution":values[1]}
    if command == "attempt" and values==["list"]: return "attempt.list", {}
    if command in {"incident","notification"} and values==["list"]:return f"{command}.list",{"state":args.state if args else None}
    if command in {"incident","notification"} and len(values)==2 and values[0]=="show":return f"{command}.show",{command:values[1]}
    raise RuntimeError(f"acción de {command} no válida")

def _agent_request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    values=args.agent_args
    if len(values)==2 and values[0]=="list":
        return "agent.list",{"project":values[1],"status":args.status}
    if len(values)==3 and values[0]=="show":
        return "agent.show",{"project":values[1],"agent":values[2],"revision":args.revision}
    if len(values)==3 and values[0]=="history":
        if not 1<=args.limit<=100: raise RuntimeError("--limit debe estar entre 1 y 100")
        return "agent.history",{"project":values[1],"agent":values[2],"issue":args.issue,
            "task":args.task,"attempt":args.attempt,"conversation":args.conversation,
            "turn":args.turn,"limit":args.limit,"before":args.before,"max_cursor":None}
    raise RuntimeError("uso: vibecoder agent list PROYECTO | show PROYECTO AGENTE | history PROYECTO AGENTE")

def _markdown_history(result: Mapping[str, Any]) -> str:
    agent=result["agent"]; lines=["# Historial de "+agent["identifier"],"",
        "- Proyecto: "+agent["project_id"],"- UUID: "+agent["id"],"- Cursor: "+str(result["max_cursor"]),""]
    for turn in result["turns"]:
        lines += ["## Turno "+turn["id"],"","- Inicio: "+turn["started_at"],
            "- Resultado: "+str(turn.get("outcome") or "desconocido"),
            "- Captura: "+turn["capture_status"],""]
        for event in turn["events"]:
            content=json.dumps(event["payload"],ensure_ascii=False,indent=2)
            runs=[len(x) for x in re.findall(r"~+",content)]
            fence="~"*max(4,(max(runs) if runs else 0)+1)
            lines += ["### "+event["event_type"],"",fence+"json",content,fence,""]
            if event["redacted"]: lines += ["> Contenido redactado antes de persistir.",""]
            if event["content_status"]!="COMPLETE": lines += ["> Contenido "+event["content_status"].lower()+".",""]
    return "\n".join(lines)

def _print_agent(args: argparse.Namespace, result: Mapping[str, Any]) -> None:
    action=args.agent_args[0]
    if action=="list":
        if not result["agents"]: print("No hay agentes")
        for item in result["agents"]: print(f"{item['identifier']}  {item['name']}  {item['kind']}  {item['status']}  rev={item['current_revision']}")
    elif action=="show":
        print(f"Agente: {result['identifier']} ({result['kind']})")
        print(f"UUID: {result['id']}"); print(f"Estado: {result['status']}"); print(f"Revisión: {result['revision']}")
        print(f"Rol: {result['role']}"); print("Responsabilidades:")
        for value in result["responsibilities"]: print("  - "+value)
        print("Exclusiones:")
        for value in result["exclusions"]: print("  - "+value)
    elif args.format=="markdown": print(_markdown_history(result))
    else:
        if not result["turns"]: print("No existe historial registrado")
        for turn in result["turns"]:
            print(f"{turn['started_at']}  {turn['id']}  {turn.get('outcome') or 'EN_CURSO'}  captura={turn['capture_status']}")
            for event in turn["events"]:
                if args.verbose or event["event_type"] in {"PROMPT","RESPONSE","ERROR","TURN_FINISHED"}:
                    print(f"  {event['turn_sequence']:04d} {event['event_type']}: {json.dumps(event['payload'],ensure_ascii=False)}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    client = ControlClient(args.socket, timeout=(DEFAULT_ADMIN_TIMEOUT if args.timeout is None else args.timeout))
    try:
        operation = args.command
        arguments = None
        if args.command == "github":
            operation = f"github.{args.github_command}"
            if args.github_command == "login":
                arguments = {"token": _read_pat()}
        elif args.command == "approval":
            operation, arguments = _approval_request(args)
            if args.approval_args[0] in {"approve", "deny"}:
                if not sys.stdin.isatty(): raise RuntimeError("la decisión requiere un terminal interactivo")
                preview = client.request("approval.show", {"approval": args.approval_args[1]})
                _print_approval(argparse.Namespace(approval_args=["show", args.approval_args[1]]), preview)
                expected = "APROBAR" if args.approval_args[0] == "approve" else "DENEGAR"
                if input(f"Escriba {expected} para confirmar: ").strip() != expected:
                    raise RuntimeError("decisión cancelada")
        elif args.command == "project":
            operation, arguments = _project_request(args)
        elif args.command == "plugin":
            operation, arguments = _plugin_request(args)
        elif args.command == "worker":
            operation, arguments = _worker_request(args)
            if operation == "worker.add" and args.timeout is None:
                client.timeout = WORKER_ADD_TIMEOUT
        elif args.command == "agent":
            operation, arguments = _agent_request(args)
        elif args.command in {"workflow","job","maintenance","backup","plan","task","attempt","session","recovery","incident","notification","clock"}:
            operation, arguments = _generic_request(args.command, getattr(args, f"{args.command}_args"), args)
            if args.command == "attempt": arguments={"kind":args.kind,"operation_id":args.operation_id}
            if operation == "task.resolve" and not args.yes:
                if not sys.stdin.isatty(): raise RuntimeError("task resolve requiere --yes en modo no interactivo")
                preview=client.request("task.inspect",{"task":arguments["task"]})
                print(json.dumps(preview,ensure_ascii=False,indent=2,sort_keys=True))
                scope="CANCELAR PLAN" if arguments["resolution"]=="cancel" else arguments["resolution"].upper()
                if input(f"Escriba {scope} para confirmar: ").strip()!=scope: raise RuntimeError("resolución cancelada")
            if operation == "session.resolve" and not args.yes:
                if not sys.stdin.isatty():raise RuntimeError("session resolve requiere --yes en modo no interactivo")
                preview=client.request("session.inspect",{"session":arguments["session"]})
                print(json.dumps(preview,ensure_ascii=False,indent=2,sort_keys=True))
                if input("Escriba INVALIDAR SESION para confirmar: ").strip()!="INVALIDAR SESION":raise RuntimeError("resolución cancelada")
            if operation in {"backup.create", "backup.restore"}:
                client.timeout = max(client.timeout, 1810.0)
        try:
            result = client.request(operation, arguments)
        except OperationResultUnconfirmed:
            if operation != "worker.add":
                raise
            name = arguments.get("name") if arguments else None
            if name is None:
                result = {"name": "(automático)", "status": "UNKNOWN", "changed": False,
                          "registration_operation": {"id": "no disponible", "status": "UNKNOWN",
                              "phase": "RESULT_UNCONFIRMED", "error_category": "COMMUNICATION_LOST"}}
            else:
                status_client = ControlClient(args.socket, timeout=DEFAULT_ADMIN_TIMEOUT)
                try:
                    result = status_client.request("worker.registration-status", {
                        "plugin": arguments["plugin"], "name": name,
                        "approval_policy": arguments.get("approval_policy")})
                except (OperationResultUnconfirmed, DaemonUnavailable, RemoteError):
                    result = {"name": name, "plugin_id": arguments["plugin"], "status": "UNKNOWN",
                              "changed": False, "registration_operation": {
                                  "id": "no disponible", "status": "UNKNOWN",
                                  "phase": "RESULT_UNCONFIRMED", "error_category": "COMMUNICATION_LOST"}}
        if args.command=="agent" and args.agent_args[0]=="history" and args.all_history:
            turns=list(result["turns"]); conversations={x["id"]:x for x in result["conversations"]}; snapshot=result["max_cursor"]
            while result.get("has_more"):
                arguments=dict(arguments); arguments["before"]=result["next_before"]; arguments["max_cursor"]=snapshot
                result=client.request(operation,arguments); turns=list(result["turns"])+turns
                conversations.update({x["id"]:x for x in result["conversations"]})
            result={**result,"turns":turns,"conversations":list(conversations.values()),
                "has_more":False,"next_before":None,"max_cursor":snapshot}
        if operation == "worker.login" and result.get("status") == "RUNNING":
            operation_id = str(result["operation_id"]); worker_name = args.worker_args[0]
            shown = ""
            while result.get("status") == "RUNNING":
                time.sleep(0.2)
                result = client.request("worker.login-status", {"worker": worker_name, "operation_id": operation_id})
                display = str(result.get("display", ""))
                if display and display != shown and not getattr(args, "as_json", False):
                    print(display, end="" if display.endswith("\n") else "\n"); shown = display
        if args.command == "doctor":
            result = dict(result)
            result["socket"] = socket_diagnostic(args.socket)
        if getattr(args, "as_json", False):
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        elif args.command == "status":
            _print_status(result)
        elif args.command == "doctor":
            _print_doctor(result)
        elif args.command == "github":
            _print_github_status(result)
        elif args.command == "project":
            _print_project(args, result)
        elif args.command == "plugin":
            _print_plugin(args, result)
        elif args.command == "worker":
            _print_worker(args, result)
        elif args.command == "approval":
            _print_approval(args, result)
        elif args.command == "agent":
            _print_agent(args, result)
        elif args.command in {"workflow","job","maintenance","backup","plan","task","attempt","session","recovery","incident","notification","clock"}:
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        elif args.command == "pause":
            print("Pausa administrativa activa" if result["changed"] else "La pausa ya estaba activa")
        else:
            print("Pausa administrativa desactivada" if result["changed"] else "No había una pausa activa")
        if isinstance(result, Mapping) and result.get("status") == "FAILED" and operation == "worker.add":
            return 5
        if isinstance(result, Mapping) and (result.get("status") in {"PENDING", "UNKNOWN", "REJECTED"} or result.get("result") == "UNCHANGED_UNKNOWN"):
            return 6
        return 0
    except DaemonPermissionDenied as exc:
        print(f"autorización: {exc}", file=sys.stderr)
        return 4
    except DaemonUnavailable as exc:
        print(f"conexión: daemon no disponible: {exc}", file=sys.stderr)
        return 3
    except RuntimeError as exc:
        if not isinstance(exc, (RemoteError, ProtocolError, DaemonUnavailable, DaemonPermissionDenied)):
            print(f"entrada: {exc}", file=sys.stderr)
            return 2
        details = exc.details if isinstance(exc, RemoteError) else {}
        print(f"operación: {exc}", file=sys.stderr)
        if details.get("method") and details.get("endpoint"):
            print(f"Endpoint GitHub: {details['method']} {details['endpoint']}", file=sys.stderr)
        if details.get("accepted_permissions"):
            print("Permisos aceptados por el endpoint: " + ", ".join(details["accepted_permissions"]), file=sys.stderr)
        if details.get("status_code") in {403, 404}:
            print("Compruebe permisos y que el repositorio esté incluido en el alcance del Fine-grained PAT.", file=sys.stderr)
        return 5


if __name__ == "__main__":
    raise SystemExit(main())
