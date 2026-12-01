from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from vibecoder.agent_service import AgentService
from vibecoder.errors import ConflictError
from vibecoder.multi_agent_plans import MultiAgentPlanService, canonical_json
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.sqlite import SQLiteRepository
from vibecoder.task_naming import (canonical_branch, canonical_pr_title,
                                   has_task_marker, pull_request_body,
                                   task_reference)
from vibecoder.workflows_v1 import WorkflowService

NOW="2026-12-01T12:00:00+00:00"


class Identity:
    def credential_for_internal_use(self):return "synthetic",{"github_user_id":7}


class TaskNamingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/"db";self.db=SQLiteRepository(self.path)
        self.db.execute("INSERT INTO github_repositories VALUES('repo',1,NULL,'owner','demo','owner/demo','main',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO projects VALUES('project','demo','repo','main',?,'ENABLED',?,?)",("a"*40,NOW,NOW))
        self.db.execute("INSERT INTO issue_workflows VALUES('issue','project',25,25,'PLANNING',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO project_authorized_users VALUES('project',7,'owner',?,NULL)",(NOW,))
        AgentService(self.db).create_main("project",actor="fixture");self.plans=MultiAgentPlanService(self.db);self.workflow=WorkflowService(self.db,Identity(),object())
    def tearDown(self):self.db.close();self.temp.cleanup()
    @staticmethod
    def task(local,title="Work",deps=()):return {"id":local,"title":title,"description":"Implement "+title,"agent":"main","dependencies":list(deps),"acceptance":["Tests pass"]}
    def value(self,tasks=(),operations=()):return {"version":2,"objective":"Build","description":"Approved","architecture_decisions":[],"agent_operations":list(operations),"tasks":list(tasks)}
    def persist(self,value,*,cycle_state="PROPOSED"):
        validated=self.plans.validate("project",value);encoded=canonical_json(validated.canonical);digest=hashlib.sha256(encoded.encode()).hexdigest();pid=str(uuid.uuid4());catalog,cdigest=self.plans.catalog("project")
        revision=int(self.db.query_one("SELECT coalesce(max(revision),0)+1 n FROM plan_revisions WHERE issue_id='issue'")["n"]);sequence=int(self.db.query_one("SELECT coalesce(max(sequence),0)+1 n FROM plan_cycles WHERE issue_id='issue'")["n"]);cycle=str(uuid.uuid4())
        with self.db.transaction():
            self.db.execute("INSERT INTO plan_cycles VALUES(?, 'issue', ?, ?, NULL, ?, ?)",(cycle,sequence,cycle_state,NOW,NOW))
            self.db.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)",(pid,"issue",revision,"PROPOSED",digest,encoded,2,cdigest,canonical_json(catalog),NOW))
            self.db.execute("INSERT INTO plan_revision_cycles VALUES(?,?,1,'ELIGIBLE')",(pid,cycle))
            for ordinal,op in enumerate(validated.operations):self.db.execute("INSERT INTO plan_agent_operations VALUES(?,?,?,?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),pid,ordinal,op.operation,op.identifier,op.expected_revision,canonical_json(op.payload),op.justification,"PROPOSED",None,None))
        return pid,digest,cycle
    def materialize(self,tasks):
        pid,digest,cycle=self.persist(self.value(tasks));self.assertEqual(self.workflow.approve_plan("issue",digest,7,"event-"+pid),1);return pid,cycle

    def test_scenarios_a_b_numbers_only_on_final_materialization_in_approved_order(self):
        tasks=[self.task("architecture","Architecture"),self.task("sprites","Sprites",("architecture",)),self.task("tests","Tests",("sprites",))]
        pid,digest,cycle=self.persist(self.value(tasks));self.assertIsNone(self.db.query_one("SELECT * FROM issue_task_counters"));self.assertEqual(self.db.query_one("SELECT count(*) n FROM tasks")["n"],0)
        self.workflow.approve_plan("issue",digest,7,"approval")
        rows=self.db.query_all("SELECT id,logical_id,visible_number,visible_ref,canonical_branch FROM tasks ORDER BY visible_number")
        self.assertEqual([(x["logical_id"],x["visible_ref"]) for x in rows],[("architecture","issue25-t1"),("sprites","issue25-t2"),("tests","issue25-t3")])
        self.assertEqual(len({x["id"] for x in rows}),3);self.assertEqual(rows[1]["canonical_branch"],"vibecoder/issue25-p1-t2")
        deps=self.db.query_all("SELECT t.visible_ref task,p.visible_ref prerequisite FROM task_dependencies d JOIN tasks t ON t.id=d.task_id JOIN tasks p ON p.id=d.depends_on_task_id ORDER BY t.visible_number")
        self.assertEqual([(x["task"],x["prerequisite"]) for x in deps],[("issue25-t2","issue25-t1"),("issue25-t3","issue25-t2")])

    def test_scenarios_c_d_successive_and_administrative_plans_do_not_reuse_numbers(self):
        _,first=self.materialize([self.task("a"),self.task("b"),self.task("c")]);self.db.execute("UPDATE plan_cycles SET state='CANCELLED' WHERE id=?",(first,))
        operation={"operation":"create","identifier":"audio","name":"Audio","role":"Audio","responsibilities":["Sound"],"exclusions":[],"justification":"Need audio"}
        pid,digest,administrative=self.persist(self.value(operations=[operation]));self.workflow.approve_plan("issue",digest,7,"admin");self.assertEqual(self.db.query_one("SELECT last_number FROM issue_task_counters")["last_number"],3);self.db.execute("UPDATE plan_cycles SET state='COMPLETED' WHERE id=?",(administrative,))
        _,second=self.materialize([self.task("d"),self.task("e")]);self.db.execute("UPDATE tasks SET status='CANCELLED' WHERE visible_number=5");self.db.execute("UPDATE plan_cycles SET state='CANCELLED' WHERE id=?",(second,))
        self.materialize([self.task("f"),self.task("g")]);self.assertEqual([x["visible_number"] for x in self.db.query_all("SELECT visible_number FROM tasks ORDER BY visible_number")],[1,2,3,4,5,6,7])
        self.assertEqual(self.db.query_one("SELECT status FROM tasks WHERE visible_number=5")["status"],"CANCELLED")

    def test_scenario_e_materialization_rollback_does_not_consume_counter(self):
        pid,digest,cycle=self.persist(self.value([self.task("a"),self.task("b")]))
        with patch("vibecoder.workflows_v1.task_reference",side_effect=["issue25-t1",RuntimeError("injected")]):
            with self.assertRaises(RuntimeError):self.workflow.approve_plan("issue",digest,7,"approval")
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM tasks")["n"],0);self.assertIsNone(self.db.query_one("SELECT * FROM issue_task_counters"));self.assertIsNotNone(self.db.query_one("SELECT * FROM approvals"))
        self.assertEqual(self.workflow.approve_plan("issue",digest,7,"approval"),1);self.assertEqual([x["visible_number"] for x in self.db.query_all("SELECT visible_number FROM tasks ORDER BY visible_number")],[1,2])

    def test_scenario_f_concurrent_and_repeated_materialization_is_idempotent(self):
        pid,digest,cycle=self.persist(self.value([self.task("a"),self.task("b")]))
        barrier=threading.Barrier(2);results=[];errors=[]
        def approve(index):
            db=SQLiteRepository(self.path);service=WorkflowService(db,Identity(),object());barrier.wait()
            try:results.append(service.approve_plan("issue",digest,7,f"event-{index}"))
            except Exception as exc:errors.append(exc)
            finally:db.close()
        threads=[threading.Thread(target=approve,args=(x,)) for x in range(2)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        self.assertFalse(errors);self.assertEqual(sorted(results),[0,1]);self.assertEqual(self.db.query_one("SELECT count(*) n FROM tasks")["n"],2);self.assertEqual(self.db.query_one("SELECT last_number FROM issue_task_counters")["last_number"],2)
        self.assertEqual(self.workflow.approve_plan("issue",digest,7,"later"),0)

    def test_public_identity_is_immutable_and_naming_is_normalized(self):
        self.materialize([self.task("a","issue99-t8:\n  Render\x00 sprites  ")]);task=self.db.query_one("SELECT * FROM tasks")
        self.assertEqual(task["canonical_pr_title"],"issue25-t1: Render sprites");self.assertEqual(task["canonical_branch"],canonical_branch(25,1,1));self.assertEqual(task_reference(25,1),"issue25-t1")
        with self.assertRaises(ConflictError):self.db.execute("UPDATE tasks SET visible_number=2 WHERE id=?",(task["id"],))
        long=canonical_pr_title(25,1,"x"*1000);self.assertEqual(len(long),256);self.assertEqual(canonical_pr_title(25,2,"\n\x00"),"issue25-t2: Implement approved task")

    def test_pr_metadata_is_structured_correlated_and_secret_free(self):
        self.materialize([self.task("a","Render")]);task=self.db.query_one("""SELECT t.*,i.project_id,i.issue_number,r.canonical_name,p.revision plan_revision,p.canonical_hash plan_digest,
            pc.plan_id,c.sequence plan_number,a.identifier agent_identifier,pr.base_branch FROM tasks t JOIN issue_workflows i ON i.id=t.issue_id
            JOIN projects pr ON pr.id=i.project_id JOIN github_repositories r ON r.id=pr.repository_id JOIN plan_revisions p ON p.id=t.plan_revision_id
            JOIN plan_revision_cycles pc ON pc.plan_revision_id=p.id JOIN plan_cycles c ON c.id=pc.plan_id JOIN agents a ON a.id=t.agent_id""")
        attempt={"id":"attempt","attempt_number":2,"base_sha":"b"*40};body=pull_request_body(task=task,dependencies=[],attempt=attempt)
        self.assertTrue(has_task_marker(body,task["id"]));self.assertIn('"publication_attempt_number":2',body);self.assertIn('"plan_number":1',body);self.assertNotIn("synthetic",body);self.assertNotIn("worker",body.lower())

    def test_scenario_g_retry_preserves_uuid_number_branch_and_title(self):
        self.materialize([self.task("a","Render")]);before=self.db.query_one("SELECT * FROM tasks");self.db.execute("UPDATE tasks SET status='FAILED' WHERE id=?",(before["id"],));self.db.execute("UPDATE scheduled_jobs SET state='SUCCEEDED' WHERE source_id=?",(before["id"],))
        result=self.workflow.retry_task(before["visible_ref"],"admin");after=self.db.query_one("SELECT * FROM tasks WHERE id=?",(before["id"],))
        self.assertEqual(result["visible_ref"],"issue25-t1");self.assertEqual((after["id"],after["visible_number"],after["canonical_branch"],after["canonical_pr_title"]),(before["id"],1,before["canonical_branch"],before["canonical_pr_title"]));self.assertEqual(self.db.query_one("SELECT last_number FROM issue_task_counters")["last_number"],1)

    def test_scenario_k_issue_and_project_scopes_are_independent(self):
        self.materialize([self.task("a")]);self.db.execute("INSERT INTO issue_workflows VALUES('issue2','project',26,26,'PLANNING',?,?)",(NOW,NOW))
        self.db.execute("INSERT INTO github_repositories VALUES('repo2',2,NULL,'other','demo','other/demo','main',?,?)",(NOW,NOW));self.db.execute("INSERT INTO projects VALUES('project2','demo2','repo2','main',?,'ENABLED',?,?)",("b"*40,NOW,NOW));other=AgentService(self.db).create_main("project2",actor="fixture");self.db.execute("INSERT INTO issue_workflows VALUES('other-issue','project2',125,25,'PLANNING',?,?)",(NOW,NOW))
        for issue,plan,cycle,agent in (("issue2","plan2","cycle2",AgentService(self.db).get_main("project")),("other-issue","plan3","cycle3",other)):
            self.db.execute("INSERT INTO plan_cycles VALUES(?,?,1,'MATERIALIZED',NULL,?,?)",(cycle,issue,NOW,NOW));self.db.execute("INSERT INTO plan_revisions VALUES(?,?,1,'APPROVED',?,'{}',2,'digest','{}',?)",(plan,issue,"hash-"+plan,NOW));self.db.execute("INSERT INTO plan_revision_cycles VALUES(?,?,1,'ELIGIBLE')",(plan,cycle));self.db.execute("INSERT INTO issue_task_counters VALUES(?,1,?)",(issue,NOW))
            number=26 if issue=="issue2" else 25;self.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",("task-"+plan,plan,issue,"local",1,f"issue{number}-t1","Work",f"vibecoder/issue{number}-p1-t1",f"issue{number}-t1: Work",agent.id,agent.current_revision,"Work","[]","PENDING",NOW,NOW))
        self.assertEqual([x["last_number"] for x in self.db.query_all("SELECT last_number FROM issue_task_counters ORDER BY issue_id")],[1,1,1]);self.assertEqual(self.db.query_one("SELECT count(*) n FROM tasks WHERE visible_number=1")["n"],3)
        with self.assertRaisesRegex(ConflictError,"ambigu"):
            self.workflow.retry_task("issue25-t1","admin")
        original=self.db.query_one("SELECT id FROM tasks WHERE issue_id='issue'")
        self.db.execute("UPDATE tasks SET status='FAILED' WHERE id=?",(original["id"],))
        self.assertEqual(self.workflow.retry_task(original["id"],"admin")["task_id"],original["id"])

    def test_scenario_l_backup_restore_preserves_counter_and_requires_reconciliation(self):
        _,cycle=self.materialize([self.task("a")]);self.db.execute("UPDATE plan_cycles SET state='COMPLETED' WHERE id=?",(cycle,));self.db.execute("INSERT INTO operational_pauses VALUES('pause','GLOBAL',NULL,'ALL','backup','test',?,NULL)",(NOW,))
        maintenance=MaintenanceService(self.db,Path(self.temp.name),Path(self.temp.name)/"backups");backup=maintenance.create_backup("test")
        copy=sqlite3.connect(Path(backup["path"])/"vibecoder.db")
        try:self.assertEqual(copy.execute("SELECT last_number FROM issue_task_counters").fetchone()[0],1);self.assertEqual(copy.execute("SELECT visible_ref FROM tasks").fetchone()[0],"issue25-t1")
        finally:copy.close()
        maintenance.restore(backup["id"],"test");self.db.execute("UPDATE operational_pauses SET released_at=? WHERE released_at IS NULL",(NOW,))
        pid,digest,new_cycle=self.persist(self.value([self.task("b")]))
        with self.assertRaises(ConflictError):self.workflow.approve_plan("issue",digest,7,"after-restore")
        self.assertEqual(self.db.query_one("SELECT last_number FROM issue_task_counters")["last_number"],1)
        self.db.execute("UPDATE recovery_barriers SET status='CLEARED',cleared_at=?,cleared_by='test' WHERE status='ACTIVE'",(NOW,));self.assertEqual(self.workflow.approve_plan("issue",digest,7,"after-restore"),1);self.assertEqual(self.db.query_one("SELECT last_number FROM issue_task_counters")["last_number"],2)


if __name__=="__main__":unittest.main()
