from __future__ import annotations

import json
import tempfile
import unittest
import uuid
import sqlite3
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.github_labels import LABELS, aggregate_plan_state
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.sqlite import SQLiteRepository
from vibecoder.workflows_v1 import WorkflowService

NOW="2026-11-30T10:00:00+00:00"


class Identity:
    def credential_for_internal_use(self):return "synthetic",{"github_user_id":7}


class API:
    def __init__(self):
        self.labels=set();self.events=[];self.comments_data=[];self.posted=[];self.operations=[];self.next_id=500;self.issue_state="open"
    def issues(self,*args):return [{"id":101,"number":1,"state":self.issue_state,"user":{"id":7},"title":"Feature","body":"Discuss feature","labels":[{"name":x} for x in sorted(self.labels)],"created_at":NOW,"updated_at":NOW}]
    def comments(self,*args):return list(self.comments_data)+list(self.posted)
    def issue_events(self,*args):return list(self.events)
    def ensure_label(self,t,r,n,c,d):self.operations.append(("ensure",n,c,d));return {"id":n,"name":n,"color":c,"description":d}
    def add_label(self,t,r,i,n):self.labels.add(n);self.operations.append(("add",n))
    def remove_label(self,t,r,i,n):self.labels.discard(n);self.operations.append(("remove",n))
    def post_comment(self,t,r,i,b):self.next_id+=1;row={"id":self.next_id,"user":{"id":7},"body":b,"created_at":NOW};self.posted.append(row);return row
    def pull_request(self,*a):return {"merged":False}
    def reviews(self,*a):return []
    def event(self,event_id,kind,label,actor=7,created="2026-11-30T20:00:00+00:00"):
        self.events.append({"id":event_id,"event":kind,"label":{"name":label},"actor":{"id":actor},"created_at":created})
        if kind=="labeled":self.labels.add(label)
        else:self.labels.discard(label)


class Workers:
    def __init__(self,repo):self.repo=repo;self.results=[];self.calls=[]
    def push(self,value):self.results.append(value)
    def execute_agent(self,**kwargs):
        self.calls.append(kwargs);value=self.results.pop(0);now=NOW
        self.repo.execute("INSERT OR IGNORE INTO plugins VALUES('fake','1','fake','{}',?)",(now,));self.repo.execute("INSERT OR IGNORE INTO workers VALUES('worker','fake','fake','1','READY','{}','/tmp/fake-m076',1,0,NULL,NULL,?,?)",(now,now))
        sid=str(uuid.uuid4());eid=str(uuid.uuid4());self.repo.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sid,kwargs["project_id"],kwargs["agent_id"],"worker",None,kwargs["purpose"],"context",None,"ACTIVE","{}",now,now));self.repo.execute("INSERT INTO provider_executions VALUES(?,?,?,?,'FINISHED','SUCCEEDED',NULL,NULL,?,'{}',?,?)",(eid,sid,"worker",kwargs["idempotency_key"],json.dumps({"text":json.dumps(value)}),now,now));return {"id":eid,"session_id":sid,"outcome":"SUCCEEDED","result_json":json.dumps({"text":json.dumps(value)})}


class GitHubLabelLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.repo=SQLiteRepository(Path(self.temp.name)/"db")
        self.repo.execute("INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",("repo",1,None,"owner","demo","owner/demo","main",NOW,NOW));self.repo.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",("project","demo","repo","main","a"*40,"ENABLED",NOW,NOW));self.repo.execute("INSERT INTO secret_metadata VALUES('secret','GITHUB_PAT','ref','ACTIVE',?,?)",(NOW,NOW));self.repo.execute("INSERT INTO github_identity VALUES(1,7,'owner','secret','ONLINE',?,?,'{}',0,NULL)",(NOW,NOW));self.repo.execute("INSERT INTO project_authorized_users VALUES('project',7,'owner',?,NULL)",(NOW,));self.main=AgentService(self.repo).create_main("project",actor="test");self.api=API();self.workers=Workers(self.repo);self.service=WorkflowService(self.repo,Identity(),self.workers,lambda:self.api)
    def tearDown(self):self.repo.close();self.temp.cleanup()
    @staticmethod
    def plan(description="Implementation"):
        return {"version":2,"objective":"Feature","description":description,"architecture_decisions":[],"agent_operations":[],"tasks":[{"id":"work","title":"Work","description":"Implement","agent":"main","dependencies":[],"acceptance":["Tests"]}]}
    def activate(self):self.api.event(1,"labeled","vibecoder:active");self.service.poll("project");return self.repo.query_one("SELECT id FROM issue_workflows")["id"]
    def propose(self):
        issue=self.activate();request=self.repo.query_one("SELECT id FROM conversation_requests WHERE kind='INTERPRET'")["id"];self.workers.push({"version":1,"intent":"PLAN","plan":self.plan()});self.service.interpret_message(request);plan=self.repo.query_one("SELECT * FROM plan_revisions ORDER BY revision DESC");self.service.publish_plan(plan["id"]);return issue,plan

    def test_exact_catalog_and_idempotent_provisioning(self):
        expected={"vibecoder:active":"5319E7","vibecoder:approve":"0E8A16","vibecoder:cancel":"B60205","vibecoder:planning":"1D76DB","vibecoder:awaiting-approval":"FBCA04","vibecoder:queued":"BFD4F2","vibecoder:working":"0052CC","vibecoder:awaiting-merge":"FBCA04","vibecoder:waiting-retry":"F9D0C4","vibecoder:blocked":"D93F0B","vibecoder:failed":"B60205","vibecoder:cancelling":"D93F0B","vibecoder:cancelled":"6E7781","vibecoder:completed":"0E8A16"}
        self.assertEqual({x.name:x.color for x in LABELS},expected);self.service.provision_labels("project",api=self.api,token="synthetic");self.service.provision_labels("project",api=self.api,token="synthetic");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM external_operations WHERE kind='GITHUB_LABEL_ENSURE'")["n"],len(LABELS))

    def test_activation_deactivation_and_reactivation_periods(self):
        issue=self.activate();self.assertIsNotNone(self.service._active_period(issue));self.assertTrue(any("está activada" in x["body"] for x in self.api.posted))
        self.api.event(2,"unlabeled","vibecoder:active",created="2026-11-30T21:00:00+00:00");self.service.poll("project");self.api.comments_data.append({"id":44,"user":{"id":7},"body":"inactive context","created_at":"2026-11-30T21:10:00+00:00"});before=len(self.workers.calls);self.service.poll("project");self.assertEqual(len(self.workers.calls),before);self.assertIsNone(self.service._active_period(issue))
        self.api.event(3,"labeled","vibecoder:active",created="2026-11-30T22:00:00+00:00");self.service.poll("project");self.assertEqual(self.service._active_period(issue)["generation"],2);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],1)

    def test_pre_activation_comments_are_context_not_individual_requests(self):
        self.api.comments_data.append({"id":40,"user":{"id":7},"body":"Earlier requirement","created_at":"2026-11-30T09:00:00+00:00"});self.activate();self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],1);self.assertEqual(self.repo.query_one("SELECT classification FROM conversation_message_classifications")["classification"],"INITIAL_CONTEXT")

    def test_label_approval_materializes_exact_published_revision_and_consumes_action(self):
        issue,plan=self.propose();self.api.event(10,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT plan_hash FROM approvals")["plan_hash"],plan["canonical_hash"]);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks")["n"],1);self.assertNotIn("vibecoder:approve",self.api.labels);self.assertEqual(self.repo.query_one("SELECT state FROM plan_cycles")["state"],"MATERIALIZED")
        self.assertTrue(any("issue1-t1 — Work — main" in x["body"] for x in self.api.posted))

    def test_approval_is_held_for_prior_uninterpreted_message_then_applied(self):
        issue,plan=self.propose();self.api.comments_data.append({"id":45,"user":{"id":7},"body":"Why this task?","created_at":"2099-01-01T09:00:00+00:00"});self.api.event(11,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM plan_label_actions")["state"],"HELD")
        request=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='45'")["id"];self.workers.push({"version":1,"intent":"ANSWER","response":"It is required."});self.service.interpret_message(request);self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM plan_label_actions")["state"],"APPLIED")

    def test_revision_request_before_approval_rejects_held_old_revision(self):
        issue,old=self.propose();self.api.comments_data.append({"id":47,"user":{"id":7},"body":"Revise this proposal","created_at":"2099-01-01T09:00:00+00:00"});self.api.event(14,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project");request=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='47'")["id"]
        self.workers.push({"version":1,"intent":"REVISE_PLAN","target_revision":old["revision"],"reason":"Requested change","plan":self.plan("Revised")});self.service.interpret_message(request);self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM plan_label_actions")["state"],"REJECTED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)

    def test_cancel_stops_pending_work_and_preserves_history(self):
        issue,plan=self.propose();self.api.event(12,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.api.event(13,"labeled","vibecoder:cancel",created="2099-01-01T11:00:00+00:00");self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT state FROM plan_cycles")["state"],"CANCELLED");self.assertEqual(self.repo.query_one("SELECT status FROM tasks")["status"],"CANCELLED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],1);self.assertNotIn("vibecoder:cancel",self.api.labels)

    def test_cancel_with_active_or_unknown_work_remains_cancelling_until_reconciled(self):
        issue,plan=self.propose();self.api.event(15,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project");task=self.repo.query_one("SELECT id FROM tasks");self.repo.execute("INSERT INTO task_runs VALUES('run',?,NULL,NULL,NULL,'branch',?,NULL,'PREPARING',?,?)",(task["id"],"a"*40,NOW,NOW));self.repo.execute("INSERT INTO recovery_barriers VALUES('barrier','ambiguous','ACTIVE',?,NULL,NULL)",(NOW,));self.api.event(16,"labeled","vibecoder:cancel",created="2099-01-01T11:00:00+00:00");self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM plan_cycles")["state"],"CANCELLING")
        self.repo.execute("UPDATE task_runs SET status='SUCCEEDED',updated_at=? WHERE id='run'",(NOW,));self.repo.execute("UPDATE recovery_barriers SET status='CLEARED',cleared_at=?,cleared_by='test' WHERE id='barrier'",(NOW,));self.service.reconcile_issue_labels(issue,api=self.api,token="synthetic",observed=set(self.api.labels));self.assertEqual(self.repo.query_one("SELECT state FROM plan_cycles")["state"],"CANCELLED")

    def test_successive_plan_has_independent_identity_after_cancellation(self):
        issue,first=self.propose();self.api.event(20,"labeled","vibecoder:cancel",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.api.comments_data.append({"id":46,"user":{"id":7},"body":"Create a new plan","created_at":"2099-01-01T11:00:00+00:00"});self.service.poll("project");request=self.repo.query_one("SELECT q.id FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='46'")["id"];self.workers.push({"version":1,"intent":"PLAN","plan":self.plan("Second")});self.service.interpret_message(request)
        cycles=self.repo.query_all("SELECT id,state FROM plan_cycles ORDER BY sequence");self.assertEqual(len(cycles),2);self.assertEqual(cycles[0]["state"],"CANCELLED");self.assertNotEqual(cycles[0]["id"],cycles[1]["id"])

    def test_unauthorized_label_event_and_snapshot_do_not_authorize(self):
        self.api.event(30,"labeled","vibecoder:active",actor=99);self.service.poll("project");self.assertIsNone(self.repo.query_one("SELECT * FROM issue_activation_periods"));self.assertEqual(self.repo.query_one("SELECT processing_state FROM github_label_events")["processing_state"],"REJECTED")

    def test_approval_while_inactive_is_rejected_and_never_transferred(self):
        issue,plan=self.propose();self.api.event(31,"unlabeled","vibecoder:active",created="2099-01-01T09:00:00+00:00");self.api.event(32,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT state FROM plan_label_actions")["state"],"REJECTED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)

    def test_simultaneous_approve_and_cancel_are_ambiguous_and_safe(self):
        issue,plan=self.propose();self.api.event(33,"labeled","vibecoder:approve",created="2099-01-01T10:00:00+00:00");self.api.event(34,"labeled","vibecoder:cancel",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.assertEqual({x["state"] for x in self.repo.query_all("SELECT state FROM plan_label_actions")},{"AMBIGUOUS"});self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0);self.assertEqual(self.repo.query_one("SELECT state FROM plan_cycles")["state"],"PROPOSED")

    def test_old_commands_are_only_conversational_text(self):
        self.activate();self.api.comments_data.extend([{"id":50,"user":{"id":7},"body":"/vibecoder plan","created_at":"2026-12-01T01:00:00+00:00"},{"id":51,"user":{"id":7},"body":"/vibecoder approve "+"a"*64,"created_at":"2026-12-01T01:01:00+00:00"}]);self.service.poll("project");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],3);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)

    def test_aggregate_precedence_and_reconciliation_preserve_foreign_labels(self):
        self.assertEqual(aggregate_plan_state({"state":"CANCELLING"},[],[]),"vibecoder:cancelling");self.assertEqual(aggregate_plan_state({"state":"MATERIALIZED"},[{"status":"RUNNING"}],[]),"vibecoder:working");self.assertEqual(aggregate_plan_state({"state":"MATERIALIZED"},[{"status":"COMPLETED"}],[{"status":"OPEN"}]),"vibecoder:awaiting-merge");self.assertEqual(aggregate_plan_state({"state":"MATERIALIZED"},[{"status":"COMPLETED"}],[{"status":"MERGED"}]),"vibecoder:completed")
        issue=self.activate();self.api.labels|={"bug","vibecoder:completed"};result=self.service.reconcile_issue_labels(issue,api=self.api,token="synthetic",observed=set(self.api.labels));self.assertIn("bug",self.api.labels);self.assertNotIn("vibecoder:completed",self.api.labels);self.assertIn("vibecoder:active",result["desired"])

    def test_closed_completed_issue_auto_deactivates_without_processing_later_comment(self):
        issue,plan=self.propose();cycle=self.repo.query_one("SELECT id FROM plan_cycles")
        self.repo.execute("UPDATE plan_cycles SET state='COMPLETED',updated_at=? WHERE id=?",(NOW,cycle["id"]))
        self.api.labels|={"vibecoder:completed"};self.api.issue_state="closed"
        self.api.comments_data.append({"id":70,"user":{"id":7},"body":"closed follow-up","created_at":"2026-12-01T02:00:00+00:00"})
        requests=self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"]
        self.service.poll("project")
        self.assertIsNone(self.service._active_period(issue));self.assertNotIn("vibecoder:active",self.api.labels);self.assertIn("vibecoder:completed",self.api.labels)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM conversation_requests")["n"],requests)
        self.assertEqual(self.repo.query_one("SELECT classification FROM conversation_message_classifications WHERE message_id=(SELECT id FROM authorized_messages WHERE remote_id='70')")["classification"],"INACTIVE_CONTEXT")
        audit=self.repo.query_one("SELECT actor,operation,detail_json FROM audit_events WHERE operation='issue.conversation.auto_deactivate'")
        self.assertEqual(audit["actor"],"daemon");self.assertIn("ISSUE_CLOSED_COMPLETED",audit["detail_json"])

    def test_closed_incomplete_issue_remains_active(self):
        issue,plan=self.propose();self.api.issue_state="closed"
        self.api.comments_data.append({"id":71,"user":{"id":7},"body":"still active","created_at":"2026-12-01T02:00:00+00:00"})
        self.service.poll("project")
        self.assertIsNotNone(self.service._active_period(issue));self.assertIn("vibecoder:active",self.api.labels)
        self.assertIsNotNone(self.repo.query_one("SELECT 1 FROM conversation_requests q JOIN authorized_messages m ON m.id=q.message_id WHERE m.remote_id='71'"))

    def test_backup_preserves_activation_events_cycles_and_actions(self):
        issue,plan=self.propose();self.api.event(60,"labeled","vibecoder:cancel",created="2099-01-01T10:00:00+00:00");self.service.poll("project");self.repo.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','test',?,NULL)",(NOW,));root=Path(self.temp.name);backup=MaintenanceService(self.repo,root,root/"backups").create_backup("test");copy=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:
            self.assertEqual(copy.execute("SELECT count(*) FROM issue_activation_periods").fetchone()[0],1);self.assertEqual(copy.execute("SELECT count(*) FROM plan_cycles").fetchone()[0],1);self.assertEqual(copy.execute("SELECT state FROM plan_label_actions").fetchone()[0],"APPLIED");self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        finally:copy.close()


if __name__=="__main__":unittest.main()
