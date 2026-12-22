from __future__ import annotations
import json
import tempfile
import unittest
import subprocess
import threading
import time
import uuid
import httpx
from datetime import datetime, timedelta
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.domain import AgentOriginKind
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.scheduler_v1 import PersistentScheduler
from vibecoder.sqlite import SQLiteRepository
from vibecoder.workflows_v1 import HttpGitHubWorkflowAPI, WorkflowService
from vibecoder.github_identity import GitHubFailureCategory, GitHubVerificationError
from vibecoder.errors import (ConflictError, RetryDeferred, ValidationError,
                              WorkerUnavailableError)
from vibecoder.execution_handoffs import ExecutionHandoffStore, build_handoff
from vibecoder.hybrid_sessions import AgentBusyError


class Identity:
    def credential_for_internal_use(self): return "secret-test-token", {"github_user_id":7,"login":"owner"}


class GitHubWorkflowDiagnosticsTests(unittest.TestCase):
    def test_http_failure_identifies_safe_method_and_endpoint_without_token(self):
        api=HttpGitHubWorkflowAPI(transport=httpx.MockTransport(lambda request:httpx.Response(
            404,json={"message":"not found"},headers={"X-Accepted-GitHub-Permissions":"pull_requests=read; contents=read"})))
        with self.assertRaises(GitHubVerificationError) as caught:
            api.pull_request("secret-test-token","owner/demo",8)
        error=caught.exception
        self.assertEqual(error.category,GitHubFailureCategory.NOT_FOUND)
        self.assertEqual(error.details["method"],"GET")
        self.assertEqual(error.details["endpoint"],"/repos/owner/demo/pulls/8")
        self.assertNotIn("secret-test-token",str(error.details))

class API:
    def __init__(self): self.posted=[];self.pull_requests=[];self.polled_pull_requests=[];self.updated_pull_requests=[];self.current_sha=None;self.branches={};self.labels={"vibecoder:active"};self.events_data=[{"id":1,"event":"labeled","label":{"name":"vibecoder:active"},"actor":{"id":7},"created_at":"2026-01-01T00:00:00+00:00"}]
    def issues(self, token, repository):
        return [{"id":101,"number":1,"user":{"id":7},"body":"Build it","labels":[{"name":x} for x in sorted(self.labels)],"created_at":"2026-01-01T00:00:00+00:00"},
                {"id":102,"number":2,"user":{"id":99},"body":"SECRET UNTRUSTED","created_at":"2026-01-01T00:00:00+00:00"}]
    def comments(self, token, repository, number): return []
    def issue_events(self,*args): return list(self.events_data) if int(args[-1])==1 else []
    def ensure_label(self,t,r,n,c,d): return {"id":n,"name":n,"color":c,"description":d}
    def add_label(self,t,r,i,n): self.labels.add(n)
    def remove_label(self,t,r,i,n): self.labels.discard(n)
    def post_comment(self, token, repository, issue_number, body): self.posted.append(body); return {"id":501}
    def create_pull_request(self,*a,**kw):
        value={"id":900,"number":3,**kw};self.pull_requests.append(value);return value
    def update_pull_request(self,*a,**kw): self.updated_pull_requests.append({"number":a[-1],**kw});return {"id":900,"number":a[-1],**kw}
    def find_pull_request(self,*a,**kw): return None
    def pull_request(self,*a,**kw): self.polled_pull_requests.append(int(a[-1]));return {"merged":False}
    def reviews(self,*a,**kw): return []
    def branch_sha(self,*a,**kw):
        branch=str(a[-1]);return self.branches.get(branch,self.current_sha if branch=="main" else None)

class Workers:
    def __init__(self, repo): self.repo=repo;self.commit_changes=False;self.last_instructions=None
    def list(self): return [{"id":"worker","name":"fake-1","status":"READY","active_executions":0,"concurrency_limit":1}]
    def create_session(self,project_id,agent_id,purpose,context_hash,worker_query,workspace_id=None):
        now="2026-01-01T00:00:00+00:00";sid="session-"+purpose.lower()
        self.repo.execute("INSERT OR IGNORE INTO plugins VALUES('fake','1.0','test','{}',?)",(now,))
        self.repo.execute("INSERT OR IGNORE INTO workers VALUES('worker','fake-1','fake','1.0','READY','{}','/tmp/fake-worker',1,0,NULL,NULL,?,?)",(now,now))
        self.repo.execute("INSERT OR IGNORE INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sid,project_id,agent_id,"worker",workspace_id,purpose,context_hash,"opaque","ACTIVE","{}",now,now));return {"id":sid}
    def execute(self,session_id,key,instructions,**kwargs):
        session=self.repo.query_one("SELECT workspace_id FROM provider_sessions WHERE id=?",(session_id,))
        if session and session["workspace_id"]:
            workspace=self.repo.query_one("SELECT path FROM workspaces WHERE id=?",(session["workspace_id"],))
            path=Path(workspace["path"]);(path/"generated.txt").write_text("corrected\n" if key.startswith("correction:") else "generated\n")
            if self.commit_changes:
                subprocess.run(("git","-C",str(path),"add","generated.txt"),check=True)
                subprocess.run(("git","-C",str(path),"-c","user.name=agent","-c","user.email=agent@example.invalid","commit","-m","provider commit"),check=True,stdout=subprocess.DEVNULL)
        plan={"version":2,"objective":"Implement feature","description":"Approved development work","architecture_decisions":[],"agent_operations":[],"tasks":[{"id":"implement","title":"Implement","description":"Implement feature","agent":"implementer","dependencies":[],"acceptance":["tests pass"]}]}
        execution="execution-"+key.replace(":","-");now="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT OR IGNORE INTO provider_executions VALUES(?,?, 'worker',?,'FINISHED','SUCCEEDED',NULL,NULL,?,'{}',?,?)",(execution,session_id,key,json.dumps({"text":json.dumps(plan)}),now,now))
        return {"id":execution,"session_id":session_id,"outcome":"SUCCEEDED","result_json":json.dumps({"text":json.dumps(plan)})}
    def execute_agent(self,*,agent_id,project_id,purpose,idempotency_key,instructions,workspace_id=None,**kwargs):
        self.last_instructions=instructions
        session=self.create_session(project_id,agent_id,purpose,"hybrid", "worker",workspace_id)
        return self.execute(session["id"],idempotency_key,instructions,**kwargs)

class UnavailableWorkers(Workers):
    def execute_agent(self, **kwargs):
        raise WorkerUnavailableError("ningún worker disponible para asignación")

class CapacityAwareWorkers(Workers):
    """Small scheduler fixture implementing the persistent reservation port."""
    def __init__(self, repo):
        super().__init__(repo);self.capacity=False
    def reserve_task_capacity(self, job_id, task_id):
        existing=self.repo.query_one("SELECT * FROM worker_capacity_reservations WHERE job_id=? AND status='RESERVED'",(job_id,))
        if existing:return existing
        task=self.repo.query_one("""SELECT t.agent_id,i.project_id FROM tasks t
            JOIN issue_workflows i ON i.id=t.issue_id WHERE t.id=? AND t.status='PENDING'""",(task_id,))
        if not task:return {"waiting_category":"NOT_ELIGIBLE","reason":"la tarea ya no está pendiente"}
        if not self.capacity:
            return {"waiting_category":"WORKER_CAPACITY","reason":"no existe worker compatible y reservable"}
        now="2026-01-01T00:00:00+00:00";rid=str(uuid.uuid4())
        self.repo.execute("INSERT OR IGNORE INTO plugins VALUES('fake','1.0','test','{}',?)",(now,))
        self.repo.execute("INSERT OR IGNORE INTO workers VALUES('worker','fake-1','fake','1.0','READY','{}','/tmp/fake-worker',1,0,NULL,NULL,?,?)",(now,now))
        self.repo.execute("INSERT INTO worker_capacity_reservations VALUES(?,?,?,?,?,?,'RESERVED',?,?,?,NULL,NULL,NULL)",
            (rid,job_id,task_id,task["project_id"],task["agent_id"],"worker",str(uuid.uuid4()),now,now))
        return self.repo.query_one("SELECT * FROM worker_capacity_reservations WHERE id=?",(rid,))
    def release_capacity_reservation(self,reservation_id,reason):
        self.repo.execute("UPDATE worker_capacity_reservations SET status='RELEASED',released_at=?,release_reason=?,updated_at=? WHERE id=? AND status='RESERVED'",
            ("2026-01-01T00:00:00+00:00",reason,"2026-01-01T00:00:00+00:00",reservation_id))
    def execute_agent(self,**kwargs):
        reservation=kwargs.pop("capacity_reservation_id",None)
        if reservation:self.repo.execute("UPDATE worker_capacity_reservations SET status='CONSUMED',consumed_at=?,updated_at=? WHERE id=?",
            ("2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00",reservation))
        return super().execute_agent(**kwargs)

class OfflineWorkflow(WorkflowService):
    def _push(self,path,branch,token): return None

class M06WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name);self.repo=SQLiteRepository(root/"state"/"db.sqlite")
        now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO installation VALUES('install',?,?)",(now,now))
        self.repo.execute("INSERT INTO secret_metadata VALUES('secret','GITHUB_PAT','opaque','ACTIVE',?,?)",(now,now))
        self.repo.execute("INSERT INTO github_identity VALUES(1,7,'owner','secret','ONLINE',?,?,'{}',0,NULL)",(now,now))
        self.repo.execute("INSERT INTO github_repositories VALUES('repo',1,NULL,'owner','demo','owner/demo','main',?,?)",(now,now))
        self.repo.execute("INSERT INTO projects VALUES('project','demo','repo','main',?,'ENABLED',?,?)",("a"*40,now,now))
        agents=AgentService(self.repo);agents.create_main("project",actor="test",correlation_id="workflow-fixture")
        agents.create_specialist("project","implementer",name="Implementer",role="Implementación",
            responsibilities=("Implementar tareas aprobadas.",),exclusions=(),
            origin_kind=AgentOriginKind.INTERNAL,provenance={"actor":"test","operation":"fixture"})
        self.repo.execute("INSERT INTO project_authorized_users VALUES('project',7,'owner',?,NULL)",(now,))
        self.api=API();self.service=OfflineWorkflow(self.repo,Identity(),Workers(self.repo),lambda:self.api)
    def tearDown(self): self.repo.close();self.temp.cleanup()
    def test_filter_plan_publish_and_exact_approval(self):
        result=self.service.poll("project");self.assertEqual(result["issues"],1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM discarded_events")["n"],1)
        self.assertNotIn("SECRET UNTRUSTED",json.dumps(self.repo.query_all("SELECT body FROM authorized_messages")))
        issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"])
        publication=self.service.publish_plan(plan["id"]);self.assertEqual(publication["status"],"SUCCEEDED")
        self.assertEqual(self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"comment-approve"),1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks")["n"],1)

    def test_concurrent_issue_discovery_is_idempotent(self):
        original=self.repo.query_one;injected=False
        def racing_query(sql,parameters=()):
            nonlocal injected
            if not injected and "SELECT 1 FROM issue_workflows WHERE id=" in sql:
                injected=True;issue_id="historical-issue-identity";now="2026-01-01T00:00:00+00:00"
                self.repo.execute("INSERT INTO issue_workflows VALUES(?,?,?,?,?,?,?)",(issue_id,"project",101,1,"NEW",now,now))
                return None
            return original(sql,parameters)
        self.repo.query_one=racing_query
        result=self.service.poll("project")
        self.assertEqual(result["issues"],0)
        self.assertEqual(original("SELECT count(*) n FROM issue_workflows WHERE github_issue_id=101")["n"],1)
        self.assertEqual(original("SELECT issue_id FROM github_label_events WHERE remote_event_id='1'")["issue_id"],"historical-issue-identity")

    def test_explicit_plan_invalid_identifier_is_corrected_once_before_revision(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");original=self.service.workers.execute;calls=[]
        invalid={"version":2,"objective":"Build","description":"Work","architecture_decisions":[],
            "agent_operations":[{"operation":"create","identifier":"game_engine","name":"Game Engine","role":"Engine","responsibilities":["Implement"],"exclusions":[],"justification":"Specialize"}],"tasks":[]}
        def scripted(session,key,instructions,**kwargs):
            calls.append((instructions,kwargs));
            if len(calls)>1:return original(session,key,instructions,**kwargs)
            eid="invalid-plan";now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO provider_executions VALUES(?,?, 'worker',?,'FINISHED','SUCCEEDED',NULL,NULL,?,'{}',?,?)",(eid,session,key,json.dumps({"text":json.dumps(invalid)}),now,now));return {"id":eid,"outcome":"SUCCEEDED","result_json":json.dumps({"text":json.dumps(invalid)})}
        self.service.workers.execute=scripted;plan=self.service.generate_plan(issue["id"])
        operation=self.repo.query_one("SELECT * FROM planning_validation_operations WHERE issue_id=?",(issue["id"],))
        self.assertEqual((operation["state"],operation["correction_count"]),("VALIDATED",1));self.assertEqual(len(calls),2)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM planning_validation_proposals")["n"],2)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM plan_revisions")["n"],1);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks")["n"],0)
        self.assertIn("INVALID_AGENT_IDENTIFIER",calls[1][0]);self.assertIn("expected_output_schema",calls[0][1]);self.assertTrue(plan["id"])

    def test_explicit_plan_second_invalid_response_stops_without_third_inference(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");calls=[]
        invalid={"version":2,"objective":"Invalid"}
        def scripted(session,key,instructions,**kwargs):
            calls.append(key);eid=f"invalid-{len(calls)}";now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO provider_executions VALUES(?,?, 'worker',?,'FINISHED','SUCCEEDED',NULL,NULL,?,'{}',?,?)",(eid,session,key,json.dumps({"text":json.dumps(invalid)}),now,now));return {"id":eid,"outcome":"SUCCEEDED","result_json":json.dumps({"text":json.dumps(invalid)})}
        self.service.workers.execute=scripted
        with self.assertRaises(Exception):self.service.generate_plan(issue["id"])
        self.assertEqual(len(calls),2);self.assertEqual(self.repo.query_one("SELECT state FROM planning_validation_operations")["state"],"FAILED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM plan_revisions")["n"],0)

    def test_plan_correction_budget_survives_quota_retry(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");original=self.service.workers.execute;calls=[]
        invalid={"version":2,"objective":"Invalid"}
        def scripted(session,key,instructions,**kwargs):
            calls.append(key);now="2026-01-01T00:00:00+00:00"
            if len(calls)==1:
                outcome="SUCCEEDED";category=None;result=json.dumps({"text":json.dumps(invalid)})
            else:
                outcome="WAITING_QUOTA";category="QUOTA_OR_RATE_LIMIT";result="{}"
            eid=f"budget-{len(calls)}";self.repo.execute("INSERT INTO provider_executions VALUES(?,?, 'worker',?,'FINISHED',?,NULL,?,?,'{}',?,?)",(eid,session,key,outcome,category,result,now,now));return {"id":eid,"outcome":outcome,"error_category":category,"result_json":result}
        self.service.workers.execute=scripted
        with self.assertRaises(RetryDeferred):self.service.generate_plan(issue["id"])
        operation=self.repo.query_one("SELECT * FROM planning_validation_operations")
        self.assertEqual((operation["state"],operation["correction_count"]),("CORRECTION_PENDING",1))
        self.service.workers.execute=original;plan=self.service.generate_plan(issue["id"])
        self.assertTrue(plan["id"]);self.assertEqual(self.repo.query_one("SELECT correction_count FROM planning_validation_operations")["correction_count"],1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM planning_validation_proposals")["n"],2)
    def test_scheduler_persists_and_obeys_pause(self):
        scheduler=PersistentScheduler(self.repo,self.service);scheduler.ensure_poll_jobs();self.assertIsNotNone(scheduler.cycle())
        now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO operational_pauses VALUES('p','GLOBAL',NULL,'ALL','test','test',?,NULL)",(now,))
        self.assertIsNone(scheduler.cycle())

    def test_scheduler_keeps_agent_contention_pending_without_provider_work(self):
        class Busy:
            def poll(inner, project_id): raise AgentBusyError("busy")
        scheduler=PersistentScheduler(self.repo,Busy());scheduler.ensure_poll_jobs()
        result=scheduler.cycle()
        self.assertEqual(result["state"],"PENDING")
        job=self.repo.query_one("SELECT state FROM scheduled_jobs WHERE id=?",(result["job_id"],))
        self.assertEqual(job["state"],"PENDING")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM provider_executions")["n"],0)
    def test_plan_task_ids_are_canonicalized_without_losing_dependencies(self):
        value={"tasks":[
            {"id":"T1","title":"One","description":"First","agent":"main","dependencies":[],"acceptance":["ok"]},
            {"id":"T2","title":"Two","description":"Second","agent":"main","dependencies":["T1"],"acceptance":["ok"]},
        ]}
        tasks=self.service._validate_plan(value)
        self.assertEqual([task.logical_id for task in tasks],["t1","t2"])
        self.assertEqual(tasks[1].dependencies,("t1",))
    def test_conversation_contract_spells_out_agent_operation_compare_and_set_fields(self):
        self.service.poll("project")
        request=self.repo.query_one("SELECT id FROM conversation_requests WHERE kind='INTERPRET'")
        with self.assertRaises(ValidationError): self.service.interpret_message(request["id"])
        prompt=self.service.workers.last_instructions
        self.assertIn("Una actualización requiere exactamente operation, identifier, expected_revision",prompt)
        self.assertIn("Archivar o reactivar requiere exactamente operation, identifier, expected_revision y justification",prompt)
        self.assertIn("expected_revision debe ser el entero revision del agente en CATALOG",prompt)
    def test_explicit_plan_retry_reschedules_unpublished_existing_revision(self):
        self.service.poll("project")
        issue=self.repo.query_one("SELECT id FROM issue_workflows")
        plan=self.service.generate_plan(issue["id"])
        before=self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE kind='PUBLISH_PLAN'")["n"]
        same=self.service.generate_plan(issue["id"])
        after=self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE kind='PUBLISH_PLAN'")["n"]
        self.assertEqual(same["id"],plan["id"])
        self.assertEqual(after,before+1)

    def test_unknown_plan_publication_is_reconciled_by_marker_and_never_blindly_reposted(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"])
        calls=[]
        def lost(*args):calls.append(args);raise OSError("lost response")
        self.api.post_comment=lost
        with self.assertRaises(OSError):self.service.publish_plan(plan["id"])
        with self.assertRaises(ConflictError):self.service.publish_plan(plan["id"])
        self.assertEqual(len(calls),1)
        self.api.comments=lambda *args:[{"id":812,"body":f"historical body\n\n<!-- vibecoder:plan:{plan['id']} -->"}]
        publication=self.service.publish_plan(plan["id"]);self.assertEqual(publication["github_comment_id"],812);self.assertEqual(len(calls),1)

    def test_historical_pending_plan_payload_is_not_regenerated_under_same_identity(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"])
        key=f"github:plan-comment:{plan['id']}";now="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO external_operations VALUES('historical','GITHUB_COMMENT','plan',?,?,?,'INTENDED',NULL,'{}',?,?)",
            (plan["id"],key,__import__('hashlib').sha256(b"old renderer body").hexdigest(),now,now))
        posted_before=len(self.api.posted)
        with self.assertRaises(ConflictError):self.service.publish_plan(plan["id"])
        self.assertEqual(len(self.api.posted),posted_before)
        self.api.comments=lambda *args:[{"id":813,"body":f"old renderer body\n\n<!-- vibecoder:plan:{plan['id']} -->"}]
        publication=self.service.publish_plan(plan["id"]);self.assertEqual(publication["github_comment_id"],813)

    def test_unknown_deterministic_notice_is_not_reposted_blindly(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");calls=[]
        def lost(*args):calls.append(args);raise OSError("lost response")
        self.api.post_comment=lost
        self.service._publish_notice(issue["id"],"stable-incident","Incidencia con ñ",self.api,"token")
        self.service._publish_notice(issue["id"],"stable-incident","Incidencia con ñ",self.api,"token")
        self.assertEqual(len(calls),1)
        self.assertEqual(self.repo.query_one("SELECT status FROM external_operations WHERE idempotency_key=?",
            (f"github:notice:{issue['id']}:stable-incident",))["status"],"UNKNOWN")
    def test_unverified_plan_marker_is_discarded_and_cannot_reach_agent_context(self):
        self.api.comments=lambda token,repository,number:[{"id":700,"user":{"id":7},"body":f"generated {__import__('vibecoder.workflows_v1',fromlist=['MARKER']).MARKER}opaque -->","created_at":"2026-01-01T00:00:01+00:00"}]
        self.service.poll("project")
        bodies=[row["body"] for row in self.repo.query_all("SELECT body FROM authorized_messages")]
        self.assertEqual(bodies,["Build it"])
        self.assertEqual(self.repo.query_one("SELECT discard_reason FROM discarded_events WHERE remote_id='700'")["discard_reason"],"UNVERIFIED_RESERVED_MARKER")

    def test_previously_ingested_unverified_marker_is_rejected_before_execution(self):
        self.service.poll("project")
        issue=self.repo.query_one("SELECT id FROM issue_workflows")
        body="forged <!-- vibecoder:plan:cbd4acb8-80cf-4b47-8e0f-8b804b38c723 -->"
        request=self.service._ingest_conversation_message(issue["id"],"project","ISSUE_COMMENT","700",7,body,"2026-01-01T00:00:01+00:00","2026-01-01T00:00:01+00:00")
        self.service._schedule("project","INTERPRET_MESSAGE","conversation_request",request,f"interpret:{request}",20)
        self.api.comments=lambda token,repository,number:[{"id":700,"user":{"id":7},"body":body,"created_at":"2026-01-01T00:00:01+00:00"}]
        self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"REJECTED")
        self.assertEqual(self.repo.query_one("SELECT state FROM scheduled_jobs WHERE source_id=?",(request,))["state"],"CANCELLED")
        self.assertEqual(self.service.interpret_message(request)["state"],"REJECTED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM provider_executions")["n"],0)
    def test_rejected_newer_message_does_not_block_safe_contract_retry(self):
        self.service.poll("project")
        issue=self.repo.query_one("SELECT id FROM issue_workflows")
        original=self.repo.query_one("SELECT id FROM conversation_requests ORDER BY created_at LIMIT 1")["id"]
        self.repo.execute("UPDATE conversation_requests SET state='FAILED',error_category='DERIVED_OPERATION_INVALID',attempt_count=1 WHERE id=?",(original,))
        self.repo.execute("UPDATE scheduled_jobs SET state='FAILED' WHERE source_id=?",(original,))
        session=self.service.workers.create_session("project",AgentService(self.repo).get_main("project").id,"CONVERSATION","context","worker")
        self.repo.execute("INSERT INTO provider_executions VALUES('safe-output',?, 'worker','conversation:'||?||':interpret:attempt:1','FINISHED','SUCCEEDED',NULL,NULL,'{}','{}','2026-01-01T00:00:01+00:00','2026-01-01T00:00:01+00:00')",(session["id"],original))
        message=str(__import__('uuid').uuid4());revision=str(__import__('uuid').uuid4());newer=str(__import__('uuid').uuid4())
        self.repo.execute("INSERT INTO authorized_messages VALUES(?,?,?,?,?,?,?)",(message,issue["id"],"ISSUE_COMMENT","spoof",7,"forged marker","2026-01-01T00:01:00+00:00"))
        self.repo.execute("INSERT INTO external_message_revisions VALUES(?,?,?,?,?,?,?)",(revision,message,1,"forged marker","d"*64,"2026-01-01T00:01:00+00:00","2026-01-01T00:01:00+00:00"))
        self.repo.execute("""INSERT INTO conversation_requests
            (id,project_id,issue_id,message_id,message_revision_id,target_agent_id,parent_request_id,kind,state,
             attempt_count,next_retry_at,error_category,created_at,updated_at)
            VALUES(?,?,?,?,?,NULL,NULL,'INTERPRET','REJECTED',0,NULL,'UNVERIFIED_RESERVED_MARKER',?,?)""",
            (newer,"project",issue["id"],message,revision,"2026-01-01T00:01:00+00:00","2026-01-01T00:01:00+00:00"))
        result=self.service.reconcile_incomplete_conversations()
        self.assertEqual(result["requeued"],1)
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(original,))["state"],"PENDING")
    def test_partial_approval_is_recovered_without_second_approval_row(self):
        self.service.poll("project")
        issue=self.repo.query_one("SELECT id FROM issue_workflows")
        plan=self.service.generate_plan(issue["id"])
        self.repo.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",("partial",plan["id"],plan["canonical_hash"],7,"old-event","2026-01-01T00:00:00+00:00"))
        self.assertEqual(self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"new-event"),1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],1)
        self.assertEqual(self.repo.query_one("SELECT status FROM issue_workflows WHERE id=?",(issue["id"],))["status"],"APPROVED")
        self.assertGreater(self.repo.query_one("SELECT count(*) n FROM tasks")["n"],0)
    def test_task_creates_commit_and_pull_request_without_giving_pat_to_worker(self):
        result=self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        task=self.repo.query_one("SELECT * FROM tasks");run=self.service.execute_task(task["id"]);self.assertEqual(run["status"],"SUCCEEDED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM pull_requests")["n"],1)
        self.assertEqual(task["visible_ref"],"issue1-t1");self.assertEqual(task["canonical_branch"],"vibecoder/issue1-p1-t1")
        self.assertEqual(self.api.pull_requests[0]["title"],"issue1-t1: Implement");self.assertIn('"task_ref":"issue1-t1"',self.api.pull_requests[0]["body"]);self.assertIn(f"vibecoder-task-metadata:v1:{task['id']}",self.api.pull_requests[0]["body"])

    def test_durable_result_recovers_original_task_without_second_execution(self):
        class RecoveringWorkers(Workers):
            def __init__(inner,repo):super().__init__(repo);inner.executions=0
            def execute_agent(inner,**kwargs):
                inner.executions+=1;result=super().execute_agent(**kwargs)
                attempt_id=kwargs["history_context"]["attempt_id"]
                session_id=result["session_id"];execution_id=result["id"]
                lease_id="lease-recovery";now="2026-01-01T00:00:00+00:00"
                inner.repo.execute("UPDATE provider_executions SET state='RUNNING',outcome=NULL WHERE id=?",(execution_id,))
                inner.repo.execute("INSERT INTO agent_execution_leases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (lease_id,kwargs["agent_id"],kwargs["project_id"],1,"token-recovery","TASK",
                     "task:"+kwargs["history_context"]["task_id"],attempt_id,"worker",execution_id,
                     "RELEASED",now,now,now,now,"RUNTIME_COMPLETED"))
                envelope=build_handoff({"execution_id":execution_id,"attempt_id":attempt_id,
                    "session_id":session_id,"worker_id":"worker","workspace_id":kwargs["workspace_id"],
                    "lease_id":lease_id,"fencing_generation":1},
                    {"outcome":"SUCCEEDED","structured_result":{"completed":True}},captured_at=now)
                ExecutionHandoffStore(inner.repo).import_record(envelope,
                    {"state":"FAILED","generation":1,"error_category":"WORKSPACE_RESTORE_FAILED"})
                return inner.repo.query_one("SELECT * FROM provider_executions WHERE id=?",(execution_id,))
            def retry_workspace_restoration(inner,execution_id):
                handoff=inner.repo.query_one("SELECT id FROM runtime_result_handoffs WHERE execution_id=?",(execution_id,))
                return ExecutionHandoffStore(inner.repo).record_restoration(handoff["id"],"SUCCEEDED")
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows")
        plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True)
        subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip()
        self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        workers=RecoveringWorkers(self.repo);self.service.workers=workers;task=self.repo.query_one("SELECT id FROM tasks")
        first=self.service.execute_task(task["id"]);self.assertEqual(first["status"],"UNKNOWN")
        now="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO external_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("ambiguous-recovery","GITHUB_PULL_REQUEST","task",task["id"],"ambiguous:key",
             "f"*64,"UNKNOWN",None,"{}",now,now))
        with self.assertRaisesRegex(ConflictError,"efectos externos ambiguos"):
            self.service.execute_task(task["id"])
        self.assertEqual(workers.executions,1)
        self.repo.execute("UPDATE external_operations SET status='CANCELLED' WHERE id='ambiguous-recovery'")
        reconciliation=self.service.reconcile_incomplete_tasks()
        recovered=self.repo.query_one("SELECT * FROM task_runs WHERE task_id=?",(task["id"],))
        self.assertEqual((reconciliation["changed"],recovered["status"],workers.executions),(1,"SUCCEEDED",1))
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM pull_requests")["n"],1)
        self.assertEqual(self.repo.query_one(
            "SELECT count(*) n FROM recovery_barriers WHERE status='ACTIVE'")["n"],0)

    def test_poll_does_not_requery_terminal_merged_pull_requests(self):
        self.test_task_creates_commit_and_pull_request_without_giving_pat_to_worker()
        self.repo.execute("UPDATE pull_requests SET status='MERGED'")
        project=self.repo.query_one("SELECT p.*,r.canonical_name FROM projects p JOIN github_repositories r ON r.id=p.repository_id WHERE p.id='project'")
        self.assertEqual(self.service._poll_pull_requests(project,"token",self.api,{7}),0)
        self.assertEqual(self.api.polled_pull_requests,[])

    def test_canonical_branch_collision_is_blocked_without_overwrite_or_random_suffix(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True);subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        task=self.repo.query_one("SELECT * FROM tasks");self.api.branches[task["canonical_branch"]]="f"*40
        with self.assertRaisesRegex(Exception,"rama canónica ya existe"):self.service.execute_task(task["id"])
        self.assertEqual(self.api.branches,{task["canonical_branch"]:"f"*40});self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(task["id"],))["status"],"BLOCKED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM pull_requests")["n"],0)

    def test_independent_task_refreshes_stale_project_sha_from_remote_head(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"LICENSE").write_text("old\n");subprocess.run(("git","-C",str(base),"add","LICENSE"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","old"),check=True,stdout=subprocess.DEVNULL)
        old=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip()
        (base/"game.py").write_text("current = True\n");subprocess.run(("git","-C",str(base),"add","game.py"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","current"),check=True,stdout=subprocess.DEVNULL)
        current=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.api.current_sha=current
        self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(old,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),old,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        task=self.repo.query_one("SELECT id FROM tasks");run=self.service.execute_task(task["id"])
        self.assertEqual(run["base_sha"],current)
        self.assertEqual(self.repo.query_one("SELECT remote_sha FROM projects WHERE id='project'")["remote_sha"],current)
        attempt=self.repo.query_one("SELECT * FROM workflow_attempts WHERE operation_kind='TASK' AND operation_id=?",(task["id"],))
        self.assertEqual((attempt["base_sha"],attempt["base_source"],attempt["status"]),(current,"REMOTE_BRANCH","SUCCEEDED"))

    def test_quota_wait_creates_new_attempt_and_persistent_backoff(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows")
        original=self.service.workers.execute;calls=[]
        def quota(session,key,instructions,**kwargs):
            calls.append(key);eid="quota-"+str(len(calls));now="2026-01-01T00:00:00+00:00"
            self.repo.execute("INSERT INTO provider_executions VALUES(?,?, 'worker',?,'FINISHED','WAITING_QUOTA',NULL,'QUOTA_OR_RATE_LIMIT','{}','{}',?,?)",(eid,session,key,now,now))
            return {"id":eid,"outcome":"WAITING_QUOTA","error_category":"QUOTA_OR_RATE_LIMIT","result_json":"{}"}
        self.service.workers.execute=quota
        with self.assertRaises(RetryDeferred):self.service.generate_plan(issue["id"])
        waiting=self.repo.query_one("SELECT * FROM workflow_attempts WHERE operation_kind='PLAN' AND operation_id=?",(issue["id"],));self.assertEqual(waiting["status"],"WAITING_RETRY");self.assertIsNotNone(waiting["next_retry_at"])
        self.service.workers.execute=original;plan=self.service.generate_plan(issue["id"])
        attempts=self.repo.query_all("SELECT attempt_number,status FROM workflow_attempts WHERE operation_kind='PLAN' AND operation_id=? ORDER BY attempt_number",(issue["id"],))
        self.assertEqual(attempts,[{"attempt_number":1,"status":"WAITING_RETRY"},{"attempt_number":2,"status":"SUCCEEDED"}]);self.assertTrue(plan["id"])

    def test_explicit_task_retry_preserves_failed_attempt_history(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        task=self.repo.query_one("SELECT id FROM tasks");now="2026-01-01T00:00:00+00:00"
        self.repo.execute("UPDATE tasks SET status='FAILED' WHERE id=?",(task["id"],))
        self.repo.execute("UPDATE scheduled_jobs SET state='FAILED' WHERE kind='EXECUTE_TASK' AND source_id=?",(task["id"],))
        self.repo.execute("INSERT INTO workflow_attempts(id,operation_kind,operation_id,attempt_number,status,failure_class,error_category,requested_by,created_at,updated_at) VALUES('old-attempt','TASK',?,1,'FAILED','FUNCTIONAL','NO_CHANGES','scheduler',?,?)",(task["id"],now,now))
        result=self.service.retry_task(task["id"],"unix:test");self.assertTrue(result["changed"])
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(task["id"],))["status"],"PENDING")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM workflow_attempts WHERE operation_id=?",(task["id"],))["n"],1)

    def test_task_accepts_clean_provider_commit_descended_from_verified_base(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        base_sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(base_sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),base_sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        self.service.workers.commit_changes=True
        task=self.repo.query_one("SELECT id FROM tasks");run=self.service.execute_task(task["id"])
        self.assertEqual(run["status"],"SUCCEEDED");self.assertNotEqual(run["result_sha"],base_sha)
        workspace=Path(self.repo.query_one("SELECT path FROM workspaces WHERE id=?",(run["workspace_id"],))["path"])
        parent=subprocess.check_output(("git","-C",str(workspace),"rev-parse",f"{run['result_sha']}^"),text=True).strip()
        self.assertEqual(parent,base_sha)

    def test_review_correction_updates_persisted_pull_request_head(self):
        self.service.poll("project"); issue=self.repo.query_one("SELECT id FROM issue_workflows"); plan=self.service.generate_plan(issue["id"]); self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        task=self.repo.query_one("SELECT id FROM tasks");run=self.service.execute_task(task["id"])
        pr=self.repo.query_one("SELECT * FROM pull_requests");now="2026-01-01T00:00:01+00:00"
        self.repo.execute("INSERT INTO review_events VALUES('review',?,'PR_COMMENT','remote-review',7,'adjust it',NULL,?)",(pr["id"],now))
        correction=self.service.apply_correction("review")
        self.assertNotEqual(correction["new_sha"],run["result_sha"])
        self.assertEqual(self.repo.query_one("SELECT head_sha FROM pull_requests WHERE id=?",(pr["id"],))["head_sha"],correction["new_sha"])
        self.assertEqual(len(self.api.updated_pull_requests),1)
        updated_body=self.api.updated_pull_requests[0]["body"]
        self.assertIn('"publication_attempt_id":"execution-correction-review"',updated_body)
        self.assertIn('"task_ref":"issue1-t1"',updated_body)
        identity=self.repo.query_one("SELECT visible_number,visible_ref,canonical_branch,canonical_pr_title FROM tasks WHERE id=?",(task["id"],));self.assertEqual((identity["visible_number"],identity["visible_ref"],identity["canonical_branch"]),(1,"issue1-t1","vibecoder/issue1-p1-t1"));self.assertEqual(self.repo.query_one("SELECT last_number FROM issue_task_counters")["last_number"],1)

    def test_dependent_task_starts_from_verified_predecessor_result(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        first=self.repo.query_one("SELECT id,plan_revision_id,issue_id,visible_number,agent_id,agent_revision FROM tasks");run=self.service.execute_task(first["id"])
        second="dependent";now="2026-01-01T00:00:00+00:00";self.repo.execute("UPDATE issue_task_counters SET last_number=2 WHERE issue_id=?",(first["issue_id"],));self.repo.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(second,first["plan_revision_id"],first["issue_id"],"verify",2,"issue1-t2","Verify predecessor","vibecoder/issue1-p1-t2","issue1-t2: Verify predecessor",first["agent_id"],first["agent_revision"],"Verify predecessor","[]","PENDING",now,now));self.repo.execute("INSERT INTO task_dependencies VALUES(?,?)",(second,first["id"]))
        with self.assertRaisesRegex(Exception,"sin producir cambios"):
            self.service.execute_task(second)
        dependent=self.repo.query_one("SELECT tr.base_sha,w.path,tr.status FROM task_runs tr JOIN workspaces w ON w.id=tr.workspace_id WHERE tr.task_id=?",(second,))
        self.assertEqual(dependent["base_sha"],run["result_sha"])
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(second,))["status"],"FAILED")
        self.assertTrue((Path(dependent["path"])/"generated.txt").exists())

        # A pre-fix installation could leave this exact terminal mismatch.
        self.repo.execute("UPDATE tasks SET status='RUNNING' WHERE id=?",(second,));self.repo.execute("UPDATE task_runs SET status='RUNNING' WHERE task_id=?",(second,));self.repo.execute("INSERT INTO scheduled_jobs VALUES('stale','project','EXECUTE_TASK','task',?,'FAILED',20,?,1,'stale-key',?,?)",(second,now,now,now))
        reconciled=self.service.reconcile_incomplete_tasks()
        self.assertEqual(reconciled,{"changed":1,"blocked":0})
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(second,))["status"],"FAILED")

    def test_recovery_classifies_pre_provider_workspace_preparation_as_functional(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        task=self.repo.query_one("SELECT id FROM tasks");now="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO task_runs VALUES('preparing-run',?,NULL,NULL,NULL,'branch','a',NULL,'PREPARING',?,?)",(task["id"],now,now))
        self.repo.execute("INSERT INTO workflow_attempts(id,operation_kind,operation_id,attempt_number,status,base_sha,base_source,requested_by,created_at,updated_at) VALUES('preparing-attempt','TASK',?,1,'RUNNING','a','REMOTE_BRANCH','scheduler',?,?)",(task["id"],now,now))
        job=self.repo.query_one("SELECT id FROM scheduled_jobs WHERE kind='EXECUTE_TASK' AND source_id=?",(task["id"],));self.repo.execute("UPDATE scheduled_jobs SET state='RUNNING',attempts=1 WHERE id=?",(job["id"],));self.repo.execute("INSERT INTO job_leases VALUES(?,?,?,?,?,?)",(job["id"],"dead-runner","token",now,now,now))
        PersistentScheduler(self.repo,self.service).recover()
        attempt=self.repo.query_one("SELECT status,failure_class,error_category FROM workflow_attempts WHERE id='preparing-attempt'")
        self.assertEqual(attempt,{"status":"FAILED","failure_class":"FUNCTIONAL","error_category":"WORKSPACE_PREPARATION_INTERRUPTED"})
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(task["id"],))["status"],"BLOCKED")
        self.assertEqual(self.repo.query_one("SELECT state FROM scheduled_jobs WHERE id=?",(job["id"],))["state"],"FAILED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM recovery_barriers")["n"],0)

    def test_worker_contention_returns_task_to_pending_for_fresh_attempt(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        base=Path(self.temp.name)/"state"/"workspaces"/"project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True);subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip();self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,));self.repo.execute("INSERT INTO workspaces VALUES('base','project','PROJECT',?,'main',?,'READY',?,?)",(str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        task=self.repo.query_one("SELECT id FROM tasks");available=self.service.workers;self.service.workers=UnavailableWorkers(self.repo)
        with self.assertRaises(RetryDeferred):self.service.execute_task(task["id"])
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(task["id"],))["status"],"PENDING")
        self.assertEqual(self.repo.query_one("SELECT status FROM task_runs WHERE task_id=?",(task["id"],))["status"],"FAILED")
        first=self.repo.query_one("SELECT attempt_number,status,failure_class,error_category,provider_execution_id FROM workflow_attempts WHERE operation_id=?",(task["id"],))
        self.assertEqual(first,{"attempt_number":1,"status":"FAILED","failure_class":"TRANSIENT","error_category":"WORKER_UNAVAILABLE","provider_execution_id":None})
        self.service.workers=available;run=self.service.execute_task(task["id"])
        self.assertEqual(run["status"],"SUCCEEDED")
        attempts=self.repo.query_all("SELECT attempt_number,status FROM workflow_attempts WHERE operation_id=? ORDER BY attempt_number",(task["id"],))
        self.assertEqual(attempts,[{"attempt_number":1,"status":"FAILED"},{"attempt_number":2,"status":"SUCCEEDED"}])

    def test_capacity_wait_survives_24_hours_without_execution_record_growth(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows")
        plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        task=self.repo.query_one("SELECT id FROM tasks");job=self.repo.query_one(
            "SELECT id FROM scheduled_jobs WHERE kind='EXECUTE_TASK' AND source_id=?",(task["id"],))
        self.repo.execute("UPDATE scheduled_jobs SET state='COMPLETED' WHERE id<>?",(job["id"],))
        workers=CapacityAwareWorkers(self.repo);self.service.workers=workers
        scheduler=PersistentScheduler(self.repo,self.service)
        baselines={table:self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"]
            for table in ("workflow_attempts","task_runs","provider_sessions","agent_execution_leases")}
        # 294 bounded reevaluations cover slightly more than 24 hours after
        # the exponential ramp reaches its five-minute ceiling.
        for _ in range(294):
            self.repo.execute("UPDATE scheduled_jobs SET eligible_at='2000-01-01T00:00:00+00:00' WHERE id=?",(job["id"],))
            self.assertIsNone(scheduler._claim())
        self.assertEqual(self.repo.query_one("SELECT attempts FROM scheduled_jobs WHERE id=?",(job["id"],))["attempts"],0)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM capacity_waits")["n"],1)
        self.assertEqual(self.repo.query_one("SELECT reevaluation_count FROM capacity_waits")["reevaluation_count"],294)
        for table,count in baselines.items():
            self.assertEqual(self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"],count)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM workspaces WHERE purpose='TASK'")["n"],0)

        base=Path(self.temp.name)/"state"/"workspaces"/"capacity-project";base.mkdir(parents=True)
        subprocess.run(("git","init","-b","main",str(base)),check=True,stdout=subprocess.DEVNULL)
        (base/"README.md").write_text("demo\n");subprocess.run(("git","-C",str(base),"add","README.md"),check=True)
        subprocess.run(("git","-C",str(base),"-c","user.name=test","-c","user.email=test@example.invalid","commit","-m","initial"),check=True,stdout=subprocess.DEVNULL)
        sha=subprocess.check_output(("git","-C",str(base),"rev-parse","HEAD"),text=True).strip()
        self.repo.execute("UPDATE projects SET remote_sha=? WHERE id='project'",(sha,))
        self.repo.execute("INSERT INTO workspaces VALUES('capacity-base','project','PROJECT',?,'main',?,'READY',?,?)",
            (str(base),sha,"2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        workers.capacity=True
        self.repo.execute("UPDATE scheduled_jobs SET eligible_at='2000-01-01T00:00:00+00:00' WHERE id=?",(job["id"],))
        result=scheduler.cycle()
        self.assertEqual(result["state"],"COMPLETED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM workflow_attempts WHERE operation_kind='TASK'")["n"],1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM task_runs WHERE task_id=?",(task["id"],))["n"],1)
        self.assertEqual(self.repo.query_one("SELECT state FROM capacity_waits")["state"],"RECOVERED")

    def test_capacity_wait_does_not_block_other_jobs_and_cancel_prevents_attempt(self):
        self.service.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows")
        plan=self.service.generate_plan(issue["id"]);self.service.approve_plan(issue["id"],plan["canonical_hash"],7,"approval")
        task=self.repo.query_one("SELECT id FROM tasks");job=self.repo.query_one(
            "SELECT id FROM scheduled_jobs WHERE kind='EXECUTE_TASK' AND source_id=?",(task["id"],))
        self.repo.execute("UPDATE scheduled_jobs SET state='COMPLETED' WHERE id<>?",(job["id"],))
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('independent-poll','project','POLL_PROJECT','project','project','PENDING',0,'2000-01-01T00:00:00+00:00',0,'independent-poll',?,?)",
            ("2026-01-01T00:00:00+00:00","2026-01-01T00:00:00+00:00"))
        workers=CapacityAwareWorkers(self.repo);self.service.workers=workers
        scheduler=PersistentScheduler(self.repo,self.service)
        claimed=scheduler._claim()
        self.assertEqual(claimed["id"],"independent-poll")
        scheduler._finish(claimed,"COMPLETED",None)
        self.repo.execute("UPDATE tasks SET status='CANCELLED' WHERE id=?",(task["id"],))
        self.repo.execute("UPDATE scheduled_jobs SET eligible_at='2000-01-01T00:00:00+00:00' WHERE id=?",(job["id"],))
        self.assertEqual(workers.reserve_task_capacity(job["id"],task["id"])["waiting_category"],"NOT_ELIGIBLE")
        self.assertIsNone(scheduler._claim())
        self.assertEqual(self.repo.query_one("SELECT state FROM scheduled_jobs WHERE id=?",(job["id"],))["state"],"CANCELLED")
        self.assertEqual(self.repo.query_one("SELECT state FROM capacity_waits WHERE job_id=?",(job["id"],))["state"],"CANCELLED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM workflow_attempts WHERE operation_kind='TASK'")["n"],0)

    def test_scheduler_cycle_recovers_poll_lease_that_expires_after_startup(self):
        now="2000-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('expired-poll','project','POLL_PROJECT','project','project','RUNNING',0,?,1,'expired-poll',?,?)",(now,now,now))
        self.repo.execute("INSERT INTO job_leases VALUES('expired-poll','old-runner','token',?,?,?)",(now,now,now))
        scheduler=PersistentScheduler(self.repo,self.service)
        scheduler.cycle()
        row=self.repo.query_one("SELECT state,attempts FROM scheduled_jobs WHERE id='expired-poll'")
        self.assertEqual(row,{"state":"COMPLETED","attempts":2})
        self.assertIsNone(self.repo.query_one("SELECT 1 FROM job_leases WHERE job_id='expired-poll'"))

    def test_independent_scheduler_runners_dispatch_jobs_concurrently(self):
        now="2026-01-01T00:00:00+00:00"
        for index in (1,2):
            self.repo.execute("INSERT INTO scheduled_jobs VALUES(?, 'project','EXECUTE_TASK','task',?,'PENDING',20,?,0,?,?,?)",
                (f"parallel-{index}",f"task-{index}",now,f"parallel-key-{index}",now,now))
        barrier=threading.Barrier(2);started=[];results=[]
        class BlockingWorkflow:
            def execute_task(inner,task_id):
                started.append(task_id);barrier.wait(timeout=3);return {"task_id":task_id}
        def run():
            repo=SQLiteRepository(self.repo.path)
            try:results.append(PersistentScheduler(repo,BlockingWorkflow()).cycle())
            finally:repo.close()
        threads=[threading.Thread(target=run) for _ in range(2)]
        [thread.start() for thread in threads];[thread.join(timeout=5) for thread in threads]
        self.assertEqual(set(started),{"task-1","task-2"})
        self.assertEqual([result["state"] for result in results].count("COMPLETED"),2)

    def test_running_job_heartbeat_prevents_false_expiry_and_recovery_barrier(self):
        now="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('long-job','project','EXECUTE_TASK','task','task-long','PENDING',20,?,0,'long-key',?,?)",(now,now,now))
        started=threading.Event();release=threading.Event();result=[]
        class BlockingWorkflow:
            def execute_task(inner,task_id):
                started.set();release.wait(timeout=5);return {"task_id":task_id}
        def run():
            repo=SQLiteRepository(self.repo.path)
            try:result.append(PersistentScheduler(repo,BlockingWorkflow(),lease_seconds=1).cycle())
            finally:repo.close()
        thread=threading.Thread(target=run);thread.start();self.assertTrue(started.wait(timeout=2))
        initial=self.repo.query_one("SELECT heartbeat_at,expires_at FROM job_leases WHERE job_id='long-job'")
        deadline=time.monotonic()+2
        renewed=initial
        while renewed["heartbeat_at"]==initial["heartbeat_at"] and time.monotonic()<deadline:
            threading.Event().wait(0.02)
            renewed=self.repo.query_one("SELECT heartbeat_at,expires_at FROM job_leases WHERE job_id='long-job'")
        self.assertNotEqual(renewed["heartbeat_at"],initial["heartbeat_at"])
        after_original=(datetime.fromisoformat(initial["expires_at"])+timedelta(milliseconds=1)).isoformat()
        recovering=PersistentScheduler(self.repo,BlockingWorkflow(),runner_id="other-runner",lease_seconds=1)
        self.assertEqual(recovering._recover_expired_jobs(after_original),0)
        self.assertEqual(self.repo.query_one("SELECT state FROM scheduled_jobs WHERE id='long-job'")["state"],"RUNNING")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM recovery_barriers")["n"],0)
        release.set();thread.join(timeout=3)
        self.assertEqual(result[0]["state"],"COMPLETED")

    def test_independent_scheduler_runners_serialize_polling_per_project(self):
        now="2026-01-01T00:00:00+00:00"
        for index in (1,2):
            self.repo.execute("INSERT INTO scheduled_jobs VALUES(?, 'project','POLL_PROJECT','project','project','PENDING',0,?,0,?,?,?)",
                (f"poll-{index}",now,f"poll-key-{index}",now,now))
        second_repo=SQLiteRepository(self.repo.path)
        try:
            first=PersistentScheduler(self.repo,self.service,runner_id="poll-runner-1")._claim()
            second=PersistentScheduler(second_repo,self.service,runner_id="poll-runner-2")._claim()
        finally:
            second_repo.close()
        self.assertIsNotNone(first)
        self.assertEqual(first["kind"],"POLL_PROJECT")
        self.assertIsNone(second)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE kind='POLL_PROJECT' AND state='RUNNING'")["n"],1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE kind='POLL_PROJECT' AND state='PENDING'")["n"],1)
    def test_backup_verify_requires_pause(self):
        now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO operational_pauses VALUES('p','GLOBAL',NULL,'ALL','test','test',?,NULL)",(now,))
        service=MaintenanceService(self.repo,Path(self.temp.name)/"state");created=service.create_backup("test");verified=service.verify(created["id"])
        self.assertTrue(verified["valid"]);self.assertEqual(verified["schema_version"],15)
        self.repo.execute("INSERT INTO audit_events VALUES('after','test','test','test',NULL,'SUCCEEDED','{}',?)",(now,))
        restored=service.restore(created["id"],"test");self.assertTrue(restored["recovery_barrier"])
        self.assertIsNone(self.repo.query_one("SELECT 1 FROM audit_events WHERE id='after'"))
        self.assertIsNotNone(self.repo.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE'"))

    def test_backup_delegates_isolated_worker_storage_to_privileged_helper(self):
        now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO operational_pauses VALUES('p2','GLOBAL',NULL,'ALL','test','test',?,NULL)",(now,))
        workers=Path(self.temp.name)/"state"/"workers";workers.mkdir(parents=True)
        class Helper:
            called=False
            def snapshot_workers(inner,destination):
                inner.called=True;destination.mkdir();(destination/"session.json").write_text("opaque")
        helper=Helper();service=MaintenanceService(self.repo,Path(self.temp.name)/"state",privileged_helper=helper)
        created=service.create_backup("test")
        self.assertTrue(helper.called)
        self.assertTrue(service.verify(created["id"])["valid"])

    def test_backup_delegates_mixed_owner_workspaces_to_privileged_helper(self):
        now="2026-01-01T00:00:00+00:00";self.repo.execute("INSERT INTO operational_pauses VALUES('p3','GLOBAL',NULL,'ALL','test','test',?,NULL)",(now,))
        workspaces=Path(self.temp.name)/"state"/"workspaces";workspaces.mkdir(parents=True)
        (workspaces/"unreadable").mkdir(mode=0o700)
        class Helper:
            called=False
            def snapshot_workspaces(inner,destination):
                inner.called=True;destination.mkdir();(destination/"workspace-evidence").write_text("opaque")
                (destination/"python3").symlink_to("/usr/bin/python3")
        helper=Helper();service=MaintenanceService(self.repo,Path(self.temp.name)/"state",privileged_helper=helper)
        created=service.create_backup("test")
        self.assertTrue(helper.called)
        self.assertTrue(service.verify(created["id"])["valid"])
        manifest=json.loads((Path(created["path"])/"manifest.json").read_text())
        self.assertEqual(manifest["links"],[{"path":"workspaces/python3","target":"/usr/bin/python3"}])

if __name__ == "__main__": unittest.main()
