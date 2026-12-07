from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_m07_github_labels import GitHubLabelLifecycleTests
from tests.test_m08_incidents import IncidentNotificationTests
from vibecoder.incidents import IncidentService
from vibecoder.scheduler_v1 import PersistentScheduler
from vibecoder.sqlite import SCHEMA_VERSION, SQLiteRepository
from vibecoder.timebase import TemporalDiagnostics


class FakeClock:
    def __init__(self):
        self.wall=datetime(2026,1,1,tzinfo=timezone.utc);self.mono=0.0
    def utc_now(self):return self.wall
    def monotonic(self):return self.mono
    def advance(self,wall,mono):self.wall+=timedelta(seconds=wall);self.mono+=mono


class TemporalChronologyTests(GitHubLabelLifecycleTests):
    def test_local_clock_ahead_does_not_reject_remote_causal_approval(self):
        issue,plan=self.propose()
        self.repo.execute("UPDATE workflow_publications SET created_at='2099-12-31T23:59:59+00:00' WHERE plan_revision_id=?",(plan["id"],))
        self.api.event(801,"labeled","vibecoder:approve",created="2026-12-01T10:01:00+00:00")
        self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],1)

    def test_premature_and_equal_timestamp_approvals_do_not_authorize(self):
        issue,plan=self.propose();published=self.repo.query_one("SELECT remote_created_at FROM workflow_publications WHERE plan_revision_id=?",(plan["id"],))["remote_created_at"]
        self.api.event(802,"labeled","vibecoder:approve",created=published);self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT state FROM plan_label_actions WHERE label_event_id=(SELECT id FROM github_label_events WHERE remote_event_id='802')")["state"],"HELD")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],0)

    def test_missing_remote_publication_evidence_is_held_then_reconciled(self):
        issue,plan=self.propose();self.repo.execute("UPDATE workflow_publications SET remote_created_at=NULL WHERE plan_revision_id=?",(plan["id"],))
        published_comment=next(x for x in self.api.posted if f"vibecoder:plan:{plan['id']}" in x["body"]);published_comment["created_at"]=None
        self.api.event(803,"labeled","vibecoder:approve",created="2026-12-01T10:01:00+00:00");self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT state FROM temporal_event_holds")["state"],"HELD")
        published_comment["created_at"]="2026-11-30T10:00:00+00:00"
        self.service.poll("project")
        self.assertEqual(self.repo.query_one("SELECT state FROM temporal_event_holds")["state"],"RELEASED")
        self.assertEqual(self.repo.query_one("SELECT count(*) n FROM approvals")["n"],1)

    def test_equal_timestamp_activation_and_deactivation_are_ambiguous(self):
        self.api.event(804,"labeled","vibecoder:active",created="2026-12-02T10:00:00+00:00")
        self.api.event(805,"unlabeled","vibecoder:active",created="2026-12-02T10:00:00+00:00")
        self.service.poll("project")
        rows=self.repo.query_all("SELECT processing_state,result FROM github_label_events WHERE remote_event_id IN ('804','805') ORDER BY remote_event_id")
        self.assertEqual([(x["processing_state"],x["result"]) for x in rows],[("AMBIGUOUS","INCOMPATIBLE_ACTIVATION_ORDER")]*2)


class ClockDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.repo=SQLiteRepository(Path(self.tmp.name)/"db");self.clock=FakeClock();self.diag=TemporalDiagnostics(self.repo,self.clock,boot_id="boot")
    def tearDown(self):self.repo.close();self.tmp.cleanup()
    def test_discontinuity_is_detected_but_does_not_authorize_anything(self):
        self.diag.observe_local();self.clock.advance(120,1);result=self.diag.observe_local()
        self.assertEqual(result["status"],"UNSAFE");self.assertGreater(result["last_discontinuity_seconds"],60)
    def test_two_stable_intervals_recover_unsafe_to_unknown_not_healthy(self):
        self.diag.observe_local();self.clock.advance(120,1);self.assertEqual(self.diag.observe_local()["status"],"UNSAFE")
        self.clock.advance(1,1);self.assertEqual(self.diag.observe_local()["status"],"UNSAFE")
        self.clock.advance(1,1);result=self.diag.observe_local()
        self.assertEqual((result["status"],result["source"]),("UNKNOWN","LOCAL_STABLE_AFTER_DISCONTINUITY"))
    def test_remote_estimate_has_uncertainty_and_thresholds_are_diagnostic(self):
        before=self.clock.utc_now();after=before+timedelta(seconds=2);remote=before+timedelta(seconds=32)
        result=self.diag.observe_remote(remote,local_before=before,local_after=after)
        self.assertEqual(result["status"],"DEGRADED");self.assertEqual(result["uncertainty_seconds"],1)
    def test_schema_is_v14(self):self.assertEqual(SCHEMA_VERSION,14)


class MonotonicCapacityTests(IncidentNotificationTests):
    def test_wall_jump_does_not_reach_capacity_threshold(self):
        self.capacity_wait();clock=FakeClock();service=IncidentService(self.repo,self.workflow,clock=clock)
        self.assertEqual(service.observe()["opened"],0);clock.advance(7200,10)
        self.assertEqual(service.observe()["opened"],0)
        clock.advance(0,890);self.assertEqual(service.observe()["opened"],1)

    def test_unsafe_discontinuity_retains_due_scheduler_jobs(self):
        clock=FakeClock();scheduler=PersistentScheduler(self.repo,self.workflow,clock=clock)
        scheduler.temporal.observe_local();clock.advance(7200,1)
        stamp="2026-01-01T00:00:00+00:00"
        self.repo.execute("INSERT INTO scheduled_jobs VALUES('clock-job','project','POLL_PROJECT','project','project','PENDING',0,?,0,'clock-job-key',?,?)",(stamp,stamp,stamp))
        self.assertIsNone(scheduler.cycle())
        self.assertEqual(self.repo.query_one("SELECT state FROM scheduled_jobs WHERE id='clock-job'")["state"],"PENDING")


if __name__=="__main__":unittest.main()
