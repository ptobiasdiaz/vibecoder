from __future__ import annotations

import json
import os
import pwd
import struct
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.history import HistoryRedactor, HistoryService, REDACTED
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.plugin_registry import PluginRegistry
from vibecoder.control_protocol import PROTOCOL_VERSION
from vibecoder.runtime_approval_server import RuntimeApprovalHandler, RuntimeApprovalServer
from vibecoder.sqlite import SQLiteRepository
from tests.test_m07_agents import seed_project


class AgentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.path=Path(self.tmp.name)/"state.db"
        self.repo=SQLiteRepository(self.path); PluginRegistry(self.repo); self.project=seed_project(self.repo)
        self.agent=AgentService(self.repo).get_by_identifier(self.project,"main"); self.history=HistoryService(self.repo)

    def tearDown(self):
        self.repo.close(); self.tmp.cleanup()

    def begin(self, key="task:one", prompt="implementa una función"):
        conversation=self.history.conversation(self.agent.id,key,operation_type="TASK",issue_number=7,task_id="task-1")
        return self.history.begin_turn(conversation["id"],worker_id="historical-worker",provider="fake",prompt=prompt)

    def test_conversation_is_agent_owned_and_idempotent(self):
        first=self.history.conversation(self.agent.id,"issue:7",operation_type="PLAN",issue_number=7)
        second=self.history.conversation(self.agent.id,"issue:7",operation_type="PLAN",issue_number=7)
        self.assertEqual(first["id"],second["id"])
        self.assertEqual(first["agent_id"],self.agent.id)

    def test_incremental_events_order_dedup_and_identical_content(self):
        turn=self.begin(); self.history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"igual"},deduplication_key="a")
        duplicate=self.history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"otra"},deduplication_key="a")
        self.history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"igual"},deduplication_key="b")
        result=self.history.history(self.agent.id)
        events=result["turns"][0]["events"]
        self.assertEqual([x["turn_sequence"] for x in events],list(range(1,len(events)+1)))
        self.assertEqual(duplicate["payload"],{"text":"igual"})
        self.assertEqual(sum(x["event_type"]=="RESPONSE" for x in events),2)

    def test_daemon_runtime_socket_accepts_incremental_history(self):
        worker="runtime-worker"; session="runtime-session"; execution="runtime-execution"
        now="2026-12-01T00:00:00+00:00"; username=pwd.getpwuid(os.getuid()).pw_name
        self.repo.execute("INSERT INTO workers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (worker,"runtime","fake","1.0.0","READY","{}",str(self.path.parent/worker),1,0,now,None,now,now))
        self.repo.execute("INSERT INTO worker_runtime_identities VALUES(?,?,?,?)",
            (worker,username,"TEST",now))
        self.repo.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (session,self.project,self.agent.id,worker,None,"CONVERSATION","context",None,"ACTIVE","{}",now,now))
        conversation=self.history.conversation(self.agent.id,"issue:socket",operation_type="CONVERSATION",issue_number=9)
        turn=self.history.begin_turn(conversation["id"],worker_id=worker,provider="fake",prompt="hello",execution_id=execution)
        self.repo.execute("INSERT INTO provider_executions VALUES(?,?,?,?,'RUNNING',NULL,NULL,NULL,'{}','{}',?,?)",
            (execution,session,worker,"socket-history",now,now))
        class Connection:
            def __enter__(self):return self
            def __exit__(self,*_args):return None
            def getsockopt(self,*_args):return struct.pack("3i",os.getpid(),os.getuid(),os.getgid())
            def sendall(self,value):self.sent=value
        connection=Connection();server=type("Server",(),{"database_path":self.path})()
        payload={"version":PROTOCOL_VERSION,"request_id":"request-1","operation":"history.append",
                "arguments":{"turn_id":turn["id"],"event":{"type":"UNKNOWN_EVENT","payload":{},
                    "provider_event_type":"thread/status/changed"},"deduplication_key":"provider:1"}}
        captured={}
        with mock.patch("vibecoder.runtime_approval_server.receive_frame",return_value=payload), \
             mock.patch("vibecoder.runtime_approval_server.send_frame",side_effect=lambda _c,value:captured.update(value)):
            RuntimeApprovalHandler(connection,None,server)
        self.assertTrue(captured["ok"]);result=captured["result"]
        self.assertEqual(result["provider_event_type"],"thread/status/changed")
        persisted=self.history.history(self.agent.id)["turns"][0]["events"]
        self.assertTrue(any(event["provider_event_type"]=="thread/status/changed" for event in persisted))
        from vibecoder import daemon
        self.assertIs(daemon.RuntimeApprovalServer,RuntimeApprovalServer)

    def test_redaction_happens_before_persistence_and_export(self):
        secret="github_pat_"+("a"*32)
        turn=self.begin(prompt=f"Authorization: Bearer {secret}")
        self.history.append(turn["id"],"TOOL_RESULT","PROVIDER",{
            "authorization":"Bearer hidden", "url":"https://user:password@example.test/x", "safe":"hello"})
        raw=self.path.read_bytes().decode("utf-8",errors="ignore")
        self.assertNotIn(secret,raw); self.assertNotIn("password@example",raw)
        exported=json.dumps(self.history.history(self.agent.id),ensure_ascii=False)
        self.assertIn(REDACTED,exported); self.assertIn("hello",exported)

    def test_metrics_are_snapshots_not_additions_and_zero_is_preserved(self):
        turn=self.begin(); self.history.metrics(turn["id"],{"input_tokens":10,"output_tokens":0})
        self.history.metrics(turn["id"],{"input_tokens":12,"output_tokens":3})
        result=self.history.history(self.agent.id)["turns"][0]["metrics"]
        self.assertEqual((result["input_tokens"],result["output_tokens"]),(12,3))

    def test_capture_completeness_is_independent_from_outcome(self):
        failed=self.begin("task:failed"); self.history.finish(failed["id"],"FAILED",capture_status="COMPLETE",error={"message":"tests"})
        interrupted=self.begin("task:unknown"); self.history.interrupt(interrupted["id"],reason="transport",ambiguous=True)
        by_id={x["id"]:x for x in self.history.history(self.agent.id,limit=10)["turns"]}
        self.assertEqual((by_id[failed["id"]]["outcome"],by_id[failed["id"]]["capture_status"]),("FAILED","COMPLETE"))
        self.assertEqual((by_id[interrupted["id"]]["outcome"],by_id[interrupted["id"]]["capture_status"]),("UNKNOWN","UNKNOWN"))

    def test_restart_recovery_preserves_confirmed_events(self):
        turn=self.begin(); self.history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"partial"})
        self.repo.close(); self.repo=SQLiteRepository(self.path); self.history=HistoryService(self.repo)
        self.assertEqual(self.history.recover_interrupted(),1)
        result=self.history.history(self.agent.id)["turns"][0]
        self.assertEqual(result["capture_status"],"UNKNOWN")
        self.assertTrue(any(x["payload"].get("text")=="partial" for x in result["events"]))

    def test_revision_is_snapshotted(self):
        turn=self.begin(); definition=AgentService(self.repo).current_definition(self.agent.id)
        AgentService(self.repo).update_definition(self.agent.id,expected_revision=1,name=definition.name,
            role=definition.role+" actualizada",responsibilities=definition.responsibilities,
            exclusions=definition.exclusions,provenance={"actor":"test"})
        self.assertEqual(self.history.turn(turn["id"])["agent_revision"],1)

    def test_page_snapshot_and_filters(self):
        ids=[]
        for n in range(4):
            turn=self.begin(f"task:{n}"); ids.append(turn["id"]); self.history.finish(turn["id"],"SUCCEEDED")
        page=self.history.history(self.agent.id,limit=2)
        self.assertTrue(page["has_more"]); self.assertEqual(len(page["turns"]),2)
        earlier=self.history.history(self.agent.id,limit=2,before=page["next_before"],max_cursor=page["max_cursor"])
        self.assertEqual(len(earlier["turns"]),2)
        filtered=self.history.history(self.agent.id,task_id="task-1")
        self.assertTrue(all(x["task_id"]=="task-1" for x in filtered["turns"]))

    def test_large_content_is_explicitly_truncated(self):
        turn=self.begin(); event=self.history.append(turn["id"],"TOOL_RESULT","PROVIDER",{"text":"x"*(300*1024)})
        self.assertEqual(event["content_status"],"TRUNCATED")
        self.assertGreater(event["original_size"],event["stored_size"])

    def test_concurrent_connections_allocate_distinct_agent_cursors(self):
        turn=self.begin(); barrier=threading.Barrier(5); failures=[]
        def writer(index):
            repository=SQLiteRepository(self.path)
            try:
                barrier.wait(); HistoryService(repository).append(turn["id"],"RESPONSE","PROVIDER",
                    {"index":index},deduplication_key=f"concurrent:{index}")
            except Exception as exc: failures.append(exc)
            finally: repository.close()
        threads=[threading.Thread(target=writer,args=(index,)) for index in range(5)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(failures,[])
        events=self.history.history(self.agent.id)["turns"][0]["events"]
        sequences=[event["agent_sequence"] for event in events]
        self.assertEqual(len(sequences),len(set(sequences)))

    def test_history_survives_reopen_without_provider_storage(self):
        turn=self.begin(); self.history.finish(turn["id"],"SUCCEEDED")
        self.repo.close(); self.repo=SQLiteRepository(self.path); self.history=HistoryService(self.repo)
        self.assertEqual(self.history.statistics(self.agent.id)["turns"],1)
        self.assertEqual(self.repo.integrity_check(),["ok"])
        self.assertEqual(list(self.repo.connection.execute("PRAGMA foreign_key_check")),[])
        self.assertEqual(self.repo.connection.execute("PRAGMA journal_mode").fetchone()[0],"wal")
        self.assertEqual(self.repo.connection.execute("PRAGMA busy_timeout").fetchone()[0],30000)

    def test_backup_restore_preserves_export_without_native_session(self):
        turn=self.begin(); self.history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"persisted"}); self.history.finish(turn["id"],"SUCCEEDED")
        self.repo.execute("INSERT INTO operational_pauses VALUES(?,?,?,?,?,?,?,?)",
            ("pause","GLOBAL",None,"ALL","test","test","2026-11-30T00:00:00+00:00",None))
        maintenance=MaintenanceService(self.repo,self.path.parent); backup=maintenance.create_backup("test")
        self.repo.execute("DELETE FROM agent_turn_metrics")
        maintenance.restore(backup["id"],"test")
        exported=self.history.history(self.agent.id)
        response=next(x for x in exported["turns"][0]["events"] if x["event_type"]=="RESPONSE")
        self.assertEqual(response["payload"]["text"],"persisted")


class RedactorTests(unittest.TestCase):
    def test_structured_nested_and_known_secret_redaction(self):
        redactor=HistoryRedactor(["synthetic-known-value"])
        result=redactor.redact({"items":[{"api_key":"value"},"synthetic-known-value"],"safe":"ok"})
        self.assertEqual(result.value["items"],[{"api_key":REDACTED},REDACTED])
        self.assertEqual(result.value["safe"],"ok")


if __name__ == "__main__": unittest.main()
