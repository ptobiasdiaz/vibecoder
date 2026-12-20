"""Administrative application service owned by the daemon."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Mapping

from .domain import ExecutionCapacity, GitHubConnectivity
from .agent_service import AgentService
from .history import HistoryService
from .operational import derive_operational_state
from .sqlite import SQLiteRepository
from .recovery import RecoveryService
from .timebase import TemporalDiagnostics
if TYPE_CHECKING:
    from .approvals import RuntimeApprovalService
    from .github_identity import GitHubIdentityService
    from .projects import ProjectService
    from .plugin_registry import PluginRegistry
    from .workers import WorkerService


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class PeerIdentity:
    pid: int
    uid: int
    gid: int
    supplementary_gids: frozenset[int] = frozenset()

    @property
    def actor(self) -> str:
        return f"unix:uid={self.uid}:gid={self.gid}:pid={self.pid}"


class AuthorizationError(RuntimeError):
    pass


class UnknownOperation(RuntimeError):
    pass


class LocalAuthorizer:
    def __init__(self, admin_gid: int):
        self.admin_gid = admin_gid

    def is_administrator(self, peer: PeerIdentity) -> bool:
        return peer.uid == 0 or peer.gid == self.admin_gid or self.admin_gid in peer.supplementary_gids


class ControlService:
    READ_OPERATIONS = frozenset({"status", "doctor", "github.status", "project.list",
                                 "project.status", "project.users", "plugin.list", "plugin.show",
                                 "worker.list", "worker.status", "worker.registration-status", "approval.list", "approval.show",
                                 "workflow.status", "job.list", "maintenance.status", "maintenance.check",
                                 "attempt.list", "backup.list", "backup.verify",
                                 "agent.list", "agent.show", "agent.history",
                                 "incident.list", "incident.show", "notification.list", "notification.show", "clock.status"})
    MUTATING_OPERATIONS = frozenset({"pause", "resume", "github.login", "github.verify",
                                     "project.add", "project.authorize", "project.deauthorize"})

    def __init__(self, repository: SQLiteRepository, authorizer: LocalAuthorizer,
                 github_identity: "GitHubIdentityService | None" = None,
                 projects: "ProjectService | None" = None,
                 plugins: "PluginRegistry | None" = None,
                 workers: "WorkerService | None" = None,
                 approvals: "RuntimeApprovalService | None" = None,
                 scheduler: Any = None, maintenance: Any = None):
        self.repository = repository
        self.authorizer = authorizer
        self.github_identity = github_identity
        self.projects = projects
        self.plugins = plugins
        self.workers = workers
        self.approvals = approvals
        self.scheduler, self.maintenance = scheduler, maintenance
        self.recovery = RecoveryService(repository, scheduler=scheduler, workers=workers)
        self.MUTATING_OPERATIONS = self.MUTATING_OPERATIONS | frozenset(
            {"worker.add", "worker.remove", "worker.set-policy", "worker.enable", "worker.disable", "worker.login", "worker.login-status", "worker.login-cancel", "worker.logout", "worker.verify",
             "approval.approve", "approval.deny", "workflow.poll", "maintenance.reconcile",
             "plan.retry", "task.retry", "maintenance.clear-barrier", "maintenance.reconcile-no-effect",
             "task.inspect", "task.reconcile", "task.resolve", "session.inspect", "session.reconcile", "session.resolve",
             "recovery.list", "recovery.show",
             "backup.create", "backup.restore"})
        self._ensure_installation()

    def _ensure_installation(self) -> None:
        if not self.repository.query_one("SELECT id FROM installation LIMIT 1"):
            now = utc_now()
            self.repository.execute("INSERT INTO installation VALUES(?,?,?)",
                                    (str(uuid.uuid4()), now, now))

    def dispatch(self, operation: str, arguments: Mapping[str, Any], peer: PeerIdentity) -> dict[str, Any]:
        if operation not in self.READ_OPERATIONS | self.MUTATING_OPERATIONS:
            raise UnknownOperation(f"operación desconocida: {operation}")
        if operation == "github.login":
            if set(arguments) != {"token"} or not isinstance(arguments.get("token"), str):
                raise ValueError("github.login requiere exclusivamente un token")
        elif operation == "project.add":
            if set(arguments) != {"observation", "branch", "ignore_dirty"} or not isinstance(arguments.get("observation"), Mapping) or (arguments["branch"] is not None and not isinstance(arguments["branch"], str)) or not isinstance(arguments["ignore_dirty"], bool):
                raise ValueError("argumentos de project.add no válidos")
        elif operation in {"project.status", "project.users"}:
            if set(arguments) != {"project"} or not isinstance(arguments.get("project"), str):
                raise ValueError(f"{operation} requiere project")
        elif operation in {"project.authorize", "project.deauthorize"}:
            if set(arguments) != {"project", "login"} or not all(isinstance(arguments.get(k), str) for k in ("project", "login")):
                raise ValueError(f"argumentos de {operation} no válidos")
        elif operation == "plugin.show":
            if set(arguments) != {"plugin"} or not isinstance(arguments.get("plugin"), str): raise ValueError("plugin.show requiere plugin")
        elif operation in {"worker.add", "worker.registration-status"}:
            if set(arguments) not in ({"plugin", "name"}, {"plugin", "name", "approval_policy"}) or not isinstance(arguments.get("plugin"), str) or (arguments["name"] is not None and not isinstance(arguments["name"], str)) or (arguments.get("approval_policy") is not None and not isinstance(arguments["approval_policy"], str)): raise ValueError(f"argumentos de {operation} no válidos")
            if operation == "worker.registration-status" and arguments["name"] is None: raise ValueError("worker.registration-status requiere name")
        elif operation == "worker.set-policy":
            if set(arguments) != {"worker", "approval_policy"} or not all(isinstance(arguments.get(x), str) for x in ("worker", "approval_policy")): raise ValueError("worker.set-policy requiere worker y approval_policy")
        elif operation in {"worker.status", "worker.remove", "worker.enable", "worker.disable", "worker.login", "worker.logout", "worker.verify"}:
            if set(arguments) != {"worker"} or not isinstance(arguments.get("worker"), str): raise ValueError(f"{operation} requiere worker")
        elif operation in {"worker.login-status", "worker.login-cancel"}:
            if set(arguments) != {"worker", "operation_id"} or not all(isinstance(arguments.get(x), str) for x in ("worker", "operation_id")):
                raise ValueError("worker.login-status requiere worker y operation_id")
        elif operation == "approval.list":
            if set(arguments) - {"pending", "worker"} or not isinstance(arguments.get("pending", False), bool) or (arguments.get("worker") is not None and not isinstance(arguments["worker"], str)):
                raise ValueError("argumentos de approval.list no válidos")
        elif operation in {"approval.show", "approval.approve", "approval.deny"}:
            if set(arguments) != {"approval"} or not isinstance(arguments.get("approval"), str):
                raise ValueError(f"{operation} requiere approval")
        elif operation in {"workflow.poll"}:
            if set(arguments) != {"project"} or not isinstance(arguments.get("project"), str): raise ValueError("workflow.poll requiere project")
        elif operation == "plan.retry":
            if set(arguments) != {"project","issue"} or not isinstance(arguments.get("project"),str) or not isinstance(arguments.get("issue"),int): raise ValueError("plan.retry requiere project e issue")
        elif operation == "task.retry":
            if set(arguments) != {"task"} or not isinstance(arguments.get("task"),str): raise ValueError("task.retry requiere task")
        elif operation in {"task.inspect", "task.reconcile"}:
            if set(arguments) != {"task"} or not isinstance(arguments.get("task"),str): raise ValueError(f"{operation} requiere task")
        elif operation == "task.resolve":
            if set(arguments) != {"task","resolution","reason","request_key"} or not all(isinstance(arguments.get(k),str) for k in ("task","resolution","reason","request_key")): raise ValueError("task.resolve requiere task, resolution, reason y request_key")
        elif operation in {"session.inspect", "session.reconcile", "session.resolve"}:
            expected={"session"} if operation=="session.inspect" else ({"session","request_key"} if operation=="session.reconcile" else {"session","reason","request_key"})
            if set(arguments)!=expected or not all(isinstance(arguments.get(k),str) for k in expected): raise ValueError(f"argumentos de {operation} no válidos")
        elif operation == "recovery.list":
            if set(arguments)-{"task"} or (arguments.get("task") is not None and not isinstance(arguments["task"],str)): raise ValueError("argumentos de recovery.list no válidos")
        elif operation == "recovery.show":
            if set(arguments)!={"resolution"} or not isinstance(arguments.get("resolution"),str): raise ValueError("recovery.show requiere resolution")
        elif operation == "attempt.list":
            if set(arguments)-{"kind","operation_id"} or (arguments.get("kind") is not None and not isinstance(arguments["kind"],str)) or (arguments.get("operation_id") is not None and not isinstance(arguments["operation_id"],str)): raise ValueError("argumentos de attempt.list no válidos")
        elif operation in {"incident.list","notification.list"}:
            if set(arguments)-{"state"} or (arguments.get("state") is not None and not isinstance(arguments["state"],str)):raise ValueError("filtro de estado inválido")
        elif operation in {"incident.show","notification.show"}:
            key="incident" if operation.startswith("incident") else "notification"
            if set(arguments)!={key} or not isinstance(arguments.get(key),str):raise ValueError(f"{operation} requiere {key}")
        elif operation == "clock.status":
            if arguments:raise ValueError("clock.status no acepta argumentos")
        elif operation == "agent.list":
            if set(arguments)-{"project","status"} or not isinstance(arguments.get("project"),str) or (arguments.get("status") is not None and not isinstance(arguments["status"],str)): raise ValueError("argumentos de agent.list no válidos")
        elif operation == "agent.show":
            if set(arguments)-{"project","agent","revision"} or not all(isinstance(arguments.get(k),str) for k in ("project","agent")) or (arguments.get("revision") is not None and not isinstance(arguments["revision"],int)): raise ValueError("argumentos de agent.show no válidos")
        elif operation == "agent.history":
            allowed={"project","agent","issue","task","attempt","conversation","turn","limit","before","max_cursor"}
            if set(arguments)-allowed or not all(isinstance(arguments.get(k),str) for k in ("project","agent")) or not isinstance(arguments.get("limit"),int): raise ValueError("argumentos de agent.history no válidos")
            if arguments.get("issue") is not None and not isinstance(arguments["issue"],int): raise ValueError("issue debe ser entero")
            if any(arguments.get(k) is not None and not isinstance(arguments[k],str) for k in ("task","attempt","conversation","turn","before")): raise ValueError("filtro histórico inválido")
            if arguments.get("max_cursor") is not None and not isinstance(arguments["max_cursor"],int): raise ValueError("max_cursor inválido")
        elif operation in {"backup.verify", "backup.restore"}:
            if set(arguments) != {"backup"} or not isinstance(arguments.get("backup"), str): raise ValueError(f"{operation} requiere backup")
        elif operation == "maintenance.clear-barrier":
            if set(arguments) != {"barrier"} or not isinstance(arguments.get("barrier"), str): raise ValueError("maintenance.clear-barrier requiere barrier")
        elif operation == "maintenance.reconcile-no-effect":
            if set(arguments) != {"execution"} or not isinstance(arguments.get("execution"), str): raise ValueError("maintenance.reconcile-no-effect requiere execution")
        elif arguments:
            raise ValueError(f"{operation} no acepta argumentos")
        if operation in self.MUTATING_OPERATIONS and not self.authorizer.is_administrator(peer):
            self.audit(peer.actor, operation, "control", None, "DENIED", "autorización local rechazada")
            raise AuthorizationError("se requiere root o pertenencia a vibecoder-admin")
        if operation == "status":
            return self.status()
        if operation == "doctor":
            return self.doctor()
        if operation.startswith("github."):
            if self.github_identity is None:
                raise ValueError("subsistema GitHub no disponible")
            if operation == "github.status":
                return self.github_identity.status()
            if operation == "github.login":
                return self.github_identity.login(str(arguments["token"]), peer.actor)
            return self.github_identity.verify_current(peer.actor)
        if operation.startswith("project."):
            if self.projects is None:
                raise ValueError("subsistema de proyectos no disponible")
            if operation == "project.add":
                return self.projects.register(arguments["observation"], branch=arguments["branch"],
                                              ignore_dirty=arguments["ignore_dirty"], actor=peer.actor)
            if operation == "project.list":
                return {"projects": self.projects.list()}
            if operation == "project.status":
                return self.projects.get(str(arguments["project"]))
            if operation == "project.users":
                return self.projects.users(str(arguments["project"]))
            if operation == "project.authorize":
                return self.projects.authorize(str(arguments["project"]), str(arguments["login"]), peer.actor)
            return self.projects.deauthorize(str(arguments["project"]), str(arguments["login"]), peer.actor)
        if operation.startswith("plugin."):
            if self.plugins is None: raise ValueError("subsistema de plugins no disponible")
            if operation == "plugin.list": return {"plugins": self.plugins.list()}
            return self.plugins.resolve(str(arguments["plugin"])).public()
        if operation.startswith("worker."):
            if self.workers is None: raise ValueError("subsistema de workers no disponible")
            if operation == "worker.list": return {"workers": self.workers.list()}
            if operation == "worker.status": return self.workers.get(str(arguments["worker"]))
            if operation == "worker.registration-status": return self.workers.registration_status(
                str(arguments["plugin"]), str(arguments["name"]),
                approval_policy=arguments.get("approval_policy"))
            if operation == "worker.add": return self.workers.add(str(arguments["plugin"]), arguments["name"], peer.actor, approval_policy=arguments.get("approval_policy"))
            if operation == "worker.remove": return self.workers.remove(str(arguments["worker"]), peer.actor)
            if operation == "worker.set-policy": return self.workers.set_approval_policy(str(arguments["worker"]), str(arguments["approval_policy"]), peer.actor)
            if operation == "worker.login": return self.workers.start_login(str(arguments["worker"]), peer.actor)
            if operation == "worker.login-status": return self.workers.login_status(str(arguments["worker"]), str(arguments["operation_id"]), peer.actor)
            if operation == "worker.login-cancel": return self.workers.cancel_login(str(arguments["worker"]), str(arguments["operation_id"]), peer.actor)
            if operation == "worker.logout": return self.workers.logout(str(arguments["worker"]), peer.actor)
            if operation == "worker.verify": return self.workers.probe(str(arguments["worker"]), peer.actor)
            if operation == "worker.enable": return self.workers.enable(str(arguments["worker"]), peer.actor)
            return self.workers.disable(str(arguments["worker"]), peer.actor)
        if operation.startswith("approval."):
            if self.approvals is None: raise ValueError("subsistema de aprobaciones no disponible")
            if operation == "approval.list":
                worker_id = None
                if arguments.get("worker"):
                    if self.workers is None: raise ValueError("subsistema de workers no disponible")
                    worker_id = str(self.workers.get(str(arguments["worker"]))["id"])
                return {"approvals": self.approvals.list(pending=bool(arguments.get("pending", False)), worker_id=worker_id)}
            approval_id = str(arguments["approval"])
            if operation == "approval.show": return self.approvals.get(approval_id)
            decision = "APPROVE" if operation == "approval.approve" else "DENY"
            result = self.approvals.decide(approval_id, decision, peer.actor)
            self.audit(peer.actor, operation, "runtime_approval", approval_id, "SUCCEEDED", f"decisión {decision}")
            return result
        if operation == "workflow.status":
            planning_validations=self.repository.query_all("""SELECT id,issue_id,state,correction_count,
                max_corrections,diagnostics_json,failure_category,plan_revision_id,created_at,updated_at
                FROM planning_validation_operations ORDER BY created_at,id""")
            for item in planning_validations:
                item["diagnostics"]=json.loads(str(item.pop("diagnostics_json")))
            return {"issues": self.repository.query_all("SELECT id,project_id,issue_number,status,updated_at FROM issue_workflows ORDER BY updated_at DESC"),
                    "plans": self.repository.query_all("SELECT p.id,p.issue_id,p.revision,p.contract_version,p.canonical_hash,m.status materialization_status,m.error materialization_error,p.created_at FROM plan_revisions p LEFT JOIN plan_materializations m ON m.plan_revision_id=p.id ORDER BY p.created_at DESC"),
                    "planning_validations": planning_validations,
                    "agent_operations": self.repository.query_all("SELECT plan_revision_id,ordinal,operation,identifier,expected_revision,status,result_agent_id,result_revision FROM plan_agent_operations ORDER BY plan_revision_id,ordinal"),
                    "tasks": self.repository.query_all("""SELECT t.id,t.logical_id,t.visible_number,t.visible_ref,t.title,
                        t.canonical_branch,t.canonical_pr_title,i.issue_number,c.sequence plan_number,
                        a.identifier agent,t.agent_revision,t.status,t.updated_at,
                        cw.category wait_category,cw.reason wait_reason,cw.first_detected_at wait_started_at,
                        cw.next_check_at,cw.reevaluation_count
                        FROM tasks t JOIN agents a ON a.id=t.agent_id JOIN issue_workflows i ON i.id=t.issue_id
                        JOIN plan_revision_cycles pc ON pc.plan_revision_id=t.plan_revision_id
                        JOIN plan_cycles c ON c.id=pc.plan_id
                        LEFT JOIN scheduled_jobs sj ON sj.kind='EXECUTE_TASK' AND sj.source_id=t.id AND sj.state='PENDING'
                        LEFT JOIN capacity_waits cw ON cw.job_id=sj.id AND cw.state='WAITING'
                        ORDER BY i.project_id,i.issue_number,t.visible_number"""),
                    "conversations": self.repository.query_all("""SELECT q.id,i.issue_number,q.kind,q.state,
                        a.identifier target_agent,q.attempt_count,q.error_category,q.created_at,q.updated_at
                        FROM conversation_requests q JOIN issue_workflows i ON i.id=q.issue_id
                        LEFT JOIN agents a ON a.id=q.target_agent_id ORDER BY q.created_at,q.id"""),
                    "delegations": self.repository.query_all("""SELECT d.id,d.source_request_id,d.delegated_request_id,
                        a.identifier target_agent,d.created_at FROM conversation_delegations d
                        JOIN agents a ON a.id=d.target_agent_id ORDER BY d.created_at,d.id"""),
                    "activation_periods": self.repository.query_all("SELECT issue_id,generation,activated_by,activated_at,deactivated_by,deactivated_at FROM issue_activation_periods ORDER BY activated_at,id"),
                    "plan_cycles": self.repository.query_all("SELECT id,issue_id,sequence,state,created_at,updated_at FROM plan_cycles ORDER BY issue_id,sequence"),
                    "label_actions": self.repository.query_all("""SELECT a.id,e.issue_id,a.action,a.plan_id,a.plan_revision_id,a.plan_digest,
                        a.activation_generation,a.state,a.reason,e.actor_github_id,e.remote_created_at FROM plan_label_actions a
                        JOIN github_label_events e ON e.id=a.label_event_id ORDER BY e.remote_created_at,e.remote_event_id"""),
                    "temporal_holds": self.repository.query_all("""SELECT h.id,h.label_event_id,h.reason,h.state,h.created_at,h.updated_at,h.released_at,
                        e.issue_id,e.remote_event_id,e.remote_created_at FROM temporal_event_holds h
                        JOIN github_label_events e ON e.id=h.label_event_id ORDER BY h.created_at,h.id"""),
                    "label_projection": self.repository.query_all("SELECT * FROM issue_label_projection ORDER BY issue_id"),
                    "pull_requests": self.repository.query_all("""SELECT pr.id,pr.number,pr.status,pr.head_ref,pr.base_ref,
                        t.id task_id,t.visible_ref,t.canonical_pr_title,pr.updated_at FROM pull_requests pr
                        JOIN tasks t ON t.id=pr.task_id ORDER BY pr.created_at""")}
        if operation == "clock.status":
            return TemporalDiagnostics(self.repository).observe_local()
        if operation == "workflow.poll":
            if self.scheduler is None: raise ValueError("scheduler no disponible")
            if self.projects is None: raise ValueError("proyectos no disponibles")
            item=self.projects.get(str(arguments["project"]));result=self.scheduler.workflows.poll(str(item["id"]));self.audit(peer.actor,operation,"project",str(item["id"]),"SUCCEEDED","poll solicitado");return result
        if operation == "plan.retry":
            return self.scheduler.workflows.retry_plan(str(arguments["project"]),int(arguments["issue"]),peer.actor)
        if operation == "task.retry":
            return self.scheduler.workflows.retry_task(str(arguments["task"]),peer.actor)
        if operation == "task.inspect":
            return self.recovery.inspect_task(str(arguments["task"]))
        if operation == "task.reconcile":
            return self.recovery.reconcile_task(str(arguments["task"]),peer.actor)
        if operation == "task.resolve":
            return self.recovery.resolve_task(str(arguments["task"]),str(arguments["resolution"]),
                str(arguments["reason"]),peer.actor,str(arguments["request_key"]))
        if operation == "session.inspect":
            return self.recovery.inspect_session(str(arguments["session"]))
        if operation == "session.reconcile":
            return self.recovery.reconcile_session(str(arguments["session"]),peer.actor,str(arguments["request_key"]))
        if operation == "session.resolve":
            return self.recovery.resolve_session(str(arguments["session"]),str(arguments["reason"]),peer.actor,str(arguments["request_key"]))
        if operation == "recovery.list":
            return self.recovery.list_resolutions(task_id=arguments.get("task"))
        if operation == "recovery.show":
            return self.recovery.get_resolution(str(arguments["resolution"]))
        if operation == "attempt.list":
            return {"attempts":self.scheduler.workflows.attempts(arguments.get("kind"),arguments.get("operation_id"))}
        if operation.startswith("incident.") or operation.startswith("notification."):
            incidents=getattr(self.scheduler,"incidents",None)
            if incidents is None:raise ValueError("subsistema de incidencias no disponible")
            if operation=="incident.list":return incidents.list_incidents(arguments.get("state"))
            if operation=="incident.show":return incidents.get_incident(str(arguments["incident"]))
            if operation=="notification.list":return incidents.list_notifications(arguments.get("state"))
            return incidents.get_notification(str(arguments["notification"]))
        if operation.startswith("agent."):
            if self.projects is None: raise ValueError("subsistema de proyectos no disponible")
            project=self.projects.get(str(arguments["project"])); agents=AgentService(self.repository)
            if operation=="agent.list":
                return {"agents":[self._agent_public(agents,item) for item in agents.list(str(project["id"]),status=arguments.get("status"))]}
            agent=agents.get_by_identifier(str(project["id"]),str(arguments["agent"]))
            if operation=="agent.show":
                revision=agents.revision(agent.id,int(arguments["revision"])) if arguments.get("revision") is not None else agents.current_definition(agent.id)
                lease=self.repository.query_one("""SELECT id,status,worker_id,generation,operation_type,acquired_at,
                    heartbeat_at,expires_at,release_reason FROM agent_execution_leases WHERE agent_id=?
                    ORDER BY generation DESC LIMIT 1""",(agent.id,))
                handles=self.repository.query_all("""SELECT id,provider,worker_id,history_cursor,agent_revision,
                    availability,logical_status,last_used_at,invalidation_reason FROM native_session_handles
                    WHERE agent_id=? ORDER BY created_at DESC LIMIT 20""",(agent.id,))
                continuity=self.repository.query_one("""SELECT mode,worker_id,history_cursor,reason,created_at
                    FROM agent_continuity_decisions WHERE agent_id=? ORDER BY created_at DESC,id DESC LIMIT 1""",(agent.id,))
                assignments=self.repository.query_all("""SELECT t.id,t.logical_id,t.visible_number,t.visible_ref,
                    t.canonical_branch,t.canonical_pr_title,t.agent_revision,t.status,p.id plan_revision_id,
                    i.issue_number,c.sequence plan_number FROM tasks t JOIN plan_revisions p ON p.id=t.plan_revision_id
                    JOIN issue_workflows i ON i.id=t.issue_id JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id
                    JOIN plan_cycles c ON c.id=pc.plan_id WHERE t.agent_id=? ORDER BY i.issue_number,t.visible_number""",(agent.id,))
                operations=self.repository.query_all("""SELECT o.operation,o.status,o.result_revision,p.id plan_revision_id,
                    i.issue_number FROM plan_agent_operations o JOIN plan_revisions p ON p.id=o.plan_revision_id
                    JOIN issue_workflows i ON i.id=p.issue_id WHERE o.result_agent_id=? ORDER BY p.created_at""",(agent.id,))
                return {**self._agent_public(agents,agent,revision),"history":HistoryService(self.repository).statistics(agent.id),
                    "execution":{"latest_lease":lease,"active":bool(lease and lease["status"] in {"RESERVED","ACTIVE","UNKNOWN"})},
                    "native_sessions":handles,"latest_continuity":continuity,"assignments":assignments,
                    "approved_plan_operations":operations,"lifecycle":[{"id":event.id,"operation":event.operation,
                        "from_status":event.from_status.value if event.from_status else None,"to_status":event.to_status.value,
                        "provenance":dict(event.provenance),"created_at":event.created_at}
                        for event in agents.lifecycle_events(agent.id)]}
            return HistoryService(self.repository).history(agent.id,issue_number=arguments.get("issue"),
                task_id=arguments.get("task"),attempt_id=arguments.get("attempt"),
                conversation_id=arguments.get("conversation"),turn_id=arguments.get("turn"),
                limit=int(arguments["limit"]),before=arguments.get("before"),max_cursor=arguments.get("max_cursor"))
        if operation == "job.list":
            return {"jobs":self.repository.query_all("""SELECT j.id,j.kind,j.source_type,j.source_id,j.state,
                j.attempts,j.eligible_at,j.updated_at,c.category wait_category,c.reason wait_reason,
                c.first_detected_at wait_started_at,c.next_check_at,c.reevaluation_count
                FROM scheduled_jobs j LEFT JOIN capacity_waits c ON c.job_id=j.id AND c.state='WAITING'
                ORDER BY j.created_at DESC LIMIT 200""")}
        if operation.startswith("maintenance."):
            if self.maintenance is None:raise ValueError("mantenimiento no disponible")
            if operation == "maintenance.status":return self.maintenance.status()
            if operation == "maintenance.check":return self.maintenance.check()
            if operation == "maintenance.clear-barrier":return self.maintenance.clear_barrier(str(arguments["barrier"]),peer.actor)
            if operation == "maintenance.reconcile-no-effect":return self.maintenance.reconcile_no_effect(str(arguments["execution"]),peer.actor)
            return self.scheduler.reconcile(peer.actor) if self.scheduler else {"changed":0}
        if operation.startswith("backup."):
            if self.maintenance is None:raise ValueError("mantenimiento no disponible")
            if operation == "backup.list":return {"backups":self.maintenance.list()}
            if operation == "backup.verify":return self.maintenance.verify(str(arguments["backup"]))
            if operation == "backup.create":return self.maintenance.create_backup(peer.actor)
            return self.maintenance.restore(str(arguments["backup"]),peer.actor)
        if operation == "pause":
            return self.pause(peer.actor)
        return self.resume(peer.actor)

    @staticmethod
    def _agent_public(service: AgentService, agent: Any, revision: Any = None) -> dict[str, Any]:
        revision=revision or service.current_definition(agent.id)
        return {"id":agent.id,"project_id":agent.project_id,"identifier":agent.identifier,
            "name":revision.name,"kind":agent.kind.value,"status":agent.status.value,
            "role":revision.role,"responsibilities":list(revision.responsibilities),
            "exclusions":list(revision.exclusions),"instruction_path":agent.instruction_path,
            "current_revision":agent.current_revision,"revision":revision.revision,
            "created_at":agent.created_at,"updated_at":agent.updated_at,
            "origin_kind":agent.origin_kind.value,"origin":dict(agent.origin),
            "revision_provenance":dict(revision.provenance)}

    def status(self) -> dict[str, Any]:
        github_row = self.repository.query_one("SELECT status FROM github_identity WHERE singleton=1")
        github = GitHubConnectivity(github_row["status"]) if github_row else GitHubConnectivity.UNCONFIGURED
        ready_workers = int(self.repository.query_one(
            """SELECT count(*) AS n FROM workers w WHERE status='READY'
               AND active_executions+(SELECT count(*) FROM worker_capacity_reservations r
                   WHERE r.worker_id=w.id AND r.status='RESERVED')<concurrency_limit""")["n"])
        all_workers = int(self.repository.query_one("SELECT count(*) AS n FROM workers WHERE status<>'RETIRED'")["n"])
        execution = (ExecutionCapacity.AVAILABLE if ready_workers else
                     ExecutionCapacity.DEGRADED if all_workers else ExecutionCapacity.NO_WORKER)
        project_count = int(self.repository.query_one("SELECT count(*) AS n FROM projects")["n"])
        paused = self.repository.query_one(
            "SELECT 1 FROM operational_pauses WHERE scope_type='GLOBAL' AND scope_id IS NULL AND kind='ALL' AND released_at IS NULL LIMIT 1") is not None
        barrier_count = int(self.repository.query_one(
            "SELECT count(*) AS n FROM recovery_barriers WHERE status='ACTIVE'")["n"])
        capacity_wait_count = int(self.repository.query_one(
            "SELECT count(*) AS n FROM capacity_waits WHERE state='WAITING'")["n"])
        open_incident_count=int(self.repository.query_one("SELECT count(*) n FROM operational_incidents WHERE state='OPEN'")["n"])
        pending_notification_count=int(self.repository.query_one("SELECT count(*) n FROM notification_outbox WHERE state IN ('PENDING','PUBLISHING','WAITING_RETRY','UNKNOWN')")["n"])
        temporal=TemporalDiagnostics(self.repository).status()
        state = derive_operational_state(github, execution,
            administratively_paused=paused, recovery_barrier=barrier_count > 0,
            projects_available=project_count > 0, eligible_work=False)
        display_state = ("READY/ONLINE" if state.readiness.value == "READY" else
                         "STANDBY/ONLINE" if state.online else "STANDBY/OFFLINE")
        return {
            "operational_state": display_state,
            "public_state": state.readiness.value,
            "connectivity": github.value,
            "online": state.online,
            "execution_capacity": execution.value,
            "administratively_paused": paused,
            "recovery_barrier": barrier_count > 0,
            "recovery_barrier_count": barrier_count,
            "capacity_wait_count": capacity_wait_count,
            "open_incident_count":open_incident_count,
            "pending_notification_count":pending_notification_count,
            "temporal_diagnostic":temporal,
            "project_count": project_count,
            "ready_worker_count": ready_workers,
            "daemon_available": True,
            "work_allowed": state.work_allowed,
        }

    def doctor(self) -> dict[str, Any]:
        status = self.status()
        integrity = self.repository.integrity_check()
        checks = [
            {"name": "daemon", "status": "OK", "detail": "control API disponible"},
            {"name": "protocol", "status": "OK", "detail": "version 1"},
            {"name": "sqlite", "status": "OK" if integrity == ["ok"] else "ERROR",
             "detail": ", ".join(integrity)},
            {"name": "github", "status": "NOT_CONFIGURED" if status["connectivity"] == "UNCONFIGURED" else status["connectivity"],
             "detail": "ejecute vibecoder github login" if status["connectivity"] == "UNCONFIGURED" else ""},
            {"name": "workers", "status": "NOT_CONFIGURED" if status["ready_worker_count"] == 0 else "OK",
             "detail": "no hay workers READY" if status["ready_worker_count"] == 0 else ""},
            {"name": "recovery_barrier", "status": "ERROR" if status["recovery_barrier"] else "OK",
             "detail": f'{status["recovery_barrier_count"]} barrera(s) activa(s)'},
        ]
        return {"schema_version": self.repository.schema_version, "protocol_version": 1,
                "database_integrity": integrity, "operational": status, "checks": checks}

    def pause(self, actor: str) -> dict[str, Any]:
        row = self.repository.query_one(
            "SELECT id,released_at FROM operational_pauses WHERE scope_type='GLOBAL' AND scope_id IS NULL AND kind='ALL' ORDER BY created_at DESC LIMIT 1")
        if row and row["released_at"] is None:
            return {"changed": False, "paused": True}
        now, pause_id = utc_now(), str(uuid.uuid4())
        with self.repository.transaction():
            self.repository.execute(
                "INSERT INTO operational_pauses(id,scope_type,scope_id,kind,reason,actor,created_at,released_at) VALUES(?,?,?,?,?,?,?,NULL)",
                (pause_id, "GLOBAL", None, "ALL", "administrative pause", actor, now))
            self.audit(actor, "pause", "operational_pause", pause_id, "SUCCEEDED", "pausa global activada")
        return {"changed": True, "paused": True}

    def resume(self, actor: str) -> dict[str, Any]:
        rows = self.repository.query_all(
            "SELECT id FROM operational_pauses WHERE scope_type='GLOBAL' AND scope_id IS NULL AND kind='ALL' AND released_at IS NULL")
        if not rows:
            return {"changed": False, "paused": False}
        now = utc_now()
        with self.repository.transaction():
            for row in rows:
                self.repository.execute("UPDATE operational_pauses SET released_at=? WHERE id=?", (now, row["id"]))
            self.audit(actor, "resume", "operational_pause", None, "SUCCEEDED", "pausa global levantada")
        return {"changed": True, "paused": False}

    def audit(self, actor: str, operation: str, target_type: str,
              target_id: str | None, result: str, detail: str) -> None:
        self.repository.execute(
            "INSERT INTO audit_events(id,actor,operation,target_type,target_id,result,detail_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), actor, operation, target_type, target_id, result,
             json.dumps({"message": detail}, ensure_ascii=False), utc_now()))
