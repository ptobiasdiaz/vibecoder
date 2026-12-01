from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.control_service import AuthorizationError, ControlService, LocalAuthorizer, PeerIdentity
from vibecoder.domain import WorkerStatus
from vibecoder.errors import ConflictError, OperationError
from vibecoder.hybrid_sessions import AgentLeaseService
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.plugin_registry import PluginRegistry
from vibecoder.sqlite import SQLiteRepository
from vibecoder.worker_runtime import DirectProcessLauncher
from vibecoder.workers import ProvisionedIdentity, WorkerService

NOW="2026-12-01T10:00:00+00:00"


class RetirementProvisioner:
    def __init__(self):self.calls=[];self.fail=None;self.block_started=None;self.release=None
    def prepare(self,worker_id,root,admin_gid):
        path=root/worker_id;path.mkdir(parents=True,mode=0o700);(path/"tmp").mkdir(mode=0o700)
        return ProvisionedIdentity("vibecoder-w-"+worker_id.replace("-","")[:12],path,"TEST",False)
    def retire(self,worker_id,unix_user,storage_path):
        self.calls.append((worker_id,unix_user,str(storage_path)))
        if self.block_started is not None:
            self.block_started.set();self.release.wait(5)
        if self.fail:raise OperationError("simulated",details={"category":self.fail})
        expected=Path(storage_path).parent/worker_id
        if storage_path!=expected or storage_path.is_symlink():raise OperationError("unsafe",details={"category":"OWNERSHIP_CONFLICT"})
        if storage_path.exists():shutil.rmtree(storage_path)
        return {"storage_removed":True,"user_removed":True,"remote_credentials_revoked":False}


class WorkerRetirementTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.db=SQLiteRepository(self.root/"db")
        self.plugins=PluginRegistry(self.db);self.provisioner=RetirementProvisioner();self.workers=WorkerService(self.db,self.plugins,self.root/"workers",DirectProcessLauncher(),self.provisioner)
    def tearDown(self):self.workers.close();self.db.close();self.temp.cleanup()
    def add(self,name="fake-1"):return self.workers.add("fake",name,"test")
    def project_agent(self):
        self.db.execute("INSERT OR IGNORE INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",("repo",1,None,"owner","repo","owner/repo","main",NOW,NOW));self.db.execute("INSERT OR IGNORE INTO projects VALUES(?,?,?,?,?,?,?,?)",("project","repo","repo","main","a"*40,"ENABLED",NOW,NOW));return AgentService(self.db).create_main("project",actor="test")
    def active_execution(self,worker,outcome=None):
        agent=self.project_agent();session=self.workers.create_session("project",agent.id,"TASK","ctx",worker["id"]);eid=str(uuid.uuid4())
        state="FINISHED" if outcome else "RUNNING";self.db.execute("INSERT INTO provider_executions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(eid,session["id"],worker["id"],"exec:"+eid,state,outcome,None,None,"{}","{}",NOW,NOW));self.db.execute("UPDATE workers SET active_executions=? WHERE id=?",(0 if outcome else 1,worker["id"]));return agent,session,eid

    def test_scenario_a_immediate_retirement_and_idempotency(self):
        worker=self.add();result=self.workers.remove("fake-1","admin");self.assertEqual(result["status"],"RETIRED");self.assertEqual(result["retirement_state"],"COMPLETED");self.assertEqual(len(self.provisioner.calls),1)
        repeated=self.workers.remove(worker["id"],"admin");self.assertFalse(repeated["changed"]);self.assertEqual(len(self.provisioner.calls),1)
        with self.assertRaises(ConflictError):self.add("fake-1")

    def test_scenario_b_active_execution_drains_and_other_worker_remains_selectable(self):
        first=self.add();second=self.add("fake-2");agent,session,eid=self.active_execution(first);pending=self.workers.remove(first["id"],"admin");self.assertEqual(pending["status"],"DRAINING");self.assertEqual(self.workers.select().worker.id,second["id"])
        self.db.execute("UPDATE provider_executions SET state='FINISHED',outcome='SUCCEEDED' WHERE id=?",(eid,));self.db.execute("UPDATE workers SET active_executions=0 WHERE id=?",(first["id"],));self.assertEqual(self.workers.progress_retirement(first["id"])["status"],"RETIRED");self.assertIsNotNone(self.db.query_one("SELECT * FROM provider_executions WHERE id=?",(eid,)))

    def test_scenario_c_agent_history_and_native_handle_survive_as_unavailable(self):
        worker=self.add();agent=self.project_agent();lease=AgentLeaseService(self.db).acquire(agent.id,operation_type="TEST",operation_key="one");assigned=AgentLeaseService(self.db).assign(lease["id"],lease["lease_token"],lease["generation"],worker["id"])
        self.db.execute("INSERT INTO native_session_handles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",("handle",agent.id,"project","fake",worker["id"],"native",0,"valid",1,"compat","AVAILABLE","CURRENT",lease["id"],lease["generation"],"{}",NOW,None,None,None))
        AgentLeaseService(self.db).finish(lease["id"],lease["lease_token"],lease["generation"],outcome="SUCCEEDED",reason="done");self.workers.remove(worker["id"],"admin");handle=self.db.query_one("SELECT * FROM native_session_handles WHERE id='handle'")
        self.assertEqual((handle["availability"],handle["logical_status"]),("UNAVAILABLE","INVALID"));self.assertEqual(AgentService(self.db).get(agent.id).id,agent.id);self.assertIsNotNone(self.db.query_one("SELECT * FROM agent_execution_leases WHERE id=?",(lease["id"],)))

    def test_scenario_d_unknown_blocks_restart_and_resumes_after_reconciliation(self):
        worker=self.add();agent,session,eid=self.active_execution(worker,"UNKNOWN");pending=self.workers.remove(worker["id"],"admin");self.assertEqual(pending["retirement_state"],"WAITING");self.assertIn("PROVIDER_EXECUTION",{x["kind"] for x in pending["retirement_blockers"]})
        restarted=WorkerService(self.db,self.plugins,self.root/"workers",DirectProcessLauncher(),self.provisioner);self.assertEqual(restarted.get(worker["id"])["status"],"DRAINING");self.db.execute("UPDATE provider_executions SET outcome='FAILED' WHERE id=?",(eid,));self.assertEqual(restarted.progress_retirement(worker["id"])["status"],"RETIRED");restarted.close()

    def test_scenario_e_assignment_and_draining_have_safe_transactional_orders(self):
        worker=self.add();agent=self.project_agent();leases=AgentLeaseService(self.db);lease=leases.acquire(agent.id,operation_type="TEST",operation_key="race");barrier=threading.Barrier(2);outcomes=[]
        def assign():
            db=SQLiteRepository(self.root/"db");barrier.wait()
            try:AgentLeaseService(db).assign(lease["id"],lease["lease_token"],lease["generation"],worker["id"]);outcomes.append("ASSIGNED")
            except ConflictError:outcomes.append("REJECTED")
            finally:db.close()
        def remove():
            db=SQLiteRepository(self.root/"db");service=WorkerService(db,PluginRegistry(db),self.root/"workers",DirectProcessLauncher(),self.provisioner);barrier.wait();service.remove(worker["id"],"admin");service.close();db.close()
        threads=[threading.Thread(target=assign),threading.Thread(target=remove)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        current=self.db.query_one("SELECT status FROM workers WHERE id=?",(worker["id"],));active=self.db.query_one("SELECT status,worker_id FROM agent_execution_leases WHERE id=?",(lease["id"],))
        self.assertIn(outcomes[0],{"ASSIGNED","REJECTED"});self.assertIn(current["status"],{"DRAINING","RETIRED"})
        if outcomes[0]=="ASSIGNED":self.assertEqual((active["status"],active["worker_id"]),("ACTIVE",worker["id"]));self.assertEqual(current["status"],"DRAINING")
        else:self.assertEqual(active["status"],"RESERVED");self.assertEqual(current["status"],"RETIRED")

    def test_scenario_f_partial_cleanup_failure_is_persisted_and_retryable(self):
        worker=self.add();self.provisioner.fail="CLEANUP_TRANSIENT";blocked=self.workers.remove(worker["id"],"admin");self.assertEqual((blocked["status"],blocked["retirement_state"]),("DRAINING","BLOCKED"));self.assertEqual(blocked["retirement_error"],"CLEANUP_TRANSIENT")
        self.provisioner.fail=None;done=self.workers.progress_retirement(worker["id"]);self.assertEqual(done["status"],"RETIRED");self.assertEqual(len(self.provisioner.calls),2)

    def test_ambiguous_cleanup_transport_is_recorded_unknown_before_reconciliation(self):
        worker=self.add();self.provisioner.fail="LAUNCHER_UNAVAILABLE";blocked=self.workers.remove(worker["id"],"admin")
        step=self.db.query_one("SELECT status,error_category FROM worker_retirement_steps WHERE retirement_id=? AND phase='REMOVE_PRIVATE_RESOURCES'",(blocked["retirement_id"],))
        self.assertEqual((step["status"],step["error_category"]),("UNKNOWN","LAUNCHER_UNAVAILABLE"));self.assertEqual(blocked["status"],"DRAINING")
        self.provisioner.fail=None;self.assertEqual(self.workers.progress_retirement(worker["id"])["status"],"RETIRED")

    def test_scenario_g_last_worker_changes_capacity_without_losing_jobs(self):
        worker=self.add();self.db.execute("INSERT INTO scheduled_jobs VALUES('job',NULL,'POLL_PROJECT','project','p','PENDING',0,?,0,'pending',?,?)",(NOW,NOW,NOW));control=ControlService(self.db,LocalAuthorizer(9),plugins=self.plugins,workers=self.workers)
        self.workers.remove(worker["id"],"admin");self.assertEqual(control.status()["execution_capacity"],"NO_WORKER");self.assertEqual(self.db.query_one("SELECT state FROM scheduled_jobs WHERE id='job'")["state"],"PENDING");self.add("fake-2");self.assertEqual(control.status()["execution_capacity"],"AVAILABLE")

    def test_scenario_h_plan_cancellation_does_not_bypass_active_worker_barrier(self):
        worker=self.add();agent,session,eid=self.active_execution(worker);self.workers.remove(worker["id"],"admin");self.db.execute("INSERT INTO recovery_barriers VALUES('cancel','plan cancellation','ACTIVE',?,NULL,NULL)",(NOW,));self.assertEqual(self.workers.progress_retirement(worker["id"])["status"],"DRAINING")
        self.db.execute("UPDATE provider_executions SET state='FINISHED',outcome='CANCELLED' WHERE id=?",(eid,));self.db.execute("UPDATE workers SET active_executions=0 WHERE id=?",(worker["id"],));self.assertEqual(self.workers.progress_retirement(worker["id"])["status"],"RETIRED")

    def test_scenario_i_backup_preserves_pending_retirement(self):
        worker=self.add();agent,session,eid=self.active_execution(worker,"UNKNOWN");self.workers.remove(worker["id"],"admin");self.db.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','test',?,NULL)",(NOW,));backup=MaintenanceService(self.db,self.root,self.root/"backups").create_backup("test")
        import sqlite3
        copy=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:self.assertEqual(copy.execute("SELECT state FROM worker_retirements").fetchone()[0],"WAITING");self.assertEqual(copy.execute("SELECT status FROM workers").fetchone()[0],"DRAINING")
        finally:copy.close()

    def test_scenario_j_retired_worker_rejects_late_execution_and_keeps_identity(self):
        worker=self.add();agent,session,eid=self.active_execution(worker,"SUCCEEDED");self.workers.remove(worker["id"],"admin");self.assertIsNotNone(self.db.query_one("SELECT * FROM provider_sessions WHERE id=?",(session["id"],)))
        with self.assertRaises(ConflictError):self.workers.execute(session["id"],"late","late")
        self.assertEqual(self.workers.get(worker["id"])["unix_user"],"vibecoder-w-"+worker["id"].replace("-","")[:12])

    def test_scenario_k_unverifiable_resource_blocks_without_deletion(self):
        worker=self.add();path=Path(worker["storage_path"]);shutil.rmtree(path);path.symlink_to(self.root);blocked=self.workers.remove(worker["id"],"admin");self.assertEqual(blocked["retirement_state"],"BLOCKED");self.assertTrue(self.root.exists());self.assertEqual(blocked["retirement_error"],"OWNERSHIP_CONFLICT")

    def test_control_authorization_and_observability(self):
        worker=self.add();control=ControlService(self.db,LocalAuthorizer(9),plugins=self.plugins,workers=self.workers)
        with self.assertRaises(AuthorizationError):control.dispatch("worker.remove",{"worker":"fake-1"},PeerIdentity(1,100,100))
        result=control.dispatch("worker.remove",{"worker":"fake-1"},PeerIdentity(1,100,9));self.assertEqual(result["status"],"RETIRED");self.assertNotIn("secret",json.dumps(result).lower())

    def test_late_probe_cannot_return_draining_worker_to_ready(self):
        worker=self.add();agent,session,eid=self.active_execution(worker);self.workers.remove(worker["id"],"admin");self.workers._set_status(worker["id"],WorkerStatus.READY,None,frozenset());self.assertEqual(self.workers.get(worker["id"])["status"],"DRAINING")

    def test_concurrent_duplicate_removal_claims_cleanup_once(self):
        worker=self.add();other_db=SQLiteRepository(self.root/"db");other=WorkerService(other_db,PluginRegistry(other_db),self.root/"workers",DirectProcessLauncher(),self.provisioner)
        self.provisioner.block_started=threading.Event();self.provisioner.release=threading.Event();results=[]
        def remove_first():
            db=SQLiteRepository(self.root/"db");service=WorkerService(db,PluginRegistry(db),self.root/"workers",DirectProcessLauncher(),self.provisioner)
            try:results.append(service.remove(worker["id"],"admin-a"))
            finally:service.close();db.close()
        first=threading.Thread(target=remove_first)
        first.start();self.assertTrue(self.provisioner.block_started.wait(2));second=other.remove(worker["id"],"admin-b")
        self.assertEqual(second["status"],"DRAINING");self.assertFalse(second["changed"]);self.assertEqual(len(self.provisioner.calls),1)
        self.provisioner.release.set();first.join(5);self.assertFalse(first.is_alive());self.assertEqual(results[0]["status"],"RETIRED");self.assertEqual(len(self.provisioner.calls),1)
        other.close();other_db.close()


if __name__=="__main__":unittest.main()
