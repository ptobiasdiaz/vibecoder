"""Durable, immutable handoff of a completed provider runtime result.

The root launcher owns the filesystem spool.  The daemon remains authoritative
for domain state and imports the same envelope into SQLite idempotently.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .errors import ConflictError, OperationError, ValidationError

HANDOFF_FORMAT_VERSION = 1
HANDOFF_ROOT = Path("/var/lib/vibecoder/runtime-handoffs")
_PHASES = ("VALIDATION","WORKSPACE_PREPARE","LAUNCH_REQUESTED","RUNTIME_STARTED",
           "RUNTIME_COMPLETED","RESULT_CAPTURED","WORKSPACE_RESTORE","RESULT_DELIVERY",
           "DAEMON_CONSOLIDATION")
_OUTCOMES = {"SUCCEEDED","FAILED","CANCELLED","WAITING_AUTH","WAITING_QUOTA","UNSUPPORTED"}
_RESULT_KEYS = {"outcome","error_category","provider_execution_reference",
                "provider_session_reference","structured_result"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode("utf-8")


def _identifier(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:return None
    if not isinstance(value,str) or not value or len(value)>200:raise ValidationError(f"{name} no válido")
    return value


def build_handoff(context: Mapping[str, Any], result: Mapping[str, Any], *, captured_at: str | None = None) -> dict[str, Any]:
    """Build the bounded immutable envelope before workspace restoration."""
    runtime={key:result[key] for key in _RESULT_KEYS if key in result}
    outcome=str(runtime.get("outcome") or "")
    if outcome not in _OUTCOMES:raise ValidationError("resultado de runtime no apto para handoff")
    structured=runtime.get("structured_result",{})
    if not isinstance(structured,dict):raise ValidationError("resultado estructurado no válido")
    raw=_canonical(runtime)
    if len(raw)>512*1024:raise ValidationError("resultado de runtime excede el límite durable")
    execution_id=_identifier(context.get("execution_id"),"execution_id")
    envelope={
        "format_version":HANDOFF_FORMAT_VERSION,
        "id":str(context.get("handoff_id") or f"runtime-result:{execution_id}"),
        "execution_id":execution_id,
        "attempt_id":_identifier(context.get("attempt_id"),"attempt_id",optional=True),
        "session_id":_identifier(context.get("session_id"),"session_id"),
        "worker_id":_identifier(context.get("worker_id"),"worker_id"),
        "workspace_id":_identifier(context.get("workspace_id"),"workspace_id",optional=True),
        "lease_id":_identifier(context.get("lease_id"),"lease_id",optional=True),
        "fencing_generation":context.get("fencing_generation"),
        "confirmed_phase":"RESULT_CAPTURED",
        "runtime_result":runtime,
        "termination":{"state":"CONFIRMED","source":"runtime_response"},
        "captured_at":captured_at or _now(),
    }
    generation=envelope["fencing_generation"]
    if generation is not None and (not isinstance(generation,int) or generation<1):
        raise ValidationError("generación de fencing no válida")
    envelope["content_hash"]=hashlib.sha256(_canonical(envelope)).hexdigest()
    return envelope


def verify_handoff(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value,Mapping):raise ValidationError("handoff no válido")
    copy=dict(value);claimed=copy.pop("content_hash",None)
    if not isinstance(claimed,str) or len(claimed)!=64 or hashlib.sha256(_canonical(copy)).hexdigest()!=claimed:
        raise ValidationError("hash de handoff no válido")
    rebuilt=build_handoff({**copy,"handoff_id":copy.get("id")},copy.get("runtime_result",{}),captured_at=str(copy.get("captured_at")))
    if rebuilt!=value:raise ValidationError("contenido de handoff no canónico")
    return dict(value)


def persist_handoff(value: Mapping[str, Any], root: Path = HANDOFF_ROOT) -> Path:
    """Atomically publish and fsync an immutable launcher-owned record."""
    envelope=verify_handoff(value);root=Path(root)
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    info=root.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or stat.S_IMODE(info.st_mode)&0o077:
        raise OperationError("spool de resultados inseguro",details={"category":"HANDOFF_STORAGE_FAILED"})
    final=root/(hashlib.sha256(str(envelope["id"]).encode()).hexdigest()+".json")
    data=_canonical(envelope)+b"\n"
    if final.exists():
        current=json.loads(final.read_text(encoding="utf-8"))
        if current!=envelope:raise ConflictError("identidad de handoff reutilizada con contenido diferente")
        return final
    temporary=root/("."+final.name+"."+uuid.uuid4().hex+".tmp")
    descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_CLOEXEC,0o600)
    try:
        with os.fdopen(descriptor,"wb",closefd=False) as output:
            output.write(data);output.flush();os.fsync(output.fileno())
    finally:os.close(descriptor)
    os.replace(temporary,final)
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
    try:os.fsync(directory)
    finally:os.close(directory)
    return final


def persist_restoration(handoff_id: str, content_hash: str, restoration: Mapping[str, Any],
                        root: Path = HANDOFF_ROOT) -> Path:
    state=str(restoration.get("state") or "UNKNOWN")
    if state not in {"SUCCEEDED","FAILED","UNKNOWN"}:raise ValidationError("resultado de restauración no válido")
    value={"format_version":1,"handoff_id":handoff_id,"content_hash":content_hash,
        "generation":int(restoration.get("generation") or 1),"state":state,
        "error_category":restoration.get("error_category"),"recorded_at":_now()}
    value["record_hash"]=hashlib.sha256(_canonical(value)).hexdigest()
    root=Path(root);final=root/(hashlib.sha256(handoff_id.encode()).hexdigest()+".restoration.json")
    data=_canonical(value)+b"\n";temporary=root/("."+final.name+"."+uuid.uuid4().hex+".tmp")
    descriptor=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_CLOEXEC,0o600)
    try:
        with os.fdopen(descriptor,"wb",closefd=False) as output:
            output.write(data);output.flush();os.fsync(output.fileno())
    finally:os.close(descriptor)
    os.replace(temporary,final)
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
    try:os.fsync(directory)
    finally:os.close(directory)
    return final


def list_handoffs(root: Path = HANDOFF_ROOT) -> list[dict[str, Any]]:
    root=Path(root)
    if not root.exists():return []
    result=[]
    for path in sorted(root.glob("*.json")):
        if path.name.endswith(".restoration.json"):continue
        if path.is_symlink() or not path.is_file() or path.stat().st_size>600*1024:
            raise OperationError("entrada de handoff insegura",details={"category":"HANDOFF_STORAGE_FAILED"})
        envelope=verify_handoff(json.loads(path.read_text(encoding="utf-8")))
        restoration_path=root/(path.name.removesuffix(".json")+".restoration.json")
        restoration={"state":"PENDING","generation":1}
        if restoration_path.exists():
            value=json.loads(restoration_path.read_text(encoding="utf-8"));claimed=value.pop("record_hash",None)
            if (claimed!=hashlib.sha256(_canonical(value)).hexdigest() or value.get("handoff_id")!=envelope["id"] or
                    value.get("content_hash")!=envelope["content_hash"]):
                raise OperationError("evidencia de restauración no correlacionada",details={"category":"HANDOFF_STORAGE_FAILED"})
            restoration={key:value.get(key) for key in ("state","generation","error_category")}
        result.append({"handoff":envelope,"restoration":restoration})
    return result


def acknowledge_handoff(handoff_id: str, content_hash: str, root: Path = HANDOFF_ROOT) -> bool:
    path=Path(root)/(hashlib.sha256(handoff_id.encode()).hexdigest()+".json")
    if not path.exists():return False
    value=verify_handoff(json.loads(path.read_text(encoding="utf-8")))
    if value["id"]!=handoff_id or value["content_hash"]!=content_hash:
        raise ConflictError("acuse de handoff no correlacionado")
    path.unlink()
    restoration=Path(root)/(hashlib.sha256(handoff_id.encode()).hexdigest()+".restoration.json")
    if restoration.exists():restoration.unlink()
    directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
    try:os.fsync(directory)
    finally:os.close(directory)
    return True


class ExecutionHandoffStore:
    """SQLite importer; it never creates executions or attempts."""
    def __init__(self, repository):self.repository=repository

    def import_record(self, value: Mapping[str, Any], restoration: Mapping[str, Any] | None = None) -> dict[str, Any]:
        envelope=verify_handoff(value);execution=self.repository.query_one(
            "SELECT id,session_id,worker_id,state,outcome FROM provider_executions WHERE id=?",(envelope["execution_id"],))
        if not execution:raise ValidationError("handoff sin ejecución correlacionada")
        if execution["session_id"]!=envelope["session_id"] or execution["worker_id"]!=envelope["worker_id"]:
            raise ConflictError("handoff no correlacionado con la ejecución")
        now=_now();existing=self.repository.query_one("SELECT * FROM runtime_result_handoffs WHERE id=?",(envelope["id"],))
        if not existing and execution["state"]=="FINISHED" and execution.get("outcome") not in {None,"UNKNOWN"}:
            raise ConflictError("la ejecución ya contiene un resultado final sin este handoff")
        if envelope.get("lease_id"):
            lease=self.repository.query_one("SELECT provider_execution_id,generation,worker_id FROM agent_execution_leases WHERE id=?",
                (envelope["lease_id"],))
            if (not lease or lease.get("provider_execution_id")!=envelope["execution_id"] or
                    lease.get("worker_id")!=envelope["worker_id"] or
                    int(lease["generation"])!=int(envelope.get("fencing_generation") or 0)):
                raise ConflictError("handoff rechazado por fencing")
        if envelope.get("attempt_id"):
            attempt=self.repository.query_one("SELECT provider_execution_id FROM workflow_attempts WHERE id=?",(envelope["attempt_id"],))
            if attempt and attempt.get("provider_execution_id") not in {None,envelope["execution_id"]}:
                raise ConflictError("handoff no corresponde al intento")
        if existing and existing["content_hash"]!=envelope["content_hash"]:
            self._conflict(envelope,existing,now);raise ConflictError("contenido conflictivo para un handoff existente")
        runtime=envelope["runtime_result"]
        with self.repository.transaction():
            if not existing:
                self.repository.execute("""INSERT INTO runtime_result_handoffs
                    (id,format_version,execution_id,attempt_id,session_id,worker_id,workspace_id,lease_id,
                     fencing_generation,confirmed_phase,runtime_outcome,provider_reference,result_json,
                     termination_json,content_hash,import_state,captured_at,imported_at,acknowledged_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'IMPORTED',?,?,NULL)""",
                    (envelope["id"],1,envelope["execution_id"],envelope.get("attempt_id"),envelope["session_id"],
                     envelope["worker_id"],envelope.get("workspace_id"),envelope.get("lease_id"),
                     envelope.get("fencing_generation"),"RESULT_CAPTURED",runtime["outcome"],
                     runtime.get("provider_execution_reference"),json.dumps(runtime,ensure_ascii=False,sort_keys=True),
                     json.dumps(envelope["termination"],sort_keys=True),envelope["content_hash"],envelope["captured_at"],now))
                for sequence,phase in enumerate(("RUNTIME_STARTED","RUNTIME_COMPLETED","RESULT_CAPTURED"),1):
                    self._phase(envelope["execution_id"],sequence,phase,"CONFIRMED",None,envelope["content_hash"],now)
            if envelope.get("attempt_id"):
                attempt=self.repository.query_one(
                    "SELECT operation_kind,operation_id,provider_execution_id,session_id,workspace_id "
                    "FROM workflow_attempts WHERE id=?",(envelope["attempt_id"],))
                if attempt:
                    for field, expected in (("provider_execution_id",envelope["execution_id"]),
                                            ("session_id",envelope["session_id"]),
                                            ("workspace_id",envelope.get("workspace_id"))):
                        if attempt.get(field) not in {None,expected}:
                            raise ConflictError("handoff incompatible con el intento persistido")
                    self.repository.execute("""UPDATE workflow_attempts SET provider_execution_id=?,
                        session_id=COALESCE(session_id,?),workspace_id=COALESCE(workspace_id,?),updated_at=?
                        WHERE id=?""",(envelope["execution_id"],envelope["session_id"],
                        envelope.get("workspace_id"),now,envelope["attempt_id"]))
                    if attempt["operation_kind"]=="TASK":
                        run=self.repository.query_one(
                            "SELECT execution_id,session_id,workspace_id FROM task_runs WHERE task_id=?",
                            (attempt["operation_id"],))
                        if run:
                            for field, expected in (("execution_id",envelope["execution_id"]),
                                                    ("session_id",envelope["session_id"]),
                                                    ("workspace_id",envelope.get("workspace_id"))):
                                if run.get(field) not in {None,expected}:
                                    raise ConflictError("handoff incompatible con el run persistido")
                            self.repository.execute("""UPDATE task_runs SET execution_id=?,
                                session_id=COALESCE(session_id,?),workspace_id=COALESCE(workspace_id,?),updated_at=?
                                WHERE task_id=?""",(envelope["execution_id"],envelope["session_id"],
                                envelope.get("workspace_id"),now,attempt["operation_id"]))
            self._restoration(envelope,restoration,now)
            restoration_state=str((restoration or {}).get("state") or "PENDING")
            if restoration_state=="SUCCEEDED":
                self.repository.execute("""UPDATE provider_executions SET state='FINISHED',outcome=?,provider_reference=?,
                    error_category=?,result_json=?,updated_at=? WHERE id=? AND state IN ('RUNNING','RECONCILING','FINISHED')""",
                    (runtime["outcome"],runtime.get("provider_execution_reference"),runtime.get("error_category"),
                     json.dumps(runtime.get("structured_result",{}),ensure_ascii=False,sort_keys=True),now,envelope["execution_id"]))
            elif restoration_state in {"FAILED","UNKNOWN"}:
                self.repository.execute("""UPDATE provider_executions SET state='FINISHED',outcome='UNKNOWN',
                    error_category=?,updated_at=? WHERE id=? AND state IN ('RUNNING','RECONCILING','FINISHED')""",
                    (str((restoration or {}).get("error_category") or "WORKSPACE_RESTORE_FAILED"),now,envelope["execution_id"]))
        return self.repository.query_one("SELECT * FROM runtime_result_handoffs WHERE id=?",(envelope["id"],)) or {}

    def record_restoration(self, handoff_id: str, state: str,
                           error_category: str | None = None) -> dict[str, Any]:
        row=self.repository.query_one("SELECT * FROM runtime_result_handoffs WHERE id=?",(handoff_id,))
        if not row:raise ValidationError("handoff no encontrado")
        runtime=json.loads(str(row["result_json"]))
        envelope={"id":row["id"],"execution_id":row["execution_id"],
            "workspace_id":row["workspace_id"],"content_hash":row["content_hash"]}
        now=_now()
        with self.repository.transaction():
            self._restoration(envelope,{"state":state,"generation":1,
                "error_category":error_category},now)
            if state=="SUCCEEDED":
                self.repository.execute("""UPDATE provider_executions SET state='FINISHED',outcome=?,
                    provider_reference=?,error_category=?,result_json=?,updated_at=? WHERE id=?""",
                    (row["runtime_outcome"],row.get("provider_reference"),runtime.get("error_category"),
                     json.dumps(runtime.get("structured_result",{}),ensure_ascii=False,sort_keys=True),
                     now,row["execution_id"]))
        return self.repository.query_one(
            "SELECT * FROM workspace_restorations WHERE handoff_id=? ORDER BY generation DESC LIMIT 1",
            (handoff_id,)) or {}

    def acknowledge(self, handoff_id: str, content_hash: str) -> dict[str, Any]:
        now=_now()
        self.repository.execute("""UPDATE runtime_result_handoffs SET import_state='ACKNOWLEDGED',acknowledged_at=?
            WHERE id=? AND content_hash=? AND import_state='IMPORTED'""",(now,handoff_id,content_hash))
        row=self.repository.query_one("SELECT * FROM runtime_result_handoffs WHERE id=?",(handoff_id,))
        if not row or row["content_hash"]!=content_hash:raise ConflictError("acuse de handoff no correlacionado")
        return row

    def _restoration(self,envelope,restoration,now):
        if not envelope.get("workspace_id"):return
        data=dict(restoration or {"state":"PENDING"});state=str(data.get("state") or "PENDING")
        if state not in {"PENDING","RUNNING","SUCCEEDED","FAILED","UNKNOWN"}:raise ValidationError("estado de restauración no válido")
        generation=int(data.get("generation") or 1);completed=now if state=="SUCCEEDED" else None
        self.repository.execute("""INSERT INTO workspace_restorations
            (id,handoff_id,execution_id,workspace_id,generation,state,attempt_count,error_category,evidence_json,started_at,completed_at,updated_at)
            VALUES(?,?,?,?,?,?,1,?,'{}',?,?,?)
            ON CONFLICT(handoff_id,generation) DO UPDATE SET
              state=CASE WHEN workspace_restorations.state='SUCCEEDED' THEN 'SUCCEEDED' ELSE excluded.state END,
              attempt_count=max(workspace_restorations.attempt_count,excluded.attempt_count),
              error_category=CASE WHEN workspace_restorations.state='SUCCEEDED' THEN workspace_restorations.error_category ELSE excluded.error_category END,
              completed_at=COALESCE(workspace_restorations.completed_at,excluded.completed_at),updated_at=excluded.updated_at""",
            (str(uuid.uuid5(uuid.NAMESPACE_URL,f"{envelope['id']}:restore:{generation}")),envelope["id"],envelope["execution_id"],
             envelope["workspace_id"],generation,state,data.get("error_category"),now,completed,now))
        sequence=5 if state in {"SUCCEEDED","FAILED"} else 4
        self._phase(envelope["execution_id"],sequence,"WORKSPACE_RESTORE","CONFIRMED" if state=="SUCCEEDED" else state,
                    data.get("error_category"),envelope["content_hash"],now)

    def _phase(self,execution_id,sequence,phase,state,category,digest,now):
        details=json.dumps({"category":category} if category else {},sort_keys=True)
        self.repository.execute("""INSERT OR IGNORE INTO execution_phase_evidence
            (id,execution_id,sequence,phase,evidence_state,category,details_json,content_hash,observed_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",(str(uuid.uuid5(uuid.NAMESPACE_URL,f"{execution_id}:{sequence}:{phase}:{state}:{digest}")),
            execution_id,sequence,phase,state if state in {"CONFIRMED","FAILED","UNKNOWN"} else "UNKNOWN",category,details,digest,now))

    def _conflict(self,envelope,existing,now):
        with self.repository.transaction():
            self._phase(envelope["execution_id"],99,"RESULT_DELIVERY","FAILED","HANDOFF_CONTENT_CONFLICT",envelope["content_hash"],now)
            self.repository.execute("INSERT OR IGNORE INTO recovery_barriers VALUES(?,?,'ACTIVE',?,NULL,NULL)",
                (str(uuid.uuid5(uuid.NAMESPACE_URL,f"handoff-conflict:{envelope['id']}")),
                 f"conflicto de handoff de ejecución {envelope['execution_id']}",now))
