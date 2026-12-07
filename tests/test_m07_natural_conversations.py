from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.conversation import ConversationContract, safe_response
from vibecoder.domain import AgentOriginKind
from vibecoder.errors import ConflictError, ValidationError
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.scheduler_v1 import PersistentScheduler
from vibecoder.sqlite import SQLiteRepository
from vibecoder.workflows_v1 import WorkflowService

NOW="2026-11-30T12:00:00+00:00"


class Identity:
    def credential_for_internal_use(self):return "synthetic-token",{"github_user_id":7}


class API:
    def __init__(self):
        self.issue_body="How does rendering work?";self.comments_data=[];self.posted=[];self.next_id=500;self.labels={"vibecoder:active"};self.events_data=[{"id":1,"event":"labeled","label":{"name":"vibecoder:active"},"actor":{"id":7},"created_at":NOW}]
    def issues(self,token,repository):return [{"id":101,"number":1,"user":{"id":7},"body":self.issue_body,"labels":[{"name":x} for x in sorted(self.labels)],"created_at":NOW,"updated_at":NOW}]
    def comments(self,token,repository,number):return list(self.comments_data)+list(self.posted)
    def issue_events(self,*args):return list(self.events_data)
    def ensure_label(self,t,r,n,c,d):return {"id":n,"name":n,"color":c,"description":d}
    def add_label(self,t,r,i,n):self.labels.add(n)
    def remove_label(self,t,r,i,n):self.labels.discard(n)
    def post_comment(self,token,repository,issue_number,body):
        self.next_id+=1;item={"id":self.next_id,"user":{"id":7},"body":body,"created_at":NOW,"updated_at":NOW};self.posted.append(item);return item
    def pull_request(self,*a,**k):return {"merged":False}
    def reviews(self,*a,**k):return []


class Workers:
    def __init__(self,repo):self.repo=repo;self.results=[];self.calls=[]
    def push(self,value):self.results.append(value)
    def execute_agent(self,**kwargs):
        self.calls.append(kwargs);value=self.results.pop(0);now=NOW
        self.repo.execute("INSERT OR IGNORE INTO plugins VALUES('fake','1','fake','{}',?)",(now,))
        self.repo.execute("INSERT OR IGNORE INTO workers VALUES('worker','fake','fake','1','READY','{}','/tmp/fake-m075',1,0,NULL,NULL,?,?)",(now,now))
        sid=str(uuid.uuid4());eid=str(uuid.uuid4());self.repo.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sid,kwargs["project_id"],kwargs["agent_id"],"worker",None,kwargs["purpose"],"context",None,"ACTIVE","{}",now,now))
        self.repo.execute("INSERT INTO provider_executions VALUES(?,?,?,?,'FINISHED','SUCCEEDED',NULL,NULL,?,'{}',?,?)",(eid,sid,"worker",kwargs["idempotency_key"],json.dumps({"text":json.dumps(value)}),now,now))
        return {"id":eid,"session_id":sid,"outcome":"SUCCEEDED","result_json":json.dumps({"text":json.dumps(value)})}


class NaturalConversationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.repo=SQLiteRepository(Path(self.temp.name)/"db")
        self.repo.execute("INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",("repo",1,None,"owner","demo","owner/demo","main",NOW,NOW));self.repo.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",("project","demo","repo","main","a"*40,"ENABLED",NOW,NOW));self.repo.execute("INSERT INTO secret_metadata VALUES('secret','GITHUB_PAT','reference','ACTIVE',?,?)",(NOW,NOW));self.repo.execute("INSERT INTO github_identity VALUES(1,7,'owner','secret','ONLINE',?,?,'{}',0,NULL)",(NOW,NOW));self.agents=AgentService(self.repo);self.main=self.agents.create_main("project",actor="test");self.repo.execute("INSERT INTO project_authorized_users VALUES(?,?,?,?,?)",("project",7,"owner",NOW,None));self.api=API();self.workers=Workers(self.repo);self.service=WorkflowService(self.repo,Identity(),self.workers,lambda:self.api)
    def tearDown(self):self.repo.close();self.temp.cleanup()
    def ingest(self):
        self.service.poll("project");return self.repo.query_one("SELECT id FROM conversation_requests WHERE kind='INTERPRET'")["id"]
    def specialist(self,identifier="graphics"):
        return self.agents.create_specialist("project",identifier,name=identifier.title(),role="Specialist",responsibilities=("Technical analysis",),exclusions=(),origin_kind=AgentOriginKind.INTERNAL,provenance={"source":"test"})
    @staticmethod
    def plan():return {"version":2,"objective":"Add particles","description":"Implementation","architecture_decisions":[],"agent_operations":[],"tasks":[{"id":"particles","title":"Particles","description":"Implement particles","agent":"main","dependencies":[],"acceptance":["Tests"]}]}

    def test_authorized_issue_is_ingested_once_and_unauthorized_text_is_excluded(self):
        request=self.ingest();self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],1)
        self.api.comments_data.append({"id":202,"user":{"id":99},"body":"FORGED SECRET INSTRUCTION","created_at":NOW})
        self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM discarded_events")["n"],1);self.assertNotIn("FORGED",json.dumps(self.repo.query_all("SELECT body FROM external_message_revisions")));self.assertTrue(request)

    def test_direct_answer_uses_one_read_only_turn_and_deterministic_signature(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"ANSWER","response":"Verified answer."});self.service.interpret_message(request)
        self.assertEqual(len(self.workers.calls),1);self.assertEqual(self.workers.calls[0]["execution_policy"],"read-only");self.assertEqual(self.repo.query_one("SELECT body FROM conversation_responses")["body"],"**vibecoder · main**\n\nVerified answer.")
        publication=self.service.publish_conversation(request);self.assertEqual(publication["status"],"SUCCEEDED");self.service.poll("project");self.assertEqual(len(self.workers.calls),1)

    def test_delegation_executes_real_specialist_without_third_turn(self):
        graphics=self.specialist();request=self.ingest();self.workers.push({"version":1,"intent":"DELEGATE","agent":"graphics","question":"Compare particle designs.","reason":"Requested specialist opinion"});self.service.interpret_message(request)
        delegated=self.repo.query_one("SELECT delegated_request_id FROM conversation_delegations")["delegated_request_id"];self.workers.push({"response":"Use a fixed pool."});self.service.respond_delegation(delegated);self.service.publish_conversation(delegated)
        self.assertEqual([c["agent_id"] for c in self.workers.calls],[self.main.id,graphics.id]);self.assertEqual(len(self.workers.calls),2);self.assertTrue(self.api.posted[-1]["body"].startswith("**vibecoder · graphics**"));self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"COMPLETED")

    def test_specialist_followup_context_is_visible_without_permanent_affinity(self):
        graphics=self.specialist();first=self.ingest();self.workers.push({"version":1,"intent":"DELEGATE","agent":"graphics","question":"Assess rendering.","reason":"Requested opinion"});self.service.interpret_message(first)
        delegated=self.repo.query_one("SELECT delegated_request_id FROM conversation_delegations")["delegated_request_id"];self.workers.push({"response":"Indexed buffers reduce memory."});self.service.respond_delegation(delegated);self.service.publish_conversation(delegated)
        self.api.comments_data.append({"id":207,"user":{"id":7},"body":"And what is the memory impact?","created_at":NOW});self.service.poll("project");follow=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='207'")["id"]
        self.workers.push({"version":1,"intent":"DELEGATE","agent":"graphics","question":"Quantify the memory impact.","reason":"Follow-up to the visible graphics response"});self.service.interpret_message(follow)
        self.assertIn("Indexed buffers reduce memory.",self.workers.calls[-1]["instructions"]);self.assertEqual(self.workers.calls[-1]["agent_id"],self.main.id)
        self.assertIn("Conserva el destinatario conversacional",self.workers.calls[-1]["instructions"])
        self.assertIn("no debe contestar en nombre del especialista",self.workers.calls[-1]["instructions"])
        second=self.repo.query_one("SELECT delegated_request_id FROM conversation_delegations WHERE source_request_id=?",(follow,))["delegated_request_id"];self.workers.push({"response":"It uses one byte per indexed pixel."});self.service.respond_delegation(second)
        self.assertEqual(self.workers.calls[-1]["agent_id"],graphics.id)

    def test_archived_or_cross_project_delegate_is_rejected(self):
        graphics=self.specialist();self.agents.archive(graphics.id,provenance={"source":"test"});contract=ConversationContract(self.repo)
        with self.assertRaises(ConflictError):contract.validate("project",{"version":1,"intent":"DELEGATE","agent":"graphics","question":"Q","reason":"R"})
        with self.assertRaises(Exception):contract.validate("project",{"version":1,"intent":"DELEGATE","agent":"missing","question":"Q","reason":"R"})

    def test_natural_plan_is_proposed_but_natural_consent_does_not_approve(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"PLAN","plan":self.plan()});self.service.interpret_message(request);plan=self.repo.query_one("SELECT * FROM plan_revisions");self.assertIsNotNone(plan);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks")["n"],0)
        prompt=self.workers.calls[-1]["instructions"]
        self.assertIn("architecture_decisions, agent_operations y tasks",prompt)
        self.assertIn("operation, identifier, name, role, responsibilities, exclusions y justification",prompt)
        self.assertIn("No uses title, summary, proposed_agents",prompt)
        self.assertIn("etiqueta vibecoder:approve",prompt)
        self.assertIn("etiqueta vibecoder:cancel",prompt)
        self.api.comments_data.append({"id":203,"user":{"id":7},"body":"Adelante","created_at":NOW});self.service.poll("project");second=self.repo.query_one("SELECT id FROM conversation_requests WHERE id<>?",(request,))["id"];self.workers.push({"version":1,"intent":"ANSWER","response":"Use the explicit approval mechanism."});self.service.interpret_message(second);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)

    def test_plan_question_preserves_digest_and_revision_supersedes_old_approval(self):
        first=self.ingest();self.workers.push({"version":1,"intent":"PLAN","plan":self.plan()});self.service.interpret_message(first);old=self.repo.query_one("SELECT * FROM plan_revisions")
        self.api.comments_data.append({"id":204,"user":{"id":7},"body":"Why this dependency?","created_at":NOW});self.service.poll("project");question=self.repo.query_one("SELECT id FROM conversation_requests WHERE id<>?",(first,))["id"];self.workers.push({"version":1,"intent":"ANSWER","response":"It preserves ordering."});self.service.interpret_message(question);self.assertEqual(self.repo.query_one("SELECT canonical_hash FROM plan_revisions WHERE id=?",(old["id"],))["canonical_hash"],old["canonical_hash"])
        self.api.comments_data.append({"id":205,"user":{"id":7},"body":"Revise the plan","created_at":NOW});self.service.poll("project");revision=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='205'")["id"];newplan={**self.plan(),"description":"Revised implementation"};self.workers.push({"version":1,"intent":"REVISE_PLAN","target_revision":1,"reason":"Explicit revision request","plan":newplan});self.service.interpret_message(revision);self.assertEqual(self.service.approve_plan(old["issue_id"],old["canonical_hash"],7,"late"),0);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM plan_revisions")["n"],2)

    def test_edit_before_processing_updates_revision_without_duplicate_request(self):
        request=self.ingest();self.api.issue_body="Edited question";self.api.issues=lambda t,r:[{"id":101,"number":1,"user":{"id":7},"body":self.api.issue_body,"created_at":NOW,"updated_at":"2026-11-30T12:01:00+00:00"}];self.service.poll("project")
        row=self.service._conversation_request(request);self.assertEqual(row["body"],"Edited question");self.assertEqual(row["message_revision"],2);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],1)

    def test_deleted_pending_comment_is_rejected_without_execution(self):
        self.ingest();self.api.comments_data.append({"id":206,"user":{"id":7},"body":"Pending question","created_at":NOW});self.service.poll("project");row=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='206'");self.api.comments_data=[];self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(row["id"],))["state"],"REJECTED")

    def test_authorization_is_revalidated_before_execution(self):
        request=self.ingest();self.repo.execute("INSERT INTO project_authorized_users VALUES('project',8,'backup',?,NULL)",(NOW,));self.repo.execute("DELETE FROM project_authorized_users WHERE project_id='project' AND github_user_id=7")
        self.service.interpret_message(request);self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"REJECTED");self.assertEqual(self.workers.calls,[])

    def test_contract_rejects_unknown_fields_implicit_approval_and_redacts(self):
        contract=ConversationContract(self.repo)
        with self.assertRaises(ValidationError):contract.validate("project",{"version":1,"intent":"APPROVE"})
        with self.assertRaises(ValidationError):contract.validate("project",{"version":1,"intent":"ANSWER","response":"ok","approve":True})
        signed,_,count=safe_response("main","token: synthetic-secret-value");self.assertGreater(count,0);self.assertNotIn("synthetic-secret-value",signed)

    def test_invalid_provider_contract_fails_without_effects(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"APPROVE"})
        with self.assertRaises(ValidationError):self.service.interpret_message(request)
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"FAILED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)
        self.repo.execute("UPDATE scheduled_jobs SET state='FAILED' WHERE source_id=?",(request,))
        result=self.service.reconcile_incomplete_conversations();self.assertEqual(result,{"changed":1,"requeued":1})
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"PENDING")

    def test_invalid_derived_plan_gets_one_controlled_correction(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"PLAN","plan":{"version":2,"objective":"Invalid"}});self.workers.push(self.plan())
        self.service.interpret_message(request)
        row=self.repo.query_one("SELECT state,error_category FROM conversation_requests WHERE id=?",(request,))
        self.assertEqual(row["state"],"COMPLETED");self.assertEqual(self.repo.query_one("SELECT planning_correction_count FROM conversation_requests WHERE id=?",(request,))["planning_correction_count"],1)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM plan_revisions")["n"],1);self.assertEqual(len(self.workers.calls),2)
        self.assertIn("CORRECCIÓN_CONTROLADA",self.workers.calls[1]["instructions"]);self.assertIn("expected_output_schema",self.workers.calls[1])

    def test_second_invalid_conversation_plan_exhausts_budget_without_publication(self):
        request=self.ingest();invalid={"version":2,"objective":"Invalid"};self.workers.push({"version":1,"intent":"PLAN","plan":invalid});self.workers.push(invalid)
        with self.assertRaises(Exception):self.service.interpret_message(request)
        row=self.repo.query_one("SELECT state,error_category,planning_correction_count FROM conversation_requests WHERE id=?",(request,))
        self.assertEqual((row["state"],row["error_category"],row["planning_correction_count"]),("FAILED","PLAN_CORRECTION_EXHAUSTED",1))
        self.assertEqual(len(self.workers.calls),2);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM plan_revisions")["n"],0)

    def test_scheduler_dispatches_conversation_and_publication_jobs(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"CLARIFY","response":"Which backend?"});scheduler=PersistentScheduler(self.repo,self.service)
        for _ in range(10):
            scheduler.cycle()
            if self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"]=="COMPLETED":break
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"COMPLETED");self.assertTrue(self.api.posted)

    def test_reconcile_requeues_local_preexecution_conversation_failure(self):
        request=self.ingest();self.repo.execute("UPDATE conversation_requests SET state='RUNNING',attempt_count=1 WHERE id=?",(request,))
        self.service._schedule("project","INTERPRET_MESSAGE","conversation_request",request,"failed-interpret",30)
        self.repo.execute("UPDATE scheduled_jobs SET state='FAILED' WHERE source_id=? AND kind='INTERPRET_MESSAGE'",(request,))
        result=self.service.reconcile_incomplete_conversations()
        self.assertEqual(result,{"changed":1,"requeued":1})
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"PENDING")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE source_id=? AND state='PENDING'",(request,))["n"],1)

    def test_reconcile_never_requeues_message_superseded_by_later_context(self):
        first=self.ingest();self.repo.execute("UPDATE conversation_requests SET state='PENDING',error_category='RECONCILED_RETRY' WHERE id=?",(first,))
        self.api.comments_data.append({"id":208,"user":{"id":7},"body":"newer authorized message","created_at":"2026-11-30T12:01:00+00:00"});self.service.poll("project")
        result=self.service.reconcile_incomplete_conversations();self.assertGreaterEqual(result["changed"],1)
        self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(first,))["state"],"REJECTED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE source_id=? AND state='PENDING'",(first,))["n"],0)

    def test_ambiguous_publication_reconciles_without_second_inference(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"ANSWER","response":"Durable answer"});self.service.interpret_message(request);original=self.api.post_comment
        def ambiguous(*args):
            original(*args);raise OSError("lost response")
        self.api.post_comment=ambiguous
        with self.assertRaises(OSError):self.service.publish_conversation(request)
        self.assertEqual(len(self.workers.calls),1);self.api.post_comment=original;result=self.service.reconcile_unknown();self.assertEqual(result["confirmed"],1);self.assertEqual(sum("vibecoder:conversation:" in x["body"] for x in self.api.posted),1);self.assertEqual(self.repo.query_one("SELECT state FROM conversation_requests WHERE id=?",(request,))["state"],"COMPLETED")

    def test_unknown_conversation_without_remote_marker_is_not_reposted(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"ANSWER","response":"Respuesta con ñ y `código`."});self.service.interpret_message(request);calls=[]
        def lost(*args):calls.append(args);raise OSError("lost response")
        self.api.post_comment=lost
        with self.assertRaises(OSError):self.service.publish_conversation(request)
        result=self.service.publish_conversation(request)
        self.assertEqual(result["status"],"UNKNOWN");self.assertEqual(len(calls),1)

    def test_backup_contains_pending_and_completed_conversation_state(self):
        request=self.ingest();self.workers.push({"version":1,"intent":"ANSWER","response":"Persist me"});self.service.interpret_message(request);self.service.publish_conversation(request);self.repo.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','test',?,NULL)",(NOW,));state=Path(self.temp.name);maintenance=MaintenanceService(self.repo,state,state/"backups");backup=maintenance.create_backup("test");copy=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:
            self.assertEqual(copy.execute("SELECT count(*) FROM conversation_requests").fetchone()[0],1);self.assertEqual(copy.execute("SELECT status FROM conversation_publications").fetchone()[0],"SUCCEEDED");self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        finally:copy.close()


if __name__=="__main__":unittest.main()
