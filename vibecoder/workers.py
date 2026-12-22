"""Neutral plugin workers, sessions and conservative provider executions."""
from __future__ import annotations

import json
import hashlib
import os
import pwd
import re
import stat
import uuid
import concurrent.futures
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Protocol

from .domain import (ExecutionOutcome, ExecutionState,
                     PluginCapability, ProviderExecution, ProviderSession,
                     ProviderSessionStatus, Worker, WorkerStatus)
from .errors import (ConflictError, InvalidTransition, NotFoundError,
                     OperationError, ValidationError,
                     WorkerUnavailableError)
from .execution_handoffs import ExecutionHandoffStore
from .github_identity import utc_now
from .history import HistoryService
from .hybrid_sessions import (AgentLeaseService, ContextReconstructor,
                              ContinuityService, InstructionResolver,
                              NativeSessionService)
from .agent_service import AgentService
from .plugin_registry import PluginRegistry, RegisteredPlugin
from .resolution import ResourceResolver
from .selection import WorkerSelection, select_worker
from .sqlite import SQLiteRepository
from .worker_runtime import (DirectProcessLauncher, RuntimeLaunchSpec,
                             WorkerProcessLauncher, runtime_request)

_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
APPROVAL_POLICIES = frozenset({"autonomous", "manual"})
_TRANSITIONS = {
    WorkerStatus.INSTALLING: {WorkerStatus.AUTHENTICATION_REQUIRED, WorkerStatus.VERIFYING, WorkerStatus.ERROR, WorkerStatus.DRAINING},
    WorkerStatus.AUTHENTICATION_REQUIRED: {WorkerStatus.VERIFYING, WorkerStatus.DISABLED, WorkerStatus.ERROR, WorkerStatus.DRAINING},
    WorkerStatus.VERIFYING: {WorkerStatus.READY, WorkerStatus.UNAVAILABLE, WorkerStatus.AUTHENTICATION_REQUIRED, WorkerStatus.ERROR, WorkerStatus.DRAINING},
    WorkerStatus.READY: {WorkerStatus.UNAVAILABLE, WorkerStatus.DISABLED, WorkerStatus.ERROR, WorkerStatus.VERIFYING, WorkerStatus.DRAINING},
    WorkerStatus.UNAVAILABLE: {WorkerStatus.VERIFYING, WorkerStatus.DISABLED, WorkerStatus.ERROR, WorkerStatus.DRAINING},
    WorkerStatus.DISABLED: {WorkerStatus.VERIFYING, WorkerStatus.DRAINING},
    WorkerStatus.ERROR: {WorkerStatus.VERIFYING, WorkerStatus.DISABLED, WorkerStatus.DRAINING},
    WorkerStatus.DRAINING: {WorkerStatus.RETIRED},
    WorkerStatus.RETIRED: set(),
}


def _safe_storage_root(info: os.stat_result, worker_uid: int, daemon_gid: int) -> bool:
    mode = stat.S_IMODE(info.st_mode)
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and
            info.st_uid == worker_uid and
            (mode == 0o700 or (mode == 0o710 and info.st_gid == daemon_gid)))


@dataclass(frozen=True)
class ProvisionedIdentity:
    unix_user: str
    storage_path: Path
    isolation_kind: str
    security_boundary: bool


class WorkerIdentityProvisioner(Protocol):
    def prepare(self, worker_id: str, storage_root: Path, admin_gid: int | None) -> ProvisionedIdentity: ...
    def retire(self, worker_id: str, unix_user: str, storage_path: Path) -> Mapping[str, Any]: ...


class PluginExecutableManager(Protocol):
    def detect(self, explicit: Path | None = None): ...
    def install(self): ...


class PreprovisionedUnixIdentity:
    """Validate a package-provisioned per-worker Unix account and private path."""
    def prepare(self, worker_id: str, storage_root: Path, admin_gid: int | None) -> ProvisionedIdentity:
        user = f"vibecoder-w-{worker_id.replace('-', '')[:12]}"
        path = storage_root / worker_id
        try: account = pwd.getpwnam(user)
        except KeyError as exc:
            raise OperationError(f"identidad Unix {user} no preparada; M06.9 instalará el aprovisionador",
                details={"category": "IDENTITY_NOT_PROVISIONED", "unix_user": user,
                         "storage_path": str(path), "worker_id": worker_id}) from exc
        if account.pw_uid in {0, os.geteuid()} or (admin_gid is not None and account.pw_gid == admin_gid):
            raise OperationError("identidad de worker no aislada del daemon o administración")
        try: info = path.lstat()
        except FileNotFoundError as exc: raise OperationError("storage privado del worker no preparado") from exc
        if not _safe_storage_root(info, account.pw_uid, os.getegid()):
            raise OperationError("propietario o permisos inseguros en storage del worker")
        temporary = path / "tmp"
        try: temp_info = temporary.lstat()
        except FileNotFoundError as exc: raise OperationError("directorio temporal privado del worker no preparado") from exc
        if stat.S_ISLNK(temp_info.st_mode) or not stat.S_ISDIR(temp_info.st_mode) or temp_info.st_uid != account.pw_uid or stat.S_IMODE(temp_info.st_mode) & 0o077:
            raise OperationError("directorio temporal del worker inseguro")
        return ProvisionedIdentity(user, path, "UNIX_USER_SYSTEMD", True)

    def retire(self, worker_id: str, unix_user: str, storage_path: Path) -> Mapping[str, Any]:
        raise OperationError("el daemon no dispone del helper privilegiado para retirar el worker",
                             details={"category":"RETIREMENT_HELPER_UNAVAILABLE"})

class PrivilegedUnixIdentityProvisioner:
    """Ask the fixed-policy root launcher to create exactly one worker UID."""
    def __init__(self, client: Any): self.client=client
    def prepare(self, worker_id: str, storage_root: Path, admin_gid: int | None) -> ProvisionedIdentity:
        value=self.client.provision(worker_id);path=Path(str(value["storage_path"]));expected=storage_root/worker_id
        if path!=expected:raise OperationError("launcher devolvió storage inesperado")
        return ProvisionedIdentity(str(value["unix_user"]),path,"UNIX_USER_SYSTEMD",True)
    def retire(self, worker_id: str, unix_user: str, storage_path: Path) -> Mapping[str, Any]:
        return self.client.deprovision(worker_id, unix_user, storage_path)


class WorkerService:
    def __init__(self, repository: SQLiteRepository, plugins: PluginRegistry,
                 storage_root: Path, launcher: WorkerProcessLauncher,
                 provisioner: WorkerIdentityProvisioner | None = None,
                 admin_gid: int | None = None,
                 executable_managers: Mapping[str, PluginExecutableManager] | None = None):
        self.repository, self.plugins = repository, plugins
        self.storage_root, self.launcher = storage_root.absolute(), launcher
        self.provisioner = provisioner or PreprovisionedUnixIdentity()
        self.admin_gid = admin_gid
        self.executable_managers = dict(executable_managers or {})
        self._authentication_jobs: dict[str, concurrent.futures.Future[dict[str, Any]]] = {}
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="worker-auth")
        self._recover_runtime_handoffs()
        self._recover_interrupted()
        self.progress_retirements()

    def close(self) -> None:
        """Stop accepting authentication jobs; systemd owns cleanup of active units."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def inspect_processes(self, worker_id: str) -> Mapping[str, Any]:
        """Ask the privileged boundary for a redacted worker process census."""
        worker=self.repository.query_one("SELECT id,unix_user FROM workers WHERE id=?",(worker_id,))
        if not worker:raise NotFoundError("worker no encontrado")
        inspector=getattr(self.launcher,"inspect_worker_processes",None)
        if inspector is None:raise OperationError("inspección privilegiada no disponible",details={"category":"PROCESS_INSPECTION_UNAVAILABLE"})
        return inspector(str(worker["id"]),str(worker["unix_user"]))

    def reserve_task_capacity(self, job_id: str, task_id: str) -> dict[str, Any]:
        """Atomically reserve one neutral worker slot before an effective attempt."""
        now=utc_now()
        with self.repository.transaction():
            existing=self.repository.query_one("SELECT * FROM worker_capacity_reservations WHERE job_id=? AND status='RESERVED'",(job_id,))
            if existing:return existing
            task=self.repository.query_one("""SELECT t.id,t.agent_id,i.project_id FROM tasks t
                JOIN issue_workflows i ON i.id=t.issue_id WHERE t.id=? AND t.status='PENDING'""",(task_id,))
            if not task:return {"waiting_category":"NOT_ELIGIBLE","reason":"la tarea ya no está pendiente"}
            if self.repository.query_one("SELECT 1 FROM agent_execution_leases WHERE agent_id=? AND status IN ('RESERVED','ACTIVE','UNKNOWN')",(task["agent_id"],)) or self.repository.query_one("SELECT 1 FROM worker_capacity_reservations WHERE agent_id=? AND status='RESERVED'",(task["agent_id"],)):
                return {"waiting_category":"AGENT_EXCLUSION","reason":"el agente tiene otra operación reservada o activa"}
            worker=self.repository.query_one("""SELECT w.id,w.name,w.active_executions,w.concurrency_limit,
                (SELECT count(*) FROM worker_capacity_reservations r WHERE r.worker_id=w.id AND r.status='RESERVED') reserved
                FROM workers w WHERE w.status='READY'
                AND w.active_executions+(SELECT count(*) FROM worker_capacity_reservations r WHERE r.worker_id=w.id AND r.status='RESERVED')<w.concurrency_limit
                ORDER BY CAST(w.active_executions+(SELECT count(*) FROM worker_capacity_reservations r WHERE r.worker_id=w.id AND r.status='RESERVED') AS REAL)/w.concurrency_limit,
                    w.name COLLATE NOCASE,w.id LIMIT 1""")
            if not worker:return {"waiting_category":"WORKER_CAPACITY","reason":"no existe worker compatible y reservable"}
            rid,token=str(uuid.uuid4()),str(uuid.uuid4())
            self.repository.execute("INSERT INTO worker_capacity_reservations VALUES(?,?,?,?,?,?,'RESERVED',?,?,?,NULL,NULL,NULL)",
                (rid,job_id,task_id,task["project_id"],task["agent_id"],worker["id"],token,now,now))
        return self.repository.query_one("SELECT * FROM worker_capacity_reservations WHERE id=?",(rid,)) or {}

    def release_capacity_reservation(self, reservation_id: str, reason: str) -> None:
        now=utc_now();self.repository.execute("""UPDATE worker_capacity_reservations
            SET status='RELEASED',released_at=?,release_reason=?,updated_at=?
            WHERE id=? AND status='RESERVED'""",(now,reason,now,reservation_id))

    def _activate_capacity_reservation(self, reservation_id: str, *, agent_id: str,
            operation_type: str, operation_key: str, attempt_id: str | None) -> dict[str, Any]:
        leases=AgentLeaseService(self.repository);now=utc_now();unavailable=False
        with self.repository.transaction():
            reservation=self.repository.query_one("SELECT * FROM worker_capacity_reservations WHERE id=? AND status='RESERVED'",(reservation_id,))
            if not reservation or reservation["agent_id"]!=agent_id:
                raise WorkerUnavailableError("la reserva de capacidad ya no es utilizable")
            worker=self.repository.query_one("SELECT status FROM workers WHERE id=?",(reservation["worker_id"],))
            if not worker or worker["status"]!="READY":
                self.repository.execute("""UPDATE worker_capacity_reservations SET status='RELEASED',
                    released_at=?,release_reason='WORKER_NO_LONGER_READY',updated_at=?
                    WHERE id=? AND status='RESERVED'""",(now,now,reservation_id))
                unavailable=True
            else:
                lease=leases.acquire(agent_id,operation_type=operation_type,operation_key=operation_key,
                    attempt_id=attempt_id,capacity_reservation_id=reservation_id)
                lease=leases.assign(str(lease["id"]),str(lease["lease_token"]),int(lease["generation"]),str(reservation["worker_id"]))
                changed=self.repository.connection.execute("UPDATE worker_capacity_reservations SET status='CONSUMED',consumed_at=?,updated_at=? WHERE id=? AND status='RESERVED'",(now,now,reservation_id))
                if changed.rowcount!=1:raise ConflictError("reserva de capacidad obsoleta")
        if unavailable:raise WorkerUnavailableError("el worker reservado dejó de estar disponible")
        return lease

    def wake_capacity_waits(self) -> int:
        now=utc_now();changed=self.repository.connection.execute("""UPDATE scheduled_jobs SET eligible_at=?,updated_at=?
            WHERE state='PENDING' AND id IN (SELECT job_id FROM capacity_waits WHERE state='WAITING')""",(now,now))
        return int(changed.rowcount)

    def _recover_interrupted(self) -> None:
        now = utc_now()
        # A reservation whose job never became RUNNING cannot own an active
        # execution.  Release only that demonstrably pre-dispatch state; a
        # RUNNING job is left to the scheduler lease recovery, which decides
        # whether provider effects are uncertain.
        self.repository.execute("""UPDATE worker_capacity_reservations SET status='RELEASED',
            released_at=?,release_reason='DAEMON_RESTART_BEFORE_DISPATCH',updated_at=?
            WHERE status='RESERVED' AND job_id IN
                (SELECT id FROM scheduled_jobs WHERE state<>'RUNNING')""",(now,now))
        self.repository.execute("UPDATE worker_retirement_steps SET status='UNKNOWN',error_category='DAEMON_RESTART',updated_at=? WHERE status='RUNNING'",(now,))
        self.repository.execute("UPDATE worker_retirements SET state='BLOCKED',last_error_category='DAEMON_RESTART',updated_at=? WHERE state='CLEANING'",(now,))
        for row in self.repository.query_all("SELECT id,worker_id FROM worker_registration_operations WHERE status='RUNNING'"):
            worker=self.repository.query_one("SELECT status FROM workers WHERE id=?",(row["worker_id"],)) if row["worker_id"] else None
            if worker and worker["status"] not in {"INSTALLING","VERIFYING"}:
                self.repository.execute("UPDATE worker_registration_operations SET phase='COMPLETED',status='SUCCEEDED',error_category=NULL,updated_at=? WHERE id=?",(now,row["id"]))
            else:
                self.repository.execute("UPDATE worker_registration_operations SET phase='RECONCILIATION_REQUIRED',error_category='DAEMON_RESTART',updated_at=? WHERE id=?",(now,row["id"]))
        for row in self.repository.query_all("SELECT id FROM provider_executions WHERE state IN ('PENDING','RUNNING')"):
            self.repository.execute("UPDATE provider_executions SET state='FINISHED',outcome='UNKNOWN',error_category='DAEMON_RESTART',updated_at=? WHERE id=?", (now, row["id"]))
        self.repository.execute("UPDATE provider_sessions SET status='UNKNOWN',updated_at=? WHERE status='CREATING'", (now,))
        self.repository.execute("UPDATE workers SET active_executions=(SELECT count(*) FROM provider_executions e WHERE e.worker_id=workers.id AND e.state IN ('PENDING','RUNNING')),updated_at=?", (now,))
        self.repository.execute("UPDATE worker_authentication_operations SET status='INTERRUPTED',error_category='DAEMON_RESTART',updated_at=? WHERE status='RUNNING'", (now,))
        HistoryService(self.repository).recover_interrupted()
        AgentLeaseService(self.repository).recover_interrupted()
        for row in self.repository.query_all("SELECT id,public_json FROM worker_authentication_operations"):
            try: public = json.loads(row["public_json"])
            except (TypeError, ValueError): public = {}
            sanitized = {k: v for k, v in public.items() if k in {"outcome", "error_category"}}
            if sanitized != public:
                self.repository.execute("UPDATE worker_authentication_operations SET public_json=?,updated_at=? WHERE id=?",
                    (json.dumps(sanitized), now, row["id"]))

    def _recover_runtime_handoffs(self) -> None:
        """Import launcher evidence before classifying interrupted executions."""
        recover=getattr(self.launcher,"recover_handoffs",None)
        if recover is None:return
        try:records=recover()
        except Exception:return
        store=ExecutionHandoffStore(self.repository)
        for record in records:
            try:
                envelope=record.get("handoff",record);restoration=record.get("restoration",{"state":"PENDING","generation":1})
                store.import_record(envelope,restoration)
                store.acknowledge(str(envelope["id"]),str(envelope["content_hash"]))
                acknowledge=getattr(self.launcher,"acknowledge_handoff",None)
                if acknowledge is not None:acknowledge(str(envelope["id"]),str(envelope["content_hash"]))
            except Exception:
                # Import conflicts and incomplete evidence remain observable in
                # SQLite/spool; startup must not discard either side.
                continue

    def _record_execution_phase(self, execution_id: str, sequence: int, phase: str,
                                state: str, category: str | None = None) -> None:
        now=utc_now();digest=hashlib.sha256(json.dumps({"execution_id":execution_id,"sequence":sequence,
            "phase":phase,"state":state,"category":category},sort_keys=True,separators=(",",":")).encode()).hexdigest()
        self.repository.execute("""INSERT OR IGNORE INTO execution_phase_evidence
            (id,execution_id,sequence,phase,evidence_state,category,details_json,content_hash,observed_at)
            VALUES(?,?,?,?,?,?,?, ?,?)""",(str(uuid.uuid5(uuid.NAMESPACE_URL,f"{execution_id}:{sequence}:{digest}")),
            execution_id,sequence,phase,state,category,json.dumps({"category":category} if category else {},sort_keys=True),digest,now))

    def retry_workspace_restoration(self, execution_id: str) -> dict[str, Any]:
        handoff=self.repository.query_one(
            "SELECT * FROM runtime_result_handoffs WHERE execution_id=?",(execution_id,))
        if not handoff:raise ConflictError("la ejecución no dispone de resultado durable")
        restoration=self.repository.query_one(
            "SELECT * FROM workspace_restorations WHERE handoff_id=? ORDER BY generation DESC LIMIT 1",
            (handoff["id"],))
        if restoration and restoration["state"]=="SUCCEEDED":return restoration
        workspace=self.repository.query_one("SELECT path FROM workspaces WHERE id=?",
            (handoff.get("workspace_id"),))
        if not workspace:raise ConflictError("el handoff no dispone de workspace correlacionado")
        restore=getattr(self.launcher,"restore_workspace",None)
        if restore is None:raise OperationError("el launcher no permite recuperar la restauración")
        try:restore(Path(str(workspace["path"])))
        except Exception as exc:
            ExecutionHandoffStore(self.repository).record_restoration(
                str(handoff["id"]),"FAILED","WORKSPACE_RESTORE_FAILED")
            raise OperationError("la restauración del workspace sigue bloqueada",
                details={"category":"WORKSPACE_RESTORE_FAILED"}) from exc
        return ExecutionHandoffStore(self.repository).record_restoration(
            str(handoff["id"]),"SUCCEEDED",None)

    def add(self, plugin_query: str, name: str | None, actor: str,
            *, configuration: Mapping[str, Any] | None = None,
            approval_policy: str | None = None) -> dict[str, Any]:
        plugin = self.plugins.resolve(plugin_query)
        policy = approval_policy or plugin.default_approval_policy
        if policy not in APPROVAL_POLICIES:
            raise ValueError("política de aprobación no válida; use autonomous o manual")
        if policy not in plugin.approval_policies:
            raise ConflictError("el plugin no admite la política de aprobación solicitada")
        public = plugin.public()
        if not public["compatible"]: raise OperationError("plugin incompatible con esta plataforma")
        if not plugin.available or not plugin.runtime:
            raise OperationError(plugin.diagnostic or "plugin no disponible")
        if not self.launcher.security_boundary and not plugin.test_only:
            raise OperationError("un plugin de producción requiere launcher con frontera de seguridad")
        worker_name = name or self._automatic_name(plugin.descriptor.plugin_id)
        if not _NAME.fullmatch(worker_name): raise ValueError("nombre de worker no válido")
        request = self._registration_request(plugin, worker_name, policy, configuration)
        worker_id, op_id, now = str(uuid.uuid5(uuid.NAMESPACE_URL,
            f"vibecoder-worker:{worker_name.casefold()}")), str(uuid.uuid4()), utc_now()
        previous = None
        with self.repository.transaction():
            previous = self.repository.query_one(
                "SELECT * FROM worker_registration_operations WHERE operation_key=?", (request["operation_key"],))
            if not previous:
                incompatible = self.repository.query_one(
                    "SELECT id FROM worker_registration_operations WHERE operation_key LIKE ? ESCAPE '\\' LIMIT 1",
                    (self._registration_prefix(worker_name) + "%",))
                existing = self.repository.query_one("SELECT id FROM workers WHERE name=? COLLATE NOCASE", (worker_name,))
                if incompatible or existing:
                    raise ConflictError(f"worker ya existe o su alta usa parámetros incompatibles: {worker_name}")
                self.repository.execute("INSERT INTO worker_registration_operations VALUES(?,NULL,?,'RESERVED','RUNNING',NULL,?,?)", (op_id, request["operation_key"], now, now))
        if previous:
            return self._registration_result(previous, plugin, worker_name, policy)
        phase = "RESERVED"
        try:
            config = dict(configuration or {})
            manager = self.executable_managers.get(plugin.descriptor.plugin_id)
            if manager is not None:
                phase = "PREPARING_EXECUTABLE"
                self._registration_phase(op_id, phase)
                try: executable = manager.detect()
                except OperationError as detected:
                    if detected.details.get("category") != "EXECUTABLE_MISSING": raise
                    executable = manager.install()
                config["executable"] = str(executable.path)
                config["executable_version"] = executable.version
                config["executable_sha256"] = executable.sha256
            elif plugin.requirements.get("managed_manifest_required"):
                raise OperationError("gestor de instalación del plugin no configurado en el daemon",
                                     details={"category": "INSTALLATION_MANAGER_UNAVAILABLE"})
            phase = "PROVISIONING_IDENTITY"
            self._registration_phase(op_id, phase)
            identity = self.provisioner.prepare(worker_id, self.storage_root, self.admin_gid)
            if self.launcher.security_boundary and not identity.security_boundary:
                raise OperationError("el aprovisionador no garantiza una identidad Unix aislada")
            config.update({"runtime_module": plugin.runtime["module"], "test_only": plugin.test_only})
            phase = "PERSISTING_WORKER"
            self._registration_phase(op_id, phase)
            with self.repository.transaction():
                self.repository.execute("INSERT OR IGNORE INTO plugin_installations VALUES(?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid5(uuid.NAMESPACE_URL, f"plugin:{plugin.descriptor.plugin_id}:{plugin.descriptor.version}")),
                     plugin.descriptor.plugin_id, plugin.descriptor.version, "INSTALLED", None, None, now, now))
                self.repository.execute("INSERT INTO workers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (worker_id, worker_name, plugin.descriptor.plugin_id, plugin.descriptor.version,
                     "INSTALLING", json.dumps(config), str(identity.storage_path), 1, 0, None, None, now, now))
                self.repository.execute("INSERT INTO worker_approval_policies VALUES(?,?,?)",
                    (worker_id, policy, now))
                self.repository.execute("INSERT INTO worker_runtime_identities VALUES(?,?,?,?)",
                    (worker_id, identity.unix_user, identity.isolation_kind, now))
                self.repository.execute("UPDATE worker_registration_operations SET worker_id=?,phase='PROBING',updated_at=? WHERE id=?", (worker_id, utc_now(), op_id))
            phase = "PROBING"
            self._transition(worker_id, WorkerStatus.VERIFYING)
            result = self.probe(worker_id, actor)
            self.repository.execute("UPDATE worker_registration_operations SET phase='COMPLETED',status='SUCCEEDED',updated_at=? WHERE id=?", (utc_now(), op_id))
            self._audit(actor, "worker.add", worker_id, "SUCCEEDED", {"plugin": plugin.descriptor.plugin_id, "name": worker_name, "approval_policy": policy})
            operation = self.repository.query_one("SELECT * FROM worker_registration_operations WHERE id=?", (op_id,))
            return {**result, "changed": True, "registration_operation": self._public_registration(operation)}
        except Exception as exc:
            uncertain = phase in {"PROVISIONING_IDENTITY", "PERSISTING_WORKER", "PROBING"}
            status, final_phase = ("RUNNING", "RECONCILIATION_REQUIRED") if uncertain else ("FAILED", phase)
            self.repository.execute("UPDATE worker_registration_operations SET phase=?,status=?,error_category=?,updated_at=? WHERE id=?",
                                    (final_phase, status, type(exc).__name__, utc_now(), op_id))
            self._audit(actor, "worker.add", worker_id, "UNKNOWN" if uncertain else "FAILED",
                        {"plugin": plugin.descriptor.plugin_id, "category": type(exc).__name__, "phase": phase})
            raise

    @staticmethod
    def _registration_prefix(worker_name: str) -> str:
        # Escape LIKE metacharacters because worker names may contain '_'.
        normalized = worker_name.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"worker-add:{normalized}:"

    def _registration_request(self, plugin: RegisteredPlugin, worker_name: str, policy: str,
                              configuration: Mapping[str, Any] | None) -> dict[str, str]:
        payload = {"plugin_id": plugin.descriptor.plugin_id,
                   "plugin_version": plugin.descriptor.version, "name": worker_name.casefold(),
                   "approval_policy": policy, "configuration": dict(configuration or {})}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"operation_key": self._registration_prefix(worker_name).replace("\\", "") + digest,
                "request_hash": digest}

    def _registration_phase(self, operation_id: str, phase: str) -> None:
        self.repository.execute("UPDATE worker_registration_operations SET phase=?,updated_at=? WHERE id=?",
                                (phase, utc_now(), operation_id))

    @staticmethod
    def _public_registration(row: Mapping[str, Any] | None) -> dict[str, Any]:
        if row is None: raise OperationError("operación de alta no disponible")
        public_status = ("UNKNOWN" if row["status"] == "RUNNING" and
                         row["phase"] == "RECONCILIATION_REQUIRED" else
                         "PENDING" if row["status"] == "RUNNING" else row["status"])
        return {"id": row["id"], "worker_id": row["worker_id"], "status": public_status,
                "phase": row["phase"], "error_category": row["error_category"],
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def _registration_result(self, row: Mapping[str, Any], plugin: RegisteredPlugin,
                             worker_name: str, policy: str) -> dict[str, Any]:
        operation = self._public_registration(row)
        if row["status"] == "SUCCEEDED" and row["worker_id"]:
            worker = self.get(str(row["worker_id"]))
            if worker["status"] == WorkerStatus.RETIRED.value:
                raise ConflictError(f"nombre reservado por un worker retirado: {worker_name}")
            return {**worker, "changed": False, "registration_operation": operation}
        return {"name": worker_name, "plugin_id": plugin.descriptor.plugin_id,
                "plugin_version": plugin.descriptor.version, "approval_policy": policy,
                "status": operation["status"], "changed": False,
                "registration_operation": operation}

    def registration_status(self, plugin_query: str, name: str,
                            *, approval_policy: str | None = None,
                            configuration: Mapping[str, Any] | None = None) -> dict[str, Any]:
        plugin = self.plugins.resolve(plugin_query)
        policy = approval_policy or plugin.default_approval_policy
        if policy not in APPROVAL_POLICIES or policy not in plugin.approval_policies:
            raise ConflictError("política de aprobación incompatible")
        if not _NAME.fullmatch(name): raise ValueError("nombre de worker no válido")
        request = self._registration_request(plugin, name, policy, configuration)
        row = self.repository.query_one("SELECT * FROM worker_registration_operations WHERE operation_key=?",
                                        (request["operation_key"],))
        if not row: raise NotFoundError("operación de alta de worker no encontrada")
        return self._registration_result(row, plugin, name, policy)

    def list(self) -> list[dict[str, Any]]:
        rows = self.repository.query_all("""SELECT w.*,i.unix_user,i.isolation_kind,COALESCE(p.policy,'manual') AS approval_policy,
            r.id retirement_id,r.state retirement_state,r.phase retirement_phase,r.blockers_json,
            r.last_error_category retirement_error,r.requested_by retirement_requested_by,
            r.requested_at retirement_requested_at,r.completed_at retirement_completed_at
            FROM workers w JOIN worker_runtime_identities i ON i.worker_id=w.id
            LEFT JOIN worker_approval_policies p ON p.worker_id=w.id
            LEFT JOIN worker_retirements r ON r.worker_id=w.id ORDER BY w.name COLLATE NOCASE""")
        return [self._public(x) for x in rows]

    def get(self, query: str) -> dict[str, Any]:
        return ResourceResolver(id_of=lambda x: x["id"], name_of=lambda x: x["name"]).resolve(query, self.list())

    def remove(self, query: str, actor: str) -> dict[str, Any]:
        """Persist DRAINING first, then advance only through provably safe phases."""
        item=self.get(query);now=utc_now()
        retirement_id=str(uuid.uuid4())
        with self.repository.transaction():
            previous=self.repository.query_one("SELECT * FROM worker_retirements WHERE worker_id=?",(item["id"],))
            if previous:retirement_id=str(previous["id"])
            else:
                current=self.repository.query_one("SELECT status FROM workers WHERE id=?",(item["id"],))
                if not current:raise NotFoundError("worker no encontrado")
                if current["status"]==WorkerStatus.RETIRED.value:raise ConflictError("worker ya retirado")
                self.repository.execute("UPDATE workers SET status='DRAINING',updated_at=? WHERE id=? AND status<>'RETIRED'",(now,item["id"]))
                self.repository.execute("INSERT INTO worker_retirements VALUES(?,?,?,'WAITING','REQUESTED','[]',NULL,?,?,NULL)",(retirement_id,item["id"],actor,now,now))
        if previous:
            result=self.progress_retirement(str(item["id"]))
            return {**result,"changed":False,"previously_requested":True}
        self._audit(actor,"worker.remove",str(item["id"]),"ACCEPTED",{"retirement_id":retirement_id})
        return {**self.progress_retirement(str(item["id"])),"changed":True,"previously_requested":False}

    def progress_retirements(self) -> list[dict[str, Any]]:
        results=[]
        for row in self.repository.query_all("SELECT worker_id FROM worker_retirements WHERE state<>'COMPLETED' ORDER BY requested_at"):
            results.append(self.progress_retirement(str(row["worker_id"])))
        return results

    def progress_retirement(self, query: str) -> dict[str, Any]:
        item=self.get(query);retirement=self.repository.query_one("SELECT * FROM worker_retirements WHERE worker_id=?",(item["id"],))
        if not retirement:raise NotFoundError("retirada no solicitada")
        if retirement["state"]=="COMPLETED":return self.get(str(item["id"]))
        running=self.repository.query_one("SELECT 1 FROM worker_retirement_steps WHERE retirement_id=? AND status='RUNNING'",(retirement["id"],))
        if retirement["state"]=="CLEANING" and running:return self.get(str(item["id"]))
        blockers=self._retirement_blockers(str(item["id"]))
        if blockers:
            now=utc_now();self.repository.execute("UPDATE worker_retirements SET state='WAITING',phase='WAITING_FOR_OPERATIONS',blockers_json=?,last_error_category=NULL,updated_at=? WHERE id=?",(json.dumps(blockers,sort_keys=True),now,retirement["id"]));return self.get(str(item["id"]))
        # Claim cleanup and its durable external-operation intent in one
        # write transaction.  A concurrent daemon/service then observes the
        # RUNNING step and cannot invoke the destructive adapter a second time.
        claimed=False
        now=utc_now()
        with self.repository.transaction():
            current=self.repository.query_one("SELECT state FROM worker_retirements WHERE id=?",(retirement["id"],))
            running=self.repository.query_one("SELECT 1 FROM worker_retirement_steps WHERE retirement_id=? AND status='RUNNING'",(retirement["id"],))
            if not (current and current["state"]=="CLEANING" and running):
                self.repository.execute("UPDATE worker_retirements SET state='CLEANING',phase='INVALIDATING_NATIVE_RESOURCES',blockers_json='[]',last_error_category=NULL,updated_at=? WHERE id=?",(now,retirement["id"]))
                self.repository.execute("UPDATE native_session_handles SET availability='UNAVAILABLE',logical_status='INVALID',invalidated_at=COALESCE(invalidated_at,?),invalidation_reason=COALESCE(invalidation_reason,'WORKER_RETIRED') WHERE worker_id=? AND availability<>'AMBIGUOUS'",(now,item["id"]))
                self.repository.execute("UPDATE provider_sessions SET status='UNAVAILABLE',updated_at=? WHERE worker_id=? AND status='ACTIVE'",(now,item["id"]))
                self._retirement_step(str(retirement["id"]),"REMOVE_PRIVATE_RESOURCES","RUNNING",{})
                self.repository.execute("UPDATE worker_retirements SET phase='REMOVING_PRIVATE_RESOURCES',updated_at=? WHERE id=?",(now,retirement["id"]))
                claimed=True
        if not claimed:return self.get(str(item["id"]))
        try:
            evidence=dict(self.provisioner.retire(str(item["id"]),str(item["unix_user"]),Path(str(item["storage_path"]))))
        except Exception as exc:
            category=str((getattr(exc,"details",{}) or {}).get("category") or type(exc).__name__)
            ambiguous=category.endswith("UNKNOWN") or category in {"LAUNCHER_UNAVAILABLE","TimeoutError"}
            self._retirement_step(str(retirement["id"]),"REMOVE_PRIVATE_RESOURCES","UNKNOWN" if ambiguous else "FAILED",{},category)
            self.repository.execute("UPDATE worker_retirements SET state='BLOCKED',last_error_category=?,updated_at=? WHERE id=?",(category,utc_now(),retirement["id"]));return self.get(str(item["id"]))
        self._retirement_step(str(retirement["id"]),"REMOVE_PRIVATE_RESOURCES","SUCCEEDED",evidence)
        now=utc_now()
        with self.repository.transaction():
            self.repository.execute("UPDATE worker_retirements SET state='CLEANING',phase='FINALIZING',updated_at=? WHERE id=?",(now,retirement["id"]))
            self.repository.execute("UPDATE workers SET status='RETIRED',config_json='{}',active_executions=0,last_error=NULL,updated_at=? WHERE id=? AND status='DRAINING'",(now,item["id"]))
            self.repository.execute("DELETE FROM worker_secret_references WHERE worker_id=?",(item["id"],))
            self.repository.execute("UPDATE worker_retirements SET state='COMPLETED',phase='COMPLETED',blockers_json='[]',last_error_category=NULL,updated_at=?,completed_at=? WHERE id=?",(now,now,retirement["id"]))
        self._retirement_step(str(retirement["id"]),"FINALIZE","SUCCEEDED",{"tombstone":True})
        self._audit(str(retirement["requested_by"]),"worker.remove.completed",str(item["id"]),"SUCCEEDED",{"retirement_id":retirement["id"]})
        return self.get(str(item["id"]))

    def _retirement_blockers(self, worker_id: str) -> list[dict[str, Any]]:
        blockers=[]
        if self.repository.query_one("SELECT 1 FROM operational_pauses WHERE released_at IS NULL LIMIT 1"):
            blockers.append({"kind":"ADMINISTRATIVE_PAUSE","count":1})
        worker=self.repository.query_one("SELECT active_executions FROM workers WHERE id=?",(worker_id,))
        if worker and int(worker["active_executions"]):blockers.append({"kind":"ACTIVE_EXECUTIONS","count":int(worker["active_executions"])})
        checks=(
            ("PROVIDER_EXECUTION","SELECT count(*) n FROM provider_executions WHERE worker_id=? AND (state<>'FINISHED' OR outcome='UNKNOWN')"),
            ("AGENT_LEASE","SELECT count(*) n FROM agent_execution_leases WHERE worker_id=? AND status IN ('RESERVED','ACTIVE','UNKNOWN')"),
            ("RUNTIME_APPROVAL","SELECT count(*) n FROM runtime_approval_requests WHERE worker_id=? AND status IN ('PENDING','DECISION_RECORDED','DELIVERING','UNKNOWN')"),
            ("AUTHENTICATION","SELECT count(*) n FROM worker_authentication_operations WHERE worker_id=? AND status='RUNNING'"),
            ("SESSION_UNCERTAIN","SELECT count(*) n FROM provider_sessions WHERE worker_id=? AND status IN ('CREATING','UNKNOWN')"),
            ("NATIVE_HANDLE_AMBIGUOUS","SELECT count(*) n FROM native_session_handles WHERE worker_id=? AND availability='AMBIGUOUS'"),
            ("EXTERNAL_UNKNOWN","""SELECT count(DISTINCT o.id) n FROM external_operations o WHERE o.status='UNKNOWN' AND (
                EXISTS(SELECT 1 FROM task_runs tr JOIN provider_executions e ON e.id=tr.execution_id WHERE o.source_type='task' AND tr.task_id=o.source_id AND e.worker_id=?) OR
                EXISTS(SELECT 1 FROM review_events rv JOIN pull_requests pr ON pr.id=rv.pull_request_id JOIN task_runs tr ON tr.task_id=pr.task_id JOIN provider_executions e ON e.id=tr.execution_id WHERE o.source_type='review' AND rv.id=o.source_id AND e.worker_id=?))"""),
        )
        for kind,sql in checks:
            parameters=(worker_id,worker_id) if kind=="EXTERNAL_UNKNOWN" else (worker_id,)
            count=int(self.repository.query_one(sql,parameters)["n"])
            if count:blockers.append({"kind":kind,"count":count})
        return blockers

    def _retirement_step(self, retirement_id: str, phase: str, status: str, evidence: Mapping[str, Any], error: str | None=None) -> None:
        now=utc_now();self.repository.execute("""INSERT INTO worker_retirement_steps VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(retirement_id,phase) DO UPDATE SET status=excluded.status,evidence_json=excluded.evidence_json,error_category=excluded.error_category,updated_at=excluded.updated_at""",
            (str(uuid.uuid4()),retirement_id,phase,status,json.dumps(dict(evidence),sort_keys=True),error,now,now))

    def disable(self, query: str, actor: str) -> dict[str, Any]:
        item = self.get(query)
        if item["status"] == WorkerStatus.DISABLED.value: return {**item, "changed": False}
        self._transition(item["id"], WorkerStatus.DISABLED)
        self._audit(actor, "worker.disable", item["id"], "SUCCEEDED", {})
        return {**self.get(item["id"]), "changed": True}

    def enable(self, query: str, actor: str) -> dict[str, Any]:
        item = self.get(query)
        if item["status"] == WorkerStatus.READY.value: return {**item, "changed": False}
        self._transition(item["id"], WorkerStatus.VERIFYING)
        result = self.probe(item["id"], actor)
        self._audit(actor, "worker.enable", item["id"], "SUCCEEDED", {"status": result["status"]})
        return {**result, "changed": True}

    def set_approval_policy(self, query: str, policy: str, actor: str) -> dict[str, Any]:
        if policy not in APPROVAL_POLICIES:
            raise ValueError("política de aprobación no válida; use autonomous o manual")
        item = self.get(query)
        plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if policy not in plugin.approval_policies:
            raise ConflictError("el plugin no admite la política de aprobación solicitada")
        if int(item["active_executions"]):
            raise ConflictError("no se puede cambiar la política durante una ejecución activa")
        previous = str(item["approval_policy"])
        if previous == policy:
            return {**item, "changed": False}
        now = utc_now()
        self.repository.execute("INSERT INTO worker_approval_policies(worker_id,policy,updated_at) VALUES(?,?,?) ON CONFLICT(worker_id) DO UPDATE SET policy=excluded.policy,updated_at=excluded.updated_at",
            (item["id"], policy, now))
        self._audit(actor, "worker.approval-policy.set", item["id"], "SUCCEEDED",
                    {"previous": previous, "current": policy})
        return {**self.get(item["id"]), "changed": True}

    def probe(self, query: str, actor: str = "daemon") -> dict[str, Any]:
        item = self.get(query); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if item["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:
            raise ConflictError("worker en retirada no verificable")
        spec = self._spec(item, plugin)
        try:
            result = self.launcher.invoke(spec, runtime_request(spec, "probe",
                {**item["configuration"], "runtime_config": item["configuration"]}))
        except OperationError as exc:
            self._set_status(item["id"], WorkerStatus.UNAVAILABLE, str(exc), frozenset())
            self._probe_record(item["id"], "UNAVAILABLE", (), exc.details.get("category"))
            return self.get(item["id"])
        try:
            capabilities = frozenset(PluginCapability(x) for x in result.get("capabilities", []))
        except (ValueError, TypeError):
            self._set_status(item["id"], WorkerStatus.ERROR,
                             "runtime declaró una capacidad desconocida", frozenset())
            self._probe_record(item["id"], "ERROR", (), "INVALID_CAPABILITY")
            return self.get(item["id"])
        allowed = plugin.descriptor.capabilities
        if not capabilities <= allowed:
            self._set_status(item["id"], WorkerStatus.ERROR, "runtime declaró capacidades no autorizadas", frozenset())
        elif not result.get("available"):
            self._set_status(item["id"], WorkerStatus.UNAVAILABLE, str(result.get("diagnostic", "no disponible")), capabilities)
        elif not result.get("authenticated", True):
            self._set_status(item["id"], WorkerStatus.AUTHENTICATION_REQUIRED, "autenticación requerida", capabilities)
        else:
            self._set_status(item["id"], WorkerStatus.READY, None, capabilities)
        self._probe_record(item["id"], self.get(item["id"])["status"], capabilities, None)
        return self.get(item["id"])

    def select(self, *, required_capabilities: frozenset[PluginCapability] = frozenset()) -> WorkerSelection:
        return select_worker([self._domain(x) for x in self.list()],
                             required_capabilities=required_capabilities)

    def execute_agent(self, *, agent_id: str, project_id: str, purpose: str,
                      idempotency_key: str, instructions: str,
                      workspace_id: str | None = None, mode: str = "success",
                      history_context: Mapping[str, Any] | None = None,
                      execution_policy: str = "worker-default",
                      capacity_reservation_id: str | None = None,
                      expected_output_schema: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Common productive path: lease, neutral selection, continuity, fenced execution."""
        existing = self.repository.query_one(
            "SELECT * FROM provider_executions WHERE idempotency_key=?", (idempotency_key,))
        if existing:
            return existing
        context = dict(history_context or {})
        leases = AgentLeaseService(self.repository)
        if capacity_reservation_id:
            lease=self._activate_capacity_reservation(capacity_reservation_id,agent_id=agent_id,
                operation_type=purpose,operation_key=str(context.get("conversation_key") or idempotency_key),
                attempt_id=context.get("attempt_id"))
        else:
            lease = leases.acquire(agent_id, operation_type=purpose,
                operation_key=str(context.get("conversation_key") or idempotency_key),
                attempt_id=context.get("attempt_id"))
        token, generation = str(lease["lease_token"]), int(lease["generation"])
        try:
            if capacity_reservation_id:
                reserved=self.repository.query_one("SELECT worker_id FROM worker_capacity_reservations WHERE id=? AND status='CONSUMED'",(capacity_reservation_id,))
                if not reserved:raise WorkerUnavailableError("reserva de capacidad no consumida")
                worker=self._domain(self.get(str(reserved["worker_id"])))
                lease=leases.get(str(lease["id"]))
            else:
                last_assignment_error = None
                for _ in range(max(1, len(self.list()))):
                    worker = self.select().worker
                    try:
                        lease = leases.assign(str(lease["id"]), token, generation, worker.id)
                        break
                    except ConflictError as exc:
                        last_assignment_error = exc
                else:
                    raise last_assignment_error or ConflictError("ningún worker disponible para asignación")
        except ConflictError as exc:
            leases.finish(str(lease["id"]), token, generation, outcome="FAILED",
                          reason="WORKER_SELECTION_FAILED")
            raise WorkerUnavailableError("ningún worker disponible para asignación") from exc
        except Exception:
            leases.finish(str(lease["id"]), token, generation, outcome="FAILED",
                          reason="WORKER_SELECTION_FAILED")
            raise
        try:
            if workspace_id:
                workspace = self.repository.query_one(
                    "SELECT id,path,base_sha FROM workspaces WHERE id=? AND project_id=?",
                    (workspace_id, project_id))
                if workspace is None:
                    raise ConflictError("workspace no pertenece al proyecto de la ejecución")
            else:
                workspace = self.repository.query_one(
                    "SELECT id,path,base_sha FROM workspaces WHERE project_id=? AND purpose='PROJECT'", (project_id,))
            # A caller may omit the workspace for read-only conversation and
            # planning operations.  The registered project's verified checkout
            # is then bound to the provider session as well as reconstruction.
            effective_workspace_id = str(workspace["id"]) if workspace else None
            agent = AgentService(self.repository).get(agent_id)
            if execution_policy not in {"worker-default","read-only"}:
                raise ValidationError("política de ejecución no soportada")
            effective_policy = ("restricted" if execution_policy == "read-only"
                                else self.get(worker.id)["approval_policy"])
            compatibility = json.dumps({"provider": worker.plugin_id, "plugin_version": worker.plugin_version,
                "policy": effective_policy, "execution_profile": execution_policy}, sort_keys=True, separators=(",", ":"))
            compatibility_digest = __import__("hashlib").sha256(compatibility.encode()).hexdigest()
            policy_digest = __import__("hashlib").sha256(json.dumps({
                "purpose": purpose, "plan_revision_id": context.get("plan_revision_id"),
                "issue_number": context.get("issue_number"), "task_id": context.get("task_id")},
                sort_keys=True,separators=(",", ":")).encode()).hexdigest()
            cursor = int(self.repository.query_one(
                "SELECT COALESCE(max(agent_sequence),0)n FROM agent_history_events WHERE agent_id=?", (agent_id,))["n"])
            if workspace:
                resolved = InstructionResolver().resolve(Path(str(workspace["path"])), agent.identifier)
                instruction_digest = __import__("hashlib").sha256(json.dumps(
                    {k:{x:y for x,y in v.items() if x != "content"} for k,v in resolved.items()},
                    sort_keys=True,separators=(",", ":")).encode()).hexdigest()
            else:
                instruction_digest = __import__("hashlib").sha256(b"NO_AUTHORIZED_WORKSPACE").hexdigest()
            validity = NativeSessionService.validity_digest(agent_id=agent_id,
                revision=agent.current_revision, history_cursor=cursor,
                instruction_digest=instruction_digest, compatibility_digest=compatibility_digest,
                policy_digest=policy_digest)
            handle = NativeSessionService(self.repository).reusable(agent_id=agent_id,
                worker_id=worker.id, history_cursor=cursor, revision=agent.current_revision,
                validity_digest=validity, compatibility_digest=compatibility_digest)
            manifest = None
            if handle:
                session = self.repository.query_one("""SELECT * FROM provider_sessions
                    WHERE agent_id=? AND worker_id=? AND provider_reference=? AND status='ACTIVE'
                      AND workspace_id IS ?
                    ORDER BY created_at DESC LIMIT 1""",
                    (agent_id, worker.id, handle["native_reference"], effective_workspace_id))
                if not session:
                    NativeSessionService(self.repository).invalidate(str(handle["id"]), reason="SESSION_RECORD_MISSING")
                    handle = None
                else:
                    try:
                        self.continue_session(str(session["id"]), approval_policy=effective_policy)
                    except (ConflictError, OperationError):
                        # Local capability/state rejection occurs before a
                        # provider turn and is therefore safe to reconstruct.
                        NativeSessionService(self.repository).invalidate(
                            str(handle["id"]), reason="RESUMPTION_UNSUPPORTED")
                        handle = None
            if not handle:
                if not workspace:
                    raise ConflictError("no existe un workspace autorizado para reconstruir el contexto")
                manifest = ContextReconstructor(self.repository).build(
                    lease_id=str(lease["id"]), token=token, generation=generation,
                    workspace=Path(str(workspace["path"])), operation={
                        "purpose": purpose, "objective": instructions,
                        "issue_number": context.get("issue_number"),
                        "task_id": context.get("task_id"), "attempt_id": context.get("attempt_id")},
                    git_references={"base_sha": workspace.get("base_sha")})
                instructions = str(manifest["context"]) + "\n\nCURRENT_OPERATION\n" + instructions
                session = self.create_session(project_id, agent_id, purpose,
                    str(manifest["context_digest"]), worker.id, effective_workspace_id,
                    approval_policy=effective_policy)
            decision = ContinuityService(self.repository).decide(
                lease_id=str(lease["id"]), token=token, generation=generation,
                history_cursor=cursor, revision=agent.current_revision,
                validity_digest=validity, compatibility_digest=compatibility_digest,
                manifest_id=str(manifest["manifest_id"]) if manifest else None,
                initial=cursor == 0)
            context.update({"lease_id": lease["id"], "fencing_generation": generation,
                "lease_token": token, "continuity_mode": decision["mode"],
                "native_handle_id": decision.get("handle_id"),
                "reconstruction_manifest_id": decision.get("manifest_id")})
            execution = self.execute(str(session["id"]), idempotency_key, instructions,
                mode=mode, history_context=context, lease_authorization=(str(lease["id"]), token, generation),
                approval_policy=effective_policy,expected_output_schema=expected_output_schema)
            outcome = str(execution.get("outcome") or "UNKNOWN")
            if outcome != "UNKNOWN":
                updated_cursor = int(self.repository.query_one(
                    "SELECT COALESCE(max(agent_sequence),0)n FROM agent_history_events WHERE agent_id=?", (agent_id,))["n"])
                session_now = self.repository.query_one("SELECT provider_reference FROM provider_sessions WHERE id=?", (session["id"],))
                if session_now and session_now.get("provider_reference"):
                    new_validity = NativeSessionService.validity_digest(agent_id=agent_id,
                        revision=agent.current_revision, history_cursor=updated_cursor,
                        instruction_digest=instruction_digest, compatibility_digest=compatibility_digest,
                        policy_digest=policy_digest)
                    NativeSessionService(self.repository).record(lease_id=str(lease["id"]), token=token,
                        generation=generation, provider=worker.plugin_id,
                        native_reference=str(session_now["provider_reference"]), history_cursor=updated_cursor,
                        validity_digest=new_validity, compatibility_digest=compatibility_digest,
                        provenance={"execution_id": execution["id"], "mode": decision["mode"]})
            leases.finish(str(lease["id"]), token, generation, outcome=outcome,
                          reason=f"PROVIDER_{outcome}")
            self.wake_capacity_waits()
            self.progress_retirement(worker.id) if self.repository.query_one("SELECT 1 FROM worker_retirements WHERE worker_id=? AND state<>'COMPLETED'",(worker.id,)) else None
            return execution
        except Exception:
            current = leases.get(str(lease["id"]))
            if current["status"] in {"RESERVED", "ACTIVE"}:
                # Once a provider execution is bound, absence of a terminal
                # result is ambiguous.  Prelaunch failures are safe to release.
                ambiguous = bool(current.get("provider_execution_id"))
                leases.finish(str(lease["id"]), token, generation,
                    outcome="UNKNOWN" if ambiguous else "FAILED",
                    reason="HYBRID_EXECUTION_EXCEPTION")
                if not ambiguous:self.wake_capacity_waits()
            if 'worker' in locals() and self.repository.query_one("SELECT 1 FROM worker_retirements WHERE worker_id=? AND state<>'COMPLETED'",(worker.id,)):
                self.progress_retirement(worker.id)
            raise

    def create_session(self, project_id: str, agent_id: str, purpose: str, context_hash: str,
                       worker_query: str, workspace_id: str | None = None,
                       approval_policy: str | None = None) -> dict[str, Any]:
        item = self.get(worker_query)
        if item["status"] != "READY": raise ConflictError("worker no utilizable")
        plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        spec = self._spec(item, plugin, workspace_id, project_id)
        session_id, now = str(uuid.uuid4()), utc_now()
        with self.repository.transaction():
            current=self.repository.query_one("SELECT status FROM workers WHERE id=?",(item["id"],))
            if not current or current["status"]!="READY":raise ConflictError("worker no utilizable")
            self.repository.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, project_id, agent_id, item["id"], workspace_id, purpose, context_hash,
                 None, "CREATING", "{}", now, now))
        effective_policy = approval_policy or item["approval_policy"]
        if effective_policy not in {"manual","autonomous","restricted"}: raise ValidationError("política de aprobación no válida")
        try:
            result = self.launcher.invoke(spec, runtime_request(spec, "create_session", {"session_id": session_id, "context_hash": context_hash,
                "approval_policy": effective_policy, "runtime_config": item["configuration"]}))
            self.repository.execute("UPDATE provider_sessions SET provider_reference=?,status='ACTIVE',continuity_json=?,updated_at=? WHERE id=?",
                (result.get("provider_reference"), json.dumps({**result.get("continuity", {}),"approval_policy":effective_policy}), utc_now(), session_id))
        except OperationError:
            self.repository.execute("UPDATE provider_sessions SET status='UNKNOWN',updated_at=? WHERE id=?", (utc_now(), session_id)); raise
        return self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,)) or {}

    def continue_session(self, session_id: str, *, approval_policy: str | None = None) -> dict[str, Any]:
        session = self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,))
        if not session or session["status"] != "ACTIVE": raise ConflictError("sesión no continuable")
        item = self.get(str(session["worker_id"])); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if PluginCapability.SESSION_CONTINUATION.value not in item["capabilities"]:
            raise ConflictError("continuación de sesión no soportada")
        spec = replace(self._spec(item, plugin, session.get("workspace_id"), str(session["project_id"])), timeout=900)
        effective_policy=approval_policy or item["approval_policy"]
        result = self.launcher.invoke(spec, runtime_request(spec, "continue_session",
            {"provider_reference": session["provider_reference"], "approval_policy": effective_policy,
             "runtime_config": item["configuration"]}))
        self.repository.execute("UPDATE provider_sessions SET continuity_json=?,updated_at=? WHERE id=?",
            (json.dumps({"continued": bool(result.get("continued"))}), utc_now(), session_id))
        return self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,)) or {}

    def execute(self, session_id: str, idempotency_key: str, instructions: str,
                *, mode: str = "success", approval_timeout: int = 300,
                history_context: Mapping[str, Any] | None = None,
                lease_authorization: tuple[str, str, int] | None = None,
                approval_policy: str | None = None,
                expected_output_schema: Mapping[str, Any] | None = None) -> dict[str, Any]:
        existing = self.repository.query_one("SELECT * FROM provider_executions WHERE idempotency_key=?", (idempotency_key,))
        if existing: return existing
        session = self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,))
        if not session or session["status"] != "ACTIVE": raise ConflictError("sesión no utilizable")
        item = self.get(str(session["worker_id"])); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if item["status"]==WorkerStatus.RETIRED.value:raise ConflictError("worker retirado")
        if item["status"]==WorkerStatus.DRAINING.value:
            if not lease_authorization:raise ConflictError("worker DRAINING no admite ejecuciones nuevas")
            lease_id,lease_token,generation=lease_authorization
            authorized=self.repository.query_one("""SELECT l.id FROM agent_execution_leases l JOIN worker_retirements r ON r.worker_id=l.worker_id
                WHERE l.id=? AND l.lease_token=? AND l.generation=? AND l.worker_id=? AND l.status='ACTIVE' AND l.acquired_at<=r.requested_at""",
                (lease_id,lease_token,generation,item["id"]))
            if not authorized:raise ConflictError("la ejecución no precede a la retirada")
        if not 1 <= approval_timeout <= 840: raise ValueError("timeout de aprobación no válido")
        # Waiting for a human approval must not consume the execution budget.
        # The launcher needs enough wall-clock time for both phases because it
        # supervises the complete isolated runtime process.
        execution_timeout = 600
        spec = replace(self._spec(item, plugin, session.get("workspace_id"), str(session["project_id"])),
                       timeout=approval_timeout + execution_timeout + 30)
        effective_policy=approval_policy or item["approval_policy"]
        execution_id, now = str(uuid.uuid4()), utc_now()
        context=dict(history_context or {})
        history=HistoryService(self.repository)
        operation_key=str(context.get("conversation_key") or re.sub(r":attempt:\d+\Z","",idempotency_key))
        conversation=history.conversation(str(session["agent_id"]),operation_key,
            operation_type=str(context.get("operation_type") or session["purpose"]),
            issue_number=context.get("issue_number"),plan_revision_id=context.get("plan_revision_id"),
            task_id=context.get("task_id"))
        with self.repository.transaction():
            current_worker=self.repository.query_one("SELECT status FROM workers WHERE id=?",(item["id"],))
            if not current_worker or current_worker["status"]==WorkerStatus.RETIRED.value:raise ConflictError("worker retirado")
            if current_worker["status"]==WorkerStatus.DRAINING.value:
                if not lease_authorization:raise ConflictError("worker DRAINING no admite ejecuciones nuevas")
                lease_id,lease_token,generation=lease_authorization
                authorized=self.repository.query_one("""SELECT l.id FROM agent_execution_leases l JOIN worker_retirements r ON r.worker_id=l.worker_id
                    WHERE l.id=? AND l.lease_token=? AND l.generation=? AND l.worker_id=? AND l.status='ACTIVE' AND l.acquired_at<=r.requested_at""",
                    (lease_id,lease_token,generation,item["id"]))
                if not authorized:raise ConflictError("la ejecución no precede a la retirada")
            turn=history.begin_turn(str(conversation["id"]),worker_id=str(item["id"]),
                provider=str(item["plugin_id"]),prompt=instructions,
                requested_model=context.get("requested_model"),issue_number=context.get("issue_number"),
                plan_revision_id=context.get("plan_revision_id"),task_id=context.get("task_id"),
                attempt_id=context.get("attempt_id"),execution_id=execution_id,
                lease_id=context.get("lease_id"),fencing_generation=context.get("fencing_generation"),
                continuity_mode=context.get("continuity_mode"),native_handle_id=context.get("native_handle_id"),
                reconstruction_manifest_id=context.get("reconstruction_manifest_id"))
            self.repository.execute("INSERT INTO provider_executions VALUES(?,?,?,?,'RUNNING',NULL,NULL,NULL,'{}','{}',?,?)",
                (execution_id, session_id, item["id"], idempotency_key, now, now))
            if not lease_authorization:
                self.repository.execute("UPDATE workers SET active_executions=active_executions+1,updated_at=? WHERE id=?", (now, item["id"]))
            if lease_authorization:
                lease_id, lease_token, generation = lease_authorization
                AgentLeaseService(self.repository).assert_fence(lease_id, lease_token, generation,
                    worker_id=str(item["id"]))
                AgentLeaseService(self.repository).bind_execution(lease_id, lease_token, generation, execution_id)
        try:
            handoff_context={"execution_id":execution_id,"attempt_id":context.get("attempt_id"),
                "session_id":session_id,"worker_id":str(item["id"]),"workspace_id":session.get("workspace_id"),
                "lease_id":context.get("lease_id"),"fencing_generation":context.get("fencing_generation")}
            result = self.launcher.invoke(spec, runtime_request(spec, "execute", {"execution_id": execution_id,
                "session_id": session_id, "session_reference": session["provider_reference"],
                "instructions": instructions, "mode": mode, "approval_timeout": approval_timeout,
                "approval_policy": effective_policy,
                "expected_output_schema":dict(expected_output_schema) if expected_output_schema else None,
                "history_turn_id": turn["id"],
                "timeout": execution_timeout,
                "runtime_config": item["configuration"],"_vibecoder_handoff":handoff_context}))
            handoff=result.pop("_vibecoder_handoff",None)
            restoration=result.pop("_vibecoder_workspace_restoration",None)
            if handoff is not None:
                imported=ExecutionHandoffStore(self.repository).import_record(handoff,restoration)
                acknowledge=getattr(self.launcher,"acknowledge_handoff",None)
                if acknowledge is not None and acknowledge(str(imported["id"]),str(imported["content_hash"])):
                    ExecutionHandoffStore(self.repository).acknowledge(str(imported["id"]),str(imported["content_hash"]))
            if restoration and restoration.get("state")!="SUCCEEDED":
                outcome=ExecutionOutcome.UNKNOWN
                category=str(restoration.get("error_category") or "WORKSPACE_RESTORE_FAILED")
            else:
                outcome = ExecutionOutcome(str(result["outcome"]))
                category = result.get("error_category")
            for index,event in enumerate(result.get("history_events",())):
                if lease_authorization:
                    AgentLeaseService(self.repository).assert_fence(*lease_authorization,
                        worker_id=str(item["id"]), execution_id=execution_id)
                if not isinstance(event,Mapping): continue
                event_type=str(event.get("type","UNKNOWN_EVENT"))
                if event_type=="METRICS":
                    raw=event.get("payload",{}); translated={"input_tokens":raw.get("inputTokens"),
                        "output_tokens":raw.get("outputTokens"),"cached_input_tokens":raw.get("cachedInputTokens"),
                        "reasoning_tokens":raw.get("reasoningTokens"),"total_tokens":raw.get("totalTokens")}
                    history.metrics(str(turn["id"]),translated)
                else:
                    history.append(str(turn["id"]),event_type,"PROVIDER",event.get("payload",{}),
                        provider_event_type=str(event.get("provider_event_type","")),
                        deduplication_key=f"runtime:{index}:{event.get('provider_event_type','')}")
        except Exception as exc:
            category = (getattr(exc, "details", {}) or {}).get("category", type(exc).__name__)
            outcome = (ExecutionOutcome.FAILED if category in {"PRELAUNCH_REJECTED","WORKSPACE_PREPARE_FAILED"}
                       else ExecutionOutcome.UNKNOWN)
            if category=="PRELAUNCH_REJECTED":self._record_execution_phase(execution_id,1,"VALIDATION","FAILED",category)
            elif category=="WORKSPACE_PREPARE_FAILED":self._record_execution_phase(execution_id,1,"WORKSPACE_PREPARE","FAILED",category)
            else:self._record_execution_phase(execution_id,1,"LAUNCH_REQUESTED","UNKNOWN",str(category))
            result = {}
        already_finalized=None
        with self.repository.transaction():
            if lease_authorization:
                AgentLeaseService(self.repository).assert_fence(*lease_authorization,
                    worker_id=str(item["id"]), execution_id=execution_id)
            current = self.repository.query_one("SELECT state FROM provider_executions WHERE id=?", (execution_id,))
            if not current or current["state"] != "RUNNING":
                # Importing a durable handoff may already have finalized this
                # execution before the synchronous launcher response returns.
                # Capacity is a projection of active executions, never an
                # ownership flag of the response path that happened to win.
                self.repository.execute("UPDATE workers SET active_executions=(SELECT count(*) FROM provider_executions e "
                    "WHERE e.worker_id=workers.id AND e.state IN ('PENDING','RUNNING')),updated_at=? WHERE id=?",
                    (utc_now(),item["id"]))
                already_finalized=self.repository.query_one("SELECT * FROM provider_executions WHERE id=?",(execution_id,)) or {}
            elif result.get("provider_session_reference"):
                self.repository.execute("UPDATE provider_sessions SET provider_reference=?,updated_at=? WHERE id=?",
                    (result["provider_session_reference"], utc_now(), session_id))
            if already_finalized is None:
                self.repository.execute("UPDATE provider_executions SET state='FINISHED',outcome=?,provider_reference=?,error_category=?,result_json=?,updated_at=? WHERE id=?",
                    (outcome.value, result.get("provider_execution_reference"), category,
                     json.dumps(result.get("structured_result", {})), utc_now(), execution_id))
                self.repository.execute("UPDATE workers SET active_executions=(SELECT count(*) FROM provider_executions e "
                    "WHERE e.worker_id=workers.id AND e.state IN ('PENDING','RUNNING')),updated_at=? WHERE id=?",
                    (utc_now(), item["id"]))
        if already_finalized is not None:
            final_outcome=str(already_finalized.get("outcome") or "UNKNOWN")
            history.finish(str(turn["id"]),final_outcome,
                capture_status="UNKNOWN" if final_outcome=="UNKNOWN" else "COMPLETE",
                native_session_ref=result.get("provider_session_reference"),
                native_turn_ref=result.get("provider_execution_reference"),
                error={"category":already_finalized.get("error_category")} if already_finalized.get("error_category") else None)
            return already_finalized
        capture="UNKNOWN" if outcome is ExecutionOutcome.UNKNOWN else "COMPLETE"
        history.finish(str(turn["id"]),outcome.value,capture_status=capture,
            native_session_ref=result.get("provider_session_reference"),
            native_turn_ref=result.get("provider_execution_reference"),
            error={"category":category} if category else None)
        return self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,)) or {}

    def authentication_methods(self, query: str) -> dict[str, Any]:
        item = self.get(query); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if item["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:raise ConflictError("worker en retirada")
        spec = self._spec(item, plugin)
        return self.launcher.invoke(spec, runtime_request(spec, "authentication_methods",
            {"runtime_config": item["configuration"]}))

    def start_login(self, query: str, actor: str, *, timeout: float = 600.0) -> dict[str, Any]:
        item = self.get(query); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if item["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:raise ConflictError("worker en retirada")
        spec = replace(self._spec(item, plugin), timeout=timeout + 15)
        running = self.repository.query_one("SELECT id FROM worker_authentication_operations WHERE worker_id=? AND status='RUNNING'", (item["id"],))
        if running: return {"operation_id": running["id"], "status": "RUNNING", "changed": False}
        operation_id, now = str(uuid.uuid4()), utc_now()
        with self.repository.transaction():
            current=self.repository.query_one("SELECT status FROM workers WHERE id=?",(item["id"],))
            if not current or current["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:raise ConflictError("worker en retirada")
            self.repository.execute("INSERT INTO worker_authentication_operations VALUES(?,?,'RUNNING','{}',NULL,?,?)",
                (operation_id, item["id"], now, now))
        request = runtime_request(spec, "login", {"runtime_config": item["configuration"], "timeout": timeout})
        self._authentication_jobs[operation_id] = self._executor.submit(self.launcher.invoke, spec, request)
        self._audit(actor, "worker.login.start", item["id"], "SUCCEEDED", {"operation_id": operation_id})
        return {"operation_id": operation_id, "status": "RUNNING", "changed": True}

    def login_status(self, query: str, operation_id: str, actor: str) -> dict[str, Any]:
        item = self.get(query)
        row = self.repository.query_one("SELECT * FROM worker_authentication_operations WHERE id=? AND worker_id=?", (operation_id, item["id"]))
        if not row: raise NotFoundError("operación de autenticación no encontrada")
        future = self._authentication_jobs.get(operation_id)
        if row["status"] != "RUNNING" or future is None or not future.done():
            public = json.loads(row["public_json"])
            if row["status"] == "RUNNING" and future is not None:
                plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}"); spec = self._spec(item, plugin)
                try:
                    progress = self.launcher.invoke(spec, runtime_request(spec, "authentication_progress",
                        {"runtime_config": item["configuration"]}))
                    public = {k: v for k, v in progress.items() if k in {"display"}}
                except OperationError: pass
            return {"operation_id": operation_id, "status": row["status"], **public}
        try:
            result = future.result(); succeeded = result.get("outcome") == "SUCCEEDED"
            status = "SUCCEEDED" if succeeded else "FAILED"
            public = {k: v for k, v in result.items() if k in {"outcome", "display", "error_category"}}
            category = result.get("error_category")
        except Exception as exc:
            status, public, category = "FAILED", {"outcome": "FAILED"}, type(exc).__name__
        persisted = {k: v for k, v in public.items() if k in {"outcome", "error_category"}}
        self.repository.execute("UPDATE worker_authentication_operations SET status=?,public_json=?,error_category=?,updated_at=? WHERE id=?",
            (status, json.dumps(persisted), category, utc_now(), operation_id))
        self._authentication_jobs.pop(operation_id, None)
        if status == "SUCCEEDED":
            self._transition(item["id"], WorkerStatus.VERIFYING); worker = self.probe(item["id"], actor)
        else: worker = self.get(item["id"])
        self._audit(actor, "worker.login.finish", item["id"], status, {"category": category})
        return {"operation_id": operation_id, "status": status, **public, "worker": worker}

    def cancel_login(self, query: str, operation_id: str, actor: str) -> dict[str, Any]:
        item = self.get(query)
        row = self.repository.query_one("SELECT status FROM worker_authentication_operations WHERE id=? AND worker_id=?", (operation_id, item["id"]))
        if not row: raise NotFoundError("operación de autenticación no encontrada")
        if row["status"] != "RUNNING": return {"operation_id": operation_id, "status": row["status"], "changed": False}
        plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}"); spec = self._spec(item, plugin)
        result = self.launcher.invoke(spec, runtime_request(spec, "authentication_cancel", {"runtime_config": item["configuration"]}))
        if result.get("cancelled"):
            self.repository.execute("UPDATE worker_authentication_operations SET status='CANCELLED',updated_at=? WHERE id=?", (utc_now(), operation_id))
        self._audit(actor, "worker.login.cancel", item["id"], "SUCCEEDED", {"operation_id": operation_id})
        return {"operation_id": operation_id, "status": "CANCELLED" if result.get("cancelled") else "RUNNING", "changed": bool(result.get("cancelled"))}

    def logout(self, query: str, actor: str) -> dict[str, Any]:
        item = self.get(query); plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}")
        if item["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:raise ConflictError("worker en retirada")
        spec = self._spec(item, plugin)
        result = self.launcher.invoke(spec, runtime_request(spec, "logout", {"runtime_config": item["configuration"]}))
        if result.get("outcome") == "SUCCEEDED":
            self._set_status(item["id"], WorkerStatus.AUTHENTICATION_REQUIRED, "autenticación requerida", frozenset())
        self._audit(actor, "worker.logout", item["id"], str(result.get("outcome", "FAILED")), {})
        return {**result, "worker": self.get(item["id"])}

    def reconcile(self, execution_id: str, *, observed_outcome: str = "SUCCEEDED") -> dict[str, Any]:
        execution = self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,))
        if not execution: raise NotFoundError("ejecución no encontrada")
        if execution["outcome"] != "UNKNOWN": return execution
        item = self.get(str(execution["worker_id"])); capabilities = set(item["capabilities"])
        if PluginCapability.RECONCILIATION.value not in capabilities or not execution["provider_reference"]:
            raise ConflictError("el resultado UNKNOWN no puede reconciliarse automáticamente")
        plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}"); spec = self._spec(item, plugin)
        result = self.launcher.invoke(spec, runtime_request(spec, "observe", {"provider_reference": execution["provider_reference"], "observed_outcome": observed_outcome,
            "runtime_config": item["configuration"]}))
        outcome = ExecutionOutcome(str(result["outcome"]))
        self.repository.execute("UPDATE provider_executions SET outcome=?,result_json=?,reconciliation_json=?,updated_at=? WHERE id=?",
            (outcome.value, json.dumps(result.get("structured_result", {})), json.dumps({"observed": True}), utc_now(), execution_id))
        if self.repository.query_one("SELECT 1 FROM worker_retirements WHERE worker_id=? AND state<>'COMPLETED'",(execution["worker_id"],)):
            self.progress_retirement(str(execution["worker_id"]))
        return self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,)) or {}

    def cancel(self, execution_id: str, *, mode: str = "success") -> dict[str, Any]:
        execution = self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,))
        if not execution: raise NotFoundError("ejecución no encontrada")
        item = self.get(str(execution["worker_id"])); capabilities = set(item["capabilities"])
        if PluginCapability.CANCELLATION.value not in capabilities: raise ConflictError("cancelación no soportada")
        if not execution["provider_reference"]: raise ConflictError("ejecución sin referencia cancelable")
        plugin = self.plugins.resolve(f"{item['plugin_id']}@{item['plugin_version']}"); spec = self._spec(item, plugin)
        result = self.launcher.invoke(spec, runtime_request(spec, "cancel", {"provider_reference": execution["provider_reference"], "mode": mode,
            "runtime_config": item["configuration"]}))
        self.repository.execute("UPDATE provider_executions SET outcome=?,updated_at=? WHERE id=?", (result["outcome"], utc_now(), execution_id))
        return self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,)) or {}

    def _spec(self, item: Mapping[str, Any], plugin: RegisteredPlugin,
              workspace_id: str | None = None, project_id: str | None = None) -> RuntimeLaunchSpec:
        workspace = None
        if workspace_id:
            row = self.repository.query_one("SELECT path,project_id FROM workspaces WHERE id=?", (workspace_id,))
            if not row: raise NotFoundError("workspace no encontrado")
            if project_id is not None and row["project_id"] != project_id:
                raise ConflictError("workspace no pertenece al proyecto de la sesión")
            workspace = Path(str(row["path"])).absolute()
            if workspace.is_symlink() or not workspace.is_dir():
                raise OperationError("workspace asignado inseguro o no disponible")
        assert plugin.runtime
        return RuntimeLaunchSpec(str(item["id"]), str(item["unix_user"]), str(plugin.runtime["module"]),
                                 Path(str(item["storage_path"])).absolute(), workspace)

    def _set_status(self, worker_id: str, status: WorkerStatus, error: str | None, capabilities: frozenset[PluginCapability]) -> None:
        now = utc_now()
        with self.repository.transaction():
            current=self.repository.query_one("SELECT status FROM workers WHERE id=?",(worker_id,))
            if not current:raise NotFoundError("worker no encontrado")
            if current["status"] in {WorkerStatus.DRAINING.value,WorkerStatus.RETIRED.value}:return
            self.repository.execute("UPDATE workers SET status=?,last_checked_at=?,last_error=?,updated_at=? WHERE id=?", (status.value, now, error, now, worker_id))
            self.repository.execute("DELETE FROM worker_capabilities WHERE worker_id=?", (worker_id,))
            for capability in capabilities:
                self.repository.execute("INSERT INTO worker_capabilities VALUES(?,?,?)", (worker_id, capability.value, now))
        if status is WorkerStatus.READY:self.wake_capacity_waits()

    def _transition(self, worker_id: str, requested: WorkerStatus) -> None:
        row = self.repository.query_one("SELECT status FROM workers WHERE id=?", (worker_id,))
        if not row: raise NotFoundError("worker no encontrado")
        current = WorkerStatus(str(row["status"]))
        if current == requested: return
        if requested not in _TRANSITIONS[current]: raise InvalidTransition("worker", current.value, requested.value)
        self.repository.execute("UPDATE workers SET status=?,updated_at=? WHERE id=?", (requested.value, utc_now(), worker_id))

    def _probe_record(self, worker_id: str, status: str, capabilities: Any, category: Any) -> None:
        self.repository.execute("INSERT INTO worker_probes VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), worker_id, status, json.dumps(sorted(x.value if isinstance(x, PluginCapability) else str(x) for x in capabilities)), category, utc_now()))

    def _automatic_name(self, plugin_id: str) -> str:
        existing = {str(x["name"]).casefold() for x in self.repository.query_all("SELECT name FROM workers")}
        index = 1
        while f"{plugin_id}-{index}".casefold() in existing: index += 1
        return f"{plugin_id}-{index}"

    def _public(self, row: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(row); result["configuration"] = json.loads(result.pop("config_json"))
        if result.get("blockers_json") is not None:result["retirement_blockers"]=json.loads(result.pop("blockers_json"))
        result["administrative_state"]=("RETIRED" if result.get("retirement_state")=="COMPLETED" or result.get("status")==WorkerStatus.RETIRED.value else "DRAINING" if result.get("retirement_id") or result.get("status")==WorkerStatus.DRAINING.value else "ACTIVE")
        result["operational_availability"]=str(result["status"])
        result["capabilities"] = [x["capability"] for x in self.repository.query_all("SELECT capability FROM worker_capabilities WHERE worker_id=? ORDER BY capability", (row["id"],))]
        return result

    def _domain(self, item: Mapping[str, Any]) -> Worker:
        return Worker(str(item["id"]), str(item["name"]), str(item["plugin_id"]), str(item["plugin_version"]),
            WorkerStatus(str(item["status"])), item["configuration"], (), str(item["storage_path"]),
            frozenset(PluginCapability(x) for x in item["capabilities"]), int(item["concurrency_limit"]),
            int(item["active_executions"]), item.get("last_checked_at"), item.get("last_error"))

    def _audit(self, actor: str, operation: str, target: str, result: str, detail: Mapping[str, Any]) -> None:
        self.repository.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), actor, operation, "worker", target, result, json.dumps(dict(detail)), utc_now()))
