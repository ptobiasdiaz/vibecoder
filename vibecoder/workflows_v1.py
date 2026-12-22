"""Provider-neutral Issues -> plans -> tasks -> pull requests workflow.

Every remote effect is preceded by an ``external_operations`` intention.  The
module deliberately exposes no merge operation and filters untrusted text
before it can reach a worker.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import quote

import httpx

from .agent_service import AgentService
from .conversation import ConversationContract, safe_response
from .errors import (ConflictError, NotFoundError, OperationError,
                     RetryDeferred, ValidationError, WorkerUnavailableError)
from .github_identity import GitHubVerificationError, GitHubFailureCategory, utc_now
from .github_labels import BY_NAME, LABELS, STATE_LABELS, aggregate_plan_state
from .multi_agent_plans import (MAX_CORRECTIONS, MultiAgentPlanService,
    PlanValidationError, canonical_json, plan_output_schema,
    planning_policy_text)
from .markdown import bullets, render_plan, string_list
from .sqlite import SQLiteRepository
from .task_naming import (canonical_branch, canonical_pr_title, has_task_marker,
                          pull_request_body, task_reference)

MARKER = "<!-- vibecoder:plan:"
LOGICAL_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


class GitHubWorkflowAPI(Protocol):
    def issues(self, token: str, repository: str) -> list[Mapping[str, Any]]: ...
    def comments(self, token: str, repository: str, issue_number: int) -> list[Mapping[str, Any]]: ...
    def post_comment(self, token: str, repository: str, issue_number: int, body: str) -> Mapping[str, Any]: ...
    def issue_events(self, token: str, repository: str, issue_number: int) -> list[Mapping[str, Any]]: ...
    def ensure_label(self, token: str, repository: str, name: str, color: str, description: str) -> Mapping[str, Any]: ...
    def add_label(self, token: str, repository: str, issue_number: int, name: str) -> None: ...
    def remove_label(self, token: str, repository: str, issue_number: int, name: str) -> None: ...
    def create_pull_request(self, token: str, repository: str, *, title: str, head: str, base: str, body: str) -> Mapping[str, Any]: ...
    def update_pull_request(self, token: str, repository: str, number: int, *, body: str) -> Mapping[str, Any]: ...
    def find_pull_request(self, token: str, repository: str, *, head: str, base: str) -> Mapping[str, Any] | None: ...
    def pull_request(self, token: str, repository: str, number: int) -> Mapping[str, Any]: ...
    def reviews(self, token: str, repository: str, number: int) -> list[Mapping[str, Any]]: ...
    def branch_sha(self, token: str, repository: str, branch: str) -> str | None: ...


class HttpGitHubWorkflowAPI:
    def __init__(self, *, api_url: str = "https://api.github.com", timeout: float = 15.0,
                 transport: httpx.BaseTransport | None = None):
        self.api_url, self.timeout, self.transport = api_url.rstrip("/"), timeout, transport

    def issues(self, token: str, repository: str) -> list[Mapping[str, Any]]:
        return self._pages(token,f"/repos/{quote(repository,safe='/')}/issues",{"state":"all"})

    def comments(self, token: str, repository: str, issue_number: int) -> list[Mapping[str, Any]]:
        return self._pages(token,f"/repos/{quote(repository,safe='/')}/issues/{issue_number}/comments",{})

    def post_comment(self, token: str, repository: str, issue_number: int, body: str) -> Mapping[str, Any]:
        return self._request(token, "POST", f"/repos/{quote(repository, safe='/')}/issues/{issue_number}/comments", json_body={"body":body})

    def issue_events(self, token: str, repository: str, issue_number: int) -> list[Mapping[str, Any]]:
        return self._pages(token,f"/repos/{quote(repository,safe='/')}/issues/{issue_number}/events",{})

    def ensure_label(self, token: str, repository: str, name: str, color: str, description: str) -> Mapping[str, Any]:
        path=f"/repos/{quote(repository,safe='/')}/labels/{quote(name,safe='')}"
        try:current=self._request(token,"GET",path)
        except GitHubVerificationError as exc:
            if exc.category is not GitHubFailureCategory.NOT_FOUND:raise
            return self._request(token,"POST",f"/repos/{quote(repository,safe='/')}/labels",json_body={"name":name,"color":color,"description":description})
        if str(current.get("color","")).upper()!=color or str(current.get("description") or "")!=description:
            return self._request(token,"PATCH",path,json_body={"new_name":name,"color":color,"description":description})
        return current

    def add_label(self, token: str, repository: str, issue_number: int, name: str) -> None:
        self._request(token,"POST",f"/repos/{quote(repository,safe='/')}/issues/{issue_number}/labels",json_body={"labels":[name]})

    def remove_label(self, token: str, repository: str, issue_number: int, name: str) -> None:
        try:self._request(token,"DELETE",f"/repos/{quote(repository,safe='/')}/issues/{issue_number}/labels/{quote(name,safe='')}")
        except GitHubVerificationError as exc:
            if exc.category is not GitHubFailureCategory.NOT_FOUND:raise

    def create_pull_request(self, token: str, repository: str, *, title: str, head: str, base: str, body: str) -> Mapping[str, Any]:
        return self._request(token, "POST", f"/repos/{quote(repository, safe='/')}/pulls", json_body={"title":title,"head":head,"base":base,"body":body})

    def update_pull_request(self, token: str, repository: str, number: int, *, body: str) -> Mapping[str, Any]:
        return self._request(token, "PATCH", f"/repos/{quote(repository, safe='/')}/pulls/{number}", json_body={"body":body})

    def find_pull_request(self, token: str, repository: str, *, head: str, base: str) -> Mapping[str, Any] | None:
        owner=repository.split("/",1)[0];values=self._request(token,"GET",f"/repos/{quote(repository,safe='/')}/pulls",params={"state":"all","head":f"{owner}:{head}","base":base,"per_page":10})
        return values[0] if values else None

    def pull_request(self, token: str, repository: str, number: int) -> Mapping[str, Any]:
        return self._request(token, "GET", f"/repos/{quote(repository, safe='/')}/pulls/{number}")

    def reviews(self, token: str, repository: str, number: int) -> list[Mapping[str, Any]]:
        result = self._pages(token,f"/repos/{quote(repository,safe='/')}/pulls/{number}/reviews",{})
        result += self._pages(token,f"/repos/{quote(repository,safe='/')}/pulls/{number}/comments",{})
        return result

    def branch_sha(self, token: str, repository: str, branch: str) -> str | None:
        try:value=self._request(token,"GET",f"/repos/{quote(repository,safe='/')}/git/ref/heads/{quote(branch,safe='')}")
        except GitHubVerificationError as exc:
            if exc.category is GitHubFailureCategory.NOT_FOUND:return None
            raise
        sha=value.get("object",{}).get("sha") if isinstance(value,dict) else None
        return str(sha) if isinstance(sha,str) else None

    def _request(self, token: str, method: str, path: str, *, params=None, json_body=None):
        headers = {"Accept":"application/vnd.github+json","Authorization":f"Bearer {token}",
                   "X-GitHub-Api-Version":"2022-11-28","User-Agent":"vibecoder/0.0.2"}
        try:
            with httpx.Client(base_url=self.api_url, headers=headers, timeout=self.timeout, transport=self.transport) as client:
                response = client.request(method, path, params=params, json=json_body)
        except httpx.TimeoutException as exc:
            raise GitHubVerificationError(GitHubFailureCategory.TIMEOUT, "GitHub no respondió antes del timeout") from exc
        except httpx.NetworkError as exc:
            raise GitHubVerificationError(GitHubFailureCategory.NETWORK, "no se pudo conectar con GitHub") from exc
        accepted = tuple(x.strip() for x in response.headers.get("x-accepted-github-permissions", "").split(",") if x.strip())
        diagnostic={"method":method,"endpoint":path}
        if response.status_code == 401: raise GitHubVerificationError(GitHubFailureCategory.TOKEN_REJECTED, "GitHub rechazó el PAT", status_code=401, **diagnostic)
        if response.status_code == 403: raise GitHubVerificationError(GitHubFailureCategory.ACCESS_DENIED, "GitHub denegó la operación", status_code=403, accepted_permissions=accepted, **diagnostic)
        if response.status_code == 404: raise GitHubVerificationError(GitHubFailureCategory.NOT_FOUND, "recurso GitHub no encontrado o fuera del alcance del PAT", status_code=404, accepted_permissions=accepted, **diagnostic)
        if response.status_code >= 500: raise GitHubVerificationError(GitHubFailureCategory.GITHUB_ERROR, "GitHub no está disponible", status_code=response.status_code)
        if response.status_code not in {200,201,204}: raise GitHubVerificationError(GitHubFailureCategory.GITHUB_ERROR, f"GitHub devolvió HTTP {response.status_code}", status_code=response.status_code)
        if response.status_code == 204:return {}
        value = response.json()
        if not isinstance(value, (dict, list)): raise OperationError("respuesta GitHub inesperada")
        return value

    def _pages(self,token,path,params):
        result=[]
        for page in range(1,101):
            values=self._request(token,"GET",path,params={**params,"per_page":100,"page":page})
            if not isinstance(values,list):raise OperationError("GitHub devolvió una colección inesperada")
            result.extend(values)
            if len(values)<100:return result
        raise OperationError("la paginación GitHub excede el límite seguro")


@dataclass(frozen=True)
class PlanTask:
    logical_id: str
    title: str
    description: str
    agent: str
    dependencies: tuple[str, ...]
    acceptance: tuple[str, ...]


class WorkflowService:
    def __init__(self, repository: SQLiteRepository, identity: Any, workers: Any,
                 api_factory: Callable[[], GitHubWorkflowAPI] = HttpGitHubWorkflowAPI):
        self.repository, self.identity, self.workers, self.api_factory = repository, identity, workers, api_factory

    def poll(self, project_id: str) -> dict[str, int]:
        project = self._project(project_id); token, identity = self.identity.credential_for_internal_use(); api = self.api_factory()
        authorized = {int(x["github_user_id"]) for x in self.repository.query_all("SELECT github_user_id FROM project_authorized_users WHERE project_id=?", (project_id,))}
        self.provision_labels(project_id,api=api,token=token)
        counts = {"issues":0,"messages":0,"conversations":0,"discarded":0,"approvals":0,"cancellations":0,"merges":0}
        for item in api.issues(token, project["canonical_name"]):
            if "pull_request" in item: continue
            remote_id, number = int(item["id"]), int(item["number"]); author = int(item["user"]["id"])
            issue_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"github-issue:{remote_id}")); now = str(item.get("created_at") or utc_now())
            observed_names={str(x.get("name")) for x in item.get("labels",[]) if isinstance(x,Mapping)}
            if author not in authorized and "vibecoder:active" not in observed_names and not self.repository.query_one("SELECT 1 FROM issue_workflows WHERE id=?",(issue_id,)):
                counts["discarded"] += self._discard(project_id,"ISSUE",str(remote_id),author,now,"UNAUTHORIZED_AUTHOR");continue
            if not self.repository.query_one("SELECT 1 FROM issue_workflows WHERE id=?", (issue_id,)):
                # Polling can run concurrently in the daemon and through the
                # administrative CLI. The stable remote identity makes the
                # insert idempotent; the loser continues with the row created
                # by the winner instead of surfacing a UNIQUE error.
                inserted=self.repository.connection.execute("INSERT OR IGNORE INTO issue_workflows VALUES(?,?,?,?,?,?,?)", (issue_id,project_id,remote_id,number,"NEW",now,utc_now()))
                counts["issues"] += int(inserted.rowcount==1)
            # Existing 0.0.2 databases may legitimately retain an older UUID
            # for the same authoritative remote issue identity. Never replace
            # that identity and never use a freshly derived, non-persisted UUID
            # as a foreign key after INSERT OR IGNORE lost a race/collision.
            persisted_issue=self.repository.query_one("SELECT id FROM issue_workflows WHERE project_id=? AND (github_issue_id=? OR issue_number=?) ORDER BY CASE WHEN github_issue_id=? THEN 0 ELSE 1 END LIMIT 1",(project_id,remote_id,number,remote_id))
            if not persisted_issue:raise ConflictError("no se pudo consolidar la identidad persistente de la Issue")
            issue_id=str(persisted_issue["id"])
            comments=list(api.comments(token, project["canonical_name"], number))
            self._enrich_publication_evidence(issue_id,comments)
            self._ingest_label_events(project,item,issue_id,authorized,api,token,counts)
            self._deactivate_closed_completed(issue_id,item)
            active=self._active_period(issue_id)
            if author not in authorized:
                counts["discarded"] += self._discard(project_id,"ISSUE",str(remote_id),author,now,"UNAUTHORIZED_AUTHOR")
            elif active:
                request=self._ingest_conversation_message(issue_id,project_id,"ISSUE",str(remote_id),author,str(item.get("body") or ""),now,str(item.get("updated_at") or now))
                if request:counts["conversations"]+=1;self._schedule(project_id,"INTERPRET_MESSAGE","conversation_request",request,f"interpret:{request}",20)
            seen_comments:set[str]=set()
            for comment in comments:
                cid, cauthor = str(comment["id"]), int(comment["user"]["id"]); created = str(comment.get("created_at") or utc_now())
                seen_comments.add(cid)
                if cauthor not in authorized:
                    counts["discarded"] += self._discard(project_id,"ISSUE_COMMENT",cid,cauthor,created,"UNAUTHORIZED_AUTHOR"); continue
                body = str(comment.get("body") or "")
                # Comments emitted by vibecoder carry an unforgeable durable
                # plan marker for reconciliation.  They are output, never new
                # agent instructions, even though the PAT owner is authorized.
                if self._is_own_publication(cid,body): continue
                # Reserved publication markers are accepted only when the
                # durable ledger proves that this daemon emitted them.  An
                # otherwise-authorized account may be shared with the PAT
                # owner, so an uncorrelated marker must not be allowed to
                # impersonate daemon output or become agent-visible input.
                if self._has_reserved_publication_marker(body):
                    counts["discarded"] += self._discard(project_id,"ISSUE_COMMENT",cid,cauthor,created,"UNVERIFIED_RESERVED_MARKER")
                    self._reject_conversation_message(cid,"UNVERIFIED_RESERVED_MARKER")
                    continue
                if active:
                    before=self.repository.query_one("SELECT id FROM authorized_messages WHERE remote_kind='ISSUE_COMMENT' AND remote_id=?",(cid,));classification=self.repository.query_one("SELECT classification FROM conversation_message_classifications WHERE message_id=?",(before["id"],)) if before else None
                    historical=created<str(active["activated_at"])
                    if historical:
                        inserted=self._message(issue_id,"ISSUE_COMMENT",cid,cauthor,body,created);request=None
                        if inserted:self._classify_message(cid,"INITIAL_CONTEXT",int(active["generation"]))
                    else:request=None if classification and classification["classification"] in {"INACTIVE_CONTEXT","INITIAL_CONTEXT"} else self._ingest_conversation_message(issue_id,project_id,"ISSUE_COMMENT",cid,cauthor,body,created,str(comment.get("updated_at") or created))
                    if not before:counts["messages"]+=1
                    if request:
                        self._classify_message(cid,"ACTIVE_REQUEST",int(active["generation"]))
                        counts["conversations"]+=1;self._schedule(project_id,"INTERPRET_MESSAGE","conversation_request",request,f"interpret:{request}",20)
                else:
                    inserted=self._message(issue_id,"ISSUE_COMMENT",cid,cauthor,body,created);counts["messages"]+=inserted
                    if inserted:self._classify_message(cid,"INACTIVE_CONTEXT",None)
            for pending in self.repository.query_all("""SELECT q.id,m.remote_id FROM conversation_requests q
                    JOIN authorized_messages m ON m.id=q.message_id WHERE q.issue_id=? AND m.remote_kind='ISSUE_COMMENT'
                    AND q.state IN ('PENDING','WAITING_RETRY')""",(issue_id,)):
                if str(pending["remote_id"]) not in seen_comments:
                    self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='SOURCE_DELETED',updated_at=? WHERE id=?",(utc_now(),pending["id"]))
            self._process_plan_actions(issue_id,counts,api,token)
            self.reconcile_issue_labels(issue_id,api=api,token=token,observed=observed_names,
                                        remote_closed=str(item.get("state") or "").lower()=="closed")
        counts["merges"] += self._poll_pull_requests(project, token, api, authorized)
        now = utc_now(); self.repository.execute("INSERT INTO workflow_cursors VALUES(?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET last_poll_at=excluded.last_poll_at,last_success_at=excluded.last_success_at,last_error=NULL,updated_at=excluded.updated_at", (project_id,now,now,None,now))
        return counts

    def _enrich_publication_evidence(self,issue_id: str,comments: list[Mapping[str,Any]]) -> None:
        missing=self.repository.query_all("""SELECT w.id,w.plan_revision_id FROM workflow_publications w
            JOIN plan_revisions p ON p.id=w.plan_revision_id WHERE p.issue_id=? AND w.status='SUCCEEDED'
            AND w.remote_created_at IS NULL""",(issue_id,))
        if not missing:return
        by_marker={str(row["plan_revision_id"]):row for row in missing}
        for comment in comments:
            body=str(comment.get("body") or "")
            for plan_id,row in tuple(by_marker.items()):
                if f"{MARKER}{plan_id} -->" in body and comment.get("created_at"):
                    self.repository.execute("UPDATE workflow_publications SET github_comment_id=?,remote_created_at=?,updated_at=? WHERE id=?",
                        (int(comment["id"]),str(comment["created_at"]),utc_now(),row["id"]));by_marker.pop(plan_id,None)

    def provision_labels(self, project_id: str, *, api: Any | None = None, token: str | None = None) -> int:
        project=self._project(project_id);api=api or self.api_factory()
        if token is None:token,_=self.identity.credential_for_internal_use()
        changed=0
        for label in LABELS:
            key=f"github-label:ensure:{project_id}:{label.name}:v1";op=self._external("GITHUB_LABEL_ENSURE","project",project_id,key,canonical_json(label.__dict__))
            try:remote=api.ensure_label(token,str(project["canonical_name"]),label.name,label.color,label.description)
            except Exception:self._external_status(op,"UNKNOWN");raise
            self._external_status(op,"SUCCEEDED",str(remote.get("id") or label.name));changed+=1
        return changed

    def _ingest_label_events(self,project,item,issue_id,authorized,api,token,counts):
        events=sorted(api.issue_events(token,str(project["canonical_name"]),int(item["number"])),key=lambda x:(str(x.get("created_at") or ""),int(x.get("id") or 0)))
        activation_ties={created for created in {str(x.get("created_at") or "") for x in events}
            if {str(x.get("event") or "") for x in events if str(x.get("created_at") or "")==created and str((x.get("label") or {}).get("name") or "")=="vibecoder:active"}>={"labeled","unlabeled"}}
        for event in events:
            kind=str(event.get("event") or "");label=event.get("label") or {};name=str(label.get("name") or "")
            if kind not in {"labeled","unlabeled"} or name not in {"vibecoder:active","vibecoder:approve","vibecoder:cancel"}:continue
            remote=str(event.get("id"));actor=int((event.get("actor") or {}).get("id") or 0);created=str(event.get("created_at") or utc_now())
            if self.repository.query_one("SELECT 1 FROM github_label_events WHERE remote_event_id=?",(remote,)):continue
            state="PENDING" if actor in authorized else "REJECTED";result=None if state=="PENDING" else "UNAUTHORIZED_ACTOR";eid=str(uuid.uuid4())
            if state=="PENDING" and name=="vibecoder:active" and created in activation_ties:state,result="AMBIGUOUS","INCOMPATIBLE_ACTIVATION_ORDER"
            self.repository.execute("INSERT INTO github_label_events(id,project_id,issue_id,remote_event_id,event_kind,label_name,actor_github_id,remote_created_at,observed_at,processing_state,result,target_plan_revision_id,activation_generation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid,project["id"],issue_id,remote,kind,name,actor,created,utc_now(),state,result,None,None))
            if state in {"REJECTED","AMBIGUOUS"}:continue
            if name=="vibecoder:active":self._apply_activation_event(eid,issue_id,kind,actor,created,api,token,item)
            elif kind=="labeled":
                action="APPROVE" if name=="vibecoder:approve" else "CANCEL";self._record_plan_action(eid,issue_id,action,created)
            else:self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='ACTION_REMOVED',activation_generation=NULL WHERE id=?",(eid,))

    def _apply_activation_event(self,event_id,issue_id,kind,actor,created,api,token,item):
        event=self.repository.query_one("SELECT * FROM github_label_events WHERE id=?",(event_id,));active=self._active_period(issue_id)
        if kind=="labeled":
            if active:self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='ALREADY_ACTIVE',activation_generation=? WHERE id=?",(active["generation"],event_id));return
            generation=int(self.repository.query_one("SELECT coalesce(max(generation),0)+1 n FROM issue_activation_periods WHERE issue_id=?",(issue_id,))["n"])
            self.repository.execute("INSERT INTO issue_activation_periods VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",(str(uuid.uuid4()),issue_id,generation,event["remote_event_id"],actor,created))
            self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='ACTIVATED',activation_generation=? WHERE id=?",(generation,event_id))
            reactivated=generation>1;text=("La conversación con vibecoder ha sido reactivada. Los comentarios realizados durante el periodo de inactividad se tendrán en cuenta como contexto. Puedes continuar la conversación o formular nuevas solicitudes." if reactivated else "La conversación con vibecoder está activada. Puedes plantear preguntas, discutir alternativas, consultar a los especialistas del proyecto o solicitar un plan de trabajo.")
            self._publish_notice(issue_id,f"activation:{generation}",text,api,token)
        else:
            if not active:self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='ALREADY_INACTIVE',activation_generation=NULL WHERE id=?",(event_id,));return
            self.repository.execute("UPDATE issue_activation_periods SET deactivated_event_id=?,deactivated_by=?,deactivated_at=? WHERE id=?",(event["remote_event_id"],actor,created,active["id"]))
            self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='DEACTIVATED',activation_generation=? WHERE id=?",(active["generation"],event_id))
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='ISSUE_DEACTIVATED',updated_at=? WHERE issue_id=? AND state IN ('PENDING','WAITING_RETRY','DELEGATION_PENDING')",(utc_now(),issue_id))
            cycle=self._current_plan(issue_id);suffix=(" La propuesta de plan se conserva, pero no podrá aprobarse mientras la conversación permanezca inactiva." if cycle and cycle["state"]=="PROPOSED" else " El plan aprobado continuará ejecutándose normalmente, incluidas las tareas pendientes, los reintentos y las publicaciones de resultados." if cycle and cycle["state"] in {"MATERIALIZED","CANCELLING"} else " No procesaré nuevas solicitudes conversacionales hasta que vuelvas a añadir la etiqueta `vibecoder:active`.")
            self._publish_notice(issue_id,f"deactivation:{active['generation']}","La conversación con vibecoder ha sido desactivada."+suffix,api,token)

    def _record_plan_action(self,event_id,issue_id,action,created):
        event=self.repository.query_one("SELECT * FROM github_label_events WHERE id=?",(event_id,));target=self._published_plan_at(issue_id,created);period=self._active_period(issue_id)
        temporal_reason=None
        if not target:
            candidate=self.repository.query_one("""SELECT p.*,c.plan_id,w.remote_created_at FROM plan_revisions p
                JOIN workflow_publications w ON w.plan_revision_id=p.id JOIN plan_revision_cycles c ON c.plan_revision_id=p.id
                WHERE p.issue_id=? AND w.status='SUCCEEDED' AND c.eligibility='ELIGIBLE'
                ORDER BY p.revision DESC LIMIT 1""",(issue_id,))
            if candidate:
                target=candidate
                temporal_reason="PUBLICATION_EVIDENCE_MISSING" if candidate["remote_created_at"] is None else "CAUSAL_ORDER_AMBIGUOUS"
        if action=="CANCEL" and not target:
            target=self.repository.query_one("""SELECT p.*,c.plan_id FROM plan_revisions p JOIN plan_revision_cycles c ON c.plan_revision_id=p.id
                JOIN plan_cycles pc ON pc.id=c.plan_id WHERE p.issue_id=? AND pc.state IN ('PROPOSED','MATERIALIZED','CANCELLING')
                ORDER BY p.created_at DESC,p.revision DESC LIMIT 1""",(issue_id,))
        aid=str(uuid.uuid4());state="PENDING";reason=None
        if not target:state,reason="REJECTED","NO_ELIGIBLE_PUBLISHED_PLAN"
        elif temporal_reason:state,reason="HELD",temporal_reason
        elif action=="APPROVE" and not period:state,reason="REJECTED","ISSUE_INACTIVE"
        self.repository.execute("INSERT INTO plan_label_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)",(aid,event_id,action,target.get("plan_id") if target else None,target.get("id") if target else None,target.get("canonical_hash") if target else None,period.get("generation") if period else None,state,reason,created,utc_now()))
        self.repository.execute("UPDATE github_label_events SET target_plan_revision_id=?,activation_generation=?,processing_state=?,result=? WHERE id=?",(target.get("id") if target else None,period.get("generation") if period else None,"PENDING" if state=="PENDING" else "REJECTED",reason,event_id))
        if state=="HELD":
            self.repository.execute("UPDATE github_label_events SET processing_state='HELD',result=? WHERE id=?",(reason,event_id))
            self.repository.execute("INSERT OR IGNORE INTO temporal_event_holds VALUES(?,?,?,?,?,?,?,NULL)",(str(uuid.uuid4()),event_id,reason,"HELD","{}",created,utc_now()))

    def _apply_approval_action(self,event_id,api,token):
        action=self.repository.query_one("SELECT a.*,e.issue_id,e.actor_github_id,e.remote_event_id,e.remote_created_at FROM plan_label_actions a JOIN github_label_events e ON e.id=a.label_event_id WHERE a.label_event_id=?",(event_id,))
        if not action or action["state"] in {"APPLIED","REJECTED"}:return 0
        publication=self.repository.query_one("SELECT remote_created_at FROM workflow_publications WHERE plan_revision_id=? AND status='SUCCEEDED'",(action["plan_revision_id"],))
        if not publication or not publication["remote_created_at"] or publication["remote_created_at"]>=action["remote_created_at"]:
            reason="PUBLICATION_EVIDENCE_MISSING" if not publication or not publication["remote_created_at"] else "CAUSAL_ORDER_AMBIGUOUS"
            now=utc_now();self.repository.execute("UPDATE plan_label_actions SET state='HELD',reason=?,updated_at=? WHERE id=?",(reason,now,action["id"]));self.repository.execute("UPDATE github_label_events SET processing_state='HELD',result=? WHERE id=?",(reason,event_id));self.repository.execute("INSERT INTO temporal_event_holds VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(label_event_id) DO UPDATE SET reason=excluded.reason,state='HELD',updated_at=excluded.updated_at",(str(uuid.uuid4()),event_id,reason,"HELD","{}",now,now));return 0
        pending=self.repository.query_one("""SELECT 1 FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id
            WHERE q.issue_id=? AND m.created_at<=? AND q.state IN ('PENDING','RUNNING','WAITING_RETRY','UNKNOWN') LIMIT 1""",(action["issue_id"],action["remote_created_at"]))
        clarification=self.repository.query_one("""SELECT 1 FROM conversation_interpretations x JOIN conversation_requests q ON q.id=x.request_id
            JOIN authorized_messages m ON m.id=q.message_id WHERE q.issue_id=? AND m.created_at<=? AND x.intent='CLARIFY' LIMIT 1""",(action["issue_id"],action["remote_created_at"]))
        if pending or clarification:
            self.repository.execute("UPDATE plan_label_actions SET state='HELD',reason='PRIOR_MESSAGE_PENDING',updated_at=? WHERE id=?",(utc_now(),action["id"]));self.repository.execute("UPDATE github_label_events SET processing_state='HELD',result='PRIOR_MESSAGE_PENDING' WHERE id=?",(event_id,));return 0
        cycle=self.repository.query_one("SELECT state FROM plan_cycles WHERE id=?",(action["plan_id"],))
        if not cycle or cycle["state"]!="PROPOSED":return self._reject_action(action,"PLAN_NOT_APPROVABLE",api,token)
        superseded=self.repository.query_one("SELECT 1 FROM plan_revision_cycles WHERE plan_revision_id=? AND eligibility<>'ELIGIBLE'",(action["plan_revision_id"],)) or self.repository.query_one("SELECT 1 FROM plan_revision_supersessions WHERE plan_revision_id=?",(action["plan_revision_id"],))
        if superseded:return self._reject_action(action,"REVISION_SUPERSEDED",api,token)
        changed=self.approve_plan(str(action["issue_id"]),str(action["plan_digest"]),int(action["actor_github_id"]),str(action["remote_event_id"]))
        self.repository.execute("UPDATE plan_label_actions SET state='APPLIED',reason=NULL,updated_at=? WHERE id=?",(utc_now(),action["id"]));self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result='APPROVED' WHERE id=?",(event_id,))
        self.repository.execute("UPDATE temporal_event_holds SET state='RELEASED',released_at=?,updated_at=? WHERE label_event_id=? AND state='HELD'",(utc_now(),utc_now(),event_id))
        self.repository.execute("UPDATE plan_cycles SET state='MATERIALIZED',updated_at=? WHERE id=?",(utc_now(),action["plan_id"]));self._consume_action(action,"vibecoder:approve",api,token)
        plan_info=self.repository.query_one("""SELECT p.revision,c.sequence FROM plan_revisions p
            JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id JOIN plan_cycles c ON c.id=pc.plan_id
            WHERE p.id=?""",(action["plan_revision_id"],))
        task_lines=[f"{row['visible_ref']} — {row['title']} — {row['agent']}" for row in self.repository.query_all(
            "SELECT t.visible_ref,t.title,a.identifier agent FROM tasks t JOIN agents a ON a.id=t.agent_id WHERE t.plan_revision_id=? ORDER BY t.visible_number",(action["plan_revision_id"],))]
        task_text=("\n\nTareas:\n\n"+bullets(task_lines)) if task_lines else ""
        self._publish_notice(str(action["issue_id"]),f"approved:{action['plan_revision_id']}",f"El plan p{plan_info['sequence']} (revisión {plan_info['revision']}) ha sido aprobado y materializado. El trabajo autorizado queda disponible para ejecución.{task_text}",api,token)
        return changed

    def _process_plan_actions(self,issue_id,counts,api,token):
        ambiguous=self.repository.query_all("""SELECT e.remote_created_at FROM github_label_events e JOIN plan_label_actions a ON a.label_event_id=e.id
            WHERE e.issue_id=? AND a.state IN ('PENDING','HELD') GROUP BY e.remote_created_at HAVING count(DISTINCT a.action)>1""",(issue_id,))
        for group in ambiguous:
            self.repository.execute("""UPDATE plan_label_actions SET state='AMBIGUOUS',reason='INCOMPATIBLE_ACTION_ORDER',updated_at=?
                WHERE label_event_id IN (SELECT e.id FROM github_label_events e WHERE e.issue_id=? AND e.remote_created_at=?) AND state IN ('PENDING','HELD')""",(utc_now(),issue_id,group["remote_created_at"]));self.repository.execute("UPDATE github_label_events SET processing_state='AMBIGUOUS',result='INCOMPATIBLE_ACTION_ORDER' WHERE issue_id=? AND remote_created_at=? AND id IN (SELECT label_event_id FROM plan_label_actions)",(issue_id,group["remote_created_at"]))
        for row in self.repository.query_all("SELECT e.id,a.action FROM github_label_events e JOIN plan_label_actions a ON a.label_event_id=e.id WHERE e.issue_id=? AND a.state IN ('PENDING','HELD') ORDER BY e.remote_created_at,e.remote_event_id",(issue_id,)):
            if row["action"]=="APPROVE":counts["approvals"]+=self._apply_approval_action(str(row["id"]),api,token)
            else:counts["cancellations"]+=self._apply_cancel_action(str(row["id"]),api,token)

    def _apply_cancel_action(self,event_id,api,token):
        action=self.repository.query_one("SELECT a.*,e.issue_id,e.remote_event_id FROM plan_label_actions a JOIN github_label_events e ON e.id=a.label_event_id WHERE a.label_event_id=?",(event_id,))
        if not action or action["state"] in {"APPLIED","REJECTED"}:return 0
        if not action["plan_id"]:return self._reject_action(action,"NO_PLAN_TO_CANCEL",api,token)
        cycle=self.repository.query_one("SELECT * FROM plan_cycles WHERE id=?",(action["plan_id"],))
        if cycle["state"] in {"CANCELLED","COMPLETED"}:return self._reject_action(action,"PLAN_TERMINAL",api,token)
        now=utc_now();revision_ids=[r["plan_revision_id"] for r in self.repository.query_all("SELECT plan_revision_id FROM plan_revision_cycles WHERE plan_id=?",(cycle["id"],))]
        if revision_ids:
            marks=",".join("?" for _ in revision_ids);self.repository.execute(f"UPDATE tasks SET status='CANCELLED',updated_at=? WHERE plan_revision_id IN ({marks}) AND status IN ('PENDING','WAITING_RETRY','FAILED')",(now,*revision_ids));self.repository.execute(f"UPDATE scheduled_jobs SET state='CANCELLED',updated_at=? WHERE source_type='task' AND source_id IN (SELECT id FROM tasks WHERE plan_revision_id IN ({marks})) AND state='PENDING'",(now,*revision_ids))
        active=self.repository.query_one("SELECT 1 FROM task_runs tr JOIN tasks t ON t.id=tr.task_id WHERE t.plan_revision_id IN (SELECT plan_revision_id FROM plan_revision_cycles WHERE plan_id=?) AND tr.status IN ('PREPARING','RUNNING','UNKNOWN')",(cycle["id"],))
        unknown=self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE' LIMIT 1")
        final=not active and not unknown;state="CANCELLED" if final else "CANCELLING";self.repository.execute("UPDATE plan_cycles SET state=?,updated_at=? WHERE id=?",(state,now,cycle["id"]));self.repository.execute("UPDATE plan_label_actions SET state='APPLIED',reason=NULL,updated_at=? WHERE id=?",(now,action["id"]));self.repository.execute("UPDATE github_label_events SET processing_state='PROCESSED',result=? WHERE id=?",(state,event_id));self._consume_action(action,"vibecoder:cancel",api,token)
        text=("El plan ha sido cancelado por el usuario. Los resultados, commits y PRs existentes se conservan." if final else "El usuario ha solicitado la cancelación del plan. No se iniciarán nuevas tareas. Las operaciones que ya estén en ejecución finalizarán de forma controlada y se reconciliarán sus resultados.")
        self._publish_notice(str(action["issue_id"]),f"cancel:{action['plan_id']}:{state}",text,api,token);return 1

    def _reject_action(self,action,reason,api,token):
        self.repository.execute("UPDATE plan_label_actions SET state='REJECTED',reason=?,updated_at=? WHERE id=?",(reason,utc_now(),action["id"]));self.repository.execute("UPDATE github_label_events SET processing_state='REJECTED',result=? WHERE id=?",(reason,action["label_event_id"]));self._consume_action(action,"vibecoder:approve" if action["action"]=="APPROVE" else "vibecoder:cancel",api,token);return 0

    def _consume_action(self,action,label,api,token):
        issue=self._issue(str(action["issue_id"]));project=self._project(str(issue["project_id"]));key=f"github-label:consume:{action['label_event_id']}";op=self._external("GITHUB_LABEL_REMOVE","label_event",str(action["label_event_id"]),key,label)
        try:api.remove_label(token,str(project["canonical_name"]),int(issue["issue_number"]),label)
        except Exception:self._external_status(op,"UNKNOWN");return
        self._external_status(op,"SUCCEEDED",label)

    def _publish_notice(self,issue_id,key,text,api,token):
        issue=self.repository.query_one("SELECT i.issue_number,r.canonical_name FROM issue_workflows i JOIN projects p ON p.id=i.project_id JOIN github_repositories r ON r.id=p.repository_id WHERE i.id=?",(issue_id,));body=f"**vibecoder · main**\n\n{text}\n\n<!-- vibecoder:notice:{key} -->";op=self._external("GITHUB_COMMENT","issue-label",issue_id,f"github:notice:{issue_id}:{key}",body)
        row=self.repository.query_one("SELECT status FROM external_operations WHERE id=?",(op,));
        if row and row["status"] in {"SUCCEEDED","UNKNOWN"}:return
        try:remote=api.post_comment(token,str(issue["canonical_name"]),int(issue["issue_number"]),body)
        except Exception:self._external_status(op,"UNKNOWN");return
        self._external_status(op,"SUCCEEDED",str(remote["id"]))

    def _active_period(self,issue_id):return self.repository.query_one("SELECT * FROM issue_activation_periods WHERE issue_id=? AND deactivated_at IS NULL",(issue_id,))
    def _current_plan(self,issue_id):return self.repository.query_one("SELECT * FROM plan_cycles WHERE issue_id=? AND state IN ('PROPOSED','MATERIALIZED','CANCELLING') ORDER BY sequence DESC LIMIT 1",(issue_id,))
    def _latest_plan(self,issue_id):return self.repository.query_one("SELECT * FROM plan_cycles WHERE issue_id=? ORDER BY sequence DESC LIMIT 1",(issue_id,))
    def _published_plan_at(self,issue_id,created):
        row=self.repository.query_one("""SELECT p.*,c.plan_id FROM plan_revisions p JOIN workflow_publications w ON w.plan_revision_id=p.id
            JOIN plan_revision_cycles c ON c.plan_revision_id=p.id WHERE p.issue_id=? AND w.status='SUCCEEDED' AND w.remote_created_at<?
            AND c.eligibility='ELIGIBLE' ORDER BY w.remote_created_at DESC,p.revision DESC LIMIT 1""",(issue_id,created))
        return row

    def _deactivate_closed_completed(self,issue_id,item):
        if str(item.get("state") or "").lower() != "closed":return False
        active=self._active_period(issue_id);cycle=self._latest_plan(issue_id)
        if not active or not cycle or cycle["state"]!="COMPLETED":return False
        now=utc_now();event_id=f"system:issue-closed-completed:{issue_id}:{active['generation']}"
        self.repository.execute("UPDATE issue_activation_periods SET deactivated_event_id=?,deactivated_by=NULL,deactivated_at=? WHERE id=?",(event_id,now,active["id"]))
        self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='ISSUE_CLOSED_COMPLETED',updated_at=? WHERE issue_id=? AND state IN ('PENDING','WAITING_RETRY','DELEGATION_PENDING')",(now,issue_id))
        self.repository.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),"daemon","issue.conversation.auto_deactivate","issue",issue_id,"SUCCEEDED",canonical_json({"activation_generation":int(active["generation"]),"reason":"ISSUE_CLOSED_COMPLETED"}),now))
        return True

    def reconcile_issue_labels(self,issue_id,*,api=None,token=None,observed=None,remote_closed=False):
        issue=self._issue(issue_id);project=self._project(str(issue["project_id"]));api=api or self.api_factory()
        if token is None:token,_=self.identity.credential_for_internal_use()
        observed=set(observed or ());active=bool(self._active_period(issue_id));cycle=self._latest_plan(issue_id);tasks=[];prs=[];published=False;unknown=False
        if cycle:
            tasks=self.repository.query_all("SELECT t.status FROM tasks t JOIN plan_revision_cycles c ON c.plan_revision_id=t.plan_revision_id WHERE c.plan_id=?",(cycle["id"],));prs=self.repository.query_all("SELECT pr.status FROM pull_requests pr JOIN tasks t ON t.id=pr.task_id JOIN plan_revision_cycles c ON c.plan_revision_id=t.plan_revision_id WHERE c.plan_id=?",(cycle["id"],));published=bool(self.repository.query_one("SELECT 1 FROM workflow_publications w JOIN plan_revision_cycles c ON c.plan_revision_id=w.plan_revision_id WHERE c.plan_id=? AND w.status='SUCCEEDED'",(cycle["id"],)));unknown=bool(self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE'"))
            if cycle["state"]=="CANCELLING" and not unknown and not self.repository.query_one("SELECT 1 FROM task_runs tr JOIN tasks t ON t.id=tr.task_id JOIN plan_revision_cycles c ON c.plan_revision_id=t.plan_revision_id WHERE c.plan_id=? AND tr.status IN ('PREPARING','RUNNING','UNKNOWN')",(cycle["id"],)):
                self.repository.execute("UPDATE plan_cycles SET state='CANCELLED',updated_at=? WHERE id=?",(utc_now(),cycle["id"]));cycle={**cycle,"state":"CANCELLED"}
        state=aggregate_plan_state(cycle,tasks,prs,has_unknown=unknown,published=published);desired=({"vibecoder:active"} if active else set())|({state} if state else set())
        if cycle and cycle["state"]=="MATERIALIZED" and state=="vibecoder:completed":
            self.repository.execute("UPDATE plan_cycles SET state='COMPLETED',updated_at=? WHERE id=?",(utc_now(),cycle["id"]))
        for name in sorted((desired-observed)):
            op=self._external("GITHUB_LABEL_ADD","issue",issue_id,f"label:add:{issue_id}:{name}:{state or 'none'}",name)
            try:api.add_label(token,str(project["canonical_name"]),int(issue["issue_number"]),name);self._external_status(op,"SUCCEEDED",name)
            except Exception:self._external_status(op,"UNKNOWN")
        remove=((observed&STATE_LABELS)-desired)
        if remote_closed and state=="vibecoder:completed" and not active and "vibecoder:active" in observed:
            remove.add("vibecoder:active")
        for name in sorted(remove):
            op=self._external("GITHUB_LABEL_REMOVE","issue",issue_id,f"label:remove:{issue_id}:{name}:{state or 'none'}",name)
            try:api.remove_label(token,str(project["canonical_name"]),int(issue["issue_number"]),name);self._external_status(op,"SUCCEEDED",name)
            except Exception:self._external_status(op,"UNKNOWN")
        now=utc_now();self.repository.execute("INSERT INTO issue_label_projection VALUES(?,?,?,?,?,?) ON CONFLICT(issue_id) DO UPDATE SET desired_json=excluded.desired_json,observed_json=excluded.observed_json,aggregate_state=excluded.aggregate_state,last_error=excluded.last_error,updated_at=excluded.updated_at",(issue_id,canonical_json(sorted(desired)),canonical_json(sorted(observed)),state,None,now));return {"desired":sorted(desired),"observed":sorted(observed),"aggregate_state":state}

    def generate_plan(self, issue_id: str) -> dict[str, Any]:
        issue = self._issue(issue_id); project = self._project(str(issue["project_id"])); agent = self._ensure_agent(project["id"], "main", "orquestador principal")
        messages = self.repository.query_all("SELECT body FROM authorized_messages WHERE issue_id=? ORDER BY created_at,id", (issue_id,))
        planning = MultiAgentPlanService(self.repository); catalog, catalog_digest = planning.catalog(str(project["id"]))
        request_json=canonical_json([str(x["body"]) for x in messages]);request_digest=hashlib.sha256(request_json.encode()).hexdigest()
        operation=self.repository.query_one("""SELECT * FROM planning_validation_operations
            WHERE issue_id=? AND state IN ('GENERATING','CORRECTION_PENDING') ORDER BY created_at DESC LIMIT 1""",(issue_id,))
        if operation and (operation["request_digest"]!=request_digest or operation["catalog_digest"]!=catalog_digest):
            self.repository.execute("UPDATE planning_validation_operations SET state='CANCELLED',failure_category='PLANNING_CONTEXT_CHANGED',updated_at=? WHERE id=?",(utc_now(),operation["id"]));operation=None
        if not operation:
            if self.repository.query_one("SELECT 1 FROM planning_validation_operations WHERE issue_id=? AND state='UNKNOWN'",(issue_id,)):
                raise ConflictError("existe una generación de plan UNKNOWN pendiente de reconciliación")
            now=utc_now();operation={"id":str(uuid.uuid4()),"catalog_digest":catalog_digest,"request_digest":request_digest,
                "state":"GENERATING","correction_count":0,"diagnostics_json":"[]","invalid_proposal_json":None}
            self.repository.execute("""INSERT INTO planning_validation_operations
                (id,issue_id,project_id,request_digest,catalog_digest,catalog_json,state,correction_count,max_corrections,
                 diagnostics_json,invalid_proposal_json,plan_revision_id,failure_category,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'GENERATING',0,1,'[]',NULL,NULL,NULL,?,?)""",
                (operation["id"],issue_id,project["id"],request_digest,catalog_digest,canonical_json(catalog),now,now))
        while True:
            operation=self.repository.query_one("SELECT * FROM planning_validation_operations WHERE id=?",(operation["id"],)) or operation
            correction=operation["state"]=="CORRECTION_PENDING";ordinal=2 if correction else 1
            attempt=self._begin_attempt("PLAN",issue_id,"scheduler")
            execution=self.workers.execute_agent(agent_id=agent,project_id=str(project["id"]),purpose="PLAN",
                idempotency_key=f"plan:{issue_id}:attempt:{attempt['attempt_number']}",
                instructions=self._planning_prompt(catalog,messages,operation if correction else None),
                history_context={"conversation_key":f"issue:{issue_id}:planning","operation_type":"PLAN",
                    "issue_number":int(issue["issue_number"]),"attempt_id":str(attempt["id"]),
                    "planning_validation_operation_id":str(operation["id"]),"proposal_ordinal":ordinal},
                expected_output_schema=plan_output_schema())
            self.repository.execute("UPDATE workflow_attempts SET provider_execution_id=?,updated_at=? WHERE id=?",(execution["id"],utc_now(),attempt["id"]))
            outcome=str(execution.get("outcome") or "UNKNOWN");category=str(execution.get("error_category") or "") or None
            if outcome=="UNKNOWN":
                self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS",category);self._record_plan_proposal(operation,ordinal,attempt,execution,"UNKNOWN",None,[])
                self.repository.execute("UPDATE planning_validation_operations SET state='UNKNOWN',failure_category=?,updated_at=? WHERE id=?",(category or "AMBIGUOUS_PROVIDER_RESULT",utc_now(),operation["id"]))
                self._barrier(f"ejecución de plan incierta {execution['id']}");raise ConflictError("la generación del plan quedó UNKNOWN")
            if outcome=="WAITING_QUOTA":
                next_retry=self._quota_retry_at(int(attempt["attempt_number"]));self._finish_attempt(attempt,"WAITING_RETRY","TRANSIENT",category,next_retry)
                raise RetryDeferred("cuota del proveedor agotada",next_retry_at=next_retry,details={"operation":"PLAN","issue_id":issue_id})
            if outcome!="SUCCEEDED":
                failure="PERMANENT" if outcome in {"WAITING_AUTH","UNSUPPORTED"} else "FUNCTIONAL";self._finish_attempt(attempt,"FAILED",failure,category)
                self.repository.execute("UPDATE planning_validation_operations SET state='FAILED',failure_category=?,updated_at=? WHERE id=?",(category or "PROVIDER_FAILURE",utc_now(),operation["id"]));raise OperationError("el worker no pudo generar el plan")
            value=None
            try:
                value=self._plan_value(execution);validated=planning.validate(str(project["id"]),value)
            except (ValidationError,ValueError,TypeError,json.JSONDecodeError) as exc:
                diagnostics=(list(exc.diagnostics) if isinstance(exc,PlanValidationError) else [{"code":"INVALID_PLAN_CONTRACT","path":"$","category":"PLAN_PROPOSAL","constraint":"plan_contract","value":"<invalid proposal>","message":str(exc)[:500]}])
                proposal=value if isinstance(value,dict) else None;self._finish_attempt(attempt,"FAILED","FUNCTIONAL","PLAN_VALIDATION_FAILED")
                self._record_plan_proposal(operation,ordinal,attempt,execution,"INVALID",proposal,diagnostics)
                if not correction and int(operation["correction_count"])<MAX_CORRECTIONS:
                    self.repository.execute("UPDATE planning_validation_operations SET state='CORRECTION_PENDING',correction_count=correction_count+1,diagnostics_json=?,invalid_proposal_json=?,updated_at=? WHERE id=?",
                        (canonical_json(diagnostics),self._bounded_plan_json(proposal),utc_now(),operation["id"]));continue
                self.repository.execute("UPDATE planning_validation_operations SET state='FAILED',diagnostics_json=?,invalid_proposal_json=?,failure_category='PLAN_VALIDATION_FAILED',updated_at=? WHERE id=?",
                    (canonical_json(diagnostics),self._bounded_plan_json(proposal),utc_now(),operation["id"]));raise OperationError("la propuesta corregida continúa siendo inválida") from exc
            latest_catalog,latest_digest=planning.catalog(str(project["id"]));latest_messages=self.repository.query_all("SELECT body FROM authorized_messages WHERE issue_id=? ORDER BY created_at,id",(issue_id,))
            latest_request=hashlib.sha256(canonical_json([str(x["body"]) for x in latest_messages]).encode()).hexdigest()
            if latest_digest!=catalog_digest or latest_request!=request_digest:
                diagnostics=[{"code":"PLANNING_CONTEXT_CHANGED","path":"$","category":"STATE_CONFLICT","constraint":"current_context","value":None,"message":"El catálogo o la solicitud cambió durante la generación."}]
                self._finish_attempt(attempt,"FAILED","FUNCTIONAL","PLANNING_CONTEXT_CHANGED");self._record_plan_proposal(operation,ordinal,attempt,execution,"INVALID",value,diagnostics)
                self.repository.execute("UPDATE planning_validation_operations SET state='CANCELLED',failure_category='PLANNING_CONTEXT_CHANGED',updated_at=? WHERE id=?",(utc_now(),operation["id"]));raise ConflictError("el contexto de planificación cambió; se requiere una nueva operación")
            self._finish_attempt(attempt,"SUCCEEDED",None,None);self._record_plan_proposal(operation,ordinal,attempt,execution,"VALID",value,[]);break
        encoded = canonical_json(validated.canonical); digest = hashlib.sha256(encoded.encode()).hexdigest()
        existing = self.repository.query_one("SELECT * FROM plan_revisions WHERE issue_id=? AND canonical_hash=?", (issue_id,digest))
        if existing:
            publication = self.repository.query_one("SELECT status FROM workflow_publications WHERE plan_revision_id=?", (existing["id"],))
            if not publication or publication["status"] != "SUCCEEDED":
                # An explicit administrative retry uses a fresh scheduler key;
                # publish_plan still
                # reconciles the durable marker before any new POST.
                self._schedule(project["id"],"PUBLISH_PLAN","plan",str(existing["id"]),
                               f"publish-plan:{existing['id']}:retry:{uuid.uuid4()}",45)
            self.repository.execute("UPDATE planning_validation_operations SET state='VALIDATED',plan_revision_id=?,updated_at=? WHERE id=?",(existing["id"],utc_now(),operation["id"]))
            return existing
        revision = int(self.repository.query_one("SELECT coalesce(max(revision),0)+1 AS n FROM plan_revisions WHERE issue_id=?", (issue_id,))["n"])
        plan_id, now = str(uuid.uuid4()), utc_now()
        with self.repository.transaction():
            self.repository.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)", (plan_id,issue_id,revision,"PROPOSED",digest,encoded,2,catalog_digest,canonical_json(catalog),now))
            cycle=self._current_plan(issue_id)
            if not cycle:
                sequence=int(self.repository.query_one("SELECT coalesce(max(sequence),0)+1 n FROM plan_cycles WHERE issue_id=?",(issue_id,))["n"]);cycle_id=str(uuid.uuid4());self.repository.execute("INSERT INTO plan_cycles VALUES(?,?,?,'PROPOSED',NULL,?,?)",(cycle_id,issue_id,sequence,now,now));cycle={"id":cycle_id}
            cycle_revision=int(self.repository.query_one("SELECT coalesce(max(cycle_revision),0)+1 n FROM plan_revision_cycles WHERE plan_id=?",(cycle["id"],))["n"]);self.repository.execute("INSERT INTO plan_revision_cycles VALUES(?,?,?,'ELIGIBLE')",(plan_id,cycle["id"],cycle_revision))
            for ordinal, agent_operation in enumerate(validated.operations):
                self.repository.execute("INSERT INTO plan_agent_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()),plan_id,ordinal,agent_operation.operation,agent_operation.identifier,agent_operation.expected_revision,
                     canonical_json(agent_operation.payload),agent_operation.justification,"PROPOSED",None,None))
            self.repository.execute("UPDATE planning_validation_operations SET state='VALIDATED',plan_revision_id=?,diagnostics_json='[]',invalid_proposal_json=NULL,updated_at=? WHERE id=?",(plan_id,now,operation["id"]))
        self._schedule(project["id"],"PUBLISH_PLAN","plan",plan_id,f"publish-plan:{plan_id}",45)
        return self.repository.query_one("SELECT * FROM plan_revisions WHERE id=?", (plan_id,)) or {}

    def _planning_prompt(self,catalog,messages,correction=None) -> str:
        base=("Eres el agente main y el único planificador oficial. No puedes aprobar el plan ni cambiar permisos. Devuelve únicamente JSON estricto del contrato v2 con las claves version, objective, description, architecture_decisions, agent_operations y tasks. agent_operations admite create/update/archive/reactivate; cada tarea requiere id,title,description,agent,dependencies,acceptance. Las operaciones sólo se aplican tras aprobación humana. "+planning_policy_text()+"\nCatálogo oficial (incluye archivados):\n"+canonical_json(catalog)+"\nEntradas autorizadas:\n"+"\n".join(str(x["body"]) for x in messages))
        if not correction:return base
        return base+"\nCORRECCIÓN_CONTROLADA: devuelve la propuesta COMPLETA, conserva el objetivo humano y corrige coherentemente todas las referencias relacionadas. No normalices silenciosamente ni devuelvas un parche parcial. Diagnósticos: "+str(correction["diagnostics_json"])+"\nPropuesta inválida anterior: "+str(correction.get("invalid_proposal_json") or "<no parseable>")

    @staticmethod
    def _plan_value(execution):
        raw=json.loads(str(execution.get("result_json") or "{}"));value=raw.get("text",raw)
        if isinstance(value,str):
            text=value.strip()
            if text.startswith("```json") and text.endswith("```"):text=text[7:-3].strip()
            elif text.startswith("```") and text.endswith("```"):text=text[3:-3].strip()
            value=json.loads(text)
        return value

    @staticmethod
    def _bounded_plan_json(value,maximum=65_536):
        if value is None:return None
        encoded=canonical_json(value)
        return encoded if len(encoded)<=maximum else encoded[:maximum]+"…<truncated>"

    def _record_plan_proposal(self,operation,ordinal,attempt,execution,status,proposal,diagnostics):
        self.repository.execute("""INSERT OR IGNORE INTO planning_validation_proposals
            (id,operation_id,ordinal,workflow_attempt_id,provider_execution_id,status,proposal_json,diagnostics_json,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",(str(uuid.uuid4()),operation["id"],ordinal,attempt["id"],execution.get("id"),status,
                self._bounded_plan_json(proposal),canonical_json(diagnostics),utc_now()))

    def publish_plan(self, plan_id: str) -> dict[str, Any]:
        plan = self.repository.query_one("SELECT p.*,i.issue_number,i.project_id,r.canonical_name FROM plan_revisions p JOIN issue_workflows i ON i.id=p.issue_id JOIN projects pr ON pr.id=i.project_id JOIN github_repositories r ON r.id=pr.repository_id WHERE p.id=?", (plan_id,))
        if not plan: raise NotFoundError("plan no encontrado")
        publication = self.repository.query_one("SELECT * FROM workflow_publications WHERE plan_revision_id=?", (plan_id,))
        body = self._render_plan(plan); key = f"github:plan-comment:{plan_id}"
        existing_operation=self.repository.query_one("SELECT id,payload_hash,status FROM external_operations WHERE idempotency_key=?",(key,))
        operation=(str(existing_operation["id"]) if existing_operation else
            self._external("GITHUB_COMMENT","plan",plan_id,key,body))
        token, _ = self.identity.credential_for_internal_use()
        api=self.api_factory()
        for comment in api.comments(token,str(plan["canonical_name"]),int(plan["issue_number"])):
            if f"{MARKER}{plan_id} -->" in str(comment.get("body") or ""):
                comment_id=int(comment["id"]);now=utc_now();remote_created=comment.get("created_at");self._external_status(operation,"SUCCEEDED",str(comment_id))
                if publication:self.repository.execute("UPDATE workflow_publications SET github_comment_id=?,status='SUCCEEDED',remote_created_at=coalesce(remote_created_at,?),updated_at=? WHERE id=?",(comment_id,remote_created,now,publication["id"]))
                else:self.repository.execute("INSERT INTO workflow_publications(id,plan_revision_id,external_operation_id,github_comment_id,status,created_at,updated_at,remote_created_at) VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),plan_id,operation,comment_id,"SUCCEEDED",now,now,remote_created))
                return self.repository.query_one("SELECT * FROM workflow_publications WHERE plan_revision_id=?",(plan_id,)) or {}
        if publication and publication["status"] == "SUCCEEDED": return publication
        if existing_operation and existing_operation["payload_hash"]!=hashlib.sha256(body.encode()).hexdigest():
            raise ConflictError("la publicación pendiente conserva un payload histórico distinto")
        external=self.repository.query_one("SELECT status FROM external_operations WHERE id=?",(operation,))
        if external and external["status"]=="UNKNOWN":raise ConflictError("la publicación del plan continúa UNKNOWN; no se repetirá ciegamente")
        try:
            response = api.post_comment(token,str(plan["canonical_name"]),int(plan["issue_number"]),body)
        except Exception:
            self._external_status(operation,"UNKNOWN"); self._barrier(f"publicación de plan incierta {operation}"); raise
        comment_id = int(response["id"]); now=utc_now();remote_created=response.get("created_at"); self._external_status(operation,"SUCCEEDED",str(comment_id))
        if publication: self.repository.execute("UPDATE workflow_publications SET github_comment_id=?,status='SUCCEEDED',remote_created_at=?,updated_at=? WHERE id=?", (comment_id,remote_created,now,publication["id"]))
        else: self.repository.execute("INSERT INTO workflow_publications(id,plan_revision_id,external_operation_id,github_comment_id,status,created_at,updated_at,remote_created_at) VALUES(?,?,?,?,?,?,?,?)", (str(uuid.uuid4()),plan_id,operation,comment_id,"SUCCEEDED",now,now,remote_created))
        return self.repository.query_one("SELECT * FROM workflow_publications WHERE plan_revision_id=?", (plan_id,)) or {}

    def execute_task(self, task_id: str, *, capacity_reservation_id: str | None = None) -> dict[str, Any]:
        task=self.repository.query_one("""SELECT t.*,p.revision plan_revision,p.canonical_hash plan_digest,
            i.project_id,i.issue_number,pr.base_branch,pr.remote_sha,r.canonical_name,
            pc.plan_id,c.sequence plan_number,a.identifier agent_identifier
            FROM tasks t JOIN plan_revisions p ON p.id=t.plan_revision_id
            JOIN issue_workflows i ON i.id=t.issue_id JOIN projects pr ON pr.id=i.project_id
            JOIN github_repositories r ON r.id=pr.repository_id
            JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id JOIN plan_cycles c ON c.id=pc.plan_id
            JOIN agents a ON a.id=t.agent_id WHERE t.id=?""",(task_id,))
        if not task:raise NotFoundError("tarea no encontrada")
        cycle=self.repository.query_one("SELECT p.state FROM plan_cycles p JOIN plan_revision_cycles c ON c.plan_id=p.id WHERE c.plan_revision_id=?",(task["plan_revision_id"],))
        if cycle and cycle["state"] in {"CANCELLING","CANCELLED"}:
            self.repository.execute("UPDATE tasks SET status='CANCELLED',updated_at=? WHERE id=? AND status NOT IN ('COMPLETED','MERGED')",(utc_now(),task_id));raise ConflictError("el plan está cancelado")
        assigned=self.repository.query_one("SELECT status,current_revision,identifier FROM agents WHERE id=?",(task["agent_id"],))
        if not assigned or assigned["status"]!="ACTIVE" or int(assigned["current_revision"])!=int(task["agent_revision"]):
            self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(utc_now(),task_id))
            raise ConflictError("la definición aprobada del agente asignado ya no es aplicable")
        blocked=self.repository.query_one("SELECT 1 FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on_task_id WHERE d.task_id=? AND t.status NOT IN ('COMPLETED','MERGED')",(task_id,))
        if blocked:raise ConflictError("dependencias de tarea incompletas")
        existing=self.repository.query_one("SELECT * FROM task_runs WHERE task_id=?",(task_id,))
        if existing and existing["status"] in {"RUNNING","UNKNOWN"}:
            recovered=self._recoverable_task_result(task,existing)
            if recovered:return self._consolidate_recovered_task(task,assigned,existing,recovered)
        if existing and existing["status"] in {"SUCCEEDED","UNKNOWN"}:return existing
        project_workspace=self.repository.query_one("SELECT * FROM workspaces WHERE project_id=? AND purpose='PROJECT'",(task["project_id"],))
        if not project_workspace:raise OperationError("workspace base no disponible")
        dependency_count=int(self.repository.query_one("SELECT count(*) n FROM task_dependencies WHERE task_id=?",(task_id,))["n"])
        dependency_runs=self.repository.query_all("SELECT tr.result_sha,w.path FROM task_dependencies d JOIN task_runs tr ON tr.task_id=d.depends_on_task_id JOIN workspaces w ON w.id=tr.workspace_id WHERE d.task_id=? AND tr.status='SUCCEEDED' AND tr.result_sha IS NOT NULL ORDER BY d.depends_on_task_id",(task_id,))
        if len(dependency_runs)!=dependency_count:raise ConflictError("resultados de dependencias no disponibles")
        token,_=self.identity.credential_for_internal_use()
        clone_source=Path(str(dependency_runs[0]["path"])) if dependency_runs else Path(str(project_workspace["path"]))
        if dependency_runs:
            start_sha=str(dependency_runs[0]["result_sha"]);base_source="DEPENDENCY"
        else:
            remote_sha=self.api_factory().branch_sha(token,str(task["canonical_name"]),str(task["base_branch"]))
            start_sha=str(remote_sha or task["remote_sha"]);base_source="REMOTE_BRANCH"
            if remote_sha:
                self._ensure_git_object(clone_source,str(task["base_branch"]),start_sha,token)
                now=utc_now();self.repository.execute("UPDATE projects SET remote_sha=?,updated_at=? WHERE id=?",(start_sha,now,task["project_id"]))
                self.repository.execute("UPDATE workspaces SET base_sha=?,updated_at=? WHERE id=?",(start_sha,now,project_workspace["id"]))
        attempt=self._begin_attempt("TASK",task_id,"scheduler",base_sha=start_sha,base_source=base_source)
        branch=str(task["canonical_branch"]); workspace_id=str(uuid.uuid5(uuid.NAMESPACE_URL,f"task-workspace:{task_id}:attempt:{attempt['attempt_number']}")); root=Path(str(project_workspace["path"])).parent; destination=root/workspace_id
        if destination.parent!=root or destination.is_symlink():raise OperationError("ruta de tarea insegura")
        run_id=str(existing["id"]) if existing else str(uuid.uuid4());now=utc_now()
        if not existing:self.repository.execute("INSERT INTO task_runs VALUES(?,?,NULL,NULL,NULL,?,?,NULL,'PREPARING',?,?)",(run_id,task_id,branch,start_sha,now,now))
        else:self.repository.execute("UPDATE task_runs SET workspace_id=NULL,session_id=NULL,execution_id=NULL,branch_name=?,base_sha=?,result_sha=NULL,status='PREPARING',updated_at=? WHERE id=?",(branch,start_sha,now,run_id))
        if not destination.exists():
            result=subprocess.run(("git","clone","--no-hardlinks","--no-checkout","--",str(clone_source),str(destination)),text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
            if result.returncode:raise OperationError("no se pudo crear el workspace de tarea")
            self._git(destination,"checkout","--detach",start_sha);self._git(destination,"switch","-c",branch,start_sha)
            try:
                for dependency in dependency_runs[1:]:
                    self._git(destination,"fetch","--no-tags","--",str(dependency["path"]),str(dependency["result_sha"]))
                    self._git(destination,"-c","user.name=vibecoder","-c","user.email=vibecoder@localhost","-c","core.hooksPath=/dev/null","merge","--no-edit","FETCH_HEAD")
            except Exception as exc:
                # No provider process has started and no remote effect exists:
                # this is a confirmed functional integration conflict, not an
                # ambiguous execution.  Preserve every predecessor result and
                # require an explicit integration strategy.
                subprocess.run(("git","-C",str(destination),"merge","--abort"),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False,timeout=30,
                               env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
                failed=utc_now();self._finish_attempt(attempt,"FAILED","FUNCTIONAL","INTEGRATION_CONFLICT")
                self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(failed,run_id))
                self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(failed,task_id))
                raise OperationError("los resultados de varias dependencias no se pueden integrar sin conflicto") from exc
            start_sha=self._git(destination,"rev-parse","HEAD").strip();self.repository.execute("UPDATE task_runs SET base_sha=?,updated_at=? WHERE id=?",(start_sha,utc_now(),run_id))
            self._git(destination,"remote","set-url","origin",f"https://github.com/{task['canonical_name']}.git")
        if not self.repository.query_one("SELECT 1 FROM workspaces WHERE id=?",(workspace_id,)):
            self.repository.execute("INSERT INTO workspaces VALUES(?,?,?,?,?,?,?,?,?)",(workspace_id,task["project_id"],"TASK",str(destination),task["base_branch"],start_sha,"READY",now,now))
        prompt=(f"Ejecutas {task['visible_ref']} del plan issue{task['issue_number']}-p{task['plan_number']} como agente permanente {assigned['identifier']} (revisión {task['agent_revision']}). "
                f"Su identificador local aprobado fue {task['logical_id']}. Implementa exclusivamente: {task['description']}. "
                "Criterios de aceptación:\n"+bullets(string_list(str(task["acceptance_json"]),field="acceptance_json"))+"\n"
                "No alteres el plan ni tus responsabilidades oficiales. Puedes proponer conocimiento técnico en Git dentro del alcance; "
                "solo un merge humano lo consolida. Trabaja en el workspace asignado. No uses GitHub, no hagas push ni merge.")
        self.repository.execute("UPDATE task_runs SET workspace_id=?,status='RUNNING',updated_at=? WHERE id=?",(workspace_id,utc_now(),run_id));self.repository.execute("UPDATE workflow_attempts SET workspace_id=?,updated_at=? WHERE id=?",(workspace_id,utc_now(),attempt["id"]));self.repository.execute("UPDATE tasks SET status='RUNNING',updated_at=? WHERE id=?",(utc_now(),task_id))
        try:
            execution=self.workers.execute_agent(agent_id=str(task["agent_id"]),project_id=str(task["project_id"]),purpose="TASK",
                idempotency_key=f"task:{task_id}:attempt:{attempt['attempt_number']}",instructions=prompt,workspace_id=workspace_id,
                history_context={"conversation_key":f"task:{task_id}","operation_type":"TASK",
                    "issue_number":int(task["issue_number"]),"plan_revision_id":str(task["plan_revision_id"]),
                    "task_id":task_id,"attempt_id":str(attempt["id"])},
                capacity_reservation_id=capacity_reservation_id)
        except WorkerUnavailableError as exc:
            # Selection failed before a provider execution or remote effect
            # existed. Close this immutable attempt and return the logical task
            # to PENDING so the scheduler can allocate a fresh attempt later.
            failed=utc_now();self._finish_attempt(attempt,"FAILED","TRANSIENT","WORKER_UNAVAILABLE")
            self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(failed,run_id))
            self.repository.execute("UPDATE tasks SET status='PENDING',updated_at=? WHERE id=?",(failed,task_id))
            next_retry=(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat()
            raise RetryDeferred("no hay capacidad de worker disponible",next_retry_at=next_retry,
                                details={"operation":"TASK","task_id":task_id}) from exc
        session_id=execution["session_id"]
        self.repository.execute("UPDATE task_runs SET session_id=?,execution_id=?,updated_at=? WHERE id=?",(session_id,execution["id"],utc_now(),run_id))
        self.repository.execute("UPDATE workflow_attempts SET session_id=?,provider_execution_id=?,updated_at=? WHERE id=?",(session_id,execution["id"],utc_now(),attempt["id"]))
        if execution.get("outcome")=="UNKNOWN":
            self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS",str(execution.get("error_category") or "") or None)
            self.repository.execute("UPDATE task_runs SET status='UNKNOWN',updated_at=? WHERE id=?",(utc_now(),run_id));self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(utc_now(),task_id));self._barrier(f"ejecución de tarea incierta {execution['id']}");return self.repository.query_one("SELECT * FROM task_runs WHERE id=?",(run_id,)) or {}
        if execution.get("outcome")=="WAITING_QUOTA":
            next_retry=self._quota_retry_at(int(attempt["attempt_number"]));self._finish_attempt(attempt,"WAITING_RETRY","TRANSIENT",str(execution.get("error_category") or "") or None,next_retry)
            self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(utc_now(),run_id));self.repository.execute("UPDATE tasks SET status='PENDING',updated_at=? WHERE id=?",(utc_now(),task_id))
            raise RetryDeferred("cuota del proveedor agotada",next_retry_at=next_retry,details={"operation":"TASK","task_id":task_id})
        if execution.get("outcome")!="SUCCEEDED":
            failure="PERMANENT" if execution.get("outcome") in {"WAITING_AUTH","UNSUPPORTED"} else "FUNCTIONAL";self._finish_attempt(attempt,"FAILED",failure,str(execution.get("error_category") or "") or None)
            self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(utc_now(),run_id));self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?",(utc_now(),task_id));raise OperationError("la ejecución de tarea falló")
        status=self._git(destination,"status","--porcelain=v1","--untracked-files=all").strip()
        head=self._git(destination,"rev-parse","HEAD").strip()
        if status:
            self._git(destination,"add","--all",":/");self._git(destination,"-c","user.name=vibecoder","-c","user.email=vibecoder@localhost","-c","core.hooksPath=/dev/null","commit","--no-gpg-sign","--no-verify","-m",f"feat: {task['logical_id']}")
            sha=self._git(destination,"rev-parse","HEAD").strip()
        elif head != start_sha:
            # A provider may commit its work as part of the approved task.  A
            # clean tree is valid only when HEAD is demonstrably descended
            # from the immutable base selected by the daemon.
            ancestry=subprocess.run(("git","-C",str(destination),"merge-base","--is-ancestor",start_sha,head),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
            if ancestry.returncode:
                failed=utc_now();self._finish_attempt(attempt,"FAILED","FUNCTIONAL","INVALID_ANCESTRY");self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(failed,run_id));self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?",(failed,task_id));raise OperationError("el commit producido no desciende de la base verificada")
            sha=head
        else:
            failed=utc_now();self._finish_attempt(attempt,"FAILED","FUNCTIONAL","NO_CHANGES");self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(failed,run_id));self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?",(failed,task_id));raise OperationError("la tarea finalizó sin producir cambios")
        # Cancellation may have been accepted while the provider was working.
        # Preserve the local result, but do not begin a new external effect.
        if self._plan_revision_is_cancelling(str(task["plan_revision_id"])):
            return self._finish_cancelled_task(attempt,run_id,task_id,sha)
        push_op=self._external("GIT_PUSH","task",task_id,f"push:{task_id}:{sha}",sha)
        remote_branch=self.api_factory().branch_sha(token,str(task["canonical_name"]),branch)
        if remote_branch is not None:
            self._external_status(push_op,"FAILED")
            self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(utc_now(),task_id))
            raise ConflictError("la rama canónica ya existe sin propiedad verificable")
        try:self._push(destination,branch,token)
        except Exception:self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS","GIT_PUSH_UNKNOWN");self._external_status(push_op,"UNKNOWN");self._barrier(f"push incierto {push_op}");raise
        self._external_status(push_op,"SUCCEEDED",sha)
        # A confirmed push remains as historical evidence, but cancellation
        # still prevents starting the subsequent PR publication.
        if self._plan_revision_is_cancelling(str(task["plan_revision_id"])):
            return self._finish_cancelled_task(attempt,run_id,task_id,sha)
        dependencies=[str(row["visible_ref"]) for row in self.repository.query_all("SELECT p.visible_ref FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id WHERE d.task_id=? ORDER BY p.visible_number",(task_id,))]
        body=pull_request_body(task=task,dependencies=dependencies,attempt=attempt)
        pr_payload=canonical_json({"title":task["canonical_pr_title"],"head":branch,"base":task["base_branch"],"body":body,"sha":sha})
        pr_op=self._external("GITHUB_PULL_REQUEST","task",task_id,f"pr:{task_id}",pr_payload)
        try:
            remote=self.api_factory().find_pull_request(token,str(task["canonical_name"]),head=branch,base=str(task["base_branch"]))
            if remote is not None and not has_task_marker(str(remote.get("body") or ""),task_id):
                raise ConflictError("el PR remoto candidato no demuestra pertenecer a la tarea")
            if remote is None:remote=self.api_factory().create_pull_request(token,str(task["canonical_name"]),title=str(task["canonical_pr_title"]),head=branch,base=str(task["base_branch"]),body=body)
        except Exception:self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS","PULL_REQUEST_UNKNOWN");self._external_status(pr_op,"UNKNOWN");self._barrier(f"creación de PR incierta {pr_op}");raise
        self._external_status(pr_op,"SUCCEEDED",str(remote["id"]));prid=str(uuid.uuid4());done=utc_now();self.repository.execute("INSERT INTO pull_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",(prid,task_id,int(remote["id"]),int(remote["number"]),branch,task["base_branch"],sha,"OPEN",None,done,done));self.repository.execute("UPDATE task_runs SET result_sha=?,status='SUCCEEDED',updated_at=? WHERE id=?",(sha,done,run_id));self.repository.execute("UPDATE workflow_attempts SET result_sha=?,updated_at=? WHERE id=?",(sha,done,attempt["id"]));self.repository.execute("UPDATE tasks SET status='COMPLETED',updated_at=? WHERE id=?",(done,task_id));self._finish_attempt(attempt,"SUCCEEDED",None,None)
        for dependent in self.repository.query_all("SELECT t.id FROM tasks t JOIN task_dependencies d ON d.task_id=t.id WHERE d.depends_on_task_id=? AND t.status='PENDING' AND NOT EXISTS(SELECT 1 FROM task_dependencies x JOIN tasks prerequisite ON prerequisite.id=x.depends_on_task_id WHERE x.task_id=t.id AND prerequisite.status NOT IN ('COMPLETED','MERGED'))",(task_id,)):
            self._schedule(str(task["project_id"]),"EXECUTE_TASK","task",str(dependent["id"]),f"execute-task:{dependent['id']}",20)
        return self.repository.query_one("SELECT * FROM task_runs WHERE id=?",(run_id,)) or {}

    def _recoverable_task_result(self, task: Mapping[str,Any], run: Mapping[str,Any]) -> dict[str,Any] | None:
        attempt=self.repository.query_one("""SELECT * FROM workflow_attempts
            WHERE operation_kind='TASK' AND operation_id=? AND status IN ('RUNNING','UNKNOWN')
            ORDER BY attempt_number DESC LIMIT 1""",(task["id"],))
        execution_id=(attempt or {}).get("provider_execution_id") or run.get("execution_id")
        if not attempt or not execution_id:return None
        execution=self.repository.query_one("SELECT * FROM provider_executions WHERE id=?",(execution_id,))
        handoff=self.repository.query_one("SELECT * FROM runtime_result_handoffs WHERE execution_id=?",(execution_id,))
        if not execution or not handoff or handoff["runtime_outcome"]!="SUCCEEDED":return None
        if handoff.get("attempt_id")!=attempt["id"] or handoff.get("workspace_id")!=run.get("workspace_id"):
            raise ConflictError("el handoff no corresponde al intento y workspace originales")
        termination=json.loads(str(handoff.get("termination_json") or "{}"))
        if termination.get("state")!="CONFIRMED":raise ConflictError("la terminación del runtime no está confirmada")
        lease=self.repository.query_one("SELECT * FROM agent_execution_leases WHERE id=?",(handoff.get("lease_id"),))
        if not lease or lease.get("provider_execution_id")!=execution_id or \
                int(lease.get("generation") or 0)!=int(handoff.get("fencing_generation") or 0):
            raise ConflictError("el resultado durable no supera la validación de fencing")
        newer=self.repository.query_one("SELECT 1 FROM agent_execution_leases WHERE agent_id=? AND generation>? LIMIT 1",
            (lease["agent_id"],lease["generation"]))
        if newer:raise ConflictError("existe una generación de fencing posterior")
        ambiguous=self.repository.query_one(
            "SELECT 1 FROM external_operations WHERE source_type='task' AND source_id=? AND status='UNKNOWN'",
            (task["id"],))
        if ambiguous:raise ConflictError("la tarea conserva efectos externos ambiguos")
        restoration=self.workers.retry_workspace_restoration(str(execution_id))
        if restoration.get("state")!="SUCCEEDED":raise ConflictError("la restauración continúa incompleta")
        workspace=self.repository.query_one("SELECT path FROM workspaces WHERE id=?",(run.get("workspace_id"),))
        if not workspace:raise ConflictError("workspace del intento no disponible")
        now=utc_now()
        with self.repository.transaction():
            self.repository.execute("UPDATE workflow_attempts SET status='RUNNING',failure_class=NULL,error_category=NULL,updated_at=? WHERE id=?",
                (now,attempt["id"]))
            self.repository.execute("UPDATE task_runs SET status='RUNNING',updated_at=? WHERE id=?",(now,run["id"]))
            self.repository.execute("UPDATE tasks SET status='RUNNING',updated_at=? WHERE id=?",(now,task["id"]))
            self.repository.execute("UPDATE agent_execution_leases SET status='RELEASED',released_at=COALESCE(released_at,?),release_reason=COALESCE(release_reason,'RUNTIME_HANDOFF_RECOVERED') WHERE id=? AND status IN ('ACTIVE','UNKNOWN')",
                (now,lease["id"]))
        return {"attempt":attempt,"execution":execution,"workspace_path":workspace["path"]}

    def _consolidate_recovered_task(self, task: Mapping[str,Any], assigned: Mapping[str,Any],
                                    run: Mapping[str,Any], recovered: Mapping[str,Any]) -> dict[str,Any]:
        attempt=recovered["attempt"];run_id=str(run["id"]);task_id=str(task["id"])
        destination=Path(str(recovered["workspace_path"]));start_sha=str(run["base_sha"])
        branch=str(run["branch_name"]);token,_=self.identity.credential_for_internal_use()
        status=self._git(destination,"status","--porcelain=v1","--untracked-files=all").strip()
        head=self._git(destination,"rev-parse","HEAD").strip()
        if status:
            self._git(destination,"add","--all",":/");self._git(destination,"-c","user.name=vibecoder","-c","user.email=vibecoder@localhost","-c","core.hooksPath=/dev/null","commit","--no-gpg-sign","--no-verify","-m",f"feat: {task['logical_id']}")
            sha=self._git(destination,"rev-parse","HEAD").strip()
        elif head != start_sha:
            ancestry=subprocess.run(("git","-C",str(destination),"merge-base","--is-ancestor",start_sha,head),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
            if ancestry.returncode:raise OperationError("el commit recuperado no desciende de la base verificada")
            sha=head
        else:raise OperationError("el resultado recuperado no contiene cambios consolidables")
        if self._plan_revision_is_cancelling(str(task["plan_revision_id"])):
            return self._finish_cancelled_task(attempt,run_id,task_id,sha)
        push_op=self._external("GIT_PUSH","task",task_id,f"push:{task_id}:{sha}",sha)
        remote_branch=self.api_factory().branch_sha(token,str(task["canonical_name"]),branch)
        if remote_branch is not None:
            ownership=self.repository.query_one(
                "SELECT status,remote_reference FROM external_operations WHERE id=?",(push_op,))
            if remote_branch!=sha or not ownership or ownership.get("status")!="SUCCEEDED" or \
                    ownership.get("remote_reference")!=sha:
                self._external_status(push_op,"FAILED");raise ConflictError("la rama canónica ya existe sin propiedad verificable")
        else:
            try:self._push(destination,branch,token)
            except Exception:self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS","GIT_PUSH_UNKNOWN");self._external_status(push_op,"UNKNOWN");self._barrier(f"push incierto {push_op}");raise
        self._external_status(push_op,"SUCCEEDED",sha)
        if self._plan_revision_is_cancelling(str(task["plan_revision_id"])):
            return self._finish_cancelled_task(attempt,run_id,task_id,sha)
        dependencies=[str(row["visible_ref"]) for row in self.repository.query_all("SELECT p.visible_ref FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id WHERE d.task_id=? ORDER BY p.visible_number",(task_id,))]
        body=pull_request_body(task=task,dependencies=dependencies,attempt=attempt)
        pr_payload=canonical_json({"title":task["canonical_pr_title"],"head":branch,"base":task["base_branch"],"body":body,"sha":sha})
        pr_op=self._external("GITHUB_PULL_REQUEST","task",task_id,f"pr:{task_id}",pr_payload)
        try:
            remote=self.api_factory().find_pull_request(token,str(task["canonical_name"]),head=branch,base=str(task["base_branch"]))
            if remote is not None and not has_task_marker(str(remote.get("body") or ""),task_id):raise ConflictError("el PR remoto candidato no demuestra pertenecer a la tarea")
            if remote is None:remote=self.api_factory().create_pull_request(token,str(task["canonical_name"]),title=str(task["canonical_pr_title"]),head=branch,base=str(task["base_branch"]),body=body)
        except Exception:self._finish_attempt(attempt,"UNKNOWN","AMBIGUOUS","PULL_REQUEST_UNKNOWN");self._external_status(pr_op,"UNKNOWN");self._barrier(f"creación de PR incierta {pr_op}");raise
        self._external_status(pr_op,"SUCCEEDED",str(remote["id"]));done=utc_now()
        self.repository.execute("INSERT INTO pull_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),task_id,int(remote["id"]),int(remote["number"]),branch,task["base_branch"],sha,"OPEN",None,done,done))
        self.repository.execute("UPDATE task_runs SET result_sha=?,status='SUCCEEDED',updated_at=? WHERE id=?",(sha,done,run_id));self.repository.execute("UPDATE workflow_attempts SET result_sha=?,updated_at=? WHERE id=?",(sha,done,attempt["id"]));self.repository.execute("UPDATE tasks SET status='COMPLETED',updated_at=? WHERE id=?",(done,task_id));self._finish_attempt(attempt,"SUCCEEDED",None,None)
        self.repository.execute("""UPDATE recovery_barriers SET status='CLEARED',cleared_at=?,cleared_by='runtime-handoff-recovery'
            WHERE status='ACTIVE' AND reason=?""",(done,f"ejecución de tarea incierta {recovered['execution']['id']}"))
        return self.repository.query_one("SELECT * FROM task_runs WHERE id=?",(run_id,)) or {}

    def _plan_revision_is_cancelling(self, plan_revision_id: str) -> bool:
        row=self.repository.query_one("""SELECT p.state FROM plan_cycles p
            JOIN plan_revision_cycles c ON c.plan_id=p.id
            WHERE c.plan_revision_id=?""",(plan_revision_id,))
        return bool(row and row["state"] in {"CANCELLING","CANCELLED"})

    def _finish_cancelled_task(self, attempt, run_id: str, task_id: str, result_sha: str) -> dict[str, Any]:
        now=utc_now()
        self.repository.execute("UPDATE task_runs SET result_sha=?,status='SUCCEEDED',updated_at=? WHERE id=?",(result_sha,now,run_id))
        self.repository.execute("UPDATE workflow_attempts SET result_sha=?,updated_at=? WHERE id=?",(result_sha,now,attempt["id"]))
        self.repository.execute("UPDATE tasks SET status='CANCELLED',updated_at=? WHERE id=?",(now,task_id))
        self._finish_attempt(attempt,"CANCELLED",None,"PLAN_CANCELLED")
        return self.repository.query_one("SELECT * FROM task_runs WHERE id=?",(run_id,)) or {}

    def apply_correction(self, review_id: str) -> dict[str, Any]:
        # Review text is already authorized and filtered by poll(). Reuse the
        # original task session/workspace, never an untrusted GitHub identity.
        row=self.repository.query_one("""SELECT rv.*,pr.id pull_request_id,pr.number pull_request_number,
            pr.task_id,pr.head_ref,tr.session_id,tr.workspace_id,tr.result_sha,w.path,t.agent_id,t.agent_revision,
            a.current_revision,a.status agent_status,i.project_id,c.state cycle_state,r.canonical_name
            FROM review_events rv JOIN pull_requests pr ON pr.id=rv.pull_request_id
            JOIN task_runs tr ON tr.task_id=pr.task_id JOIN tasks t ON t.id=pr.task_id
            JOIN agents a ON a.id=t.agent_id JOIN plan_revisions p ON p.id=t.plan_revision_id
            JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id JOIN plan_cycles c ON c.id=pc.plan_id
            JOIN issue_workflows i ON i.id=p.issue_id JOIN projects project ON project.id=i.project_id
            JOIN github_repositories r ON r.id=project.repository_id JOIN workspaces w ON w.id=tr.workspace_id
            WHERE rv.id=? ORDER BY tr.created_at DESC LIMIT 1""",(review_id,))
        if not row:raise NotFoundError("revisión no encontrada")
        if row["cycle_state"] in {"CANCELLING","CANCELLED"}:raise ConflictError("el plan está cancelado")
        if row["agent_status"]!="ACTIVE" or int(row["current_revision"])!=int(row["agent_revision"]):
            raise ConflictError("la corrección no puede ejecutarse con una definición distinta de la aprobada")
        existing=self.repository.query_one("SELECT * FROM corrections WHERE source_review_id=?",(review_id,))
        if existing and existing["status"]=="SUCCEEDED":return existing
        execution=self.workers.execute_agent(agent_id=str(row["agent_id"]),project_id=str(row["project_id"]),purpose="CORRECTION",
            idempotency_key=f"correction:{review_id}",instructions=f"Aplica únicamente este feedback autorizado de revisión: {row['body']}. No publiques ni hagas merge.",workspace_id=str(row["workspace_id"]),
            history_context={"conversation_key":f"task:{row['task_id']}","operation_type":"CORRECTION",
                "task_id":str(row["task_id"])})
        if execution.get("outcome")=="UNKNOWN":self._barrier(f"corrección incierta {execution['id']}");raise ConflictError("corrección UNKNOWN")
        if execution.get("outcome")!="SUCCEEDED":raise OperationError("corrección fallida")
        path=Path(str(row["path"]));self._git(path,"add","--all",":/");self._git(path,"-c","user.name=vibecoder","-c","user.email=vibecoder@localhost","-c","core.hooksPath=/dev/null","commit","--no-gpg-sign","--no-verify","-m","fix: address review feedback");sha=self._git(path,"rev-parse","HEAD").strip();token,_=self.identity.credential_for_internal_use();op=self._external("GIT_PUSH","review",review_id,f"correction-push:{review_id}:{sha}",sha)
        try:self._push(path,str(row["head_ref"]),token)
        except Exception:self._external_status(op,"UNKNOWN");self._barrier(f"push de corrección incierto {op}");raise
        self._external_status(op,"SUCCEEDED",sha);now=utc_now()
        task_metadata=self.repository.query_one("""SELECT t.*,p.revision plan_revision,p.canonical_hash plan_digest,
            i.project_id,i.issue_number,project.base_branch,r.canonical_name,pc.plan_id,c.sequence plan_number,
            a.identifier agent_identifier FROM tasks t JOIN plan_revisions p ON p.id=t.plan_revision_id
            JOIN issue_workflows i ON i.id=t.issue_id JOIN projects project ON project.id=i.project_id
            JOIN github_repositories r ON r.id=project.repository_id JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id
            JOIN plan_cycles c ON c.id=pc.plan_id JOIN agents a ON a.id=t.agent_id WHERE t.id=?""",(row["task_id"],))
        assert task_metadata is not None
        dependencies=[str(item["visible_ref"]) for item in self.repository.query_all(
            "SELECT parent.visible_ref FROM task_dependencies d JOIN tasks parent ON parent.id=d.depends_on_task_id WHERE d.task_id=? ORDER BY parent.visible_number",
            (row["task_id"],))]
        correction_number=1+int(self.repository.query_one(
            "SELECT count(*) n FROM corrections WHERE pull_request_id=?",(row["pull_request_id"],))["n"])
        publication={"id":str(execution["id"]),"attempt_number":correction_number,"base_sha":str(row["result_sha"])}
        body=pull_request_body(task=task_metadata,dependencies=dependencies,attempt=publication)
        metadata_op=self._external("GITHUB_PULL_REQUEST_UPDATE","review",review_id,
            f"correction-pr:{review_id}:{sha}",canonical_json({"body":body,"sha":sha}))
        try:self.api_factory().update_pull_request(token,str(row["canonical_name"]),int(row["pull_request_number"]),body=body)
        except Exception:self._external_status(metadata_op,"UNKNOWN");self._barrier(f"actualización de PR incierta {metadata_op}");raise
        self._external_status(metadata_op,"SUCCEEDED",str(row["pull_request_number"]))
        if existing:self.repository.execute("UPDATE corrections SET status='SUCCEEDED',new_sha=?,updated_at=? WHERE id=?",(sha,now,existing["id"]))
        else:self.repository.execute("INSERT INTO corrections VALUES(?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),row["pull_request_id"],review_id,"AUTHORIZED_REVIEW","SUCCEEDED",row["result_sha"],sha,now,now))
        self.repository.execute("UPDATE pull_requests SET head_sha=?,updated_at=? WHERE id=?",(sha,now,row["pull_request_id"]))
        return self.repository.query_one("SELECT * FROM corrections WHERE source_review_id=?",(review_id,)) or {}

    def approve_plan(self, issue_id: str, digest: str, github_user_id: int, remote_event_id: str) -> int:
        plan = self.repository.query_one("SELECT * FROM plan_revisions WHERE issue_id=? AND canonical_hash=?", (issue_id,digest))
        if not plan: return 0
        if self.repository.query_one("SELECT 1 FROM plan_revision_supersessions WHERE plan_revision_id=?",(plan["id"],)): return 0
        now=utc_now(); issue=self._issue(issue_id)
        if not self.repository.query_one("SELECT 1 FROM project_authorized_users WHERE project_id=? AND github_user_id=?",(issue["project_id"],github_user_id)):
            return 0
        prior = self.repository.query_one("SELECT * FROM approvals WHERE plan_revision_id=?", (plan["id"],))
        materialized = self.repository.query_one("SELECT * FROM plan_materializations WHERE plan_revision_id=?", (plan["id"],))
        if prior and materialized and materialized["status"] == "SUCCEEDED": return 0
        if prior and (prior["plan_hash"] != digest or int(prior["approver_github_id"]) != github_user_id):
            raise ConflictError("la revisión ya tiene una aprobación distinta")
        if not prior:
            with self.repository.transaction():
                self.repository.execute("INSERT OR IGNORE INTO approvals VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()),plan["id"],digest,github_user_id,remote_event_id,now))
            prior = self.repository.query_one("SELECT * FROM approvals WHERE plan_revision_id=?", (plan["id"],))
        assert prior is not None
        if prior["plan_hash"] != digest or int(prior["approver_github_id"]) != github_user_id:
            raise ConflictError("la revisión ya tiene una aprobación distinta")
        if not materialized:
            with self.repository.transaction():
                self.repository.execute("INSERT OR IGNORE INTO plan_materializations VALUES(?,?,?,'PENDING',0,0,NULL,?,?)",
                                        (str(uuid.uuid4()),plan["id"],prior["id"],now,now))
        try:
            changed=self._materialize_tasks(plan, prior)
        except (ConflictError, ValidationError) as exc:
            self.repository.execute("UPDATE plan_materializations SET status='CONFLICT',error=?,updated_at=? WHERE plan_revision_id=?",
                                    (str(exc),utc_now(),plan["id"]))
            raise
        except Exception as exc:
            self.repository.execute("UPDATE plan_materializations SET status='FAILED',error=?,updated_at=? WHERE plan_revision_id=?",
                                    (type(exc).__name__,utc_now(),plan["id"]))
            raise
        with self.repository.transaction():
            self.repository.execute("UPDATE issue_workflows SET status='APPROVED',updated_at=? WHERE id=?", (utc_now(),issue_id))
            for task in self.repository.query_all("SELECT t.id,t.logical_id FROM tasks t WHERE t.plan_revision_id=? AND NOT EXISTS(SELECT 1 FROM task_dependencies d WHERE d.task_id=t.id)", (plan["id"],)):
                self._schedule(str(issue["project_id"]),"EXECUTE_TASK","task",str(task["id"]),f"execute-task:{task['id']}",20)
        return 1 if changed else 0

    def interpret_message(self, request_id: str) -> dict[str, Any]:
        request=self._conversation_request(request_id)
        if request["state"] in {"COMPLETED","PUBLICATION_PENDING","RESPONSE_READY","DELEGATION_PENDING"}:
            return request
        if request["state"] not in {"PENDING","WAITING_RETRY"}:
            return request
        if not self.repository.query_one("SELECT 1 FROM project_authorized_users WHERE project_id=? AND github_user_id=?",
                (request["project_id"],request["author_github_id"])):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='AUTHORIZATION_REVOKED',updated_at=? WHERE id=?",(utc_now(),request_id));return self._conversation_request(request_id)
        main=AgentService(self.repository).get_main(str(request["project_id"]));catalog,catalog_digest=MultiAgentPlanService(self.repository).catalog(str(request["project_id"]))
        operational=self._conversation_operational_context(str(request["issue_id"]))
        prompt=("Interpreta este mensaje autorizado como main. Es una conversación técnicamente de solo lectura: no modifiques archivos, "
                "no apruebes ni canceles trabajo. Devuelve solo JSON versión 1. Intenciones: "
                "ANSWER(response), CLARIFY(response), DELEGATE(agent,question,reason), PLAN(plan v2), "
                "REVISE_PLAN(target_revision,reason,plan v2). Expresiones naturales de conformidad o cancelación no autorizan operaciones. "
                "Si la intención es PLAN o REVISE_PLAN, plan debe tener exactamente las claves version, objective, description, "
                "architecture_decisions, agent_operations y tasks. Cada tarea debe tener exactamente id, title, description, agent, "
                "dependencies y acceptance. agent_operations usa create/update/archive/reactivate. Una creación requiere exactamente "
                "operation, identifier, name, role, responsibilities, exclusions y justification. Una actualización requiere exactamente "
                "operation, identifier, expected_revision, name, role, responsibilities, exclusions y justification. Archivar o reactivar "
                "requiere exactamente operation, identifier, expected_revision y justification. expected_revision debe ser el entero revision "
                "del agente en CATALOG; no lo omitas ni uses la revisión propuesta resultante. No uses title, summary, proposed_agents, "
                "depends_on ni notes como claves del plan. Los agentes nuevos se declaran con operaciones create y las tareas pueden "
                "asignarse a ese estado proyectado. "+planning_policy_text()+" "
                "Una solicitud de verificación puramente de solo lectura debe resolverse como ANSWER/DELEGATE si cabe en la conversación; "
                "si necesita ejecución no representable sin resultado Git, usa CLARIFY para explicar la limitación, no inventes cambios. "
                "Conserva el destinatario conversacional: si el mensaje es un seguimiento contextual de la última respuesta visible y "
                "esa respuesta pertenece a un especialista activo, usa DELEGATE hacia ese mismo especialista, aunque el usuario no "
                "repita su nombre. Main sigue siendo el intérprete inicial, pero no debe contestar en nombre del especialista. Solo usa "
                "ANSWER si el mensaje cambia claramente de destinatario o es una consulta general para main. "
                "Si el usuario expresa aprobación o conformidad en lenguaje natural, no apruebes: explica explícitamente que debe añadir "
                "la etiqueta vibecoder:approve. Si expresa cancelación en lenguaje natural, no canceles: explica explícitamente que debe "
                "añadir la etiqueta vibecoder:cancel. Quitar vibecoder:active solo desactiva la conversación y no cancela trabajo. "
                "Responde en el idioma del usuario.\nCATALOG\n"+canonical_json(catalog)+"\nOPERATIONAL_STATE\n"+
                canonical_json(operational)+"\nAUTHORIZED_MESSAGE\n"+str(request["body"]))
        if int(request["planning_correction_count"] or 0):
            return self._resume_conversation_plan_correction(request,main,catalog)
        now=utc_now();self.repository.execute("UPDATE conversation_requests SET state='RUNNING',attempt_count=attempt_count+1,updated_at=? WHERE id=?",(now,request_id))
        attempt_number=int(request["attempt_count"])+1
        execution=self.workers.execute_agent(agent_id=main.id,project_id=str(request["project_id"]),purpose="CONVERSATION",
            idempotency_key=f"conversation:{request_id}:interpret:attempt:{attempt_number}",instructions=prompt,execution_policy="read-only",
            history_context={"conversation_key":f"issue:{request['issue_id']}:main","operation_type":"CONVERSATION",
                "issue_number":int(request["issue_number"]),"conversation_request_id":request_id})
        outcome=str(execution.get("outcome") or "UNKNOWN")
        if outcome=="UNKNOWN":
            self.repository.execute("UPDATE conversation_requests SET state='UNKNOWN',error_category=?,updated_at=? WHERE id=?",(str(execution.get("error_category") or "AMBIGUOUS"),utc_now(),request_id));self._barrier(f"conversación incierta {execution['id']}");return self._conversation_request(request_id)
        if outcome=="WAITING_QUOTA":
            retry=self._quota_retry_at(int(request["attempt_count"])+1);self.repository.execute("UPDATE conversation_requests SET state='WAITING_RETRY',next_retry_at=?,error_category='QUOTA',updated_at=? WHERE id=?",(retry,utc_now(),request_id));raise RetryDeferred("cuota del proveedor agotada",next_retry_at=retry,details={"request_id":request_id})
        if outcome!="SUCCEEDED":
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',error_category=?,updated_at=? WHERE id=?",(str(execution.get("error_category") or "FUNCTIONAL"),utc_now(),request_id));raise OperationError("interpretación conversacional fallida")
        if not self._active_period(str(request["issue_id"])):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='ISSUE_DEACTIVATED_DURING_EXECUTION',updated_at=? WHERE id=?",(utc_now(),request_id));return self._conversation_request(request_id)
        try:value=self._provider_json(execution);decision=ConversationContract(self.repository).validate(str(request["project_id"]),value)
        except (ValueError,TypeError,json.JSONDecodeError,ValidationError,ConflictError) as exc:
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',error_category='INVALID_STRUCTURED_RESULT',updated_at=? WHERE id=?",(utc_now(),request_id));raise ValidationError("resultado conversacional inválido") from exc
        if decision.intent in {"PLAN","REVISE_PLAN"}:
            try:MultiAgentPlanService(self.repository).validate(str(request["project_id"]),decision.payload["plan"])
            except ValidationError as exc:
                diagnostics=(list(exc.diagnostics) if isinstance(exc,PlanValidationError) else [{"code":"INVALID_PLAN_CONTRACT","path":"plan","category":"PLAN_PROPOSAL","constraint":"plan_contract","value":"<invalid proposal>","message":str(exc)[:500]}])
                context={"intent":decision.intent,"target_revision":decision.payload.get("target_revision"),
                    "reason":decision.payload.get("reason"),"message_revision_id":request["message_revision_id"],
                    "catalog_digest":catalog_digest}
                self.repository.execute("""UPDATE conversation_requests SET state='RUNNING',planning_correction_count=1,
                    planning_diagnostics_json=?,invalid_plan_json=?,planning_context_json=?,error_category='PLAN_CORRECTION_PENDING',updated_at=? WHERE id=?""",
                    (canonical_json(diagnostics),self._bounded_plan_json(decision.payload["plan"]),canonical_json(context),utc_now(),request_id))
                request=self._conversation_request(request_id)
                return self._resume_conversation_plan_correction(request,main,catalog)
            current=self._conversation_request(request_id);_,current_digest=MultiAgentPlanService(self.repository).catalog(str(request["project_id"]))
            if current["message_revision_id"]!=request["message_revision_id"] or current_digest!=catalog_digest:
                self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='PLANNING_CONTEXT_CHANGED',updated_at=? WHERE id=?",(utc_now(),request_id))
                return self._conversation_request(request_id)
        return self._complete_conversation_interpretation(request,main,decision,execution)

    def _resume_conversation_plan_correction(self,request,main,catalog):
        context=json.loads(str(request["planning_context_json"] or "{}"))
        if not context or context.get("message_revision_id")!=request["message_revision_id"] or not self._active_period(str(request["issue_id"])):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='PLANNING_CONTEXT_CHANGED',updated_at=? WHERE id=?",(utc_now(),request["id"]))
            return self._conversation_request(str(request["id"]))
        prompt=("CORRECCIÓN_CONTROLADA de una propuesta de plan. Devuelve exclusivamente la propuesta COMPLETA del contrato v2; "
            "conserva el objetivo humano, corrige todas las referencias relacionadas y no devuelvas un parche. "+planning_policy_text()+
            "\nCATALOG\n"+canonical_json(catalog)+"\nDIAGNOSTICS\n"+str(request["planning_diagnostics_json"])+
            "\nINVALID_PLAN\n"+str(request["invalid_plan_json"]))
        attempt_number=int(request["attempt_count"])+1;now=utc_now()
        self.repository.execute("UPDATE conversation_requests SET state='RUNNING',attempt_count=attempt_count+1,updated_at=? WHERE id=?",(now,request["id"]))
        execution=self.workers.execute_agent(agent_id=main.id,project_id=str(request["project_id"]),purpose="PLAN",
            idempotency_key=f"conversation:{request['id']}:interpret:attempt:{attempt_number}",instructions=prompt,
            history_context={"conversation_key":f"issue:{request['issue_id']}:planning","operation_type":"PLAN_CORRECTION",
                "issue_number":int(request["issue_number"]),"conversation_request_id":str(request["id"]),"correction_number":1},
            expected_output_schema=plan_output_schema())
        outcome=str(execution.get("outcome") or "UNKNOWN")
        if outcome=="UNKNOWN":
            self.repository.execute("UPDATE conversation_requests SET state='UNKNOWN',error_category='AMBIGUOUS_PLAN_CORRECTION',updated_at=? WHERE id=?",(utc_now(),request["id"]));self._barrier(f"corrección de plan incierta {execution['id']}");return self._conversation_request(str(request["id"]))
        if outcome=="WAITING_QUOTA":
            retry=self._quota_retry_at(attempt_number);self.repository.execute("UPDATE conversation_requests SET state='WAITING_RETRY',next_retry_at=?,error_category='QUOTA',updated_at=? WHERE id=?",(retry,utc_now(),request["id"]));raise RetryDeferred("cuota del proveedor agotada",next_retry_at=retry,details={"request_id":request["id"]})
        if outcome!="SUCCEEDED":
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',error_category=?,updated_at=? WHERE id=?",(str(execution.get("error_category") or "PLAN_CORRECTION_FAILED"),utc_now(),request["id"]));raise OperationError("corrección de plan fallida")
        try:
            value=self._plan_value(execution);MultiAgentPlanService(self.repository).validate(str(request["project_id"]),value)
        except (ValidationError,ValueError,TypeError,json.JSONDecodeError) as exc:
            diagnostics=(list(exc.diagnostics) if isinstance(exc,PlanValidationError) else [{"code":"INVALID_PLAN_CONTRACT","path":"plan","category":"PLAN_PROPOSAL","constraint":"plan_contract","value":"<invalid proposal>","message":str(exc)[:500]}])
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',planning_diagnostics_json=?,invalid_plan_json=?,error_category='PLAN_CORRECTION_EXHAUSTED',updated_at=? WHERE id=?",(canonical_json(diagnostics),self._bounded_plan_json(value) if isinstance(value,dict) else None,utc_now(),request["id"]));raise OperationError("la propuesta corregida continúa siendo inválida") from exc
        current=self._conversation_request(str(request["id"]));_,current_digest=MultiAgentPlanService(self.repository).catalog(str(request["project_id"]))
        if (current["message_revision_id"]!=context["message_revision_id"] or
                current_digest!=context["catalog_digest"] or not self._active_period(str(request["issue_id"]))):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='PLANNING_CONTEXT_CHANGED',updated_at=? WHERE id=?",(utc_now(),request["id"]));return self._conversation_request(str(request["id"]))
        payload={"version":1,"intent":context["intent"],"plan":value}
        if context["intent"]=="REVISE_PLAN":payload.update(target_revision=context["target_revision"],reason=context["reason"])
        decision=ConversationContract(self.repository).validate(str(request["project_id"]),payload)
        return self._complete_conversation_interpretation(current,main,decision,execution)

    def _complete_conversation_interpretation(self,request,main,decision,execution):
        request_id=str(request["id"]);interpretation_id=str(uuid.uuid4());created=utc_now()
        try:
            with self.repository.transaction():
                self.repository.execute("INSERT INTO conversation_interpretations VALUES(?,?,?,?,?,?,?)",(interpretation_id,request_id,main.id,decision.intent,canonical_json(decision.payload),execution["id"],created))
                if decision.intent in {"ANSWER","CLARIFY"}:
                    self._store_response(request_id,main.id,decision.intent,str(decision.payload["response"]),str(execution["id"]),created)
                elif decision.intent=="DELEGATE":
                    target=AgentService(self.repository).get_by_identifier(str(request["project_id"]),str(decision.payload["agent"]));delegated=str(uuid.uuid5(uuid.UUID(request_id),f"delegate:{target.id}"))
                    self.repository.execute("""INSERT INTO conversation_requests
                        (id,project_id,issue_id,message_id,message_revision_id,target_agent_id,parent_request_id,kind,state,
                         attempt_count,next_retry_at,error_category,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,'DELEGATED','PENDING',0,NULL,NULL,?,?)""",
                        (delegated,request["project_id"],request["issue_id"],request["message_id"],request["message_revision_id"],target.id,request_id,created,created))
                    self.repository.execute("INSERT INTO conversation_delegations VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),interpretation_id,request_id,delegated,target.id,decision.payload["question"],decision.payload["reason"],created))
                    self.repository.execute("UPDATE conversation_requests SET state='DELEGATION_PENDING',updated_at=? WHERE id=?",(created,request_id))
                    self._schedule(str(request["project_id"]),"RESPOND_DELEGATION","conversation_request",delegated,f"delegate:{delegated}",20)
                else:
                    plan=self._persist_plan_value(request,decision.payload["plan"])
                    if decision.intent=="REVISE_PLAN":
                        target=self.repository.query_one("SELECT * FROM plan_revisions WHERE issue_id=? AND revision=?",(request["issue_id"],decision.payload["target_revision"]))
                        if not target or self.repository.query_one("SELECT 1 FROM approvals WHERE plan_revision_id=?",(target["id"],)):raise ConflictError("solo puede revisarse un plan pendiente")
                        self.repository.execute("INSERT INTO plan_revision_supersessions VALUES(?,?,?,?,?)",(target["id"],request_id,plan["id"],decision.payload["reason"],created))
                        self.repository.execute("UPDATE plan_revision_cycles SET eligibility='SUPERSEDED' WHERE plan_revision_id=?",(target["id"],))
                    self.repository.execute("UPDATE conversation_requests SET state='COMPLETED',updated_at=? WHERE id=?",(created,request_id))
        except (ValidationError,ConflictError):
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',error_category='DERIVED_OPERATION_INVALID',updated_at=? WHERE id=?",(utc_now(),request_id))
            raise
        return self._conversation_request(request_id)

    def respond_delegation(self, request_id: str) -> dict[str, Any]:
        request=self._conversation_request(request_id)
        if request["state"] in {"RESPONSE_READY","PUBLICATION_PENDING","COMPLETED"}:return request
        agent=AgentService(self.repository).get(str(request["target_agent_id"]));delegation=self.repository.query_one("SELECT * FROM conversation_delegations WHERE delegated_request_id=?",(request_id,))
        if not delegation:raise NotFoundError("delegación no encontrada")
        prompt=("Responde como especialista usando únicamente lectura. No modifiques archivos, no planifiques, no apruebes, no delegues. "
                "Distingue hechos, recomendaciones y trabajo que requeriría un plan. Devuelve solo JSON {\"response\":\"...\"}. "
                "Mensaje humano original: "+request["body"]+"\nPregunta de main: "+delegation["question"]+"\nMotivo: "+delegation["reason"])
        self.repository.execute("UPDATE conversation_requests SET state='RUNNING',attempt_count=attempt_count+1,updated_at=? WHERE id=?",(utc_now(),request_id))
        attempt_number=int(request["attempt_count"])+1
        execution=self.workers.execute_agent(agent_id=agent.id,project_id=str(request["project_id"]),purpose="CONVERSATION",
            idempotency_key=f"conversation:{request_id}:specialist:attempt:{attempt_number}",instructions=prompt,execution_policy="read-only",
            history_context={"conversation_key":f"issue:{request['issue_id']}:{agent.identifier}","operation_type":"CONVERSATION",
                "issue_number":int(request["issue_number"]),"conversation_request_id":request_id})
        if execution.get("outcome")=="WAITING_QUOTA":
            retry=self._quota_retry_at(attempt_number);self.repository.execute("UPDATE conversation_requests SET state='WAITING_RETRY',next_retry_at=?,error_category='QUOTA',updated_at=? WHERE id=?",(retry,utc_now(),request_id));raise RetryDeferred("cuota del proveedor agotada",next_retry_at=retry,details={"request_id":request_id})
        if execution.get("outcome")!="SUCCEEDED":
            state="UNKNOWN" if execution.get("outcome")=="UNKNOWN" else "FAILED";self.repository.execute("UPDATE conversation_requests SET state=?,error_category=?,updated_at=? WHERE id=?",(state,str(execution.get("error_category") or execution.get("outcome")),utc_now(),request_id));
            if state=="UNKNOWN":self._barrier(f"respuesta delegada incierta {execution['id']}")
            return self._conversation_request(request_id)
        if not self._active_period(str(request["issue_id"])):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='ISSUE_DEACTIVATED_DURING_EXECUTION',updated_at=? WHERE id=?",(utc_now(),request_id));return self._conversation_request(request_id)
        value=self._provider_json(execution)
        if not isinstance(value,dict) or set(value)!={"response"} or not isinstance(value["response"],str):
            self.repository.execute("UPDATE conversation_requests SET state='FAILED',error_category='INVALID_STRUCTURED_RESULT',updated_at=? WHERE id=?",(utc_now(),request_id));raise ValidationError("respuesta especializada inválida")
        self._store_response(request_id,agent.id,"SPECIALIST",value["response"],str(execution["id"]),utc_now())
        return self._conversation_request(request_id)

    def publish_conversation(self, request_id: str) -> dict[str, Any]:
        request=self._conversation_request(request_id);response=self.repository.query_one("SELECT * FROM conversation_responses WHERE request_id=?",(request_id,))
        if not response:raise NotFoundError("respuesta conversacional no encontrada")
        if not self._active_period(str(request["issue_id"])):
            self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='ISSUE_INACTIVE_BEFORE_PUBLICATION',updated_at=? WHERE id=?",(utc_now(),request_id));return {"status":"REJECTED"}
        publication=self.repository.query_one("SELECT * FROM conversation_publications WHERE response_id=?",(response["id"],))
        if publication and publication["status"]=="SUCCEEDED":return publication
        body=str(response["body"]);publication_id=str(publication["id"]) if publication else str(uuid.uuid4());body+=f"\n\n<!-- vibecoder:conversation:{publication_id} -->"
        operation=self._external("GITHUB_COMMENT","conversation",response["id"],f"github:conversation:{response['id']}",body)
        issue=self.repository.query_one("SELECT i.issue_number,r.canonical_name FROM issue_workflows i JOIN projects p ON p.id=i.project_id JOIN github_repositories r ON r.id=p.repository_id WHERE i.id=?",(request["issue_id"],));token,_=self.identity.credential_for_internal_use();api=self.api_factory()
        for comment in api.comments(token,str(issue["canonical_name"]),int(issue["issue_number"])):
            if f"<!-- vibecoder:conversation:{publication_id} -->" in str(comment.get("body") or ""):
                cid=int(comment["id"]);self._external_status(operation,"SUCCEEDED",str(cid));self._finish_conversation_publication(publication,response,publication_id,operation,cid,"SUCCEEDED",request_id);return self.repository.query_one("SELECT * FROM conversation_publications WHERE id=?",(publication_id,)) or {}
        if publication and publication["status"]=="UNKNOWN":return publication
        try:remote=api.post_comment(token,str(issue["canonical_name"]),int(issue["issue_number"]),body)
        except Exception:
            self._external_status(operation,"UNKNOWN");self._finish_conversation_publication(publication,response,publication_id,operation,None,"UNKNOWN",request_id);self._barrier(f"publicación conversacional incierta {operation}");raise
        cid=int(remote["id"]);self._external_status(operation,"SUCCEEDED",str(cid));self._finish_conversation_publication(publication,response,publication_id,operation,cid,"SUCCEEDED",request_id)
        return self.repository.query_one("SELECT * FROM conversation_publications WHERE id=?",(publication_id,)) or {}

    def reconcile_unknown(self) -> dict[str,int]:
        token,_=self.identity.credential_for_internal_use();api=self.api_factory();confirmed=0
        for operation in self.repository.query_all("SELECT * FROM external_operations WHERE status='UNKNOWN' ORDER BY created_at"):
            if operation["kind"]=="GITHUB_COMMENT" and operation["source_type"]=="conversation":
                row=self.repository.query_one("""SELECT cp.id publication_id,cp.response_id,cr.request_id,
                    i.issue_number,r.canonical_name FROM conversation_publications cp
                    JOIN conversation_responses cr ON cr.id=cp.response_id JOIN conversation_requests q ON q.id=cr.request_id
                    JOIN issue_workflows i ON i.id=q.issue_id JOIN projects p ON p.id=i.project_id
                    JOIN github_repositories r ON r.id=p.repository_id WHERE cr.id=?""",(operation["source_id"],))
                if row:
                    for comment in api.comments(token,str(row["canonical_name"]),int(row["issue_number"])):
                        if f"<!-- vibecoder:conversation:{row['publication_id']} -->" in str(comment.get("body") or ""):
                            cid=int(comment["id"]);self._external_status(str(operation["id"]),"SUCCEEDED",str(cid));self.repository.execute("UPDATE conversation_publications SET status='SUCCEEDED',github_comment_id=?,updated_at=? WHERE id=?",(cid,utc_now(),row["publication_id"]));self.repository.execute("UPDATE conversation_requests SET state='COMPLETED',updated_at=? WHERE id=?",(utc_now(),row["request_id"]));confirmed+=1;break
            elif operation["kind"]=="GITHUB_COMMENT":
                plan=self.repository.query_one("SELECT p.id,i.issue_number,r.canonical_name FROM plan_revisions p JOIN issue_workflows i ON i.id=p.issue_id JOIN projects pr ON pr.id=i.project_id JOIN github_repositories r ON r.id=pr.repository_id WHERE p.id=?",(operation["source_id"],))
                if plan:
                    for comment in api.comments(token,str(plan["canonical_name"]),int(plan["issue_number"])):
                        if f"{MARKER}{plan['id']} -->" in str(comment.get("body") or ""):
                            self._external_status(str(operation["id"]),"SUCCEEDED",str(comment["id"]));confirmed+=1;break
            elif operation["kind"] in {"GIT_PUSH","GITHUB_PULL_REQUEST"} and operation["source_type"]=="task":
                task=self.repository.query_one("SELECT tr.branch_name,tr.result_sha,t.id,i.issue_number,pr.base_branch,r.canonical_name FROM task_runs tr JOIN tasks t ON t.id=tr.task_id JOIN plan_revisions p ON p.id=t.plan_revision_id JOIN issue_workflows i ON i.id=p.issue_id JOIN projects pr ON pr.id=i.project_id JOIN github_repositories r ON r.id=pr.repository_id WHERE t.id=?",(operation["source_id"],))
                if not task:continue
                if operation["kind"]=="GIT_PUSH" and api.branch_sha(token,str(task["canonical_name"]),str(task["branch_name"]))==task["result_sha"]:
                    self._external_status(str(operation["id"]),"SUCCEEDED",str(task["result_sha"]));confirmed+=1
                if operation["kind"]=="GITHUB_PULL_REQUEST":
                    remote=api.find_pull_request(token,str(task["canonical_name"]),head=str(task["branch_name"]),base=str(task["base_branch"]))
                    if remote:
                        self._external_status(str(operation["id"]),"SUCCEEDED",str(remote["id"]));confirmed+=1
                        if not self.repository.query_one("SELECT 1 FROM pull_requests WHERE task_id=?",(task["id"],)):
                            now=utc_now();self.repository.execute("INSERT INTO pull_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),task["id"],int(remote["id"]),int(remote["number"]),task["branch_name"],task["base_branch"],task["result_sha"],"OPEN",None,now,now))
        return {"confirmed":confirmed}

    def reconcile_incomplete_conversations(self) -> dict[str,int]:
        """Requeue conversations whose failed local job never created a provider attempt."""
        changed=requeued=0
        superseded=self.repository.query_all("""SELECT q.id FROM conversation_requests q
            WHERE q.state='PENDING' AND q.error_category='RECONCILED_RETRY'
            AND EXISTS(SELECT 1 FROM conversation_requests newer WHERE newer.issue_id=q.issue_id
                AND newer.kind='INTERPRET' AND newer.state<>'REJECTED' AND newer.created_at>q.created_at)""")
        for row in superseded:
            now=utc_now();self.repository.execute("UPDATE conversation_requests SET state='REJECTED',error_category='SUPERSEDED_BY_LATER_MESSAGE',updated_at=? WHERE id=?",(now,row["id"]))
            self.repository.execute("UPDATE scheduled_jobs SET state='CANCELLED',updated_at=? WHERE source_id=? AND state='PENDING'",(now,row["id"]))
            changed+=1
        reconciled_jobs=self.repository.query_all("""SELECT j.id FROM scheduled_jobs j JOIN conversation_requests q ON q.id=j.source_id
            JOIN provider_executions e ON e.idempotency_key='conversation:'||q.id||':'||CASE WHEN q.kind='INTERPRET' THEN 'interpret' ELSE 'specialist' END||':attempt:'||q.attempt_count
            WHERE j.state='UNKNOWN' AND e.outcome='FAILED' AND e.error_category='RECONCILED_NO_EFFECT'""")
        for row in reconciled_jobs:
            self.repository.execute("UPDATE scheduled_jobs SET state='FAILED',updated_at=? WHERE id=?",(utc_now(),row["id"]));changed+=1
        rows=self.repository.query_all("""SELECT q.id,q.project_id,q.kind,q.attempt_count FROM conversation_requests q
            WHERE q.state='RUNNING' AND EXISTS(SELECT 1 FROM scheduled_jobs j WHERE j.source_id=q.id
                AND j.kind IN ('INTERPRET_MESSAGE','RESPOND_DELEGATION') AND j.state='FAILED')
            AND NOT EXISTS(SELECT 1 FROM provider_executions e WHERE e.idempotency_key=
                'conversation:'||q.id||':'||CASE WHEN q.kind='INTERPRET' THEN 'interpret' ELSE 'specialist' END||':attempt:'||q.attempt_count)""")
        for row in rows:
            kind="INTERPRET_MESSAGE" if row["kind"]=="INTERPRET" else "RESPOND_DELEGATION"
            now=utc_now();self.repository.execute("UPDATE conversation_requests SET state='PENDING',error_category='LOCAL_PREEXECUTION_FAILURE',updated_at=? WHERE id=? AND state='RUNNING'",(now,row["id"]))
            self._schedule(str(row["project_id"]),kind,"conversation_request",str(row["id"]),
                f"conversation-recovery:{row['id']}:{row['attempt_count']}:{uuid.uuid4()}",30)
            changed+=1;requeued+=1
        retryable=self.repository.query_all("""SELECT q.id,q.project_id,q.kind,q.attempt_count FROM conversation_requests q
            WHERE ((q.state='FAILED' AND q.error_category IN ('INVALID_STRUCTURED_RESULT','DERIVED_OPERATION_INVALID')) OR q.state='UNKNOWN')
            AND NOT EXISTS(SELECT 1 FROM conversation_requests newer WHERE newer.issue_id=q.issue_id
                AND newer.kind='INTERPRET' AND newer.state<>'REJECTED' AND newer.created_at>q.created_at)
            AND NOT EXISTS(SELECT 1 FROM scheduled_jobs j WHERE j.source_id=q.id AND j.state IN ('PENDING','RUNNING'))
            AND EXISTS(SELECT 1 FROM provider_executions e WHERE e.idempotency_key=
                'conversation:'||q.id||':'||CASE WHEN q.kind='INTERPRET' THEN 'interpret' ELSE 'specialist' END||':attempt:'||q.attempt_count
                AND (e.outcome='SUCCEEDED' OR (e.outcome='FAILED' AND e.error_category='RECONCILED_NO_EFFECT')))""")
        for row in retryable:
            kind="INTERPRET_MESSAGE" if row["kind"]=="INTERPRET" else "RESPOND_DELEGATION"
            now=utc_now();self.repository.execute("UPDATE conversation_requests SET state='PENDING',error_category='RECONCILED_RETRY',updated_at=? WHERE id=? AND state IN ('FAILED','UNKNOWN')",(now,row["id"]))
            self._schedule(str(row["project_id"]),kind,"conversation_request",str(row["id"]),
                f"conversation-contract-recovery:{row['id']}:{row['attempt_count']}:{uuid.uuid4()}",30)
            changed+=1;requeued+=1
        return {"changed":changed,"requeued":requeued}

    def reconcile_incomplete_tasks(self) -> dict[str, int]:
        """Repair only locally provable task/job terminal-state mismatches."""
        changed=blocked=0
        recoverable=self.repository.query_all("""SELECT DISTINCT t.id FROM tasks t
            JOIN task_runs tr ON tr.task_id=t.id
            JOIN workflow_attempts a ON a.operation_kind='TASK' AND a.operation_id=t.id
            JOIN runtime_result_handoffs h ON h.execution_id=COALESCE(a.provider_execution_id,tr.execution_id)
            WHERE t.status IN ('RUNNING','BLOCKED') AND tr.status IN ('RUNNING','UNKNOWN')
            AND a.status IN ('RUNNING','UNKNOWN') AND h.runtime_outcome='SUCCEEDED'""")
        for candidate in recoverable:
            try:
                result=self.execute_task(str(candidate["id"]))
                if result.get("status")=="SUCCEEDED":
                    now=utc_now();self.repository.execute("""UPDATE scheduled_jobs SET state='COMPLETED',updated_at=?
                        WHERE kind='EXECUTE_TASK' AND source_id=? AND state IN ('RUNNING','FAILED','UNKNOWN')""",
                        (now,candidate["id"]));changed+=1
            except Exception:
                blocked+=1
        rows=self.repository.query_all("SELECT t.id task_id,tr.id run_id,tr.status run_status,w.path,e.outcome,e.id execution_id FROM scheduled_jobs j JOIN tasks t ON t.id=j.source_id JOIN task_runs tr ON tr.task_id=t.id JOIN provider_executions e ON e.id=tr.execution_id JOIN workspaces w ON w.id=tr.workspace_id WHERE j.kind='EXECUTE_TASK' AND j.state='FAILED' AND t.status='RUNNING' AND tr.status='RUNNING' AND e.state='FINISHED'")
        for row in rows:
            now=utc_now();outcome=str(row["outcome"] or "UNKNOWN")
            if outcome=="SUCCEEDED" and not self._git(Path(str(row["path"])),"status","--porcelain=v1","--untracked-files=all").strip():
                self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(now,row["run_id"]));self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?",(now,row["task_id"]));changed+=1
            elif outcome not in {"SUCCEEDED","UNKNOWN"}:
                self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(now,row["run_id"]));self.repository.execute("UPDATE tasks SET status='FAILED',updated_at=? WHERE id=?",(now,row["task_id"]));changed+=1
            else:
                status="UNKNOWN" if outcome=="UNKNOWN" else "BLOCKED";self.repository.execute("UPDATE task_runs SET status=?,updated_at=? WHERE id=?",(status,now,row["run_id"]));self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(now,row["task_id"]));self._barrier(f"estado posterior a ejecución requiere reconciliación {row['execution_id']}");changed+=1;blocked+=1
        return {"changed":changed,"blocked":blocked}

    def retry_plan(self, project_query: str, issue_number: int, actor: str) -> dict[str, Any]:
        project=self._resolve_project(project_query)
        issue=self.repository.query_one("SELECT * FROM issue_workflows WHERE project_id=? AND issue_number=?",(project["id"],issue_number))
        if not issue:raise NotFoundError("issue no encontrada")
        active=self.repository.query_one("SELECT 1 FROM scheduled_jobs WHERE kind='GENERATE_PLAN' AND source_id=? AND state IN ('PENDING','RUNNING')",(issue["id"],))
        if active:return {"changed":False,"issue_number":issue_number,"state":"ALREADY_SCHEDULED"}
        if self.repository.query_one("SELECT 1 FROM workflow_attempts WHERE operation_kind='PLAN' AND operation_id=? AND status='UNKNOWN'",(issue["id"],)):
            raise ConflictError("el plan tiene un intento UNKNOWN pendiente de reconciliación")
        self._schedule(str(project["id"]),"GENERATE_PLAN","issue",str(issue["id"]),f"plan-retry:{issue['id']}:{uuid.uuid4()}",50)
        self._audit_retry(actor,"plan.retry","issue",str(issue["id"]),{"issue_number":issue_number})
        return {"changed":True,"issue_number":issue_number,"state":"PENDING"}

    def retry_task(self, query: str, actor: str) -> dict[str, Any]:
        rows=self.repository.query_all("SELECT t.*,i.project_id,i.issue_number FROM tasks t JOIN issue_workflows i ON i.id=t.issue_id WHERE t.id=? OR t.visible_ref=? COLLATE NOCASE",(query,query))
        exact=[row for row in rows if row["id"]==query]
        if exact:task=exact[0]
        elif not rows:raise NotFoundError("tarea no encontrada")
        elif len(rows)>1:raise ConflictError("nombre de tarea ambiguo; utilice el ID completo")
        else:task=rows[0]
        active=self.repository.query_one("SELECT 1 FROM scheduled_jobs WHERE kind='EXECUTE_TASK' AND source_id=? AND state IN ('PENDING','RUNNING')",(task["id"],))
        if active:return {"changed":False,"task_id":task["id"],"state":"ALREADY_SCHEDULED"}
        if task["status"]!="FAILED":raise ConflictError("solo se puede reintentar una tarea FAILED")
        if not self.repository.query_one("SELECT 1 FROM approvals WHERE plan_revision_id=?",(task["plan_revision_id"],)):
            raise ConflictError("el plan de la tarea no está aprobado")
        if self.repository.query_one("SELECT 1 FROM workflow_attempts WHERE operation_kind='TASK' AND operation_id=? AND status='UNKNOWN'",(task["id"],)):
            raise ConflictError("la tarea tiene un intento UNKNOWN pendiente de reconciliación")
        if self.repository.query_one("SELECT 1 FROM external_operations WHERE source_type='task' AND source_id=? AND status='UNKNOWN'",(task["id"],)):
            raise ConflictError("la tarea tiene efectos externos UNKNOWN pendientes de reconciliación")
        blocked=self.repository.query_one("SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.depends_on_task_id WHERE d.task_id=? AND p.status NOT IN ('COMPLETED','MERGED')",(task["id"],))
        if blocked:raise ConflictError("la tarea sigue bloqueada por una dependencia")
        now=utc_now();self.repository.execute("UPDATE tasks SET status='PENDING',updated_at=? WHERE id=?",(now,task["id"]))
        self._schedule(str(task["project_id"]),"EXECUTE_TASK","task",str(task["id"]),f"task-retry:{task['id']}:{uuid.uuid4()}",20)
        self._audit_retry(actor,"task.retry","task",str(task["id"]),{"issue_number":task["issue_number"]})
        return {"changed":True,"task_id":task["id"],"logical_id":task["logical_id"],"visible_ref":task["visible_ref"],"state":"PENDING"}

    def attempts(self, operation_kind: str | None = None, operation_id: str | None = None) -> list[dict[str, Any]]:
        sql="""SELECT w.*,t.visible_ref,t.canonical_branch,t.canonical_pr_title
            FROM workflow_attempts w LEFT JOIN tasks t ON w.operation_kind='TASK' AND t.id=w.operation_id""";params=[];clauses=[]
        if operation_kind:clauses.append("w.operation_kind=?");params.append(operation_kind.upper())
        if operation_id:clauses.append("w.operation_id=?");params.append(operation_id)
        if clauses:sql += " WHERE " + " AND ".join(clauses)
        return self.repository.query_all(sql+" ORDER BY w.created_at,w.attempt_number",params)

    def _materialize_tasks(self, plan: Mapping[str, Any], approval: Mapping[str, Any]) -> bool:
        if self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE' LIMIT 1"):
            raise ConflictError("la materialización está bloqueada por reconciliación pendiente")
        issue = self._issue(str(plan["issue_id"])); project_id = str(issue["project_id"])
        planning=MultiAgentPlanService(self.repository); validated=planning.validate(project_id,json.loads(str(plan["plan_json"])))
        snapshot={item["identifier"]:item for item in json.loads(str(plan["catalog_json"]))["agents"]}
        created_or_reactivated={op.identifier for op in validated.operations if op.operation in {"create","reactivate"}}
        for task in validated.tasks:
            if task.agent in created_or_reactivated:continue
            expected=snapshot.get(task.agent); current=planning.agents.get_by_identifier(project_id,task.agent)
            if expected is None or int(expected["revision"])!=current.current_revision or expected["status"]!=current.status.value:
                raise ConflictError("las precondiciones del agente asignado quedaron obsoletas")
        cycle=self.repository.query_one("""SELECT c.id,c.sequence FROM plan_revision_cycles pc
            JOIN plan_cycles c ON c.id=pc.plan_id WHERE pc.plan_revision_id=?""",(plan["id"],))
        if not cycle:raise ConflictError("la revisión no pertenece a un plan visible")
        ids={t.logical_id:str(uuid.uuid5(uuid.UUID(str(plan["id"])),t.logical_id)) for t in validated.tasks}; now=utc_now()
        provenance={"source":"approved_plan","issue_id":plan["issue_id"],"plan_revision_id":plan["id"],
                    "plan_revision":plan["revision"],"plan_hash":plan["canonical_hash"],
                    "approval_id":approval["id"],"approver_github_id":approval["approver_github_id"]}
        service=AgentService(self.repository)
        with self.repository.transaction():
            current=self.repository.query_one("SELECT status FROM plan_materializations WHERE plan_revision_id=?",(plan["id"],))
            if current and current["status"]=="SUCCEEDED":return False
            for ordinal, operation in enumerate(validated.operations):
                payload=operation.payload
                if operation.operation=="create":
                    result=service.create_specialist(project_id,operation.identifier,name=payload["name"],role=payload["role"],responsibilities=payload["responsibilities"],exclusions=payload["exclusions"],origin_kind="APPROVED_PLAN",provenance=provenance)
                else:
                    agent=service.get_by_identifier(project_id,operation.identifier)
                    if agent.current_revision!=operation.expected_revision:raise ConflictError("precondición de revisión obsoleta")
                    if operation.operation=="update":
                        service.update_definition(agent.id,expected_revision=int(operation.expected_revision),name=payload["name"],role=payload["role"],responsibilities=payload["responsibilities"],exclusions=payload["exclusions"],provenance=provenance);result=service.get(agent.id)
                    elif operation.operation=="archive":result=service.archive(agent.id,provenance=provenance)
                    else:result=service.reactivate(agent.id,provenance=provenance)
                self.repository.execute("UPDATE plan_agent_operations SET status='APPLIED',result_agent_id=?,result_revision=? WHERE plan_revision_id=? AND ordinal=?",
                                        (result.id,result.current_revision,plan["id"],ordinal))
            first_number=0
            if validated.tasks:
                self.repository.execute("INSERT OR IGNORE INTO issue_task_counters VALUES(?,0,?)",(plan["issue_id"],now))
                counter=self.repository.query_one("SELECT last_number FROM issue_task_counters WHERE issue_id=?",(plan["issue_id"],))
                first_number=int(counter["last_number"])+1
                self.repository.execute("UPDATE issue_task_counters SET last_number=last_number+?,updated_at=? WHERE issue_id=?",(len(validated.tasks),now,plan["issue_id"]))
            for offset,task in enumerate(validated.tasks):
                agent=service.get_by_identifier(project_id,task.agent)
                if agent.status.value!="ACTIVE":raise ConflictError("el agente asignado no está ACTIVE")
                number=first_number+offset;visible=task_reference(int(issue["issue_number"]),number)
                branch=canonical_branch(int(issue["issue_number"]),int(cycle["sequence"]),number)
                pr_title=canonical_pr_title(int(issue["issue_number"]),number,task.title)
                self.repository.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ids[task.logical_id],plan["id"],plan["issue_id"],task.logical_id,number,visible,task.title,branch,pr_title,
                     agent.id,agent.current_revision,task.description,json.dumps(task.acceptance,ensure_ascii=False),"PENDING",now,now))
            for task in validated.tasks:
                for dependency in task.dependencies: self.repository.execute("INSERT OR IGNORE INTO task_dependencies VALUES(?,?)", (ids[task.logical_id],ids[dependency]))
            self.repository.execute("UPDATE plan_materializations SET status='SUCCEEDED',operation_count=?,task_count=?,error=NULL,updated_at=? WHERE plan_revision_id=?",
                                    (len(validated.operations),len(validated.tasks),now,plan["id"]))
        return True

    def _poll_pull_requests(self, project, token, api, authorized) -> int:
        merged=0
        for row in self.repository.query_all("SELECT pr.*,t.plan_revision_id FROM pull_requests pr JOIN tasks t ON t.id=pr.task_id JOIN plan_revisions p ON p.id=t.plan_revision_id JOIN issue_workflows i ON i.id=p.issue_id WHERE i.project_id=? AND pr.status<>'MERGED'", (project["id"],)):
            remote=api.pull_request(token,project["canonical_name"],int(row["number"]))
            if bool(remote.get("merged")) and not self.repository.query_one("SELECT 1 FROM verified_merges WHERE pull_request_id=?", (row["id"],)):
                sha=str(remote.get("merge_commit_sha") or ""); self.repository.execute("INSERT INTO verified_merges VALUES(?,?,?,?,?)", (str(uuid.uuid4()),row["id"],sha,"HUMAN",utc_now())); self.repository.execute("UPDATE pull_requests SET status='MERGED',merge_commit_sha=?,updated_at=? WHERE id=?", (sha,utc_now(),row["id"])); merged+=1
            incoming=list(api.reviews(token,project["canonical_name"],int(row["number"])))+list(api.comments(token,project["canonical_name"],int(row["number"])))
            for review in incoming:
                rid=str(review["id"]); author=int(review["user"]["id"]); created=str(review.get("submitted_at") or review.get("created_at") or utc_now())
                kind="PR_REVIEW_COMMENT" if review.get("pull_request_review_id") else "PR_REVIEW" if "state" in review else "PR_COMMENT"
                if author not in authorized: self._discard(project["id"],kind,rid,author,created,"UNAUTHORIZED_AUTHOR"); continue
                if self.repository.query_one("SELECT 1 FROM review_events WHERE remote_kind=? AND remote_id=?", (kind,rid)): continue
                body=str(review.get("body") or ""); review_id=str(uuid.uuid4());self.repository.execute("INSERT INTO review_events VALUES(?,?,?,?,?,?,?,?)", (review_id,row["id"],kind,rid,author,body,review.get("state"),created))
                cycle=self.repository.query_one("SELECT state FROM plan_cycles WHERE id=(SELECT plan_id FROM plan_revision_cycles WHERE plan_revision_id=?)",(row["plan_revision_id"],))
                if body.strip() and (not cycle or cycle["state"] not in {"CANCELLING","CANCELLED"}):
                    self._schedule(project["id"],"APPLY_CORRECTION","review",review_id,f"correction:{review_id}",15)
        return merged

    def _validate_plan(self, value: Any) -> tuple[PlanTask,...]:
        if not isinstance(value,dict) or not isinstance(value.get("tasks"),list) or not value["tasks"]: raise ValidationError("plan estructurado inválido")
        result=[]; names=set()
        for raw in value["tasks"]:
            if not isinstance(raw,dict) or set(raw)!={"id","title","description","agent","dependencies","acceptance"}: raise ValidationError("tarea de plan inválida")
            if not isinstance(raw["dependencies"],list) or not isinstance(raw["acceptance"],list): raise ValidationError("identificador o campos de tarea inválidos")
            # Provider output is probabilistic.  Canonicalize case at the trust
            # boundary, then reject collisions instead of making prompt casing
            # part of the durable workflow contract.
            logical=str(raw["id"]).casefold(); deps=tuple(str(x).casefold() for x in raw["dependencies"]); acceptance=tuple(str(x) for x in raw["acceptance"])
            if not LOGICAL_ID.fullmatch(logical) or logical in names: raise ValidationError("identificador o campos de tarea inválidos")
            names.add(logical); result.append(PlanTask(logical,str(raw["title"]),str(raw["description"]),str(raw["agent"]),deps,acceptance))
        if any(d not in names for t in result for d in t.dependencies): raise ValidationError("dependencia inexistente")
        visiting=set(); done=set(); by={t.logical_id:t for t in result}
        def visit(name):
            if name in visiting: raise ValidationError("el DAG contiene un ciclo")
            if name in done:return
            visiting.add(name)
            for dep in by[name].dependencies:visit(dep)
            visiting.remove(name);done.add(name)
        for name in names:visit(name)
        return tuple(result)

    def _project(self, project_id):
        row=self.repository.query_one("SELECT p.*,r.canonical_name FROM projects p JOIN github_repositories r ON r.id=p.repository_id WHERE p.id=?",(project_id,))
        if not row:raise NotFoundError("proyecto no encontrado")
        return row
    def _resolve_project(self, query):
        rows=self.repository.query_all("SELECT p.*,r.canonical_name FROM projects p JOIN github_repositories r ON r.id=p.repository_id WHERE p.id=? OR p.name=? COLLATE NOCASE OR r.canonical_name=? COLLATE NOCASE",(query,query,query))
        exact=[row for row in rows if row["id"]==query or str(row["canonical_name"]).casefold()==query.casefold()]
        if len(exact)==1:return exact[0]
        if not rows:raise NotFoundError("proyecto no encontrado")
        if len(rows)>1:raise ConflictError("proyecto ambiguo")
        return rows[0]
    def _issue(self, issue_id):
        row=self.repository.query_one("SELECT * FROM issue_workflows WHERE id=?",(issue_id,))
        if not row:raise NotFoundError("issue no encontrado")
        return row
    def _message(self, issue,kind,remote,author,body,created):
        if self.repository.query_one("SELECT 1 FROM authorized_messages WHERE remote_kind=? AND remote_id=?",(kind,remote)):return 0
        self.repository.execute("INSERT INTO authorized_messages VALUES(?,?,?,?,?,?,?)",(str(uuid.uuid4()),issue,kind,remote,author,body,created));return 1
    def _classify_message(self,remote,classification,generation):
        message=self.repository.query_one("SELECT id FROM authorized_messages WHERE remote_id=?",(remote,))
        if message:self.repository.execute("INSERT OR IGNORE INTO conversation_message_classifications VALUES(?,?,?,?)",(message["id"],generation,classification,utc_now()))
    def _ingest_conversation_message(self,issue,project,kind,remote,author,body,created,updated):
        self._message(issue,kind,remote,author,body,created)
        return self._ensure_conversation_request(issue,project,kind,remote,body,created,updated)
    def _ensure_conversation_request(self,issue,project,kind,remote,body,created,updated):
        message=self.repository.query_one("SELECT * FROM authorized_messages WHERE remote_kind=? AND remote_id=?",(kind,remote))
        if not message:return None
        digest=hashlib.sha256(body.encode()).hexdigest();revision=self.repository.query_one("SELECT * FROM external_message_revisions WHERE message_id=? AND body_digest=?",(message["id"],digest))
        if not revision:
            number=int(self.repository.query_one("SELECT coalesce(max(revision),0)+1 n FROM external_message_revisions WHERE message_id=?",(message["id"],))["n"]);rid=str(uuid.uuid4())
            try:self.repository.execute("INSERT INTO external_message_revisions VALUES(?,?,?,?,?,?,?)",(rid,message["id"],number,body,digest,updated,utc_now()))
            except ConflictError:
                revision=self.repository.query_one("SELECT * FROM external_message_revisions WHERE message_id=? AND body_digest=?",(message["id"],digest))
                if not revision:raise
            else:revision=self.repository.query_one("SELECT * FROM external_message_revisions WHERE id=?",(rid,))
        existing=self.repository.query_one("SELECT * FROM conversation_requests WHERE message_id=? AND kind='INTERPRET' ORDER BY created_at LIMIT 1",(message["id"],))
        if existing:
            if existing["state"] in {"PENDING","WAITING_RETRY"} and existing["message_revision_id"]!=revision["id"]:
                self.repository.execute("UPDATE conversation_requests SET message_revision_id=?,updated_at=? WHERE id=?",(revision["id"],utc_now(),existing["id"]))
            return None
        request_id=str(uuid.uuid4());now=utc_now()
        try:self.repository.execute("""INSERT INTO conversation_requests
            (id,project_id,issue_id,message_id,message_revision_id,target_agent_id,parent_request_id,kind,state,
             attempt_count,next_retry_at,error_category,created_at,updated_at)
            VALUES(?,?,?,?,?,NULL,NULL,'INTERPRET','PENDING',0,NULL,NULL,?,?)""",(request_id,project,issue,message["id"],revision["id"],now,now))
        except ConflictError:
            existing=self.repository.query_one("SELECT id FROM conversation_requests WHERE message_id=? AND kind='INTERPRET'",(message["id"],));return str(existing["id"]) if existing else None
        return request_id
    def _conversation_request(self,request_id):
        row=self.repository.query_one("""SELECT q.*,m.author_github_id,m.remote_kind,m.remote_id,m.created_at message_created_at,
            mr.body,mr.revision message_revision,i.issue_number FROM conversation_requests q
            JOIN authorized_messages m ON m.id=q.message_id JOIN external_message_revisions mr ON mr.id=q.message_revision_id
            JOIN issue_workflows i ON i.id=q.issue_id WHERE q.id=?""",(request_id,))
        if not row:raise NotFoundError("solicitud conversacional no encontrada")
        return row
    def _conversation_operational_context(self,issue_id):
        return {"plans":self.repository.query_all("SELECT p.id,p.revision,p.canonical_hash,CASE WHEN a.id IS NULL THEN 'PENDING_APPROVAL' ELSE 'APPROVED' END status FROM plan_revisions p LEFT JOIN approvals a ON a.plan_revision_id=p.id WHERE p.issue_id=? ORDER BY p.revision",(issue_id,)),
            "tasks":self.repository.query_all("SELECT t.id,t.logical_id,t.visible_number,t.visible_ref,t.canonical_branch,a.identifier agent,t.status FROM tasks t JOIN agents a ON a.id=t.agent_id WHERE t.issue_id=? ORDER BY t.visible_number",(issue_id,)),
            "pull_requests":self.repository.query_all("SELECT pr.number,pr.status,t.visible_ref,t.canonical_pr_title FROM pull_requests pr JOIN tasks t ON t.id=pr.task_id WHERE t.issue_id=? ORDER BY t.visible_number",(issue_id,)),
            "authorized_context_messages":self.repository.query_all("""SELECT m.remote_kind,m.created_at,m.body,c.classification
                FROM authorized_messages m JOIN conversation_message_classifications c ON c.message_id=m.id
                WHERE m.issue_id=? AND c.classification IN ('INITIAL_CONTEXT','INACTIVE_CONTEXT')
                ORDER BY m.created_at DESC,m.id DESC LIMIT 20""",(issue_id,))[::-1],
            "recent_conversation":self.repository.query_all("""SELECT q.id request_id,a.identifier agent,r.response_kind,r.body,r.created_at
                FROM conversation_responses r JOIN conversation_requests q ON q.id=r.request_id
                JOIN agents a ON a.id=r.agent_id WHERE q.issue_id=?
                ORDER BY r.created_at DESC,r.id DESC LIMIT 20""",(issue_id,))[::-1]}
    def _provider_json(self,execution):
        raw=json.loads(str(execution.get("result_json") or "{}"));value=raw.get("text",raw)
        if isinstance(value,str):
            text=value.strip()
            if text.startswith("```json") and text.endswith("```"):text=text[7:-3].strip()
            elif text.startswith("```") and text.endswith("```"):text=text[3:-3].strip()
            value=json.loads(text)
        return value
    def _store_response(self,request_id,agent_id,kind,body,execution_id,created):
        agent=AgentService(self.repository).get(agent_id);signed,digest,_=safe_response(agent.identifier,body);response_id=str(uuid.uuid4())
        self.repository.execute("INSERT INTO conversation_responses VALUES(?,?,?,?,?,?,?,?)",(response_id,request_id,agent_id,kind,signed,digest,execution_id,created))
        self.repository.execute("UPDATE conversation_requests SET state='PUBLICATION_PENDING',updated_at=? WHERE id=?",(created,request_id))
        project=self.repository.query_one("SELECT project_id FROM conversation_requests WHERE id=?",(request_id,));self._schedule(project["project_id"],"PUBLISH_CONVERSATION","conversation_request",request_id,f"publish-conversation:{request_id}",30)
    def _finish_conversation_publication(self,publication,response,pid,operation,cid,status,request_id):
        now=utc_now()
        if publication:self.repository.execute("UPDATE conversation_publications SET github_comment_id=?,status=?,updated_at=? WHERE id=?",(cid,status,now,pid))
        else:self.repository.execute("INSERT INTO conversation_publications VALUES(?,?,?,?,?,1,?,?)",(pid,response["id"],operation,cid,status,now,now))
        if status=="SUCCEEDED":
            self.repository.execute("UPDATE conversation_requests SET state='COMPLETED',updated_at=? WHERE id=?",(now,request_id))
            parent=self.repository.query_one("SELECT parent_request_id FROM conversation_requests WHERE id=?",(request_id,))
            if parent and parent["parent_request_id"]:self.repository.execute("UPDATE conversation_requests SET state='COMPLETED',updated_at=? WHERE id=?",(now,parent["parent_request_id"]))
    def _is_own_publication(self,remote_id,body=""):
        if self.repository.query_one("SELECT 1 FROM conversation_publications WHERE github_comment_id=?",(int(remote_id),)) or self.repository.query_one("SELECT 1 FROM workflow_publications WHERE github_comment_id=?",(int(remote_id),)) or self.repository.query_one("SELECT 1 FROM external_operations WHERE kind='GITHUB_COMMENT' AND remote_reference=? AND source_type='issue-label'",(str(remote_id),)):return True
        conversation=re.search(r"<!-- vibecoder:conversation:([0-9a-f-]{36}) -->",body)
        if conversation and self.repository.query_one("SELECT 1 FROM conversation_publications WHERE id=? AND status IN ('INTENDED','UNKNOWN','SUCCEEDED')",(conversation.group(1),)):return True
        incident=re.search(r"<!-- vibecoder:incident-notification:([0-9a-f-]{36}) -->",body)
        if incident and self.repository.query_one("SELECT 1 FROM notification_outbox WHERE id=?",(incident.group(1),)):return True
        plan=re.search(r"<!-- vibecoder:plan:([0-9a-f-]{36}) -->",body)
        return bool(plan and self.repository.query_one("SELECT 1 FROM workflow_publications WHERE plan_revision_id=?",(plan.group(1),)))
    @staticmethod
    def _has_reserved_publication_marker(body):
        return bool(re.search(r"<!--\s*vibecoder:(?:plan|conversation|notice|incident-notification):",body,re.IGNORECASE))
    def _reject_conversation_message(self,remote_id,reason):
        now=utc_now()
        self.repository.execute("""UPDATE conversation_requests SET state='REJECTED',error_category=?,updated_at=?
            WHERE message_id IN (SELECT id FROM authorized_messages WHERE remote_kind='ISSUE_COMMENT' AND remote_id=?)
            AND state IN ('PENDING','WAITING_RETRY')""",(reason,now,str(remote_id)))
        self.repository.execute("""UPDATE scheduled_jobs SET state='CANCELLED',updated_at=?
            WHERE source_type='conversation_request' AND source_id IN (
                SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id
                WHERE m.remote_kind='ISSUE_COMMENT' AND m.remote_id=?) AND state='PENDING'""",(now,str(remote_id)))
    def _persist_plan_value(self,request,value):
        planning=MultiAgentPlanService(self.repository);catalog,digest=planning.catalog(str(request["project_id"]));validated=planning.validate(str(request["project_id"]),value);encoded=canonical_json(validated.canonical);plan_hash=hashlib.sha256(encoded.encode()).hexdigest()
        existing=self.repository.query_one("SELECT * FROM plan_revisions WHERE issue_id=? AND canonical_hash=?",(request["issue_id"],plan_hash))
        if existing:return existing
        revision=int(self.repository.query_one("SELECT coalesce(max(revision),0)+1 n FROM plan_revisions WHERE issue_id=?",(request["issue_id"],))["n"]);pid=str(uuid.uuid4());now=utc_now()
        self.repository.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)",(pid,request["issue_id"],revision,"PROPOSED",plan_hash,encoded,2,digest,canonical_json(catalog),now))
        cycle=self._current_plan(str(request["issue_id"]))
        if not cycle:
            sequence=int(self.repository.query_one("SELECT coalesce(max(sequence),0)+1 n FROM plan_cycles WHERE issue_id=?",(request["issue_id"],))["n"]);cycle_id=str(uuid.uuid4())
            self.repository.execute("INSERT INTO plan_cycles VALUES(?,?,?,'PROPOSED',?,?,?)",(cycle_id,request["issue_id"],sequence,request["id"],now,now));cycle={"id":cycle_id,"state":"PROPOSED"}
        if cycle["state"]!="PROPOSED":raise ConflictError("ya existe un plan operativo; debe finalizar o cancelarse antes de crear otro")
        cycle_revision=int(self.repository.query_one("SELECT coalesce(max(cycle_revision),0)+1 n FROM plan_revision_cycles WHERE plan_id=?",(cycle["id"],))["n"])
        self.repository.execute("INSERT INTO plan_revision_cycles VALUES(?,?,?,'ELIGIBLE')",(pid,cycle["id"],cycle_revision))
        for ordinal,operation in enumerate(validated.operations):self.repository.execute("INSERT INTO plan_agent_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),pid,ordinal,operation.operation,operation.identifier,operation.expected_revision,canonical_json(operation.payload),operation.justification,"PROPOSED",None,None))
        self._schedule(str(request["project_id"]),"PUBLISH_PLAN","plan",pid,f"publish-plan:{pid}",45);return self.repository.query_one("SELECT * FROM plan_revisions WHERE id=?",(pid,)) or {}
    def _discard(self, project,kind,remote,author,created,reason):
        if self.repository.query_one("SELECT 1 FROM discarded_events WHERE remote_kind=? AND remote_id=?",(kind,remote)):return 0
        self.repository.execute("INSERT INTO discarded_events VALUES(?,?,?,?,?,?,?)",(str(uuid.uuid4()),project,kind,remote,author,created,reason));return 1
    def _ensure_agent(self, project_id,name,role):
        # M07.1 makes SQLite's permanent agent record authoritative.  Agent
        # creation from generated plan text belongs to M07.4 and is therefore
        # deliberately not performed here.
        return AgentService(self.repository).get_by_identifier(project_id,name).id
    def _schedule(self,project,kind,source_type,source_id,key,priority):
        now=utc_now();self.repository.execute("INSERT OR IGNORE INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',?,?,0,?,?,?)",(str(uuid.uuid4()),project,kind,source_type,source_id,priority,now,key,now,now))
    def _begin_attempt(self,kind,operation_id,requested_by,base_sha=None,base_source=None):
        now=utc_now()
        with self.repository.transaction():
            unresolved=self.repository.query_one("SELECT id,status FROM workflow_attempts WHERE operation_kind=? AND operation_id=? AND status IN ('RUNNING','UNKNOWN')",(kind,operation_id))
            if unresolved:raise ConflictError(f"existe un intento {unresolved['status']} pendiente de reconciliación")
            number=int(self.repository.query_one("SELECT coalesce(max(attempt_number),0)+1 n FROM workflow_attempts WHERE operation_kind=? AND operation_id=?",(kind,operation_id))["n"])
            aid=str(uuid.uuid4());self.repository.execute("INSERT INTO workflow_attempts(id,operation_kind,operation_id,attempt_number,provider_execution_id,status,failure_class,error_category,base_sha,base_source,next_retry_at,requested_by,created_at,updated_at) VALUES(?,?,?,?,NULL,'RUNNING',NULL,NULL,?,?,NULL,?,?,?)",(aid,kind,operation_id,number,base_sha,base_source,requested_by,now,now))
        return self.repository.query_one("SELECT * FROM workflow_attempts WHERE id=?",(aid,)) or {}
    def _finish_attempt(self,attempt,status,failure_class,error_category,next_retry_at=None):
        self.repository.execute("UPDATE workflow_attempts SET status=?,failure_class=?,error_category=?,next_retry_at=?,updated_at=? WHERE id=?",(status,failure_class,error_category,next_retry_at,utc_now(),attempt["id"]))
    @staticmethod
    def _quota_retry_at(attempt_number):
        # 15m, 30m, 1h, 2h, 4h, then 6h.  Deterministic jitter derives
        # from the immutable attempt number so restarts do not move the date.
        seconds=min(21600,900*(2**max(0,min(attempt_number-1,5))))+(attempt_number*37%181)
        return (datetime.now(timezone.utc)+timedelta(seconds=seconds)).isoformat()
    def _audit_retry(self,actor,action,resource_type,resource_id,details):
        self.repository.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),actor,action,resource_type,resource_id,"SUCCEEDED",json.dumps(details,sort_keys=True),utc_now()))
    def _ensure_git_object(self,path,branch,sha,token):
        present=subprocess.run(("git","-C",str(path),"cat-file","-e",f"{sha}^{{commit}}"),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_TERMINAL_PROMPT":"0"})
        if present.returncode==0:return
        import tempfile
        with tempfile.TemporaryDirectory(prefix="askpass-") as directory:
            helper=Path(directory)/"askpass";helper.write_text("#!/bin/sh\ncase \"$1\" in *Username*) printf '%s\\n' x-access-token;; *) printf '%s\\n' \"$VIBECODER_GIT_TOKEN\";; esac\n");helper.chmod(0o700)
            env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_TERMINAL_PROMPT":"0","GIT_ASKPASS":str(helper),"VIBECODER_GIT_TOKEN":token}
            managed="vibecoder-base-"+re.sub(r"[^A-Za-z0-9._-]","-",branch)
            result=subprocess.run(("git","-C",str(path),"-c","credential.helper=","-c","core.hooksPath=/dev/null","fetch","--no-tags","--force","origin",f"refs/heads/{branch}:refs/heads/{managed}"),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=120,check=False,shell=False,env=env)
            if result.returncode:raise OperationError("no se pudo obtener la referencia Git remota actual")
        verified=subprocess.run(("git","-C",str(path),"cat-file","-e",f"{sha}^{{commit}}"),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null"})
        if verified.returncode:raise OperationError("GitHub y Git no confirmaron el mismo SHA base")
    def _external(self,kind,source_type,source_id,key,payload):
        payload_hash=hashlib.sha256(payload.encode()).hexdigest()
        row=self.repository.query_one("SELECT id,payload_hash FROM external_operations WHERE idempotency_key=?",(key,))
        if row:
            if row["payload_hash"]!=payload_hash:raise ConflictError("la identidad externa ya tiene un payload consolidado distinto")
            return str(row["id"])
        oid=str(uuid.uuid4());now=utc_now();self.repository.execute("INSERT INTO external_operations VALUES(?,?,?,?,?,?,'INTENDED',NULL,'{}',?,?)",(oid,kind,source_type,source_id,key,payload_hash,now,now));return oid
    def _external_status(self,oid,status,remote=None):self.repository.execute("UPDATE external_operations SET status=?,remote_reference=?,updated_at=? WHERE id=?",(status,remote,utc_now(),oid))
    def _barrier(self,reason):self.repository.execute("INSERT INTO recovery_barriers VALUES(?,?, 'ACTIVE',?,NULL,NULL)",(str(uuid.uuid4()),reason,utc_now()))
    def _render_plan(self,plan):
        return render_plan(data=json.loads(str(plan["plan_json"])),revision=int(plan["revision"]),
            digest=str(plan["canonical_hash"]),plan_id=str(plan["id"]),marker_prefix=MARKER)
    def _git(self,path,*args):
        result=subprocess.run(("git",*args),cwd=path,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120,check=False,shell=False,env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_TERMINAL_PROMPT":"0"})
        if result.returncode:raise OperationError("operación Git local fallida")
        return result.stdout
    def _push(self,path,branch,token):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="askpass-") as directory:
            helper=Path(directory)/"askpass";helper.write_text("#!/bin/sh\ncase \"$1\" in *Username*) printf '%s\\n' x-access-token;; *) printf '%s\\n' \"$VIBECODER_GIT_TOKEN\";; esac\n");helper.chmod(0o700)
            env={"PATH":"/usr/bin:/bin","LANG":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_TERMINAL_PROMPT":"0","GIT_ASKPASS":str(helper),"VIBECODER_GIT_TOKEN":token}
            result=subprocess.run(("git","-c","credential.helper=","-c","core.hooksPath=/dev/null","push","--porcelain","--no-verify","origin",f"{branch}:refs/heads/{branch}"),cwd=path,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120,check=False,shell=False,env=env)
            if result.returncode:raise OperationError("push Git fallido")

