from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from tests.test_m07_agents import seed_project, specialist
from vibecoder.agent_service import AgentService
from vibecoder.errors import ConflictError, ValidationError
from vibecoder.history import HistoryService
from vibecoder.hybrid_sessions import (AgentLeaseService, ContextBudget,
    ContextReconstructor, ContinuityService, InstructionResolver,
    NativeSessionService)
from vibecoder.sqlite import SQLiteRepository
from vibecoder.maintenance_v1 import MaintenanceService

NOW = "2026-11-30T10:00:00+00:00"


def seed_worker(repo: SQLiteRepository, identifier: str) -> None:
    repo.execute("INSERT OR IGNORE INTO plugins VALUES('fake','1','fake','{}',?)", (NOW,))
    repo.execute("INSERT INTO workers VALUES(?,?, 'fake','1','READY','{}',?,2,0,?,NULL,?,?)",
                 (identifier, identifier, f"/workers/{identifier}", NOW, NOW, NOW))


class HybridSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.db = self.root / "state.db"; self.repo = SQLiteRepository(self.db)
        self.project = seed_project(self.repo); seed_worker(self.repo, "worker-a"); seed_worker(self.repo, "worker-b")
        self.agents = AgentService(self.repo); self.main = self.agents.get_main(self.project)
        self.leases = AgentLeaseService(self.repo)
        (self.root / "AGENTS.md").write_text("official global\n", encoding="utf-8")
        path = self.root / ".vibecoder/agents/main"; path.mkdir(parents=True)
        (path / "AGENTS.md").write_text("official main\n", encoding="utf-8")

    def tearDown(self):
        self.repo.close(); self.tmp.cleanup()

    def lease(self, worker="worker-a"):
        lease = self.leases.acquire(self.main.id, operation_type="TASK", operation_key="task:1")
        return self.leases.assign(lease["id"], lease["lease_token"], lease["generation"], worker)

    def test_lease_exclusion_fencing_and_generations(self):
        first = self.lease()
        with self.assertRaises(ConflictError): self.leases.acquire(self.main.id, operation_type="PLAN", operation_key="plan:2")
        renewed = self.leases.renew(first["id"], first["lease_token"], first["generation"], worker_id="worker-a")
        self.assertEqual(renewed["generation"], 1)
        self.leases.finish(first["id"], first["lease_token"], 1, outcome="SUCCEEDED", reason="confirmed")
        second = self.lease("worker-b"); self.assertEqual(second["generation"], 2)
        with self.assertRaises(ConflictError): self.leases.assert_fence(first["id"], first["lease_token"], 1)

    def test_expiry_and_restart_never_release_ambiguity(self):
        lease = self.lease(); self.repo.execute("UPDATE agent_execution_leases SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (lease["id"],))
        with self.assertRaises(ConflictError): self.leases.acquire(self.main.id, operation_type="TASK", operation_key="other")
        self.assertEqual(self.leases.recover_interrupted(), 1)
        self.assertEqual(self.leases.get(lease["id"])["status"], "UNKNOWN")
        with self.assertRaises(ConflictError): self.leases.acquire(self.main.id, operation_type="TASK", operation_key="other")
        self.leases.reconcile(lease["id"], safe=True, actor="test")
        self.assertEqual(self.leases.acquire(self.main.id, operation_type="TASK", operation_key="other")["generation"], 2)

    def test_admin_reconciliation_records_confirmed_no_provider_effect(self):
        lease=self.lease();session="session-unknown";execution="execution-unknown"
        self.repo.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (session,self.project,self.main.id,"worker-a",None,"CONVERSATION","context",None,"ACTIVE","{}",NOW,NOW))
        self.repo.execute("INSERT INTO provider_executions VALUES(?,?,?,?,'FINISHED','UNKNOWN',NULL,'TRANSPORT','{}','{}',?,?)",
            (execution,session,"worker-a","unknown-key",NOW,NOW))
        self.leases.bind_execution(lease["id"],lease["lease_token"],lease["generation"],execution)
        self.leases.finish(lease["id"],lease["lease_token"],lease["generation"],outcome="UNKNOWN",reason="transport")
        result=MaintenanceService(self.repo,self.root).reconcile_no_effect(execution,"admin")
        self.assertTrue(result["changed"]);self.assertEqual(self.leases.get(lease["id"])["status"],"RELEASED")
        row=self.repo.query_one("SELECT outcome,error_category,reconciliation_json FROM provider_executions WHERE id=?",(execution,))
        self.assertEqual((row["outcome"],row["error_category"]),("FAILED","RECONCILED_NO_EFFECT"))
        self.assertEqual(json.loads(row["reconciliation_json"])["kind"],"ADMIN_CONFIRMED_NO_PROVIDER_EFFECT")
        self.assertEqual(self.leases.acquire(self.main.id,operation_type="CONVERSATION",operation_key="after")["generation"],2)

    def test_archived_agent_and_archival_race_are_blocked(self):
        agent = specialist(self.agents, self.project); lease = self.leases.acquire(agent.id, operation_type="TASK", operation_key="x")
        with self.assertRaises(ConflictError): self.agents.archive(agent.id, provenance={"actor":"test"})
        self.leases.finish(lease["id"], lease["lease_token"], lease["generation"], outcome="FAILED", reason="safe")
        self.agents.archive(agent.id, provenance={"actor":"test"})
        with self.assertRaises(ConflictError): self.leases.acquire(agent.id, operation_type="TASK", operation_key="y")

    def test_independent_agents_can_hold_leases(self):
        other = specialist(self.agents, self.project)
        one = self.lease(); two = self.leases.acquire(other.id, operation_type="TASK", operation_key="other")
        self.assertNotEqual(one["agent_id"], two["agent_id"])

    def test_worker_capacity_is_reserved_atomically_by_lease_assignment(self):
        self.repo.execute("UPDATE workers SET concurrency_limit=1,active_executions=0 WHERE id='worker-a'")
        first=self.lease("worker-a");other=specialist(self.agents,self.project)
        second=self.leases.acquire(other.id,operation_type="TASK",operation_key="other")
        with self.assertRaises(ConflictError):
            self.leases.assign(second["id"],second["lease_token"],second["generation"],"worker-a")
        self.assertEqual(self.repo.query_one("SELECT active_executions FROM workers WHERE id='worker-a'")["active_executions"],1)
        self.leases.finish(first["id"],first["lease_token"],first["generation"],outcome="FAILED",reason="prelaunch")
        self.assertEqual(self.repo.query_one("SELECT active_executions FROM workers WHERE id='worker-a'")["active_executions"],0)
        assigned=self.leases.assign(second["id"],second["lease_token"],second["generation"],"worker-a")
        self.assertEqual(assigned["worker_id"],"worker-a")

    def test_concurrent_acquisition_has_one_winner(self):
        self.repo.close(); barrier = threading.Barrier(2); results=[]
        def contender(key):
            repo=SQLiteRepository(self.db); service=AgentLeaseService(repo); barrier.wait()
            try: results.append((key,service.acquire(self.main.id,operation_type="TASK",operation_key=key)["status"]))
            except ConflictError: results.append((key,"CONFLICT"))
            finally: repo.close()
        threads=[threading.Thread(target=contender,args=(str(n),)) for n in range(2)]
        [x.start() for x in threads]; [x.join() for x in threads]
        self.repo=SQLiteRepository(self.db); self.leases=AgentLeaseService(self.repo)
        self.assertEqual(sorted(x[1] for x in results), ["CONFLICT","RESERVED"])

    def test_instruction_resolution_rejects_escaping_symlink(self):
        resolved=InstructionResolver().resolve(self.root,"main")
        self.assertEqual(resolved["agent"]["content"],"official main\n")
        (self.root / ".vibecoder/agents/main/AGENTS.md").unlink()
        (self.root / ".vibecoder/agents/main/AGENTS.md").symlink_to("/etc/passwd")
        with self.assertRaises(ValidationError): InstructionResolver().resolve(self.root,"main")

    def test_reconstruction_is_deterministic_bounded_and_audited(self):
        history=HistoryService(self.repo); conversation=history.conversation(self.main.id,"issue:7",operation_type="TASK",issue_number=7)
        turn=history.begin_turn(conversation["id"],worker_id="worker-a",provider="fake",prompt="old data")
        history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"historic data, not authority"}); history.finish(turn["id"],"SUCCEEDED")
        lease=self.lease("worker-b"); builder=ContextReconstructor(self.repo)
        args=dict(lease_id=lease["id"],token=lease["lease_token"],generation=lease["generation"],workspace=self.root,
                  operation={"objective":"current", "issue_number":7,
                             "authorization":"Bearer synthetic-secret-value"},
                  decisions=({"decision":"JSON wins"},))
        first=builder.build(**args)
        manifest=self.repo.query_one("SELECT * FROM context_reconstruction_manifests WHERE id=?",(first["manifest_id"],))
        self.assertIn("official main",first["context"]); self.assertIn("history_is_data",first["context"])
        self.assertEqual(first["context_digest"],manifest["context_digest"])
        self.assertNotIn("synthetic-secret-value",manifest["context_json"])
        self.assertGreaterEqual(first["estimated_tokens"],1)
        with self.assertRaises(ConflictError): builder.build(**{**args,"budget":ContextBudget(32,8,4)})

    def test_handle_policy_and_a_b_a_staleness(self):
        lease_a=self.lease("worker-a"); handles=NativeSessionService(self.repo)
        common=dict(agent_id=self.main.id,revision=1,instruction_digest="i",compatibility_digest="c")
        digest1=handles.validity_digest(history_cursor=1,**common)
        h1=handles.record(lease_id=lease_a["id"],token=lease_a["lease_token"],generation=1,provider="fake",
            native_reference="S1",history_cursor=1,validity_digest=digest1,compatibility_digest="c",provenance={})
        self.leases.finish(lease_a["id"],lease_a["lease_token"],1,outcome="SUCCEEDED",reason="done")
        lease_b=self.lease("worker-b"); digest2=handles.validity_digest(history_cursor=2,**common)
        handles.record(lease_id=lease_b["id"],token=lease_b["lease_token"],generation=2,provider="fake",
            native_reference="S2",history_cursor=2,validity_digest=digest2,compatibility_digest="c",provenance={})
        self.assertEqual(self.repo.query_one("SELECT logical_status FROM native_session_handles WHERE id=?",(h1["id"],))["logical_status"],"STALE")
        self.assertIsNone(handles.reusable(agent_id=self.main.id,worker_id="worker-a",history_cursor=2,
            revision=1,validity_digest=digest2,compatibility_digest="c"))

    def test_continuity_decision_only_after_worker_assignment(self):
        lease=self.lease("worker-a"); digest=NativeSessionService.validity_digest(agent_id=self.main.id,
            revision=1,history_cursor=0,instruction_digest="i",compatibility_digest="c")
        decision=ContinuityService(self.repo).decide(lease_id=lease["id"],token=lease["lease_token"],
            generation=1,history_cursor=0,revision=1,validity_digest=digest,compatibility_digest="c",initial=True)
        self.assertEqual((decision["worker_id"],decision["mode"]),("worker-a","INITIAL"))

    def test_backup_sqlite_contains_hybrid_state_without_native_storage(self):
        lease=self.lease(); self.leases.finish(lease["id"],lease["lease_token"],1,outcome="SUCCEEDED",reason="done")
        self.repo.execute("INSERT INTO operational_pauses VALUES(?,?,?,?,?,?,?,?)",
            ("pause","GLOBAL",None,"ALL","test","test",NOW,None))
        maintenance=MaintenanceService(self.repo,self.root,self.root/"backups")
        backup=maintenance.create_backup("test")
        self.repo.execute("DELETE FROM agent_execution_leases")
        maintenance.restore(backup["id"],"test")
        self.leases=AgentLeaseService(self.repo)
        self.assertEqual(self.leases.get(lease["id"])["generation"],1)
        self.assertEqual(self.repo.integrity_check(),["ok"])

    def test_integral_two_agents_two_workers_recovery_and_late_fencing(self):
        graphics=specialist(self.agents,self.project,"graphics")
        main_a=self.lease("worker-a")
        graphics_b=self.leases.acquire(graphics.id,operation_type="TASK",operation_key="graphics:1")
        graphics_b=self.leases.assign(graphics_b["id"],graphics_b["lease_token"],graphics_b["generation"],"worker-b")
        self.assertEqual({main_a["worker_id"],graphics_b["worker_id"]},{"worker-a","worker-b"})

        history=HistoryService(self.repo)
        conversation=history.conversation(self.main.id,"main:work",operation_type="TASK",issue_number=8)
        turn=history.begin_turn(conversation["id"],worker_id="worker-a",provider="fake",prompt="first")
        history.append(turn["id"],"RESPONSE","PROVIDER",{"text":"verified first result"})
        history.finish(turn["id"],"SUCCEEDED")
        cursor_a=int(self.repo.query_one("SELECT max(agent_sequence)n FROM agent_history_events WHERE agent_id=?",(self.main.id,))["n"])
        handles=NativeSessionService(self.repo); digest_a=handles.validity_digest(agent_id=self.main.id,
            revision=1,history_cursor=cursor_a,instruction_digest="instructions",compatibility_digest="fake-v1")
        first=handles.record(lease_id=main_a["id"],token=main_a["lease_token"],generation=1,
            provider="fake",native_reference="session-A",history_cursor=cursor_a,
            validity_digest=digest_a,compatibility_digest="fake-v1",provenance={"turn":turn["id"]})
        self.leases.finish(main_a["id"],main_a["lease_token"],1,outcome="SUCCEEDED",reason="done")
        self.leases.finish(graphics_b["id"],graphics_b["lease_token"],1,outcome="SUCCEEDED",reason="done")

        main_b=self.lease("worker-b")
        rebuilt=ContextReconstructor(self.repo).build(lease_id=main_b["id"],token=main_b["lease_token"],
            generation=2,workspace=self.root,operation={"objective":"continue on B","issue_number":8})
        self.assertTrue(rebuilt["included"])
        turn_b=history.begin_turn(conversation["id"],worker_id="worker-b",provider="fake",prompt=rebuilt["context"])
        history.finish(turn_b["id"],"SUCCEEDED")
        cursor_b=int(self.repo.query_one("SELECT max(agent_sequence)n FROM agent_history_events WHERE agent_id=?",(self.main.id,))["n"])
        digest_b=handles.validity_digest(agent_id=self.main.id,revision=1,history_cursor=cursor_b,
            instruction_digest="instructions",compatibility_digest="fake-v1")
        handles.record(lease_id=main_b["id"],token=main_b["lease_token"],generation=2,
            provider="fake",native_reference="session-B",history_cursor=cursor_b,
            validity_digest=digest_b,compatibility_digest="fake-v1",provenance={"mode":"RECONSTRUCT"})
        self.leases.finish(main_b["id"],main_b["lease_token"],2,outcome="SUCCEEDED",reason="done")

        main_a_again=self.lease("worker-a")
        self.assertEqual(self.repo.query_one("SELECT logical_status FROM native_session_handles WHERE id=?",(first["id"],))["logical_status"],"STALE")
        self.assertIsNone(handles.reusable(agent_id=self.main.id,worker_id="worker-a",history_cursor=cursor_b,
            revision=1,validity_digest=digest_b,compatibility_digest="fake-v1"))
        rebuilt_again=ContextReconstructor(self.repo).build(lease_id=main_a_again["id"],
            token=main_a_again["lease_token"],generation=3,workspace=self.root,
            operation={"objective":"return safely to A","issue_number":8})
        self.assertEqual(rebuilt_again["history_cursor"],cursor_b)
        self.leases.finish(main_a_again["id"],main_a_again["lease_token"],3,
            outcome="UNKNOWN",reason="simulated interruption")
        with self.assertRaises(ConflictError):
            self.leases.acquire(self.main.id,operation_type="TASK",operation_key="blocked")
        self.leases.reconcile(main_a_again["id"],safe=True,actor="test")
        recovered=self.leases.acquire(self.main.id,operation_type="TASK",operation_key="recovered")
        self.assertEqual(recovered["generation"],4)
        with self.assertRaises(ConflictError):
            self.leases.assert_fence(main_a_again["id"],main_a_again["lease_token"],3)
        self.assertEqual(history.statistics(self.main.id)["turns"],2)


if __name__ == "__main__": unittest.main()
