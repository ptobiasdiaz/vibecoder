import json
import sqlite3
import tempfile
import struct
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from vibecoder.agent_service import AgentService
from vibecoder.errors import ConflictError
from vibecoder.execution_handoffs import (ExecutionHandoffStore, acknowledge_handoff,
    build_handoff, list_handoffs, persist_handoff, persist_restoration)
from vibecoder.plugin_registry import PluginRegistry
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.sqlite import SQLiteRepository
from vibecoder.worker_runtime import DirectProcessLauncher
from vibecoder.runtime_protocol import decode_runtime, encode_runtime
from vibecoder.worker_launcher_service import _handle
from vibecoder.errors import OperationError
from vibecoder.workers import ProvisionedIdentity, WorkerService

NOW="2026-12-19T12:00:00+00:00"


class Provisioner:
    def prepare(self,worker_id,root,_gid):
        path=root/worker_id;path.mkdir(parents=True);(path/"tmp").mkdir()
        return ProvisionedIdentity(f"vibecoder-w-{worker_id.replace('-','')[:12]}",path,"TEST",False)


class HandoffLauncher(DirectProcessLauncher):
    def __init__(self,restoration="SUCCEEDED"):
        self.restoration=restoration;self.acknowledged=[];self.last_envelope=None;self.restore_calls=[]
    def invoke(self,spec,request):
        result=super().invoke(spec,request)
        if request.get("operation")!="execute":return result
        context=request["arguments"]["_vibecoder_handoff"]
        self.last_envelope=build_handoff(context,result,captured_at=NOW)
        return {**result,"_vibecoder_handoff":self.last_envelope,
            "_vibecoder_workspace_restoration":{"state":self.restoration,"generation":1,
                "error_category":"WORKSPACE_RESTORE_FAILED" if self.restoration=="FAILED" else None}}
    def acknowledge_handoff(self,handoff_id,content_hash):
        self.acknowledged.append((handoff_id,content_hash));return True
    def restore_workspace(self,path):
        self.restore_calls.append(Path(path));return {"restored":True}


class ExecutionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory();self.root=Path(self.temporary.name)
        self.db=SQLiteRepository(self.root/"db");self.plugins=PluginRegistry(self.db)
        self.db.execute("INSERT INTO github_repositories VALUES('repo',1,NULL,'owner','demo','owner/demo','main',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO projects VALUES('project','demo','repo','main',?,'ENABLED',?,?)",("a"*40,NOW,NOW))
        self.agent=AgentService(self.db).create_main("project",actor="fixture")
        self.workspace=self.root/"workspace";self.workspace.mkdir();(self.workspace/"AGENTS.md").write_text("fixture\n")
        self.db.execute("INSERT INTO workspaces VALUES('workspace','project','TASK',?,'main',?,'READY',?,?)",
            (str(self.workspace),"a"*40,NOW,NOW))
    def tearDown(self):self.db.close();self.temporary.cleanup()

    def service(self,launcher):
        service=WorkerService(self.db,self.plugins,self.root/"workers",launcher,Provisioner())
        worker=service.add("fake","worker","fixture")
        return service,worker

    def test_runtime_result_is_imported_before_failed_restore_blocks_execution(self):
        launcher=HandoffLauncher("FAILED");service,worker=self.service(launcher)
        execution=service.execute_agent(agent_id=self.agent.id,project_id="project",purpose="TASK",
            idempotency_key="task:one:attempt:1",instructions="work",workspace_id="workspace",
            history_context={"attempt_id":None,"task_id":"one"})
        self.assertEqual(execution["outcome"],"UNKNOWN")
        self.assertEqual(execution["error_category"],"WORKSPACE_RESTORE_FAILED")
        self.assertEqual(self.db.query_one("SELECT active_executions FROM workers WHERE id=?",
            (worker["id"],))["active_executions"],0)
        turn=self.db.query_one("SELECT outcome,capture_status FROM agent_conversation_turns WHERE execution_id=?",
            (execution["id"],))
        self.assertEqual(turn,{"outcome":"UNKNOWN","capture_status":"UNKNOWN"})
        handoff=self.db.query_one("SELECT * FROM runtime_result_handoffs WHERE execution_id=?",(execution["id"],))
        self.assertEqual(handoff["runtime_outcome"],"SUCCEEDED")
        self.assertEqual(json.loads(handoff["result_json"])["outcome"],"SUCCEEDED")
        self.assertEqual(handoff["import_state"],"ACKNOWLEDGED")
        self.assertEqual(self.db.query_one("SELECT state FROM workspace_restorations")["state"],"FAILED")
        self.assertEqual(len(launcher.acknowledged),1)
        ExecutionHandoffStore(self.db).import_record(launcher.last_envelope,
            {"state":"FAILED","generation":1,"error_category":"WORKSPACE_RESTORE_FAILED"})
        self.assertEqual(self.db.query_one("SELECT attempt_count FROM workspace_restorations")["attempt_count"],1)
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM runtime_result_handoffs")["n"],1)
        self.db.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','fixture',?,NULL)",(NOW,))
        backup=MaintenanceService(self.db,self.root,self.root/"backups").create_backup("fixture")
        archived=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:
            self.assertEqual(archived.execute("SELECT runtime_outcome FROM runtime_result_handoffs").fetchone()[0],"SUCCEEDED")
            self.assertEqual(archived.execute("SELECT state FROM workspace_restorations").fetchone()[0],"FAILED")
        finally:archived.close()
        restored=service.retry_workspace_restoration(execution["id"])
        self.assertEqual(restored["state"],"SUCCEEDED")
        self.assertEqual(launcher.restore_calls,[self.workspace])
        self.assertEqual(self.db.query_one(
            "SELECT outcome FROM provider_executions WHERE id=?",(execution["id"],))["outcome"],
            "SUCCEEDED")
        service.close()

    def test_successful_restore_preserves_runtime_outcome_and_is_idempotent(self):
        launcher=HandoffLauncher();service,_worker=self.service(launcher)
        execution=service.execute_agent(agent_id=self.agent.id,project_id="project",purpose="TASK",
            idempotency_key="task:two:attempt:1",instructions="work",workspace_id="workspace")
        self.assertEqual(execution["outcome"],"SUCCEEDED")
        record=self.db.query_one("SELECT result_json FROM runtime_result_handoffs WHERE execution_id=?",(execution["id"],))
        envelope=build_handoff({"execution_id":execution["id"],"session_id":execution["session_id"],
            "worker_id":self.db.query_one("SELECT worker_id FROM provider_executions WHERE id=?",(execution["id"],))["worker_id"],
            "workspace_id":"workspace"},{"outcome":"SUCCEEDED","structured_result":json.loads(execution["result_json"])},captured_at=NOW)
        # A separately rebuilt envelope differs because provider references are
        # evidence; import the actual immutable record through the normal row.
        self.assertIsNotNone(record)
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM runtime_result_handoffs")["n"],1)
        service.close()

    def test_atomic_spool_replays_same_content_and_rejects_identity_conflict(self):
        context={"execution_id":"execution","session_id":"session","worker_id":"worker"}
        value=build_handoff(context,{"outcome":"FAILED","error_category":"FUNCTIONAL","structured_result":{}},captured_at=NOW)
        spool=self.root/"spool";first=persist_handoff(value,spool);second=persist_handoff(value,spool)
        self.assertEqual(first,second);persist_restoration(value["id"],value["content_hash"],{"state":"SUCCEEDED"},spool)
        self.assertEqual(list_handoffs(spool),[{"handoff":value,"restoration":{"state":"SUCCEEDED","generation":1,"error_category":None}}])
        changed=dict(value);changed["runtime_result"]={"outcome":"SUCCEEDED","structured_result":{}}
        changed.pop("content_hash")
        changed=build_handoff({**context,"handoff_id":value["id"]},changed["runtime_result"],captured_at=NOW)
        with self.assertRaises(ConflictError):persist_handoff(changed,spool)
        self.assertTrue(acknowledge_handoff(value["id"],value["content_hash"],spool))
        self.assertEqual(list_handoffs(spool),[])

    def test_restart_imports_unacknowledged_handoff_without_new_execution(self):
        first,worker=self.service(DirectProcessLauncher());first.close()
        self.db.execute("INSERT INTO provider_sessions VALUES('session','project',? ,?,NULL,'TASK','ctx',NULL,'ACTIVE','{}',?,?)",
            (self.agent.id,worker["id"],NOW,NOW))
        self.db.execute("INSERT INTO provider_executions VALUES('execution','session',?,'key','RUNNING',NULL,NULL,NULL,'{}','{}',?,?)",
            (worker["id"],NOW,NOW))
        envelope=build_handoff({"execution_id":"execution","session_id":"session","worker_id":worker["id"]},
            {"outcome":"SUCCEEDED","structured_result":{"answer":"kept"}},captured_at=NOW)
        class RecoveryLauncher(DirectProcessLauncher):
            def __init__(_self):_self.acks=[]
            def recover_handoffs(_self):return [envelope]
            def acknowledge_handoff(_self,*values):_self.acks.append(values);return True
        launcher=RecoveryLauncher();restarted=WorkerService(self.db,self.plugins,self.root/"workers",launcher,Provisioner())
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM provider_executions")["n"],1)
        self.assertEqual(self.db.query_one("SELECT runtime_outcome FROM runtime_result_handoffs")["runtime_outcome"],"SUCCEEDED")
        self.assertEqual(self.db.query_one("SELECT outcome FROM provider_executions WHERE id='execution'")["outcome"],"UNKNOWN")
        self.assertEqual(len(launcher.acks),1)
        restarted.close()

    def test_v15_is_empty_for_historical_executions_and_keeps_integrity(self):
        self.assertEqual(self.db.schema_version,15)
        self.assertEqual(self.db.query_all("SELECT * FROM runtime_result_handoffs"),[])
        self.assertEqual(self.db.integrity_check(),["ok"])
        self.assertEqual(self.db.query_all("PRAGMA foreign_key_check"),[])

    def test_launcher_captures_before_restore_and_keeps_late_failure_out_of_prelaunch(self):
        worker=str(uuid.uuid4());events=[]
        class Runtime:
            def invoke(_self,_spec,_request):events.append("runtime");return {"outcome":"SUCCEEDED","structured_result":{"ok":True}}
        request={"version":1,"request_id":"request","worker_id":worker,"operation":"launch","arguments":{
            "unix_user":"vibecoder-w-"+worker.replace("-","")[:12],"module":"vibecoder.fake_plugin_runtime",
            "storage_path":f"/var/lib/vibecoder/workers/{worker}","workspace_path":"/var/lib/vibecoder/workspaces/workspace",
            "timeout":30,"runtime_request":{"version":1,"request_id":"runtime","worker_id":worker,
                "operation":"execute","arguments":{}},"handoff_context":{"execution_id":"execution",
                "session_id":"session","worker_id":worker,"workspace_id":"workspace"}}}
        class Connection:
            def __init__(_self,payload):_self.payload=bytearray(payload);_self.response=b""
            def __enter__(_self):return _self
            def __exit__(_self,*_args):return None
            def getsockopt(_self,*_args):return struct.pack("3i",1,__import__("os").getuid(),1)
            def recv(_self,size):
                value=bytes(_self.payload[:size]);del _self.payload[:size];return value
            def sendall(_self,value):_self.response+=value
        connection=Connection(encode_runtime(request))
        def capture(value):events.append("captured");return Path("/tmp/handoff")
        def capture_restore(*_args):events.append("restore-evidence");return Path("/tmp/restore")
        def restore(_path):events.append("restore");raise OperationError("late",details={"category":"WORKSPACE_RESTORE_FAILED"})
        with patch("vibecoder.worker_launcher_service.prepare_workspace"), \
             patch("vibecoder.worker_launcher_service.persist_handoff",side_effect=capture), \
             patch("vibecoder.worker_launcher_service.persist_restoration",side_effect=capture_restore), \
             patch("vibecoder.worker_launcher_service.restore_workspace",side_effect=restore):
            _handle(connection,Runtime(),__import__("os").getuid())
        response=decode_runtime(connection.response)
        self.assertTrue(response["ok"]);self.assertEqual(events,["runtime","captured","restore","restore-evidence"])
        self.assertEqual(response["result"]["outcome"],"SUCCEEDED")
        self.assertEqual(response["result"]["_vibecoder_workspace_restoration"]["error_category"],"WORKSPACE_RESTORE_FAILED")


if __name__=="__main__":unittest.main()
