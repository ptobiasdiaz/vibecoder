"""Persistent conservative scheduler for the 0.0.1 workflow."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from typing import Any

from .github_identity import utc_now
from .errors import RetryDeferred
from .hybrid_sessions import AgentBusyError
from .sqlite import SQLiteRepository


class PersistentScheduler:
    SAFE_RETRY_KINDS = frozenset({"POLL_PROJECT", "GENERATE_PLAN", "PUBLISH_PLAN", "PUBLISH_CONVERSATION", "POLL_PULL_REQUESTS"})

    def __init__(self, repository: SQLiteRepository, workflows: Any, *, runner_id: str | None = None,
                 lease_seconds: int = 120):
        self.repository, self.workflows = repository, workflows
        self.runner_id = runner_id or f"daemon:{uuid.uuid4()}"
        self.lease_seconds = lease_seconds

    def ensure_poll_jobs(self) -> None:
        now = utc_now()
        for row in self.repository.query_all("SELECT id FROM projects WHERE status='ENABLED'"):
            key = f"poll-project:{row['id']}"
            self.repository.execute("INSERT OR IGNORE INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',0,?,0,?,?,?)",
                (str(uuid.uuid4()),row["id"],"POLL_PROJECT","project",row["id"],now,key,now,now))

    def recover(self) -> int:
        now=utc_now(); recovered=self._recover_expired_jobs(now)
        # A task which stopped while preparing/merging its local workspace has
        # not started the provider and cannot have produced a remote effect.
        # Classify that state explicitly instead of manufacturing UNKNOWN.
        for attempt in self.repository.query_all("SELECT a.id,a.operation_id,tr.id run_id FROM workflow_attempts a JOIN task_runs tr ON tr.task_id=a.operation_id WHERE a.operation_kind='TASK' AND a.status='RUNNING' AND a.provider_execution_id IS NULL AND tr.status='PREPARING'"):
            self.repository.execute("UPDATE workflow_attempts SET status='FAILED',failure_class='FUNCTIONAL',error_category='WORKSPACE_PREPARATION_INTERRUPTED',updated_at=? WHERE id=?",(now,attempt["id"]))
            self.repository.execute("UPDATE task_runs SET status='FAILED',updated_at=? WHERE id=?",(now,attempt["run_id"]))
            self.repository.execute("UPDATE tasks SET status='BLOCKED',updated_at=? WHERE id=?",(now,attempt["operation_id"]))
        for attempt in self.repository.query_all("SELECT a.id,a.provider_execution_id FROM workflow_attempts a LEFT JOIN provider_executions e ON e.id=a.provider_execution_id WHERE a.status='RUNNING' AND (a.provider_execution_id IS NULL OR e.outcome='UNKNOWN')"):
            self.repository.execute("UPDATE workflow_attempts SET status='UNKNOWN',failure_class='AMBIGUOUS',error_category='DAEMON_RESTART',updated_at=? WHERE id=?",(now,attempt["id"]))
            self._barrier(f"intento interrumpido requiere reconciliación: {attempt['id']}")
        return recovered

    def _recover_expired_jobs(self, now: str | None = None) -> int:
        """Recover leases that expire after startup without guessing effects."""
        now=now or utc_now(); rows=self.repository.query_all("SELECT j.id,j.kind,j.source_id FROM scheduled_jobs j JOIN job_leases l ON l.job_id=j.id WHERE j.state='RUNNING' AND l.expires_at<?",(now,))
        for row in rows:
            # A crashed local poll can safely be repeated; provider and publication
            # jobs rely on their own idempotency records. Task execution cannot.
            pre_effect = row["kind"]=="EXECUTE_TASK" and self.repository.query_one("SELECT 1 FROM workflow_attempts a JOIN task_runs tr ON tr.task_id=a.operation_id WHERE a.operation_kind='TASK' AND a.operation_id=? AND a.status='RUNNING' AND a.provider_execution_id IS NULL AND tr.status='PREPARING'",(row["source_id"],))
            conversation_safe=False
            if row["kind"] in {"INTERPRET_MESSAGE","RESPOND_DELEGATION"}:
                suffix="interpret" if row["kind"]=="INTERPRET_MESSAGE" else "specialist"
                execution=self.repository.query_one("SELECT outcome FROM provider_executions WHERE idempotency_key LIKE ? ORDER BY created_at DESC LIMIT 1",(f"conversation:{row['source_id']}:{suffix}:attempt:%",))
                conversation_safe=not execution or execution.get("outcome") not in {None,"UNKNOWN"}
            state="FAILED" if pre_effect else "PENDING" if row["kind"] in self.SAFE_RETRY_KINDS or conversation_safe else "UNKNOWN"
            self.repository.execute("UPDATE scheduled_jobs SET state=?,updated_at=? WHERE id=?",(state,now,row["id"]))
            self.repository.execute("DELETE FROM job_leases WHERE job_id=?",(row["id"],))
            if state=="UNKNOWN":
                if row["kind"] in {"INTERPRET_MESSAGE","RESPOND_DELEGATION"}:self.repository.execute("UPDATE conversation_requests SET state='UNKNOWN',error_category='DAEMON_RESTART',updated_at=? WHERE id=?",(now,row["source_id"]))
                self._barrier(f"job interrumpido con efecto incierto: {row['id']}")
        return len(rows)

    def cycle(self) -> dict[str, Any] | None:
        self._recover_expired_jobs()
        workers=getattr(self.workflows,"workers",None)
        if workers is not None and hasattr(workers,"progress_retirements"):
            workers.progress_retirements()
        if self._blocked(): return None
        self.ensure_poll_jobs(); job=self._claim()
        if not job:return None
        heartbeat_stop, heartbeat_thread = self._start_lease_heartbeat(job)
        try:
            result=self._dispatch(job)
        except AgentBusyError as exc:
            # Agent mutual exclusion is ordinary scheduler contention, not an
            # execution failure. No worker or provider attempt was consumed.
            self.repository.execute("DELETE FROM job_leases WHERE job_id=?",(job["id"],))
            eligible=(datetime.now(timezone.utc)+timedelta(seconds=5)).isoformat()
            self.repository.execute("UPDATE scheduled_jobs SET state='PENDING',eligible_at=?,updated_at=? WHERE id=?",
                                    (eligible,utc_now(),job["id"]))
            return {"job_id":job["id"],"state":"PENDING","error":type(exc).__name__,
                    "next_retry_at":eligible}
        except RetryDeferred as exc:
            # The provider confirmed that no useful effect completed.  Keep
            # the same logical job pending, but the workflow will allocate a
            # fresh immutable provider-attempt identity when it becomes due.
            self.repository.execute("DELETE FROM job_leases WHERE job_id=?",(job["id"],))
            self.repository.execute("UPDATE scheduled_jobs SET state='PENDING',eligible_at=?,updated_at=? WHERE id=?",
                                    (exc.next_retry_at,utc_now(),job["id"]))
            return {"job_id":job["id"],"state":"PENDING","error":exc.code,
                    "next_retry_at":exc.next_retry_at}
        except Exception as exc:
            current=self.repository.query_one("SELECT attempts FROM scheduled_jobs WHERE id=?",(job["id"],)) or {"attempts":1}
            if job["kind"] in self.SAFE_RETRY_KINDS and int(current["attempts"])<5 and not self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE'"):
                self.repository.execute("DELETE FROM job_leases WHERE job_id=?",(job["id"],));eligible=(datetime.now(timezone.utc)+timedelta(seconds=min(300,15*(2**(int(current['attempts'])-1))))).isoformat();self.repository.execute("UPDATE scheduled_jobs SET state='PENDING',eligible_at=?,updated_at=? WHERE id=?",(eligible,utc_now(),job["id"]));state="PENDING"
            else:
                self._finish(job,"FAILED",type(exc).__name__);state="FAILED"
            return {"job_id":job["id"],"state":state,"error":type(exc).__name__}
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=max(1.0, self.lease_seconds / 3))
        self._finish(job,"COMPLETED",None)
        if job["kind"]=="POLL_PROJECT":
            # Recurring polling is a new job, never mutation of a completed one.
            if not self.repository.query_one("SELECT 1 FROM scheduled_jobs WHERE kind='POLL_PROJECT' AND source_id=? AND state IN ('PENDING','RUNNING')",(job["source_id"],)):
                next_at=(datetime.now(timezone.utc)+timedelta(seconds=30)).isoformat()
                key=f"poll-project:{job['project_id']}:{next_at}"
                now=utc_now();self.repository.execute("INSERT INTO scheduled_jobs VALUES(?,?,?,?,?,'PENDING',0,?,0,?,?,?)",
                    (str(uuid.uuid4()),job["project_id"],"POLL_PROJECT","project",job["project_id"],next_at,key,now,now))
        return {"job_id":job["id"],"state":"COMPLETED","result":result}

    def status(self) -> dict[str, Any]:
        counts={str(x["state"]):int(x["n"]) for x in self.repository.query_all("SELECT state,count(*) n FROM scheduled_jobs GROUP BY state")}
        return {"runner_id":self.runner_id,"jobs":counts,"leases":int(self.repository.query_one("SELECT count(*) n FROM job_leases")["n"]),
                "unknown_external_operations":int(self.repository.query_one("SELECT count(*) n FROM external_operations WHERE status='UNKNOWN'")["n"])}

    def reconcile(self, actor: str) -> dict[str, int]:
        # Reconciliation never guesses remote outcomes. It only releases jobs
        # whose corresponding durable operation has confirmed success.
        remote=self.workflows.reconcile_unknown();local=self.workflows.reconcile_incomplete_tasks();changed=int(local.get("changed",0))
        conversations=self.workflows.reconcile_incomplete_conversations();changed+=int(conversations.get("changed",0))
        for row in self.repository.query_all("SELECT j.id FROM scheduled_jobs j JOIN external_operations o ON o.source_id=j.source_id WHERE j.state='UNKNOWN' AND o.status='SUCCEEDED'"):
            self.repository.execute("UPDATE scheduled_jobs SET state='COMPLETED',updated_at=? WHERE id=?",(utc_now(),row["id"]));changed+=1
        self.repository.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),actor,"maintenance.reconcile","scheduler",None,"SUCCEEDED",f'{{"changed":{changed}}}',utc_now()))
        return {"changed":changed,"remote_confirmed":int(remote.get("confirmed",0)),"blocked":int(local.get("blocked",0)),
                "conversations_requeued":int(conversations.get("requeued",0))}

    def _claim(self):
        now=utc_now(); expires=(datetime.now(timezone.utc)+timedelta(seconds=self.lease_seconds)).isoformat(); token=str(uuid.uuid4())
        with self.repository.transaction():
            row=self.repository.query_one("""SELECT j.* FROM scheduled_jobs j
                WHERE j.state='PENDING' AND j.eligible_at<=?
                AND (j.kind<>'POLL_PROJECT' OR NOT EXISTS(
                    SELECT 1 FROM scheduled_jobs active WHERE active.kind='POLL_PROJECT'
                    AND active.source_id=j.source_id AND active.state='RUNNING'))
                ORDER BY j.priority DESC,j.created_at,j.id LIMIT 1""",(now,))
            if not row:return None
            self.repository.execute("UPDATE scheduled_jobs SET state='RUNNING',attempts=attempts+1,updated_at=? WHERE id=?",(now,row["id"]))
            self.repository.execute("INSERT INTO job_leases VALUES(?,?,?,?,?,?)",(row["id"],self.runner_id,token,now,now,expires))
        return {**row,"lease_token":token}

    def _start_lease_heartbeat(self, job: dict[str, Any]) -> tuple[Event, Thread]:
        """Keep a claimed job live while dispatch performs blocking I/O.

        Scheduler runners use independent SQLite connections.  Without this
        heartbeat, a second runner can mistake a healthy provider execution
        for a crashed runner as soon as the initial lease expires.
        """
        stop = Event()
        interval = max(0.1, self.lease_seconds / 3)

        def heartbeat() -> None:
            repository = SQLiteRepository(self.repository.path)
            try:
                while not stop.wait(interval):
                    now = utc_now()
                    expires = (datetime.now(timezone.utc)+timedelta(seconds=self.lease_seconds)).isoformat()
                    cursor = repository.connection.execute(
                        """UPDATE job_leases SET heartbeat_at=?,expires_at=?
                           WHERE job_id=? AND runner_id=? AND lease_token=?
                           AND EXISTS(SELECT 1 FROM scheduled_jobs
                                      WHERE id=? AND state='RUNNING')""",
                        (now,expires,job["id"],self.runner_id,job["lease_token"],job["id"]))
                    if cursor.rowcount != 1:
                        return
            finally:
                repository.close()

        thread = Thread(target=heartbeat,name=f"job-heartbeat-{job['id']}",daemon=True)
        thread.start()
        return stop,thread

    def _dispatch(self,job):
        if job["kind"]=="POLL_PROJECT":return self.workflows.poll(str(job["project_id"]))
        if job["kind"]=="GENERATE_PLAN":return self.workflows.generate_plan(str(job["source_id"]))
        if job["kind"]=="PUBLISH_PLAN":return self.workflows.publish_plan(str(job["source_id"]))
        if job["kind"]=="EXECUTE_TASK":return self.workflows.execute_task(str(job["source_id"]))
        if job["kind"]=="APPLY_CORRECTION":return self.workflows.apply_correction(str(job["source_id"]))
        if job["kind"]=="INTERPRET_MESSAGE":return self.workflows.interpret_message(str(job["source_id"]))
        if job["kind"]=="RESPOND_DELEGATION":return self.workflows.respond_delegation(str(job["source_id"]))
        if job["kind"]=="PUBLISH_CONVERSATION":return self.workflows.publish_conversation(str(job["source_id"]))
        raise ValueError(f"tipo de job no soportado: {job['kind']}")

    def _finish(self,job,state,error):
        now=utc_now();self.repository.execute("DELETE FROM job_leases WHERE job_id=?",(job["id"],));self.repository.execute("UPDATE scheduled_jobs SET state=?,updated_at=? WHERE id=?",(state,now,job["id"]))
        if state=="FAILED":self.repository.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),"scheduler","job.failed","scheduled_job",job["id"],"FAILED",f'{{"error":"{error}"}}',now))

    def _blocked(self):
        paused=self.repository.query_one("SELECT 1 FROM operational_pauses WHERE released_at IS NULL LIMIT 1")
        barrier=self.repository.query_one("SELECT 1 FROM recovery_barriers WHERE status='ACTIVE' LIMIT 1")
        github=self.repository.query_one("SELECT status FROM github_identity WHERE singleton=1")
        return bool(paused or barrier or not github or github["status"]!="ONLINE")

    def _barrier(self,reason):self.repository.execute("INSERT INTO recovery_barriers VALUES(?,?, 'ACTIVE',?,NULL,NULL)",(str(uuid.uuid4()),reason,utc_now()))
