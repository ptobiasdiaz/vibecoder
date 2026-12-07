from __future__ import annotations

import hashlib
import json
import re
import tempfile
import unittest
import uuid
from pathlib import Path

from vibecoder.agent_service import (AGENT_IDENTIFIER_JSON_PATTERN,
    AgentService, validate_identifier)
from vibecoder.domain import AgentStatus
from vibecoder.errors import ConflictError, ValidationError
from vibecoder.multi_agent_plans import (PlanValidationError,
    MultiAgentPlanService, canonical_json, plan_output_schema,
    planning_policy_text)
from vibecoder.sqlite import SQLiteRepository
from vibecoder.workflows_v1 import WorkflowService

NOW = "2026-11-30T10:00:00+00:00"


class Identity:
    def credential_for_internal_use(self): return "synthetic", {"github_user_id": 7}


class MultiAgentPlanningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.repo = SQLiteRepository(Path(self.temp.name)/"db.sqlite")
        self.repo.execute("INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",("repo",1,None,"owner","demo","owner/demo","main",NOW,NOW))
        self.repo.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",("project","demo","repo","main","a"*40,"ENABLED",NOW,NOW))
        self.agents=AgentService(self.repo); self.main=self.agents.create_main("project",actor="fixture")
        self.repo.execute("INSERT INTO issue_workflows VALUES(?,?,?,?,?,?,?)",("issue","project",10,1,"PLANNING",NOW,NOW))
        self.repo.execute("INSERT INTO project_authorized_users VALUES(?,?,?,?,?)",("project",7,"owner",NOW,None))
        self.plans=MultiAgentPlanService(self.repo); self.workflow=WorkflowService(self.repo,Identity(),object())

    def tearDown(self): self.repo.close(); self.temp.cleanup()

    def plan(self, *, operations=None, tasks=None):
        return {"version":2,"objective":"Build a game","description":"Approved scope","architecture_decisions":[],
                "agent_operations":operations or [],"tasks":tasks or []}

    def create(self, identifier="graphics"):
        return {"operation":"create","identifier":identifier,"name":"Graphics","role":"Graphics subsystem",
                "responsibilities":["Rendering"],"exclusions":["Physics"],"justification":"Permanent specialization"}

    def task(self, agent="main", logical="t1", dependencies=None):
        return {"id":logical,"title":"Work","description":"Implement work","agent":agent,
                "dependencies":dependencies or [],"acceptance":["Tests pass"]}

    def persist(self, value):
        validated=self.plans.validate("project",value); encoded=canonical_json(validated.canonical); digest=hashlib.sha256(encoded.encode()).hexdigest(); pid=str(uuid.uuid4())
        catalog,cdigest=self.plans.catalog("project")
        with self.repo.transaction():
            self.repo.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)",(pid,"issue",1,"PROPOSED",digest,encoded,2,cdigest,canonical_json(catalog),NOW))
            cycle=self.repo.query_one("SELECT id FROM plan_cycles WHERE issue_id='issue' AND state='PROPOSED'")
            if not cycle:
                cycle_id=str(uuid.uuid4());self.repo.execute("INSERT INTO plan_cycles VALUES(?, 'issue', 1, 'PROPOSED', NULL, ?, ?)",(cycle_id,NOW,NOW));cycle={"id":cycle_id}
            self.repo.execute("INSERT INTO plan_revision_cycles VALUES(?,?,1,'ELIGIBLE')",(pid,cycle["id"]))
            for ordinal,op in enumerate(validated.operations):
                self.repo.execute("INSERT INTO plan_agent_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),pid,ordinal,op.operation,op.identifier,op.expected_revision,canonical_json(op.payload),op.justification,"PROPOSED",None,None))
        return pid,digest

    def test_catalog_is_deterministic_includes_archived_and_has_no_worker_data(self):
        graphics=self.agents.create_specialist("project","graphics",name="Graphics",role="Render",responsibilities=("Sprites",),exclusions=(),origin_kind="INTERNAL",provenance={"source":"test"})
        self.agents.archive(graphics.id,provenance={"source":"test"})
        first,digest=self.plans.catalog("project"); second,digest2=self.plans.catalog("project")
        self.assertEqual((first,digest),(second,digest2)); self.assertEqual([x["identifier"] for x in first["agents"]],["graphics","main"])
        self.assertEqual(first["agents"][0]["status"],"ARCHIVED"); self.assertNotIn("worker",canonical_json(first).lower())
        with self.assertRaises(ValidationError): self.plans.catalog("project",maximum_bytes=32)

    def test_projected_create_and_assignment_is_valid_but_not_materialized(self):
        validated=self.plans.validate("project",self.plan(operations=[self.create()],tasks=[self.task("graphics")]))
        self.assertEqual(validated.tasks[0].agent,"graphics")
        with self.assertRaises(Exception): self.agents.get_by_identifier("project","graphics")

    def test_agent_identifier_domain_schema_and_prompt_share_the_exact_grammar(self):
        valid=("a","qa2","game-engine","a"+"b"*62+"9")
        invalid=("","A","2graphics","-graphics","graphics-","game_engine","game engine",
                 "gráficos","../graphics","a/b","a\n","a"*65)
        pattern=plan_output_schema()["properties"]["tasks"]["items"]["properties"]["agent"]["pattern"]
        self.assertEqual(pattern,AGENT_IDENTIFIER_JSON_PATTERN)
        for value in valid:
            self.assertEqual(validate_identifier(value),value);self.assertIsNotNone(re.search(pattern,value))
        for value in invalid:
            with self.assertRaises(ValidationError):validate_identifier(value)
            self.assertIsNone(re.search(pattern,value),value)
        policy=planning_policy_text();self.assertIn("game_engine",policy);self.assertIn("cambio Git legítimo",policy)

    def test_invalid_identifier_and_inconsistent_reference_have_structured_diagnostics(self):
        with self.assertRaises(PlanValidationError) as caught:
            self.plans.validate("project",self.plan(operations=[self.create("game_engine")]))
        self.assertEqual(caught.exception.diagnostics[0]["code"],"INVALID_AGENT_IDENTIFIER")
        with self.assertRaises(PlanValidationError) as caught:
            self.plans.validate("project",self.plan(operations=[self.create("game-engine")],tasks=[self.task("game_engine")]))
        self.assertEqual(caught.exception.diagnostics[0]["path"],"tasks[0].agent")

    def test_visible_agent_name_keeps_unicode(self):
        operation=self.create("graphics");operation["name"]="Gráficos y animación 🎨"
        validated=self.plans.validate("project",self.plan(operations=[operation]))
        self.assertEqual(validated.operations[0].payload["name"],"Gráficos y animación 🎨")

    def test_empty_unknown_and_incompatible_plans_are_rejected(self):
        with self.assertRaises(ValidationError): self.plans.validate("project",self.plan())
        bad=self.create();bad["operation"]="grant_permissions"
        with self.assertRaises(ValidationError): self.plans.validate("project",self.plan(operations=[bad]))
        with self.assertRaises(ValidationError): self.plans.validate("project",self.plan(operations=[self.create()],tasks=[self.task("missing")]))

    def test_approved_mixed_plan_materializes_agents_tasks_and_provenance_once(self):
        pid,digest=self.persist(self.plan(operations=[self.create()],tasks=[self.task("graphics")]))
        self.assertEqual(self.workflow.approve_plan("issue",digest,7,"event-1"),1)
        graphics=self.agents.get_by_identifier("project","graphics"); task=self.repo.query_one("SELECT * FROM tasks WHERE plan_revision_id=?",(pid,))
        self.assertEqual((graphics.status,task["agent_id"],task["agent_revision"]),(AgentStatus.ACTIVE,graphics.id,1))
        self.assertEqual(graphics.origin["plan_revision_id"],pid)
        self.assertEqual(self.repo.query_one("SELECT status FROM plan_materializations WHERE plan_revision_id=?",(pid,))["status"],"SUCCEEDED")
        self.assertEqual(self.workflow.approve_plan("issue",digest,7,"event-1"),0)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM agents WHERE identifier='graphics'")["n"],1)

    def test_administrative_plan_creates_no_task_or_job(self):
        pid,digest=self.persist(self.plan(operations=[self.create("audio")]))
        self.workflow.approve_plan("issue",digest,7,"event-admin")
        self.assertIsNotNone(self.agents.get_by_identifier("project","audio"))
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks WHERE plan_revision_id=?",(pid,))["n"],0)
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM scheduled_jobs WHERE source_type='task'")["n"],0)

    def test_unauthorized_approval_has_no_effect(self):
        pid,digest=self.persist(self.plan(operations=[self.create("audio")]))
        self.assertEqual(self.workflow.approve_plan("issue",digest,99,"unauthorized"),0)
        self.assertIsNone(self.repo.query_one("SELECT 1 FROM approvals WHERE plan_revision_id=?",(pid,)))
        self.assertIsNone(self.repo.query_one("SELECT 1 FROM agents WHERE identifier='audio'"))

    def test_stale_plan_rolls_back_every_local_effect(self):
        graphics=self.agents.create_specialist("project","graphics",name="G",role="R",responsibilities=("Render",),exclusions=(),origin_kind="INTERNAL",provenance={"source":"test"})
        update={"operation":"update","identifier":"graphics","expected_revision":1,"name":"G2","role":"R2","responsibilities":["Render"],"exclusions":[],"justification":"Broaden"}
        pid,digest=self.persist(self.plan(operations=[update,self.create("audio")],tasks=[self.task("audio")]))
        self.agents.update_definition(graphics.id,expected_revision=1,name="Concurrent",role="R",responsibilities=("Render",),exclusions=(),provenance={"source":"other-plan"})
        with self.assertRaises(ConflictError): self.workflow.approve_plan("issue",digest,7,"event-stale")
        with self.assertRaises(Exception): self.agents.get_by_identifier("project","audio")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM tasks WHERE plan_revision_id=?",(pid,))["n"],0)
        self.assertEqual(self.repo.query_one("SELECT status FROM plan_materializations WHERE plan_revision_id=?",(pid,))["status"],"CONFLICT")
        self.assertIsNotNone(self.repo.query_one("SELECT 1 FROM approvals WHERE plan_revision_id=?",(pid,)))

    def test_archive_and_assignment_same_plan_is_rejected(self):
        graphics=self.agents.create_specialist("project","graphics",name="G",role="R",responsibilities=("Render",),exclusions=(),origin_kind="INTERNAL",provenance={"source":"test"})
        archive={"operation":"archive","identifier":"graphics","expected_revision":graphics.current_revision,"justification":"No longer needed"}
        with self.assertRaises(ValidationError): self.plans.validate("project",self.plan(operations=[archive],tasks=[self.task("graphics")]))

    def test_task_blocks_if_approved_definition_changes(self):
        pid,digest=self.persist(self.plan(tasks=[self.task("main")]))
        self.workflow.approve_plan("issue",digest,7,"event-task")
        self.agents.update_definition(self.main.id,expected_revision=1,name="Main 2",role="Coordination",responsibilities=self.agents.current_definition(self.main.id).responsibilities,exclusions=(),provenance={"source":"approved-plan"})
        task=self.repo.query_one("SELECT id FROM tasks WHERE plan_revision_id=?",(pid,))
        with self.assertRaises(ConflictError): self.workflow.execute_task(task["id"])
        self.assertEqual(self.repo.query_one("SELECT status FROM tasks WHERE id=?",(task["id"],))["status"],"BLOCKED")


if __name__ == "__main__": unittest.main()
