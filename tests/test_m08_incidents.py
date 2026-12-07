from __future__ import annotations

import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.domain import AgentOriginKind
from vibecoder.incidents import CAPACITY_NOTIFICATION_SECONDS, IncidentService
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.scheduler_v1 import PersistentScheduler
from vibecoder.sqlite import SQLiteRepository
from tests.test_m06_workflows_scheduler_maintenance import API, Identity, OfflineWorkflow, Workers

NOW="2026-01-01T00:00:00+00:00"


class IncidentNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.repo=SQLiteRepository(self.root/"db")
        self.repo.execute("INSERT INTO installation VALUES('install',?,?)",(NOW,NOW));self.repo.execute("INSERT INTO secret_metadata VALUES('secret','GITHUB_PAT','opaque','ACTIVE',?,?)",(NOW,NOW));self.repo.execute("INSERT INTO github_identity VALUES(1,7,'owner','secret','ONLINE',?,?,'{}',0,NULL)",(NOW,NOW));self.repo.execute("INSERT INTO github_repositories VALUES('repo',1,NULL,'owner','demo','owner/demo','main',?,?)",(NOW,NOW));self.repo.execute("INSERT INTO projects VALUES('project','demo','repo','main',?,'ENABLED',?,?)",("a"*40,NOW,NOW));agents=AgentService(self.repo);agents.create_main("project",actor="test");agents.create_specialist("project","implementer",name="Implementer",role="Implementación",responsibilities=("Implementar.",),exclusions=(),origin_kind=AgentOriginKind.INTERNAL,provenance={"actor":"test"});self.repo.execute("INSERT INTO project_authorized_users VALUES('project',7,'owner',?,NULL)",(NOW,));self.api=API();self.workflow=OfflineWorkflow(self.repo,Identity(),Workers(self.repo),lambda:self.api);self.incidents=IncidentService(self.repo,self.workflow)
        self.workflow.poll("project");issue=self.repo.query_one("SELECT id FROM issue_workflows");plan=self.workflow.generate_plan(issue["id"]);self.workflow.approve_plan(issue["id"],plan["canonical_hash"],7,"approval");self.task=self.repo.query_one("SELECT * FROM tasks");self.issue=issue
    def tearDown(self):self.repo.close();self.tmp.cleanup()

    def capacity_wait(self,state="WAITING"):
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('job','project','EXECUTE_TASK','task',?,'PENDING',20,?,0,'job-key',?,?)",(self.task["id"],NOW,NOW,NOW));self.repo.execute("""INSERT INTO capacity_waits VALUES('wait','job','project','task',?,'WORKER_CAPACITY','none','[]',?,?,?, ?,1,NULL,?)""",(self.task["id"],state,NOW,NOW,"2026-01-01T00:05:00+00:00",NOW))

    def test_short_capacity_wait_is_silent_and_threshold_opens_once(self):
        self.capacity_wait();before=tuple(self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"] for table in ("workflow_attempts","task_runs","provider_sessions","workspaces"));self.assertEqual(self.incidents.observe("2026-01-01T00:14:59+00:00"),{"opened":0,"resolved":0});self.assertEqual(self.incidents.observe("2026-01-01T00:15:00+00:00")["opened"],1)
        start=datetime(2026,1,1,tzinfo=timezone.utc)
        for check in range(1,289):self.incidents.observe((start+timedelta(minutes=5*check)).isoformat())
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM operational_incidents")["n"],1);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM notification_outbox")["n"],1)
        self.assertEqual(before,tuple(self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"] for table in ("workflow_attempts","task_runs","provider_sessions","workspaces")))

    def test_capacity_recovery_only_notifies_after_opening_was_published(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");notification=self.repo.query_one("SELECT id FROM notification_outbox");self.incidents.publish(notification["id"]);self.repo.execute("UPDATE capacity_waits SET state='RECOVERED',recovered_at=? WHERE id='wait'",("2026-01-01T00:16:00+00:00",));self.incidents.observe("2026-01-01T00:16:00+00:00")
        self.assertEqual(self.repo.query_one("SELECT state FROM operational_incidents")["state"],"RESOLVED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM notification_outbox")["n"],2)

    def test_resolved_before_delivery_supersedes_opening_without_recovery_noise(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");self.repo.execute("UPDATE capacity_waits SET state='RECOVERED' WHERE id='wait'");self.incidents.observe("2026-01-01T00:16:00+00:00")
        self.assertEqual(self.repo.query_one("SELECT state FROM notification_outbox")["state"],"SUPERSEDED");self.assertEqual(self.repo.query_one("SELECT count(*) n FROM notification_outbox")["n"],1)

    def test_publication_is_worker_independent_unicode_and_idempotent(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");nid=self.repo.query_one("SELECT id FROM notification_outbox")["id"];before=tuple(self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"] for table in ("provider_executions","provider_sessions","workflow_attempts","workspaces"));result=self.incidents.publish(nid);again=self.incidents.publish(nid);after=tuple(self.repo.query_one(f"SELECT count(*) n FROM {table}")["n"] for table in ("provider_executions","provider_sessions","workflow_attempts","workspaces"))
        self.assertEqual((result["state"],again["state"]),("PUBLISHED","PUBLISHED"));self.assertEqual(before,after);self.assertEqual(sum("Notificación automática" in body for body in self.api.posted),1);self.assertIn("capacidad",self.api.posted[-1])

    def test_lost_response_stays_unknown_and_reconciles_by_marker_without_repost(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");item=self.repo.query_one("SELECT * FROM notification_outbox");calls=[]
        def lost(*args):calls.append(args);raise OSError("lost")
        self.api.post_comment=lost;self.assertEqual(self.incidents.publish(item["id"])["state"],"UNKNOWN");self.assertTrue(self.workflow._is_own_publication(91,item["marker"]));self.assertEqual(self.incidents.publish(item["id"])["state"],"UNKNOWN");self.assertEqual(len(calls),1);self.api.comments=lambda *args:[{"id":91,"body":item["marker"]}];self.assertEqual(self.incidents.publish(item["id"])["state"],"PUBLISHED");self.assertEqual(len(calls),1)

    def test_confirmed_pre_send_failure_uses_bounded_retry_job(self):
        class PreSendFailure(RuntimeError):safe_to_retry=True;category="GITHUB_RATE_LIMIT"
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");item=self.repo.query_one("SELECT * FROM notification_outbox");self.api.post_comment=lambda *args:(_ for _ in ()).throw(PreSendFailure())
        result=self.incidents.publish(item["id"]);self.assertEqual((result["state"],result["error_category"]),("WAITING_RETRY","GITHUB_RATE_LIMIT"));self.assertIsNotNone(result["next_attempt_at"]);self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE kind='PUBLISH_NOTIFICATION'")["n"],2)

    def test_rate_limit_retry_after_is_respected_when_longer_than_default(self):
        class RateLimited(RuntimeError):
            safe_to_retry=True;category="GITHUB_RATE_LIMIT";retry_after=300
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");item=self.repo.query_one("SELECT * FROM notification_outbox");self.api.post_comment=lambda *args:(_ for _ in ()).throw(RateLimited())
        before=datetime.now(timezone.utc);result=self.incidents.publish(item["id"]);scheduled=datetime.fromisoformat(result["next_attempt_at"])
        self.assertGreaterEqual((scheduled-before).total_seconds(),299)

    def test_unknown_task_and_definitive_planning_failure_are_correlated(self):
        self.repo.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?",(self.task["id"],));self.repo.execute("INSERT INTO workflow_attempts(id,operation_kind,operation_id,attempt_number,status,failure_class,error_category,requested_by,created_at,updated_at) VALUES('attempt','TASK',?,1,'UNKNOWN','AMBIGUOUS','DAEMON_RESTART','test',?,?)",(self.task["id"],NOW,NOW));self.incidents.observe(NOW);self.incidents.observe(NOW)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM operational_incidents WHERE category='EXECUTION_UNKNOWN'")["n"],1)
        self.repo.execute("INSERT INTO planning_validation_operations VALUES('planning',?,'project','r','c','{}','FAILED',1,1,'[{\"code\":\"INVALID_AGENT_IDENTIFIER\"}]',NULL,NULL,'PLAN_VALIDATION_FAILED',?,?)",(self.issue["id"],NOW,NOW));self.incidents.observe(NOW);body=self.repo.query_one("SELECT payload FROM notification_outbox n JOIN operational_incidents i ON i.id=n.incident_id WHERE i.category='PLANNING_VALIDATION_FAILED'")["payload"];self.assertIn("INVALID_AGENT_IDENTIFIER",body);self.assertNotIn("traceback",body.lower())

    def test_new_capacity_episode_gets_new_identity(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");self.repo.execute("UPDATE capacity_waits SET state='RECOVERED' WHERE id='wait'");self.incidents.observe("2026-01-01T00:16:00+00:00");self.repo.execute("UPDATE capacity_waits SET state='WAITING',first_detected_at='2026-01-02T00:00:00+00:00' WHERE id='wait'");self.incidents.observe("2026-01-02T00:15:00+00:00");self.assertEqual([x["episode"] for x in self.repo.query_all("SELECT episode FROM operational_incidents ORDER BY episode")],[1,2])

    def test_execution_barrier_allows_notice_but_restore_barrier_blocks_it(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");self.repo.execute("INSERT INTO recovery_barriers VALUES('execution-barrier','ejecución incierta','ACTIVE',?,NULL,NULL)",(NOW,));scheduler=PersistentScheduler(self.repo,self.workflow,incidents=self.incidents);self.assertEqual(scheduler.cycle()["state"],"COMPLETED");self.assertEqual(self.repo.query_one("SELECT state FROM notification_outbox")["state"],"PUBLISHED")
        self.repo.execute("DELETE FROM recovery_barriers");self.repo.execute("UPDATE notification_outbox SET state='PENDING',remote_comment_id=NULL WHERE id=(SELECT id FROM notification_outbox)")
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('restore-job','project','PUBLISH_NOTIFICATION','notification',(SELECT id FROM notification_outbox),'PENDING',5,?,0,'restore-notification',?,?)",(NOW,NOW,NOW));self.repo.execute("INSERT INTO recovery_barriers VALUES('restore-barrier','restauración backup requiere reconciliación','ACTIVE',?,NULL,NULL)",(NOW,));self.assertIsNone(scheduler.cycle())

    def test_notification_backlog_does_not_displace_higher_priority_work(self):
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");notification=self.repo.query_one("SELECT id FROM notification_outbox")["id"]
        for number in range(25):
            self.repo.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',5,?,0,?,?,?)",(f"notice-{number}","project","PUBLISH_NOTIFICATION","notification",notification,NOW,f"notice-backlog-{number}",NOW,NOW))
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('urgent-reconcile','project','RECONCILE','project','project','PENDING',20,?,0,'urgent-reconcile',?,?)",(NOW,NOW,NOW))
        scheduler=PersistentScheduler(self.repo,self.workflow,incidents=self.incidents);claimed=scheduler._claim()
        self.assertNotEqual(claimed["kind"],"PUBLISH_NOTIFICATION");self.assertGreater(int(claimed["priority"]),5)

    def test_sustained_notifications_cannot_starve_lower_priority_job_families(self):
        scheduler=PersistentScheduler(self.repo,self.workflow,incidents=self.incidents)
        families=("POLL_PROJECT","EXECUTE_TASK","INTERPRET_MESSAGE","GENERATE_PLAN",
                  "RECONCILE","PUBLISH_PR","APPLY_CORRECTION","CANCEL_PLAN")
        for ordinal,kind in enumerate(families):
            with self.subTest(kind=kind):
                self.repo.execute("DELETE FROM job_leases")
                self.repo.execute("DELETE FROM capacity_waits")
                self.repo.execute("DELETE FROM scheduled_jobs")
                for burst in range(scheduler.NOTIFICATION_BURST_LIMIT):
                    jid=f"completed-notice-{ordinal}-{burst}"
                    stamp=f"2027-01-01T00:{ordinal:02d}:{burst:02d}+00:00"
                    self.repo.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'COMPLETED',5,?,1,?,?,?)",
                        (jid,"project","PUBLISH_NOTIFICATION","notification",jid,NOW,f"completed-notice-key-{ordinal}-{burst}",stamp,stamp))
                self.repo.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',5,?,0,?,?,?)",
                    (f"pending-notice-{ordinal}","project","PUBLISH_NOTIFICATION","notification",f"notice-{ordinal}",NOW,f"pending-notice-key-{ordinal}",NOW,NOW))
                jid=f"fair-{ordinal}"
                self.repo.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',0,?,0,?,?,?)",
                    (jid,"project",kind,"test",jid,NOW,f"fair-key-{ordinal}",NOW,NOW))
                claimed=scheduler._claim()
                self.assertEqual(claimed["id"],jid)
                scheduler._finish(claimed,"COMPLETED",None)

    def test_official_backup_preserves_incident_outbox_and_payload_hash(self):
        import sqlite3
        self.capacity_wait();self.incidents.observe("2026-01-01T00:15:00+00:00");expected=self.repo.query_one("SELECT id,payload_hash,state FROM notification_outbox");self.repo.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','test',?,NULL)",(NOW,));backup=MaintenanceService(self.repo,self.root).create_backup("test");copy=sqlite3.connect(Path(backup["path"])/"vibecoder.db");copy.row_factory=sqlite3.Row
        try:
            self.assertEqual(dict(copy.execute("SELECT id,payload_hash,state FROM notification_outbox").fetchone()),expected);self.assertEqual(copy.execute("SELECT count(*) FROM operational_incidents").fetchone()[0],1)
        finally:copy.close()


if __name__=="__main__":unittest.main()
