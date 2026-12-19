"""Conservative administrative inspection and recovery of uncertain work."""
from __future__ import annotations

import json
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Mapping

from .errors import ConflictError, NotFoundError, ValidationError
from .history import HistoryRedactor
from .sqlite import SQLiteRepository


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class EvidenceState(StrEnum):
    CONFIRMED = "CONFIRMED"
    NOT_CONFIRMED = "NOT_CONFIRMED"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True)
class Evidence:
    kind: str
    state: EvidenceState
    source: str
    reason: str
    identity: str | None = None
    generation: int | None = None
    scope: str | None = None
    details: Mapping[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {"kind": self.kind, "state": self.state.value, "source": self.source,
                "reason": self.reason, "identity": self.identity,
                "generation": self.generation, "scope": self.scope,
                "details": dict(self.details or {})}


class RecoveryService:
    """Correlate uncertainty and apply fenced, audited administrative choices."""

    def __init__(self, repository: SQLiteRepository, *, scheduler: Any = None,
                 workers: Any = None):
        self.repository = repository
        self.scheduler = scheduler
        self.workers = workers

    def _task(self, query: str) -> dict[str, Any]:
        rows = self.repository.query_all("""SELECT t.*,i.project_id,i.issue_number,
            a.identifier agent_identifier,c.id plan_id,c.sequence plan_sequence,c.state plan_state,
            p.revision plan_revision FROM tasks t
            JOIN issue_workflows i ON i.id=t.issue_id
            JOIN agents a ON a.id=t.agent_id
            JOIN plan_revisions p ON p.id=t.plan_revision_id
            JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id
            JOIN plan_cycles c ON c.id=pc.plan_id
            WHERE t.id=? OR t.visible_ref=? COLLATE NOCASE""", (query, query))
        exact = [row for row in rows if row["id"] == query]
        if exact:
            return exact[0]
        if not rows:
            raise NotFoundError("tarea no encontrada")
        if len(rows) != 1:
            raise ConflictError("nombre de tarea ambiguo; utilice el UUID completo")
        return rows[0]

    def _correlated(self, task: Mapping[str, Any]) -> dict[str, Any]:
        attempt = self.repository.query_one("""SELECT * FROM workflow_attempts
            WHERE operation_kind='TASK' AND operation_id=? ORDER BY attempt_number DESC LIMIT 1""",
            (task["id"],))
        run = self.repository.query_one("SELECT * FROM task_runs WHERE task_id=?", (task["id"],))
        execution_id = (attempt or {}).get("provider_execution_id") or (run or {}).get("execution_id")
        execution = self.repository.query_one("SELECT * FROM provider_executions WHERE id=?", (execution_id,)) if execution_id else None
        session_id = (attempt or {}).get("session_id") or (run or {}).get("session_id") or (execution or {}).get("session_id")
        session = self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,)) if session_id else None
        lease = None
        if execution_id:
            lease = self.repository.query_one("SELECT * FROM agent_execution_leases WHERE provider_execution_id=?", (execution_id,))
        if not lease and attempt:
            lease = self.repository.query_one("SELECT * FROM agent_execution_leases WHERE attempt_id=? ORDER BY generation DESC LIMIT 1", (attempt["id"],))
        worker_id = (lease or {}).get("worker_id") or (session or {}).get("worker_id") or (execution or {}).get("worker_id")
        worker = self.repository.query_one("SELECT id,name,status FROM workers WHERE id=?", (worker_id,)) if worker_id else None
        workspace_id = (attempt or {}).get("workspace_id") or (run or {}).get("workspace_id") or (session or {}).get("workspace_id")
        workspace = self.repository.query_one("SELECT id,status,base_sha,purpose,path FROM workspaces WHERE id=?", (workspace_id,)) if workspace_id else None
        external = self.repository.query_all("SELECT id,kind,status,remote_reference,reconciliation_json FROM external_operations WHERE source_type='task' AND source_id=? ORDER BY created_at", (task["id"],))
        barriers = self.repository.query_all("SELECT id,reason,status,created_at FROM recovery_barriers WHERE status='ACTIVE' AND (? IS NULL OR reason LIKE '%'||?||'%')", (execution_id, execution_id)) if execution_id else []
        handles = self.repository.query_all("""SELECT id,worker_id,availability,logical_status,created_generation,
            invalidated_at,invalidation_reason FROM native_session_handles WHERE agent_id=?
            AND (? IS NULL OR worker_id=?) ORDER BY created_at DESC""", (task["agent_id"], worker_id, worker_id))
        handoff=self.repository.query_one("""SELECT id,format_version,execution_id,attempt_id,workspace_id,lease_id,
            fencing_generation,confirmed_phase,runtime_outcome,provider_reference,content_hash,import_state,
            captured_at,imported_at,acknowledged_at FROM runtime_result_handoffs WHERE execution_id=?""",
            (execution_id,)) if execution_id else None
        restoration=self.repository.query_one("""SELECT id,handoff_id,execution_id,workspace_id,generation,state,
            attempt_count,error_category,started_at,completed_at,updated_at FROM workspace_restorations
            WHERE execution_id=? ORDER BY generation DESC LIMIT 1""",(execution_id,)) if execution_id else None
        phases=self.repository.query_all("""SELECT sequence,phase,evidence_state,category,observed_at
            FROM execution_phase_evidence WHERE execution_id=? ORDER BY sequence""",(execution_id,)) if execution_id else []
        return {"attempt": attempt, "run": run, "execution": execution, "session": session,
                "lease": lease, "worker": worker, "workspace": workspace,
                "external_operations": external, "barriers": barriers, "handles": handles,
                "runtime_result_handoff":handoff,"workspace_restoration":restoration,
                "execution_phases":phases}

    def _evidence(self, task: Mapping[str, Any], related: Mapping[str, Any]) -> list[Evidence]:
        execution, lease, worker = related["execution"], related["lease"], related["worker"]
        external = related["external_operations"]
        possible_start = bool(execution and (execution.get("provider_reference") or execution.get("state") != "PENDING"))
        pre_provider = bool(execution and execution.get("outcome") == "UNKNOWN" and
                            not execution.get("provider_reference") and
                            str(execution.get("error_category") or "") in {
                                "WORKER_UNAVAILABLE", "WORKER_SELECTION_FAILED", "PRIVILEGED_WORKSPACE_FAILED"})
        if not execution:
            start = Evidence("PROVIDER_START", EvidenceState.UNKNOWN,
                             "sqlite", "la ausencia de una fila no demuestra que el proveedor no comenzara")
        elif pre_provider:
            start = Evidence("PROVIDER_START", EvidenceState.NOT_CONFIRMED, "provider_execution",
                             "la categoría pre-proveedor y la ausencia de referencia demuestran que no comenzó",
                             str(execution["id"]))
        elif possible_start:
            start = Evidence("PROVIDER_START", EvidenceState.UNKNOWN, "provider_execution",
                             "la ejecución pudo comenzar y no existe resultado concluyente", str(execution["id"]))
        else:
            start = Evidence("PROVIDER_START", EvidenceState.UNKNOWN, "provider_execution",
                             "la ausencia de respuesta no demuestra ausencia de inicio", str(execution["id"]))
        process_observation: Mapping[str, Any] | None = None
        process_error: str | None = None
        if worker and worker["status"] != "RETIRED" and self.workers is not None:
            try: process_observation=self.workers.inspect_processes(str(worker["id"]))
            except Exception as exc: process_error=type(exc).__name__
        if pre_provider:
            termination = Evidence("TERMINATION", EvidenceState.CONFIRMED, "provider_execution",
                                   "fallo clasificado antes del inicio del proveedor", str(execution["id"]))
        elif worker and worker["status"] == "RETIRED":
            termination = Evidence("TERMINATION", EvidenceState.CONFIRMED, "worker_retirement",
                                   "el worker completó su retirada durable", str(worker["id"]))
        elif process_observation and process_observation.get("identity_confirmed") and process_observation.get("termination_confirmed"):
            termination = Evidence("TERMINATION", EvidenceState.CONFIRMED, "privileged_worker_inspection",
                                   "la identidad Unix dedicada no tiene procesos ni unidades activas", str(worker["id"]),
                                   details={"active_unit_count":int(process_observation.get("active_unit_count",0)),
                                            "process_count":int(process_observation.get("process_count",0)),
                                            "privileged_operation_count":int(process_observation.get("privileged_operation_count",0))})
        elif process_observation and process_observation.get("identity_confirmed"):
            termination = Evidence("TERMINATION", EvidenceState.NOT_CONFIRMED, "privileged_worker_inspection",
                                   "la identidad Unix dedicada conserva procesos o unidades activas", str(worker["id"]),
                                   details={"active_unit_count":int(process_observation.get("active_unit_count",0)),
                                            "process_count":int(process_observation.get("process_count",0)),
                                            "privileged_operation_count":int(process_observation.get("privileged_operation_count",0))})
        elif lease and lease["status"] in {"ACTIVE", "RESERVED"}:
            termination = Evidence("TERMINATION", EvidenceState.NOT_CONFIRMED, "agent_lease",
                                   "existe un lease capaz de continuar", str(lease["id"]), int(lease["generation"]))
        else:
            termination = Evidence("TERMINATION", EvidenceState.UNKNOWN, "persisted_state",
                                   "la inspección no está disponible; lease expirado o desconexión no prueban terminación",
                                   details={"inspection_error":process_error} if process_error else None)
        ambiguous = [op["id"] for op in external if op["status"] == "UNKNOWN"]
        effects = Evidence("EXTERNAL_EFFECTS", EvidenceState.UNKNOWN if ambiguous else EvidenceState.NOT_CONFIRMED,
                           "external_operations", "existen publicaciones ambiguas" if ambiguous else
                           "el ledger no contiene operaciones externas ambiguas",
                           details={"ambiguous_operation_ids": ambiguous})
        workspace=related.get("workspace")
        if not workspace:
            local_git=Evidence("LOCAL_GIT",EvidenceState.NOT_APPLICABLE,"workspace","no existe workspace correlacionado")
        else:
            try:
                head=subprocess.run(("git","-C",str(workspace["path"]),"rev-parse","--verify","HEAD"),
                    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,check=False,timeout=10)
                status=subprocess.run(("git","-C",str(workspace["path"]),"status","--porcelain=v1","--untracked-files=all"),
                    stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,check=False,timeout=10)
                if head.returncode or status.returncode:raise RuntimeError("git inspection failed")
                local_git=Evidence("LOCAL_GIT",EvidenceState.CONFIRMED,"git_workspace",
                    "workspace observado; sus efectos locales se conservan y no se reutilizan ciegamente",str(workspace["id"]),
                    details={"head_sha":head.stdout.strip(),"dirty_entry_count":len(status.stdout.splitlines())})
            except Exception as exc:
                local_git=Evidence("LOCAL_GIT",EvidenceState.UNKNOWN,"git_workspace",
                    "no se pudo verificar el workspace correlacionado",str(workspace["id"]),details={"inspection_error":type(exc).__name__})
        fence = Evidence("FENCING", EvidenceState.CONFIRMED if lease else EvidenceState.NOT_APPLICABLE,
                         "agent_execution_leases", "la generación se invalidará atómicamente" if lease else
                         "no existe lease que invalidar", (str(lease["id"]) if lease else None),
                         (int(lease["generation"]) if lease else None))
        plan = Evidence("WORKFLOW", EvidenceState.NOT_CONFIRMED if task["plan_state"] in {"CANCELLED", "COMPLETED"} else EvidenceState.CONFIRMED,
                        "plan_cycles", f"estado del plan: {task['plan_state']}", str(task["plan_id"]))
        return [start, termination, effects, local_git, fence, plan]

    def inspect_task(self, query: str) -> dict[str, Any]:
        task = self._task(query); related = self._correlated(task); evidence = self._evidence(task, related)
        attempt, run, execution, session, lease = (related[k] for k in ("attempt", "run", "execution", "session", "lease"))
        capacity_wait=self.repository.query_one("""SELECT c.* FROM capacity_waits c JOIN scheduled_jobs j ON j.id=c.job_id
            WHERE j.kind='EXECUTE_TASK' AND j.source_id=? ORDER BY c.updated_at DESC LIMIT 1""",(task["id"],))
        capacity_reservation=self.repository.query_one("""SELECT id,job_id,worker_id,status,created_at,consumed_at,
            released_at,release_reason FROM worker_capacity_reservations WHERE task_id=?
            ORDER BY created_at DESC LIMIT 1""",(task["id"],))
        actions: dict[str, dict[str, Any]] = {}
        ambiguous = any(e.kind == "EXTERNAL_EFFECTS" and e.state is EvidenceState.UNKNOWN for e in evidence)
        local_unknown = any(e.kind == "LOCAL_GIT" and e.state is EvidenceState.UNKNOWN for e in evidence)
        terminated = any(e.kind == "TERMINATION" and e.state is EvidenceState.CONFIRMED for e in evidence)
        auto = any(e.kind == "PROVIDER_START" and e.state is EvidenceState.NOT_CONFIRMED for e in evidence) and terminated and not ambiguous and not local_unknown
        for action in ("reconcile", "retry", "fail", "cancel"):
            allowed = (auto if action == "reconcile" else terminated and not ambiguous and not local_unknown)
            if action == "cancel": allowed = allowed and task["plan_state"] not in {"CANCELLED", "COMPLETED"}
            if action in {"retry", "fail"}: allowed = allowed and task["plan_state"] == "MATERIALIZED"
            actions[action] = {"allowed": allowed, "reason": "comprobaciones satisfechas" if allowed else
                               "falta terminación confirmada, coherencia del plan o ausencia de efectos ambiguos"}
        return {"kind": "TASK_RECOVERY_INSPECTION", "observed_at": _now(),
                "task": {k: task.get(k) for k in ("id","visible_ref","project_id","issue_number","plan_revision_id","plan_revision","plan_id","plan_sequence","plan_state","agent_id","agent_identifier","agent_revision","status")},
                "dependencies": self.repository.query_all("SELECT depends_on_task_id FROM task_dependencies WHERE task_id=? ORDER BY depends_on_task_id", (task["id"],)),
                "attempt": self._safe_attempt(attempt), "run": self._safe_run(run),
                "execution": self._safe_execution(execution), "session": self._safe_session(session),
                "lease": self._safe_lease(lease), "worker": related["worker"],
                "workspace": self._safe_workspace(related["workspace"]), "handles": related["handles"],
                "runtime_result_handoff":related["runtime_result_handoff"],
                "workspace_restoration":related["workspace_restoration"],
                "execution_phases":related["execution_phases"],
                "capacity_wait": capacity_wait, "capacity_reservation": capacity_reservation,
                "external_operations": related["external_operations"], "barriers": related["barriers"],
                "evidence": [item.public() for item in evidence], "actions": actions,
                "resolutions": self.list_resolutions(task_id=str(task["id"]))["resolutions"]}

    def reconcile_task(self, query: str, actor: str) -> dict[str, Any]:
        if self.scheduler is not None and getattr(self.scheduler, "workflows", None) is not None:
            self.scheduler.workflows.reconcile_unknown()
            self.scheduler.workflows.reconcile_incomplete_tasks()
        inspection = self.inspect_task(query); task = inspection["task"]
        if not inspection["actions"]["reconcile"]["allowed"]:
            return {"changed": False, "result": "UNCHANGED_UNKNOWN", "inspection": inspection}
        return self._apply_task_resolution(task, "RETRY", "reconciliación automática pre-proveedor",
                                           actor, inspection, automatic=True)

    def resolve_task(self, query: str, resolution: str, reason: str, actor: str,
                     request_key: str) -> dict[str, Any]:
        resolution = resolution.upper()
        if resolution not in {"RETRY", "FAIL", "CANCEL"}:
            raise ValidationError("resolución no permitida")
        reason = str(HistoryRedactor().redact(reason.strip()).value)
        if not reason or len(reason) > 1000:
            raise ValidationError("el motivo es obligatorio y debe tener como máximo 1000 caracteres")
        existing = self.repository.query_one("SELECT * FROM administrative_resolutions WHERE request_key=?", (request_key,))
        if existing:
            return self.get_resolution(str(existing["id"]))
        inspection = self.inspect_task(query); action = resolution.casefold()
        if not inspection["actions"][action]["allowed"]:
            return self._reject_task_resolution(inspection["task"], resolution, reason, actor, request_key, inspection)
        return self._apply_task_resolution(inspection["task"], resolution, reason, actor, inspection,
                                           request_key=request_key)

    def _apply_task_resolution(self, task: Mapping[str, Any], resolution: str, reason: str,
                               actor: str, inspection: Mapping[str, Any], *, automatic: bool = False,
                               request_key: str | None = None) -> dict[str, Any]:
        # External and workspace observations can become stale between inspect
        # and application. Repeat every mandatory check immediately before CAS.
        inspection=self.inspect_task(str(task["id"]))
        if automatic:
            if not inspection["actions"]["reconcile"]["allowed"]:
                return {"changed":False,"result":"UNCHANGED_UNKNOWN","inspection":inspection}
        elif not inspection["actions"][resolution.casefold()]["allowed"]:
            return self._reject_task_resolution(task,resolution,reason,actor,
                request_key or f"rejected:{task['id']}:{uuid.uuid4()}",inspection)
        resolution_id = str(uuid.uuid4()); request_key = request_key or f"auto:{task['id']}:{resolution_id}"
        now = _now(); attempt = inspection.get("attempt") or {}; run = inspection.get("run") or {}
        lease = inspection.get("lease") or {}; session = inspection.get("session") or {}
        before = {"task": task["status"], "attempt": attempt.get("status"), "run": run.get("status"),
                  "lease": lease.get("status"), "session": session.get("status")}
        with self.repository.transaction():
            current = self._task(str(task["id"]))
            if current["status"] != task["status"] or current["plan_state"] != task["plan_state"]:
                raise ConflictError("el estado cambió durante la recuperación; repita la inspección")
            self.repository.execute("""INSERT INTO administrative_resolutions
                (id,request_key,entity_type,entity_id,project_id,task_id,attempt_id,run_id,session_id,lease_id,worker_id,
                 actor,resolution,reason,status,uncertainty_residual,state_before_json,state_after_json,generation_before,
                 generation_after,effects_json,error_category,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,NULL,? ,NULL,?,?,NULL)""",
                (resolution_id,request_key,"TASK",task["id"],task["project_id"],task["id"],attempt.get("id"),run.get("id"),
                 session.get("id"),lease.get("id"),(inspection.get("worker") or {}).get("id"),actor,resolution,reason,"PENDING",
                 0 if automatic else 1,_json(before),lease.get("generation"),_json({"automatic":automatic}),now,now))
            self._insert_checks(resolution_id, inspection["evidence"])
            generation_after = self._invalidate_lease(lease, actor, now)
            execution=inspection.get("execution") or {}
            if execution.get("id") and execution.get("outcome")=="UNKNOWN":
                category="RECONCILED_PRE_PROVIDER" if automatic else "ADMINISTRATIVELY_RESOLVED_UNKNOWN"
                self.repository.execute("UPDATE provider_executions SET outcome='FAILED',error_category=?,reconciliation_json=?,updated_at=? WHERE id=? AND outcome='UNKNOWN'",
                    (category,_json({"resolution_id":resolution_id,"historical_outcome":"UNKNOWN","automatic":automatic}),now,execution["id"]))
            if attempt.get("id") and attempt.get("status")=="UNKNOWN":
                self.repository.execute("UPDATE workflow_attempts SET status='FAILED',failure_class='AMBIGUOUS',error_category=?,updated_at=? WHERE id=? AND status='UNKNOWN'",
                    ("RECONCILED_PRE_PROVIDER" if automatic else "ADMINISTRATIVELY_RESOLVED_UNKNOWN",now,attempt["id"]))
            if session.get("id") and session.get("status") in {"CREATING","ACTIVE","UNKNOWN"}:
                self.repository.execute("UPDATE provider_sessions SET status='INVALID',updated_at=? WHERE id=?", (now,session["id"]))
                self.repository.execute("UPDATE native_session_handles SET availability='INVALID',logical_status='INVALID',invalidated_at=?,invalidation_reason=? WHERE agent_id=? AND worker_id=? AND invalidated_at IS NULL", (now,"ADMINISTRATIVE_RECOVERY",task["agent_id"],session.get("worker_id")))
            if run.get("id"):
                self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=? AND status='UNKNOWN'", (now,run["id"]))
            if resolution == "RETRY":
                self.repository.execute("UPDATE tasks SET status='PENDING',updated_at=? WHERE id=?", (now,task["id"]))
                self._schedule_task(task, resolution_id, now)
            elif resolution == "FAIL":
                self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?", (now,task["id"]))
            else:
                self._cancel_plan(task, now)
            self._clear_correlated_barriers(inspection, actor, now)
            if resolution == "CANCEL" and not self.repository.query_one("""SELECT 1 FROM task_runs tr
                JOIN tasks t ON t.id=tr.task_id JOIN plan_revision_cycles pc ON pc.plan_revision_id=t.plan_revision_id
                WHERE pc.plan_id=? AND tr.status IN ('PREPARING','RUNNING','UNKNOWN')""",(task["plan_id"],)) and not self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE'"):
                self.repository.execute("UPDATE plan_cycles SET state='CANCELLED',updated_at=? WHERE id=? AND state='CANCELLING'",(now,task["plan_id"]))
            after = {"task": "PENDING" if resolution == "RETRY" else "FAILED" if resolution == "FAIL" else "CANCELLED",
                     "scheduler_continues": resolution == "RETRY"}
            changed = self.repository.connection.execute("""UPDATE administrative_resolutions SET status='APPLIED',
                state_after_json=?,generation_after=?,updated_at=?,completed_at=? WHERE id=? AND status='PENDING'""",
                (_json(after),generation_after,now,now,resolution_id))
            if changed.rowcount != 1:
                raise ConflictError("la resolución perdió su compare-and-swap")
        return self.get_resolution(resolution_id)

    def _reject_task_resolution(self, task: Mapping[str, Any], resolution: str, reason: str,
                                actor: str, request_key: str, inspection: Mapping[str, Any]) -> dict[str, Any]:
        rid, now = str(uuid.uuid4()), _now()
        with self.repository.transaction():
            self.repository.execute("""INSERT INTO administrative_resolutions
                (id,request_key,entity_type,entity_id,project_id,task_id,actor,resolution,reason,status,
                 uncertainty_residual,state_before_json,effects_json,error_category,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,'REJECTED',1,?,?, 'SAFETY_CHECK_FAILED',?,?,?)""",
                (rid,request_key,"TASK",task["id"],task["project_id"],task["id"],actor,resolution,reason,
                 _json({"task":task["status"]}),_json({}),now,now,now))
            self._insert_checks(rid, inspection["evidence"])
        return self.get_resolution(rid)

    def inspect_session(self, session_id: str) -> dict[str, Any]:
        session = self.repository.query_one("SELECT * FROM provider_sessions WHERE id=?", (session_id,))
        if not session: raise NotFoundError("sesión no encontrada")
        executions = self.repository.query_all("SELECT id,state,outcome,provider_reference,error_category,updated_at FROM provider_executions WHERE session_id=? ORDER BY created_at", (session_id,))
        leases = self.repository.query_all("SELECT id,status,generation,provider_execution_id,released_at,release_reason FROM agent_execution_leases WHERE worker_id=? AND agent_id=? ORDER BY generation", (session["worker_id"],session["agent_id"]))
        handles = self.repository.query_all("SELECT id,availability,logical_status,created_generation,invalidated_at,invalidation_reason FROM native_session_handles WHERE worker_id=? AND agent_id=? ORDER BY created_at", (session["worker_id"],session["agent_id"]))
        worker = self.repository.query_one("SELECT id,name,status FROM workers WHERE id=?", (session["worker_id"],))
        task_rows=self.repository.query_all("""SELECT DISTINCT operation_id task_id FROM workflow_attempts
            WHERE session_id=? AND operation_kind='TASK' UNION SELECT DISTINCT task_id FROM task_runs WHERE session_id=?""",(session_id,session_id))
        task_ids=[str(row["task_id"]) for row in task_rows]
        external=[]
        if task_ids:
            marks=','.join('?' for _ in task_ids)
            external=self.repository.query_all(f"SELECT id,kind,source_id,status,remote_reference FROM external_operations WHERE source_type='task' AND source_id IN ({marks}) ORDER BY created_at",task_ids)
        active = any(e["state"] != "FINISHED" for e in executions) or any(l["status"] in {"ACTIVE","RESERVED"} for l in leases)
        pre_provider_categories={"WORKER_UNAVAILABLE","WORKER_SELECTION_FAILED","PRIVILEGED_WORKSPACE_FAILED"}
        uncertain=[e for e in executions if e["outcome"]=="UNKNOWN"]
        pre_provider=bool(uncertain) and all(not e.get("provider_reference") and e.get("error_category") in pre_provider_categories for e in uncertain)
        ambiguous = any(e["outcome"] == "UNKNOWN" and not (not e.get("provider_reference") and e.get("error_category") in pre_provider_categories) for e in executions)
        external_ambiguous=any(item["status"]=="UNKNOWN" for item in external)
        process_observation=None;process_error=None
        if worker and worker["status"]!="RETIRED" and self.workers is not None:
            try:process_observation=self.workers.inspect_processes(str(worker["id"]))
            except Exception as exc:process_error=type(exc).__name__
        process_terminated=bool(process_observation and process_observation.get("identity_confirmed") and process_observation.get("termination_confirmed"))
        process_active=bool(process_observation and process_observation.get("identity_confirmed") and not process_observation.get("termination_confirmed"))
        terminated=(not active and pre_provider) or bool(worker and worker["status"]=="RETIRED" and not active) or (not active and process_terminated)
        termination_reason=("sesión aún activa" if active else "fallo pre-proveedor demostrado" if pre_provider else
            "terminación confirmada por retirada durable" if worker and worker["status"]=="RETIRED" else
            "la identidad Unix dedicada no tiene procesos ni unidades activas" if process_terminated else
            "la identidad Unix dedicada conserva procesos o unidades activas" if process_active else
            "evidencia insuficiente")
        termination_state=EvidenceState.NOT_CONFIRMED if active or process_active else EvidenceState.CONFIRMED if terminated else EvidenceState.UNKNOWN
        return {"kind":"SESSION_RECOVERY_INSPECTION","observed_at":_now(),"session":self._safe_session(session),
                "worker":worker,"executions":executions,"leases":leases,"handles":handles,"task_ids":task_ids,"external_operations":external,
                "evidence":[Evidence("TERMINATION",termination_state,"privileged_worker_inspection" if process_observation else "persisted_state",termination_reason,
                            details={"active_unit_count":int(process_observation.get("active_unit_count",0)),"process_count":int(process_observation.get("process_count",0)),"privileged_operation_count":int(process_observation.get("privileged_operation_count",0))} if process_observation else ({"inspection_error":process_error} if process_error else None)).public(),
                            Evidence("HISTORICAL_EXECUTION",EvidenceState.UNKNOWN if ambiguous else EvidenceState.NOT_CONFIRMED,"provider_executions","el inicio o resultado histórico permanece incierto" if ambiguous else "sin ejecución histórica ambigua observada").public(),
                            Evidence("EXTERNAL_EFFECTS",EvidenceState.UNKNOWN if external_ambiguous else EvidenceState.NOT_CONFIRMED,"external_operations","existe una publicación remota ambigua" if external_ambiguous else "sin publicación remota ambigua correlacionada",details={"ambiguous_operation_ids":[item["id"] for item in external if item["status"]=="UNKNOWN"]}).public()],
                "reconcile_allowed": bool(terminated and pre_provider and not ambiguous),
                "administrative_invalidation_allowed":bool(terminated and not external_ambiguous)}

    def reconcile_session(self, session_id: str, actor: str, request_key: str) -> dict[str, Any]:
        view = self.inspect_session(session_id)
        if not view["reconcile_allowed"]:
            return {"changed":False,"result":"UNCHANGED_UNKNOWN","inspection":view}
        now=_now(); session=view["session"]; rid=str(uuid.uuid4())
        with self.repository.transaction():
            self.repository.execute("""INSERT INTO administrative_resolutions
                (id,request_key,entity_type,entity_id,project_id,session_id,worker_id,actor,resolution,reason,status,
                 uncertainty_residual,state_before_json,effects_json,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,'reconciliación automática de sesión','APPLIED',0,?,?, ?,?,?)""",
                (rid,request_key,"SESSION",session_id,session["project_id"],session_id,session["worker_id"],actor,
                 "INVALIDATE_SESSION",_json({"session":session["status"]}),_json({}),now,now,now))
            self._insert_checks(rid,view["evidence"])
            for execution in view["executions"]:
                if execution["outcome"]=="UNKNOWN":
                    self.repository.execute("UPDATE provider_executions SET outcome='FAILED',error_category='RECONCILED_PRE_PROVIDER',reconciliation_json=?,updated_at=? WHERE id=? AND outcome='UNKNOWN'",(_json({"resolution_id":rid,"kind":"CONFIRMED_PRE_PROVIDER"}),now,execution["id"]))
            for lease in view["leases"]:
                if lease["status"]=="UNKNOWN":
                    full=self.repository.query_one("SELECT * FROM agent_execution_leases WHERE id=?",(lease["id"],)) or {}
                    self._invalidate_lease(full,actor,now)
            self.repository.execute("UPDATE provider_sessions SET status='INVALID',updated_at=? WHERE id=?",(now,session_id))
            self.repository.execute("UPDATE native_session_handles SET availability='INVALID',logical_status='INVALID',invalidated_at=?,invalidation_reason='SESSION_RECONCILED' WHERE worker_id=? AND agent_id=? AND invalidated_at IS NULL",(now,session["worker_id"],session["agent_id"]))
        if self.workers is not None:
            self.workers.progress_retirements()
        return self.get_resolution(rid)

    def resolve_session(self, session_id: str, reason: str, actor: str, request_key: str) -> dict[str, Any]:
        reason=str(HistoryRedactor().redact(reason.strip()).value)
        if not reason or len(reason)>1000:raise ValidationError("el motivo es obligatorio y debe tener como máximo 1000 caracteres")
        existing=self.repository.query_one("SELECT * FROM administrative_resolutions WHERE request_key=?",(request_key,))
        if existing:return self.get_resolution(str(existing["id"]))
        view=self.inspect_session(session_id)
        # Re-observe the privileged boundary immediately before the CAS.
        view=self.inspect_session(session_id)
        if not view["administrative_invalidation_allowed"]:
            return self._reject_session_resolution(view,reason,actor,request_key)
        now=_now();session=view["session"];rid=str(uuid.uuid4())
        with self.repository.transaction():
            current=self.repository.query_one("SELECT status FROM provider_sessions WHERE id=?",(session_id,))
            if not current or current["status"]!=session["status"]:raise ConflictError("la sesión cambió durante la recuperación")
            self.repository.execute("""INSERT INTO administrative_resolutions
                (id,request_key,entity_type,entity_id,project_id,session_id,worker_id,actor,resolution,reason,status,
                 uncertainty_residual,state_before_json,effects_json,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,'APPLIED',1,?,?,?,?,?)""",
                (rid,request_key,"SESSION",session_id,session["project_id"],session_id,session["worker_id"],actor,
                 "INVALIDATE_SESSION",reason,_json({"session":session["status"]}),_json({"historical_outcome":"UNKNOWN"}),now,now,now))
            self._insert_checks(rid,view["evidence"])
            for execution in view["executions"]:
                if execution["outcome"]=="UNKNOWN":
                    self.repository.execute("UPDATE provider_executions SET outcome='FAILED',error_category='ADMINISTRATIVELY_RESOLVED_UNKNOWN',reconciliation_json=?,updated_at=? WHERE id=? AND outcome='UNKNOWN'",(_json({"resolution_id":rid,"historical_outcome":"UNKNOWN"}),now,execution["id"]))
            for lease in view["leases"]:
                if lease["status"]=="UNKNOWN":
                    full=self.repository.query_one("SELECT * FROM agent_execution_leases WHERE id=?",(lease["id"],)) or {}
                    self._invalidate_lease(full,actor,now)
            self.repository.execute("UPDATE provider_sessions SET status='INVALID',updated_at=? WHERE id=? AND status=?",(now,session_id,session["status"]))
            self.repository.execute("UPDATE native_session_handles SET availability='INVALID',logical_status='INVALID',invalidated_at=?,invalidation_reason='SESSION_ADMINISTRATIVELY_INVALIDATED' WHERE worker_id=? AND agent_id=? AND invalidated_at IS NULL",(now,session["worker_id"],session["agent_id"]))
        if self.workers is not None:self.workers.progress_retirements()
        return self.get_resolution(rid)

    def _reject_session_resolution(self, view: Mapping[str,Any], reason: str, actor: str, request_key: str) -> dict[str,Any]:
        rid,now=str(uuid.uuid4()),_now();session=view["session"]
        with self.repository.transaction():
            self.repository.execute("""INSERT INTO administrative_resolutions
                (id,request_key,entity_type,entity_id,project_id,session_id,worker_id,actor,resolution,reason,status,
                 uncertainty_residual,state_before_json,effects_json,error_category,created_at,updated_at,completed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,'REJECTED',1,?,?, 'SAFETY_CHECK_FAILED',?,?,?)""",
                (rid,request_key,"SESSION",session["id"],session["project_id"],session["id"],session["worker_id"],actor,
                 "INVALIDATE_SESSION",reason,_json({"session":session["status"]}),_json({}),now,now,now))
            self._insert_checks(rid,view["evidence"])
        return self.get_resolution(rid)

    def list_resolutions(self, *, task_id: str | None = None) -> dict[str, Any]:
        sql="SELECT * FROM administrative_resolutions"; params: list[Any]=[]
        if task_id: sql += " WHERE task_id=?"; params.append(task_id)
        rows=self.repository.query_all(sql+" ORDER BY created_at,id",params)
        return {"resolutions":[self._public_resolution(row) for row in rows]}

    def get_resolution(self, resolution_id: str) -> dict[str, Any]:
        row=self.repository.query_one("SELECT * FROM administrative_resolutions WHERE id=?",(resolution_id,))
        if not row: raise NotFoundError("resolución no encontrada")
        result=self._public_resolution(row)
        result["checks"]=self.repository.query_all("""SELECT ordinal,check_kind,evidence_state,source,
            observed_at,identity,generation,scope,reason,evidence_json FROM administrative_resolution_checks
            WHERE resolution_id=? ORDER BY ordinal""",(resolution_id,))
        return result

    def _insert_checks(self, rid: str, evidence: list[Mapping[str, Any]]) -> None:
        for ordinal,item in enumerate(evidence):
            self.repository.execute("""INSERT INTO administrative_resolution_checks
                (id,resolution_id,ordinal,check_kind,evidence_state,source,observed_at,identity,generation,scope,reason,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(str(uuid.uuid4()),rid,ordinal,item["kind"],item["state"],item["source"],_now(),item.get("identity"),item.get("generation"),item.get("scope"),item["reason"],_json(item.get("details") or {})))

    def _invalidate_lease(self, lease: Mapping[str, Any], actor: str, now: str) -> int | None:
        if not lease: return None
        current=self.repository.query_one("SELECT generation FROM agent_fencing_counters WHERE agent_id=?",(lease["agent_id"],))
        before=max(int(lease["generation"]),int((current or {}).get("generation",0))); after=before+1
        self.repository.execute("""INSERT INTO agent_fencing_counters(agent_id,generation,updated_at) VALUES(?,?,?)
            ON CONFLICT(agent_id) DO UPDATE SET generation=excluded.generation,updated_at=excluded.updated_at""",(lease["agent_id"],after,now))
        self.repository.execute("UPDATE agent_execution_leases SET status='RELEASED',released_at=?,release_reason=?,heartbeat_at=? WHERE id=? AND status='UNKNOWN'",(now,f"ADMINISTRATIVE_RECOVERY:{actor}",now,lease["id"]))
        return after

    def _schedule_task(self, task: Mapping[str, Any], rid: str, now: str) -> None:
        if self.repository.query_one("SELECT 1 FROM scheduled_jobs WHERE kind='EXECUTE_TASK' AND source_id=? AND state IN ('PENDING','RUNNING')",(task["id"],)): return
        self.repository.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',20,?,0,?,?,?)",
            (str(uuid.uuid4()),task["project_id"],"EXECUTE_TASK","task",task["id"],now,f"administrative-retry:{rid}",now,now))

    def _cancel_plan(self, task: Mapping[str, Any], now: str) -> None:
        self.repository.execute("UPDATE plan_cycles SET state='CANCELLING',updated_at=? WHERE id=? AND state='MATERIALIZED'",(now,task["plan_id"]))
        revision_ids=[r["plan_revision_id"] for r in self.repository.query_all("SELECT plan_revision_id FROM plan_revision_cycles WHERE plan_id=?",(task["plan_id"],))]
        if revision_ids:
            marks=','.join('?' for _ in revision_ids)
            self.repository.execute(f"UPDATE tasks SET status='CANCELLED',updated_at=? WHERE plan_revision_id IN ({marks}) AND status IN ('PENDING','WAITING_RETRY','FAILED','BLOCKED')",(now,*revision_ids))
            self.repository.execute(f"UPDATE scheduled_jobs SET state='CANCELLED',updated_at=? WHERE source_type='task' AND source_id IN (SELECT id FROM tasks WHERE plan_revision_id IN ({marks})) AND state='PENDING'",(now,*revision_ids))

    def _clear_correlated_barriers(self, inspection: Mapping[str, Any], actor: str, now: str) -> None:
        for barrier in inspection.get("barriers",[]):
            self.repository.execute("UPDATE recovery_barriers SET status='CLEARED',cleared_at=?,cleared_by=? WHERE id=? AND status='ACTIVE'",(now,actor,barrier["id"]))

    @staticmethod
    def _safe_attempt(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","attempt_number","provider_execution_id","status","failure_class","error_category","base_sha","base_source","next_retry_at","workspace_id","session_id","result_sha","created_at","updated_at")}
    @staticmethod
    def _safe_run(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","task_id","workspace_id","session_id","execution_id","branch_name","base_sha","result_sha","status","created_at","updated_at")}
    @staticmethod
    def _safe_execution(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","session_id","worker_id","state","outcome","provider_reference","error_category","created_at","updated_at")}
    @staticmethod
    def _safe_session(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","project_id","agent_id","worker_id","workspace_id","purpose","provider_reference","status","created_at","updated_at")}
    @staticmethod
    def _safe_lease(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","agent_id","project_id","generation","operation_type","operation_key","attempt_id","worker_id","provider_execution_id","status","acquired_at","heartbeat_at","expires_at","released_at","release_reason")}
    @staticmethod
    def _safe_workspace(row):
        if not row:return None
        return {k:row.get(k) for k in ("id","status","base_sha","purpose")}
    @staticmethod
    def _public_resolution(row):
        result={k:row.get(k) for k in ("id","request_key","entity_type","entity_id","project_id","task_id","attempt_id","run_id","session_id","lease_id","worker_id","actor","resolution","reason","status","uncertainty_residual","generation_before","generation_after","error_category","created_at","updated_at","completed_at")}
        for key in ("state_before_json","state_after_json","effects_json"):
            value=row.get(key);result[key[:-5]]=json.loads(value) if value else None
        return result
