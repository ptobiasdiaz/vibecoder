from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from vibecoder.agent_service import AgentService
from vibecoder.control_service import AuthorizationError, ControlService, LocalAuthorizer, PeerIdentity
from vibecoder.errors import ConflictError, ValidationError
from vibecoder.multi_agent_plans import MultiAgentPlanService, canonical_json
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.recovery import RecoveryService
from vibecoder.hybrid_sessions import AgentLeaseService
from vibecoder.sqlite import DatabaseKind, SQLiteRepository, classify_database
from vibecoder.workflows_v1 import WorkflowService

NOW="2026-12-06T12:00:00+00:00"


class Identity:
    def credential_for_internal_use(self): return "synthetic",{"github_user_id":7}


class ProcessObserver:
    def __init__(self, repository, observations):
        self.repository=repository;self.observations=list(observations);self.progress_calls=0
    def inspect_processes(self, _worker_id):
        if len(self.observations)>1:return self.observations.pop(0)
        return self.observations[0]
    def progress_retirements(self):
        self.progress_calls+=1
        remaining=self.repository.query_one("SELECT count(*) n FROM provider_sessions WHERE worker_id='worker' AND status IN ('CREATING','UNKNOWN')")["n"]
        if not remaining:self.repository.execute("UPDATE workers SET status='RETIRED' WHERE id='worker'")
        return []


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.db=SQLiteRepository(self.root/"db")
        self.db.execute("INSERT INTO github_repositories VALUES('repo',1,NULL,'owner','demo','owner/demo','main',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO projects VALUES('project','demo','repo','main',?,'ENABLED',?,?)",("a"*40,NOW,NOW))
        self.db.execute("INSERT INTO issue_workflows VALUES('issue','project',1,1,'PLANNING',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO project_authorized_users VALUES('project',7,'owner',?,NULL)",(NOW,))
        self.agent=AgentService(self.db).create_main("project",actor="fixture")
        plans=MultiAgentPlanService(self.db);value={"version":2,"objective":"Build","description":"Approved","architecture_decisions":[],"agent_operations":[],"tasks":[{"id":"work","title":"Work","description":"Implement","agent":"main","dependencies":[],"acceptance":["Pass"]}]}
        validated=plans.validate("project",value);encoded=canonical_json(validated.canonical);digest=hashlib.sha256(encoded.encode()).hexdigest();catalog,cdigest=plans.catalog("project")
        self.db.execute("INSERT INTO plan_cycles VALUES('cycle','issue',1,'PROPOSED',NULL,?,?)",(NOW,NOW))
        self.plan_id=str(uuid.uuid4())
        self.db.execute("INSERT INTO plan_revisions VALUES(?,'issue',1,'PROPOSED',?,?,2,?,?,?)",(self.plan_id,digest,encoded,cdigest,canonical_json(catalog),NOW))
        self.db.execute("INSERT INTO plan_revision_cycles VALUES(?,'cycle',1,'ELIGIBLE')",(self.plan_id,))
        WorkflowService(self.db,Identity(),object()).approve_plan("issue",digest,7,"event")
        self.db.execute("UPDATE plan_cycles SET state='MATERIALIZED' WHERE id='cycle'")
        self.task=self.db.query_one("SELECT * FROM tasks")
        self.recovery=RecoveryService(self.db)
    def tearDown(self): self.db.close();self.temp.cleanup()

    def uncertain(self, *, category="WORKER_UNAVAILABLE", provider_reference=None, external_unknown=False, worker_status="READY"):
        self.db.execute("INSERT INTO plugins VALUES('fake','1','fake','{}',?)",(NOW,))
        self.db.execute("INSERT INTO workers VALUES('worker','worker','fake','1',?, '{}','/tmp/synthetic-worker',1,0,NULL,NULL,?,?)",(worker_status,NOW,NOW))
        self.db.execute("INSERT INTO worker_approval_policies VALUES('worker','manual',?)",(NOW,))
        self.db.execute("INSERT INTO provider_sessions VALUES('session','project',?,'worker',NULL,'TASK','ctx',NULL,'UNKNOWN','{}',?,?)",(self.agent.id,NOW,NOW))
        self.db.execute("INSERT INTO provider_executions VALUES('execution','session','worker','exec-key','FINISHED','UNKNOWN',?,?, '{}','{}',?,?)",(provider_reference,category,NOW,NOW))
        self.db.execute("INSERT INTO workflow_attempts(id,operation_kind,operation_id,attempt_number,provider_execution_id,status,failure_class,error_category,requested_by,created_at,updated_at,session_id) VALUES('attempt','TASK',?,1,'execution','UNKNOWN','AMBIGUOUS',?,'fixture',?,?, 'session')",(self.task["id"],category,NOW,NOW))
        self.db.execute("INSERT INTO task_runs VALUES('run',?,NULL,'session','execution',?,'base',NULL,'UNKNOWN',?,?)",(self.task["id"],self.task["canonical_branch"],NOW,NOW))
        self.db.execute("UPDATE tasks SET status='BLOCKED' WHERE id=?",(self.task["id"],))
        self.db.execute("INSERT INTO agent_fencing_counters VALUES(?,1,?)",(self.agent.id,NOW))
        self.db.execute("INSERT INTO agent_execution_leases VALUES('lease',?,'project',1,'secret-token','TASK','task', 'attempt','worker','execution','UNKNOWN',?,?,?,NULL,'AMBIGUOUS')",(self.agent.id,NOW,NOW,NOW))
        self.db.execute("INSERT INTO recovery_barriers VALUES('barrier','ejecución de tarea incierta execution','ACTIVE',?,NULL,NULL)",(NOW,))
        if external_unknown:self.db.execute("INSERT INTO external_operations VALUES('external','GIT_PUSH','task',?,'external-key','hash','UNKNOWN',NULL,'{}',?,?)",(self.task["id"],NOW,NOW))

    def test_new_database_is_v10_and_has_immutable_audit(self):
        self.assertEqual(self.db.schema_version,15);self.assertEqual(self.db.integrity_check(),["ok"])
        self.assertEqual(list(self.db.connection.execute("PRAGMA foreign_key_check")),[])

    def test_migrates_historical_v9_atomically_and_preserves_unknown(self):
        path=self.root/"historical";con=sqlite3.connect(path)
        try:con.executescript((Path(__file__).parents[1]/"vibecoder/migrations/0009_schema.sql").read_text())
        finally:con.close()
        self.assertEqual(classify_database(path),DatabaseKind.MIGRATABLE)
        migrated=SQLiteRepository(path)
        self.assertEqual(migrated.schema_version,15);self.assertIsNotNone(migrated.query_one("SELECT name FROM sqlite_master WHERE name='administrative_resolutions'"));migrated.close()

    def test_failed_migration_rolls_back_without_partial_schema(self):
        path=self.root/"failure-v9";con=sqlite3.connect(path)
        try:con.executescript((Path(__file__).parents[1]/"vibecoder/migrations/0009_schema.sql").read_text())
        finally:con.close()
        bad=self.root/"bad-migration.sql";bad.write_text("BEGIN IMMEDIATE; CREATE TABLE partial(id); SELECT * FROM missing; COMMIT;",encoding="utf-8")
        with patch("vibecoder.sqlite.MIGRATION_9_10_FILE",bad):
            with self.assertRaises(sqlite3.DatabaseError):SQLiteRepository(path)
        check=sqlite3.connect(path)
        try:
            self.assertEqual(check.execute("SELECT schema_version FROM schema_metadata").fetchone()[0],9)
            self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='partial'").fetchone())
        finally:check.close()

    def test_v9_migration_preserves_populated_unknown_rows(self):
        self.uncertain();path=self.root/"populated-v9"
        target=sqlite3.connect(path)
        try:self.db.connection.backup(target)
        finally:target.close()
        con=sqlite3.connect(path)
        try:
            con.execute("PRAGMA foreign_keys=OFF");con.execute("DROP TABLE workspace_restorations");con.execute("DROP TABLE execution_phase_evidence");con.execute("DROP TABLE runtime_result_handoffs");con.execute("DROP TABLE temporal_event_holds");con.execute("DROP TABLE temporal_diagnostics");con.execute("ALTER TABLE workflow_publications DROP COLUMN remote_created_at");con.execute("DROP TABLE notification_outbox");con.execute("DROP TABLE operational_incidents");con.execute("DROP TABLE planning_validation_proposals");con.execute("DROP TABLE planning_validation_operations")
            for column in ("planning_context_json","invalid_plan_json","planning_diagnostics_json","planning_correction_count"):
                con.execute(f"ALTER TABLE conversation_requests DROP COLUMN {column}")
            con.execute("DROP TABLE worker_capacity_reservations");con.execute("DROP TABLE capacity_waits");con.execute("DROP TABLE administrative_resolution_checks");con.execute("DROP TABLE administrative_resolutions")
            con.execute("ALTER TABLE schema_metadata RENAME TO metadata_v10")
            con.execute("CREATE TABLE schema_metadata(singleton INTEGER PRIMARY KEY CHECK(singleton=1),schema_version INTEGER NOT NULL CHECK(schema_version=9),product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2'))")
            con.execute("INSERT INTO schema_metadata VALUES(1,9,'vibecoder-0.0.2')");con.execute("DROP TABLE metadata_v10");con.commit()
        finally:con.close()
        migrated=SQLiteRepository(path)
        self.assertEqual(migrated.query_one("SELECT status FROM workflow_attempts WHERE id='attempt'")["status"],"UNKNOWN")
        self.assertEqual(migrated.query_one("SELECT outcome FROM provider_executions WHERE id='execution'")["outcome"],"UNKNOWN")
        self.assertEqual(migrated.query_one("SELECT status FROM recovery_barriers WHERE id='barrier'")["status"],"ACTIVE");migrated.close()

    def test_inspection_is_redacted_and_has_no_side_effects(self):
        self.uncertain();before=self.db.connection.total_changes;view=self.recovery.inspect_task(self.task["visible_ref"])
        self.assertEqual(self.db.connection.total_changes,before);self.assertNotIn("secret-token",str(view));self.assertTrue(view["actions"]["reconcile"]["allowed"])
        self.assertEqual({x["state"] for x in view["evidence"]},{"CONFIRMED","NOT_CONFIRMED","NOT_APPLICABLE"})

    def test_uninspectable_correlated_workspace_blocks_recovery(self):
        self.uncertain()
        missing=self.root/"missing-workspace"
        self.db.execute("INSERT INTO workspaces VALUES('workspace','project','TASK',?,'main','base','READY',?,?)",(str(missing),NOW,NOW))
        self.db.execute("UPDATE task_runs SET workspace_id='workspace' WHERE id='run'")
        self.db.execute("UPDATE workflow_attempts SET workspace_id='workspace' WHERE id='attempt'")
        self.db.execute("UPDATE provider_sessions SET workspace_id='workspace' WHERE id='session'")
        result=self.recovery.reconcile_task(self.task["id"],"admin")
        self.assertEqual(result["result"],"UNCHANGED_UNKNOWN")
        local=next(item for item in result["inspection"]["evidence"] if item["kind"]=="LOCAL_GIT")
        self.assertEqual(local["state"],"UNKNOWN")

    def test_visible_reference_ambiguity_is_rejected(self):
        self.db.execute("INSERT INTO github_repositories VALUES('r2',2,NULL,'other','demo','other/demo','main',?,?)",(NOW,NOW));self.db.execute("INSERT INTO projects VALUES('p2','other','r2','main','b','ENABLED',?,?)",(NOW,NOW));a=AgentService(self.db).create_main("p2",actor="x")
        self.db.execute("INSERT INTO issue_workflows VALUES('i2','p2',2,1,'PLANNING',?,?)",(NOW,NOW));self.db.execute("INSERT INTO plan_cycles VALUES('c2','i2',1,'MATERIALIZED',NULL,?,?)",(NOW,NOW));self.db.execute("INSERT INTO plan_revisions VALUES('p2plan','i2',1,'APPROVED','h','{}',2,'d','{}',?)",(NOW,));self.db.execute("INSERT INTO plan_revision_cycles VALUES('p2plan','c2',1,'ELIGIBLE')");self.db.execute("INSERT INTO issue_task_counters VALUES('i2',1,?)",(NOW,));self.db.execute("INSERT INTO tasks VALUES('t2','p2plan','i2','x',1,'issue1-t1','X','vibecoder/issue1-p1-t1','issue1-t1: X',?,1,'x','[]','PENDING',?,?)",(a.id,NOW,NOW))
        with self.assertRaisesRegex(ConflictError,"ambiguo"):self.recovery.inspect_task("issue1-t1")

    def test_automatic_pre_provider_reconciliation_schedules_fresh_attempt(self):
        self.uncertain();result=self.recovery.reconcile_task(self.task["id"],"admin")
        self.assertEqual(result["status"],"APPLIED");self.assertEqual(result["resolution"],"RETRY")
        self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE id=?",(self.task["id"],))["status"],"PENDING")
        self.assertEqual(self.db.query_one("SELECT state FROM scheduled_jobs WHERE source_id=?",(self.task["id"],))["state"],"PENDING")
        self.assertEqual(self.db.query_one("SELECT status FROM workflow_attempts WHERE id='attempt'")["status"],"FAILED")
        self.assertEqual(self.db.query_one("SELECT generation FROM agent_fencing_counters WHERE agent_id=?",(self.agent.id,))["generation"],2)
        self.assertEqual(self.db.query_one("SELECT status FROM recovery_barriers WHERE id='barrier'")["status"],"CLEARED")
        with self.assertRaises(ConflictError):AgentLeaseService(self.db).assert_fence("lease","secret-token",1,worker_id="worker",execution_id="execution")
        fresh=WorkflowService(self.db,Identity(),object())._begin_attempt("TASK",self.task["id"],"scheduler")
        self.assertEqual(fresh["attempt_number"],2)

    def test_ambiguous_remote_effect_rejects_resolution_and_audits_it(self):
        self.uncertain(external_unknown=True);result=self.recovery.resolve_task(self.task["id"],"retry","operator accepts history","admin","request")
        self.assertEqual(result["status"],"REJECTED");self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE id=?",(self.task["id"],))["status"],"BLOCKED")
        self.assertEqual(self.db.query_one("SELECT status FROM recovery_barriers WHERE id='barrier'")["status"],"ACTIVE")

    def test_active_or_unproven_execution_cannot_be_resolved(self):
        self.uncertain(category="NETWORK_UNKNOWN",provider_reference="native-turn")
        result=self.recovery.resolve_task(self.task["id"],"fail","cannot continue","admin","request")
        self.assertEqual((result["status"],result["error_category"]),("REJECTED","SAFETY_CHECK_FAILED"))

    def test_privileged_process_observation_allows_residual_unknown_resolution(self):
        self.uncertain(category="NETWORK_UNKNOWN",provider_reference="native-turn")
        observer=ProcessObserver(self.db,[{"identity_confirmed":True,"termination_confirmed":True,"active_unit_count":0,"process_count":0}])
        result=RecoveryService(self.db,workers=observer).resolve_task(self.task["id"],"retry","accepted residual uncertainty","admin","observed")
        self.assertEqual(result["status"],"APPLIED")
        check=self.db.query_one("SELECT source,evidence_state FROM administrative_resolution_checks WHERE resolution_id=? AND check_kind='TERMINATION'",(result["id"],))
        self.assertEqual((check["source"],check["evidence_state"]),("privileged_worker_inspection","CONFIRMED"))

    def test_process_observation_is_revalidated_and_active_process_rejects(self):
        self.uncertain(category="NETWORK_UNKNOWN",provider_reference="native-turn")
        observer=ProcessObserver(self.db,[
            {"identity_confirmed":True,"termination_confirmed":True,"active_unit_count":0,"process_count":0},
            {"identity_confirmed":True,"termination_confirmed":False,"active_unit_count":1,"process_count":1}])
        result=RecoveryService(self.db,workers=observer).resolve_task(self.task["id"],"retry","race-safe observation","admin","changed-observation")
        self.assertEqual(result["status"],"REJECTED")
        self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE id=?",(self.task["id"],))["status"],"BLOCKED")

    def test_retry_is_idempotent_by_request_key(self):
        self.uncertain();first=self.recovery.resolve_task(self.task["id"],"retry","accepted uncertainty","admin","same")
        second=self.recovery.resolve_task(self.task["id"],"retry","accepted uncertainty","admin","same")
        self.assertEqual(first["id"],second["id"]);self.assertEqual(self.db.query_one("SELECT count(*) n FROM scheduled_jobs WHERE source_id=?",(self.task["id"],))["n"],1)

    def test_fail_preserves_unknown_history(self):
        self.uncertain();result=self.recovery.resolve_task(self.task["id"],"fail","abandon safely","admin","fail")
        self.assertEqual(result["status"],"APPLIED");self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE id=?",(self.task["id"],))["status"],"FAILED")
        self.assertEqual(self.db.query_one("SELECT outcome FROM provider_executions WHERE id='execution'")["outcome"],"FAILED")
        self.assertEqual(result["uncertainty_residual"],1)
        check=self.db.query_one("SELECT id FROM administrative_resolution_checks WHERE resolution_id=?",(result["id"],))
        with self.assertRaises(ConflictError):
            self.db.execute("UPDATE administrative_resolution_checks SET reason='rewritten' WHERE id=?",(check["id"],))

    def test_cancel_has_plan_scope(self):
        self.uncertain();result=self.recovery.resolve_task(self.task["id"],"cancel","cancel approved work","admin","cancel")
        self.assertEqual(result["status"],"APPLIED");self.assertEqual(self.db.query_one("SELECT state FROM plan_cycles WHERE id='cycle'")["state"],"CANCELLED")
        self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE id=?",(self.task["id"],))["status"],"CANCELLED")

    def test_reason_and_resolution_validation(self):
        self.uncertain()
        with self.assertRaises(ValidationError):self.recovery.resolve_task(self.task["id"],"completed","x","admin","x")
        with self.assertRaises(ValidationError):self.recovery.resolve_task(self.task["id"],"retry"," ","admin","x")

    def test_administrative_reason_is_redacted_before_persistence(self):
        self.uncertain();secret="github_pat_"+("a"*32)
        result=self.recovery.resolve_task(self.task["id"],"fail",f"operator supplied {secret}","admin","redacted")
        self.assertNotIn(secret,result["reason"]);self.assertIn("[REDACTED]",result["reason"])

    def test_control_requires_administrator_even_for_inspection(self):
        self.uncertain();control=ControlService(self.db,LocalAuthorizer(9))
        with self.assertRaises(AuthorizationError):control.dispatch("task.inspect",{"task":self.task["id"]},PeerIdentity(1,100,100))
        result=control.dispatch("task.inspect",{"task":self.task["id"]},PeerIdentity(1,100,9));self.assertEqual(result["kind"],"TASK_RECOVERY_INSPECTION")

    def test_concurrent_resolution_has_single_effect(self):
        self.uncertain();barrier=threading.Barrier(2);out=[]
        def run():
            db=SQLiteRepository(self.root/"db");service=RecoveryService(db);barrier.wait()
            try:out.append(service.resolve_task(self.task["id"],"retry","race","admin","shared"))
            except ConflictError:out.append({"status":"CONFLICT"})
            finally:db.close()
        threads=[threading.Thread(target=run) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM administrative_resolutions")["n"],1)
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM scheduled_jobs WHERE source_id=?",(self.task["id"],))["n"],1)

    def test_pre_provider_session_reconciliation_invalidates_handle_and_execution(self):
        self.uncertain(worker_status="DRAINING")
        self.db.execute("INSERT INTO native_session_handles VALUES('handle',?,'project','fake','worker','native',0,'valid',1,'compat','AMBIGUOUS','CURRENT','lease',1,'{}',?,NULL,NULL,NULL)",(self.agent.id,NOW))
        view=self.recovery.inspect_session("session");self.assertTrue(view["reconcile_allowed"])
        result=self.recovery.reconcile_session("session","admin","session-request");self.assertEqual(result["status"],"APPLIED")
        self.assertEqual(self.db.query_one("SELECT status FROM provider_sessions WHERE id='session'")["status"],"INVALID")
        self.assertEqual(self.db.query_one("SELECT outcome FROM provider_executions WHERE id='execution'")["outcome"],"FAILED")
        self.assertEqual(self.db.query_one("SELECT availability FROM native_session_handles WHERE id='handle'")["availability"],"INVALID")

    def test_two_unknown_sessions_gate_durable_retirement_until_both_are_resolved(self):
        self.uncertain(category="NETWORK_UNKNOWN",provider_reference="turn-one",worker_status="DRAINING")
        self.db.execute("INSERT INTO provider_sessions VALUES('session-two','project',?,'worker',NULL,'CONVERSATION','ctx-two','native-two','UNKNOWN','{}',?,?)",(self.agent.id,NOW,NOW))
        self.db.execute("INSERT INTO provider_executions VALUES('execution-two','session-two','worker','exec-key-two','FINISHED','UNKNOWN','turn-two','NETWORK_UNKNOWN','{}','{}',?,?)",(NOW,NOW))
        observer=ProcessObserver(self.db,[{"identity_confirmed":True,"termination_confirmed":True,"active_unit_count":0,"process_count":0}])
        recovery=RecoveryService(self.db,workers=observer)
        first=recovery.resolve_session("session","historical execution cannot continue","admin","session-one")
        self.assertEqual(first["status"],"APPLIED");self.assertEqual(self.db.query_one("SELECT status FROM workers WHERE id='worker'")["status"],"DRAINING")
        second=recovery.resolve_session("session-two","second historical execution cannot continue","admin","session-two")
        self.assertEqual(second["status"],"APPLIED");self.assertEqual(self.db.query_one("SELECT status FROM workers WHERE id='worker'")["status"],"RETIRED")
        self.assertEqual(observer.progress_calls,2)

    def test_session_resolution_cannot_bypass_ambiguous_task_publication(self):
        self.uncertain(category="NETWORK_UNKNOWN",provider_reference="turn",external_unknown=True,worker_status="DRAINING")
        observer=ProcessObserver(self.db,[{"identity_confirmed":True,"termination_confirmed":True,"active_unit_count":0,"process_count":0}])
        result=RecoveryService(self.db,workers=observer).resolve_session("session","do not bypass publication","admin","blocked-session")
        self.assertEqual(result["status"],"REJECTED")
        self.assertEqual(self.db.query_one("SELECT status FROM provider_sessions WHERE id='session'")["status"],"UNKNOWN")

    def test_backup_restore_preserves_resolution_audit_and_fencing(self):
        self.uncertain();resolved=self.recovery.resolve_task(self.task["id"],"fail","archive uncertainty","admin","backup-resolution")
        self.db.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','admin',?,NULL)",(NOW,))
        maintenance=MaintenanceService(self.db,self.root,self.root/"backups");backup=maintenance.create_backup("admin")
        archived=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:
            self.assertEqual(archived.execute("SELECT status FROM administrative_resolutions WHERE id=?",(resolved["id"],)).fetchone()[0],"APPLIED")
            self.assertEqual(archived.execute("SELECT generation FROM agent_fencing_counters WHERE agent_id=?",(self.agent.id,)).fetchone()[0],2)
        finally:archived.close()
        maintenance.restore(backup["id"],"admin")
        self.assertEqual(self.db.query_one("SELECT status FROM administrative_resolutions WHERE id=?",(resolved["id"],))["status"],"APPLIED")
        self.assertIsNotNone(self.db.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE'"))


if __name__=="__main__":unittest.main()
