from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from vibecoder.agent_service import AgentService
from vibecoder.control_service import ControlService, LocalAuthorizer, PeerIdentity
from vibecoder.history import HistoryService
from vibecoder.sqlite import SQLiteRepository
from tests.test_m07_agents import seed_project


class ProjectsStub:
    def __init__(self, project_id: str): self.project_id=project_id
    def get(self, query: str):
        if query not in {self.project_id,"demo"}: raise ValueError("proyecto no encontrado")
        return {"id":self.project_id,"name":"demo"}


class HistoryControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.repo=SQLiteRepository(Path(self.tmp.name)/"db")
        self.project=seed_project(self.repo); self.agent=AgentService(self.repo).get_by_identifier(self.project,"main")
        self.control=ControlService(self.repo,LocalAuthorizer(1234),projects=ProjectsStub(self.project))
        self.peer=PeerIdentity(1,2000,2000)

    def tearDown(self): self.repo.close(); self.tmp.cleanup()

    def test_read_only_agent_operations_use_daemon_service(self):
        listed=self.control.dispatch("agent.list",{"project":"demo","status":None},self.peer)
        self.assertEqual(listed["agents"][0]["identifier"],"main")
        shown=self.control.dispatch("agent.show",{"project":"demo","agent":"main","revision":1},self.peer)
        self.assertEqual(shown["revision"],1); self.assertEqual(shown["history"]["turns"],0)

    def test_history_filters_are_applied_in_daemon_query(self):
        history=HistoryService(self.repo); conversation=history.conversation(self.agent.id,"issue:16",operation_type="PLAN",issue_number=16)
        turn=history.begin_turn(conversation["id"],worker_id=None,provider="fake",prompt="plan")
        history.finish(turn["id"],"SUCCEEDED")
        result=self.control.dispatch("agent.history",{"project":"demo","agent":"main","issue":16,
            "task":None,"attempt":None,"conversation":None,"turn":None,"limit":10,"before":None,"max_cursor":None},self.peer)
        self.assertEqual(len(result["turns"]),1); self.assertEqual(result["turns"][0]["issue_number"],16)

    def test_no_agent_history_mutation_is_exposed(self):
        self.assertNotIn("agent.history.delete",ControlService.READ_OPERATIONS|ControlService.MUTATING_OPERATIONS)


if __name__ == "__main__": unittest.main()
