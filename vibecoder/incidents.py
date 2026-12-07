"""Persistent daemon-owned incidents and deterministic GitHub notifications."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .github_identity import utc_now
from .markdown import bullets
from .sqlite import SQLiteRepository
from .timebase import Clock, SystemClock

CAPACITY_NOTIFICATION_SECONDS = 900
INCIDENT_MARKER = "vibecoder:incident-notification"

PUBLIC_TITLES = {
    "TASK_TRANSIENT_FAILURE":"Tarea temporalmente interrumpida",
    "PROVIDER_QUOTA_EXHAUSTED":"Límite de uso del proveedor alcanzado",
    "WORKER_CAPACITY_UNAVAILABLE":"Espera prolongada de capacidad",
    "TASK_PERMANENT_FAILURE":"Tarea detenida por un fallo permanente",
    "TASK_FUNCTIONAL_FAILURE":"Tarea detenida por un fallo funcional",
    "GIT_CONFLICT":"Conflicto Git bloqueante",
    "DEPENDENCY_BLOCKED":"Dependencias bloqueadas",
    "EXECUTION_UNKNOWN":"Intervención administrativa necesaria",
    "EXTERNAL_OPERATION_UNKNOWN":"Publicación externa incierta",
    "PLANNING_VALIDATION_FAILED":"No se ha podido generar un plan válido",
    "ADMINISTRATIVE_INTERVENTION_REQUIRED":"Intervención administrativa necesaria",
}


class IncidentService:
    def __init__(self, repository: SQLiteRepository, workflows: Any, *, clock: Clock | None = None):
        self.repository,self.workflows=repository,workflows
        self.clock=clock or SystemClock();self._capacity_monotonic:dict[str,tuple[float,float]]={}

    def observe(self, now: str | None = None) -> dict[str,int]:
        explicit_now=now is not None;now=now or self.clock.utc_now().isoformat();opened=resolved=0
        for wait in self.repository.query_all("""SELECT cw.*,t.issue_id,t.visible_ref,a.identifier agent
            FROM capacity_waits cw JOIN tasks t ON t.id=cw.source_id JOIN agents a ON a.id=t.agent_id
            WHERE cw.source_type='task'"""):
            if wait["category"]!="WORKER_CAPACITY":continue
            if wait["state"]=="WAITING" and self._capacity_elapsed(wait,now,explicit_now)>=CAPACITY_NOTIFICATION_SECONDS:
                opened+=self._open("capacity_wait",wait["id"],"WORKER_CAPACITY_UNAVAILABLE",wait,now,
                    {"task_ref":wait["visible_ref"],"agent":wait["agent"],"state":"esperando capacidad","automatic":True})
            elif wait["state"] in {"RECOVERED","CANCELLED"}:
                resolved+=self._resolve("capacity_wait",wait["id"],"WORKER_CAPACITY_UNAVAILABLE",now,
                    "Capacidad compatible disponible; la tarea vuelve a ser elegible.")
        for task in self.repository.query_all("""SELECT t.id,t.issue_id,t.visible_ref,t.status,a.identifier agent,
            wa.status attempt_status,wa.failure_class,wa.error_category,wa.next_retry_at
            FROM tasks t JOIN agents a ON a.id=t.agent_id LEFT JOIN workflow_attempts wa ON wa.id=(
              SELECT id FROM workflow_attempts WHERE operation_kind='TASK' AND operation_id=t.id ORDER BY attempt_number DESC LIMIT 1)
            WHERE t.status IN ('FAILED','BLOCKED','WAITING_RETRY') OR wa.status IN ('UNKNOWN','WAITING_RETRY','FAILED')"""):
            category=self._task_category(task)
            if not category:continue
            blocked=[x["visible_ref"] for x in self.repository.query_all("SELECT d.visible_ref FROM task_dependencies td JOIN tasks d ON d.id=td.task_id WHERE td.depends_on_task_id=? ORDER BY d.visible_number",(task["id"],))]
            details={"task_ref":task["visible_ref"],"agent":task["agent"],"state":task["status"],
                "error_category":self._safe_code(task.get("error_category")),"next_retry_at":task.get("next_retry_at"),"blocked_tasks":blocked[:10],
                "automatic":category in {"TASK_TRANSIENT_FAILURE","PROVIDER_QUOTA_EXHAUSTED"}}
            opened+=self._open("task",task["id"],category,task,now,details)
        for incident in self.repository.query_all("SELECT i.entity_id,i.category FROM operational_incidents i JOIN tasks t ON t.id=i.entity_id WHERE i.entity_type='task' AND i.state='OPEN'"):
            task=self.repository.query_one("""SELECT t.status,wa.status attempt_status,wa.failure_class,wa.error_category FROM tasks t LEFT JOIN workflow_attempts wa ON wa.id=(SELECT id FROM workflow_attempts WHERE operation_kind='TASK' AND operation_id=t.id ORDER BY attempt_number DESC LIMIT 1) WHERE t.id=?""",(incident["entity_id"],))
            if task and self._task_category(task)!=incident["category"]:resolved+=self._resolve("task",incident["entity_id"],incident["category"],now,"La condición operativa comunicada ya no está activa.")
        for operation in self.repository.query_all("""SELECT p.id,p.issue_id,p.state,p.failure_category,p.diagnostics_json
            FROM planning_validation_operations p WHERE p.state IN ('FAILED','UNKNOWN')"""):
            category="EXECUTION_UNKNOWN" if operation["state"]=="UNKNOWN" else "PLANNING_VALIDATION_FAILED"
            diagnostics=[]
            try:diagnostics=[str(x.get("code")) for x in json.loads(operation["diagnostics_json"]) if isinstance(x,dict) and x.get("code")][:5]
            except (TypeError,json.JSONDecodeError):pass
            opened+=self._open("planning",operation["id"],category,operation,now,
                {"state":operation["state"],"error_category":self._safe_code(operation.get("failure_category")),"diagnostics":[self._safe_code(x) for x in diagnostics]})
        for incident in self.repository.query_all("SELECT entity_id,category FROM operational_incidents WHERE entity_type='planning' AND state='OPEN'"):
            operation=self.repository.query_one("SELECT state FROM planning_validation_operations WHERE id=?",(incident["entity_id"],))
            if operation and operation["state"] not in {"FAILED","UNKNOWN"}:resolved+=self._resolve("planning",incident["entity_id"],incident["category"],now,"La operación de planificación ya no permanece bloqueada.")
        for operation in self.repository.query_all("""SELECT o.id,o.status,t.issue_id,t.visible_ref,a.identifier agent FROM external_operations o
            JOIN tasks t ON o.source_type='task' AND o.source_id=t.id JOIN agents a ON a.id=t.agent_id
            WHERE o.status='UNKNOWN'"""):
            opened+=self._open("external_operation",operation["id"],"EXTERNAL_OPERATION_UNKNOWN",operation,now,{"task_ref":operation["visible_ref"],"agent":operation["agent"],"state":"UNKNOWN"})
        for incident in self.repository.query_all("SELECT entity_id FROM operational_incidents WHERE entity_type='external_operation' AND category='EXTERNAL_OPERATION_UNKNOWN' AND state='OPEN'"):
            operation=self.repository.query_one("SELECT status FROM external_operations WHERE id=?",(incident["entity_id"],))
            if operation and operation["status"]!="UNKNOWN":resolved+=self._resolve("external_operation",incident["entity_id"],"EXTERNAL_OPERATION_UNKNOWN",now,"La operación externa ha sido reconciliada.")
        for resolution in self.repository.query_all("SELECT task_id,resolution,completed_at FROM administrative_resolutions WHERE status='APPLIED' AND task_id IS NOT NULL"):
            for category in ("EXECUTION_UNKNOWN","ADMINISTRATIVE_INTERVENTION_REQUIRED"):
                resolved+=self._resolve("task",resolution["task_id"],category,now,
                    f"Se aplicó una resolución administrativa `{resolution['resolution']}`.")
        return {"opened":opened,"resolved":resolved}

    def _capacity_elapsed(self,wait: dict[str,Any],now: str,explicit_now: bool) -> float:
        # Explicit timestamps are used by deterministic reconciliation/tests.
        # Production thresholding uses monotonic duration within this boot, so
        # an UTC step cannot manufacture 900 seconds of waiting.  A restart is
        # conservative: it starts a new observed-duration segment.
        if explicit_now:return max(0.0,self._elapsed(wait["first_detected_at"],now))
        current=self.clock.monotonic();episode=str(wait["id"])+":"+str(wait["first_detected_at"])
        started,base=self._capacity_monotonic.get(episode,(current,0.0));self._capacity_monotonic[episode]=(started,base)
        return max(0.0,base+current-started)

    @staticmethod
    def _elapsed(start: str,end: str) -> float:
        return (datetime.fromisoformat(end)-datetime.fromisoformat(start)).total_seconds()

    @staticmethod
    def _task_category(task: dict[str,Any]) -> str|None:
        status=str(task.get("attempt_status") or "");error=str(task.get("error_category") or "");failure=str(task.get("failure_class") or "")
        if status=="UNKNOWN":return "EXECUTION_UNKNOWN"
        if "QUOTA" in error:return "PROVIDER_QUOTA_EXHAUSTED"
        if "GIT" in error:return "GIT_CONFLICT"
        if status=="WAITING_RETRY":return "TASK_TRANSIENT_FAILURE"
        if status=="FAILED":return "TASK_PERMANENT_FAILURE" if failure=="PERMANENT" else "TASK_FUNCTIONAL_FAILURE"
        return None

    @staticmethod
    def _safe_code(value: Any) -> str|None:
        if value is None:return None
        text=str(value)
        return text if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}",text) else "REDACTED"

    def _open(self,entity_type: str,entity_id: str,category: str,row: dict[str,Any],now: str,details: dict[str,Any]) -> int:
        existing=self.repository.query_one("SELECT id FROM operational_incidents WHERE entity_type=? AND entity_id=? AND category=? AND state='OPEN'",(entity_type,entity_id,category))
        if existing:return 0
        issue_id=str(row["issue_id"]);issue=self.repository.query_one("SELECT project_id FROM issue_workflows WHERE id=?",(issue_id,))
        if not issue:return 0
        episode=int(self.repository.query_one("SELECT coalesce(max(episode),0)+1 n FROM operational_incidents WHERE entity_type=? AND entity_id=? AND category=?",(entity_type,entity_id,category))["n"])
        incident_id=str(uuid.uuid4());severity="CRITICAL" if "UNKNOWN" in category else "ERROR" if category in {"TASK_PERMANENT_FAILURE","TASK_FUNCTIONAL_FAILURE","GIT_CONFLICT","PLANNING_VALIDATION_FAILED"} else "WARNING"
        with self.repository.transaction():
            if entity_type=="task" and category in {"TASK_PERMANENT_FAILURE","TASK_FUNCTIONAL_FAILURE","GIT_CONFLICT","EXECUTION_UNKNOWN"}:
                previous=self.repository.query_all("SELECT id FROM operational_incidents WHERE entity_type='task' AND entity_id=? AND category IN ('TASK_TRANSIENT_FAILURE','PROVIDER_QUOTA_EXHAUSTED') AND state='OPEN'",(entity_id,))
                for item in previous:
                    self.repository.execute("UPDATE operational_incidents SET state='SUPERSEDED',resolved_at=?,updated_at=? WHERE id=?",(now,now,item["id"]))
                    self.repository.execute("UPDATE notification_outbox SET state='SUPERSEDED',updated_at=? WHERE incident_id=? AND state IN ('PENDING','WAITING_RETRY')",(now,item["id"]))
            self.repository.execute("INSERT INTO operational_incidents VALUES(?,?,?,?,?,?,?,'OPEN',?,?,?,NULL,?)",
                (incident_id,issue["project_id"],issue_id,entity_type,entity_id,category,episode,severity,json.dumps(details,ensure_ascii=False,sort_keys=True),now,now))
            self._enqueue(incident_id,"OPENED",1,details,now)
        return 1

    def _resolve(self,entity_type: str,entity_id: str,category: str,now: str,summary: str) -> int:
        incident=self.repository.query_one("SELECT * FROM operational_incidents WHERE entity_type=? AND entity_id=? AND category=? AND state='OPEN'",(entity_type,entity_id,category))
        if not incident:return 0
        with self.repository.transaction():
            self.repository.execute("UPDATE operational_incidents SET state='RESOLVED',resolved_at=?,updated_at=? WHERE id=? AND state='OPEN'",(now,now,incident["id"]))
            opened=self.repository.query_one("SELECT state FROM notification_outbox WHERE incident_id=? AND notification_type='OPENED'",(incident["id"],))
            if opened and opened["state"]=="PUBLISHED":self._enqueue(incident["id"],"RECOVERED",2,{"summary":summary},now)
            elif opened and opened["state"] in {"PENDING","WAITING_RETRY"}:
                self.repository.execute("UPDATE notification_outbox SET state='SUPERSEDED',updated_at=? WHERE incident_id=? AND notification_type='OPENED'",(now,incident["id"]))
        return 1

    def _enqueue(self,incident_id: str,kind: str,generation: int,details: dict[str,Any],now: str) -> None:
        incident=self.repository.query_one("SELECT * FROM operational_incidents WHERE id=?",(incident_id,));nid=str(uuid.uuid4())
        marker=f"<!-- {INCIDENT_MARKER}:{nid} -->";payload=self._render(incident,kind,details,marker)
        self.repository.execute("""INSERT OR IGNORE INTO notification_outbox
            (id,incident_id,project_id,issue_id,notification_type,generation,payload,payload_hash,marker,state,attempts,next_attempt_at,external_operation_id,remote_comment_id,error_category,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,'PENDING',0,?,NULL,NULL,NULL,?,?)""",
            (nid,incident_id,incident["project_id"],incident["issue_id"],kind,generation,payload,hashlib.sha256(payload.encode()).hexdigest(),marker,now,now,now))
        self.repository.execute("INSERT OR IGNORE INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',5,?,0,?,?,?)",
            (str(uuid.uuid4()),incident["project_id"],"PUBLISH_NOTIFICATION","notification",nid,now,f"publish-notification:{nid}",now,now))

    def _render(self,incident: dict[str,Any],kind: str,details: dict[str,Any],marker: str) -> str:
        title="Incidencia recuperada" if kind=="RECOVERED" else PUBLIC_TITLES.get(str(incident["category"]),"Incidencia operativa")
        lines=["**vibecoder · main**","","_Notificación automática del sistema_","",f"### {title}",""]
        if kind=="RECOVERED":lines += [str(details["summary"]),""]
        else:
            facts=[]
            if details.get("task_ref"):facts.append(f"Tarea: `{details['task_ref']}`")
            if details.get("agent"):facts.append(f"Agente: `{details['agent']}`")
            facts.append(f"Categoría: `{incident['category']}`")
            if details.get("state"):facts.append(f"Estado confirmado: {details['state']}")
            if details.get("next_retry_at"):facts.append(f"Próximo reintento confirmado: {details['next_retry_at']}")
            if details.get("blocked_tasks"):facts.append("Tareas directamente bloqueadas: "+", ".join(f"`{x}`" for x in details["blocked_tasks"]))
            lines += [bullets(facts),""]
            if incident["category"]=="WORKER_CAPACITY_UNAVAILABLE":lines += ["No se ha iniciado un intento durante este episodio de espera. Vibecoder continuará automáticamente cuando exista capacidad compatible.",""]
            elif "UNKNOWN" in str(incident["category"]):lines += ["No se realizarán nuevos intentos mientras persista la incertidumbre. Un administrador puede inspeccionar la tarea mediante la CLI; esta notificación no autoriza una resolución.",""]
            elif details.get("automatic"):lines += ["La recuperación continuará automáticamente; no se requiere intervención humana por el momento.",""]
            else:lines += ["El trabajo afectado permanece bloqueado hasta resolver la causa indicada.",""]
            if details.get("diagnostics"):lines += ["Diagnósticos:","",bullets(tuple(f"`{x}`" for x in details["diagnostics"])),""]
        lines += [f"Incidencia: `{incident['id']}`","",marker]
        return "\n".join(lines)

    def publish(self,notification_id: str) -> dict[str,Any]:
        item=self.repository.query_one("""SELECT n.*,i.category,w.issue_number,r.canonical_name FROM notification_outbox n
            JOIN operational_incidents i ON i.id=n.incident_id JOIN issue_workflows w ON w.id=n.issue_id
            JOIN projects p ON p.id=n.project_id JOIN github_repositories r ON r.id=p.repository_id WHERE n.id=?""",(notification_id,))
        if not item:raise ValueError("notificación inexistente")
        if item["state"] in {"PUBLISHED","SUPERSEDED","FAILED"}:return item
        key=f"github:incident-notification:{notification_id}"
        operation=self.workflows._external("GITHUB_COMMENT","notification",notification_id,key,item["payload"])
        if not item.get("external_operation_id"):self.repository.execute("UPDATE notification_outbox SET external_operation_id=?,updated_at=? WHERE id=?",(operation,utc_now(),notification_id))
        token,_=self.workflows.identity.credential_for_internal_use();api=self.workflows.api_factory()
        for comment in api.comments(token,item["canonical_name"],int(item["issue_number"])):
            if item["marker"] in str(comment.get("body") or ""):
                now=utc_now();cid=int(comment["id"]);self.workflows._external_status(operation,"SUCCEEDED",str(cid));self.repository.execute("UPDATE notification_outbox SET state='PUBLISHED',remote_comment_id=?,updated_at=? WHERE id=?",(cid,now,notification_id));return self.get_notification(notification_id)
        external=self.repository.query_one("SELECT status FROM external_operations WHERE id=?",(operation,))
        if external and external["status"]=="UNKNOWN":self.repository.execute("UPDATE notification_outbox SET state='UNKNOWN',updated_at=? WHERE id=?",(utc_now(),notification_id));return self.get_notification(notification_id)
        try:remote=api.post_comment(token,item["canonical_name"],int(item["issue_number"]),item["payload"])
        except Exception as exc:
            now=utc_now();safe=bool(getattr(exc,"safe_to_retry",False));state="WAITING_RETRY" if safe else "UNKNOWN";category=str(getattr(exc,"category","DELIVERY_AMBIGUOUS" if not safe else "DELIVERY_TRANSIENT"))
            requested_delay=getattr(exc,"retry_after",None)
            try:requested_delay=int(requested_delay) if requested_delay is not None else 0
            except (TypeError,ValueError):requested_delay=0
            # Never contradict a longer server-mandated delay. Invalid or
            # absent values retain the established safe minimum.
            retry_delay=max(60,requested_delay)
            next_attempt=(datetime.fromisoformat(now)+timedelta(seconds=retry_delay)).isoformat() if safe else None
            category=self._safe_code(category) or "DELIVERY_ERROR";self.workflows._external_status(operation,"FAILED" if safe else "UNKNOWN");self.repository.execute("UPDATE notification_outbox SET state=?,attempts=attempts+1,error_category=?,next_attempt_at=?,updated_at=? WHERE id=?",(state,category,next_attempt,now,notification_id))
            if safe:self.repository.execute("INSERT OR IGNORE INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',5,?,0,?,?,?)",(str(uuid.uuid4()),item["project_id"],"PUBLISH_NOTIFICATION","notification",notification_id,next_attempt,f"publish-notification:{notification_id}:retry:{int(item['attempts'])+1}",now,now))
            return self.get_notification(notification_id)
        now=utc_now();cid=int(remote["id"]);self.workflows._external_status(operation,"SUCCEEDED",str(cid));self.repository.execute("UPDATE notification_outbox SET state='PUBLISHED',attempts=attempts+1,remote_comment_id=?,updated_at=? WHERE id=?",(cid,now,notification_id));return self.get_notification(notification_id)

    def list_incidents(self,state: str|None=None) -> dict[str,Any]:
        return {"incidents":self.repository.query_all("SELECT * FROM operational_incidents WHERE (? IS NULL OR state=?) ORDER BY opened_at,id",(state,state))}
    def get_incident(self,value: str) -> dict[str,Any]:
        row=self.repository.query_one("SELECT * FROM operational_incidents WHERE id=?",(value,))
        if not row:raise ValueError("incidencia inexistente")
        row["public_details"]=json.loads(row.pop("public_details_json"));row["notifications"]=self.repository.query_all("SELECT * FROM notification_outbox WHERE incident_id=? ORDER BY generation,id",(value,));return row
    def list_notifications(self,state: str|None=None) -> dict[str,Any]:
        return {"notifications":self.repository.query_all("SELECT * FROM notification_outbox WHERE (? IS NULL OR state=?) ORDER BY created_at,id",(state,state))}
    def get_notification(self,value: str) -> dict[str,Any]:
        row=self.repository.query_one("SELECT * FROM notification_outbox WHERE id=?",(value,))
        if not row:raise ValueError("notificación inexistente")
        return row

    def reconcile_unknown(self) -> dict[str,int]:
        confirmed=0
        for item in self.repository.query_all("SELECT id FROM notification_outbox WHERE state='UNKNOWN'"):
            if self.publish(item["id"])["state"]=="PUBLISHED":confirmed+=1
        return {"confirmed":confirmed}
