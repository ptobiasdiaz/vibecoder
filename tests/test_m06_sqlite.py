import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vibecoder.agent_service import AgentService
from vibecoder.errors import ConflictError
from vibecoder.sqlite import (
    DatabaseKind, IncompatibleDatabaseError, SQLiteRepository, classify_database,
)


NOW = "2026-01-01T00:00:00Z"


class SQLiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "db.sqlite"
    def tearDown(self):
        self.tmp.cleanup()

    def test_initializes_schema_two_and_integrity(self):
        db = SQLiteRepository(self.path)
        self.assertEqual(db.schema_version, 15)
        self.assertEqual(db.integrity_check(), ["ok"])
        db.close()
        self.assertEqual(classify_database(self.path), DatabaseKind.CURRENT)

    def seed_project(self, db):
        db.execute("INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",
                   ("r", 10, None, "owner", "repo", "owner/repo", "main", NOW, NOW))
        db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",
                   ("p", "repo", "r", "main", "abc", "ENABLED", NOW, NOW))

    def test_foreign_keys_uniqueness_last_user_and_transaction(self):
        db = SQLiteRepository(self.path)
        self.seed_project(db)
        db.execute("INSERT INTO project_authorized_users VALUES(?,?,?,?,?)", ("p", 1, "alice", NOW, None))
        with self.assertRaises(ConflictError):
            db.remove_project_authorization("p", 1)
        with self.assertRaisesRegex(ConflictError,r"INSERT INTO project_authorized_users"):
            db.execute("INSERT INTO project_authorized_users VALUES(?,?,?,?,?)", ("p", 1, "other", NOW, None))
        with self.assertRaises(RuntimeError):
            with db.transaction():
                db.execute("INSERT INTO installation VALUES(?,?,?)", ("i", NOW, NOW))
                raise RuntimeError("rollback")
        self.assertIsNone(db.query_one("SELECT * FROM installation"))
        db.close()

    def test_agent_scope_and_immutable_revisions(self):
        db = SQLiteRepository(self.path)
        self.seed_project(db)
        db.execute("INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)", ("r2", 11, None, "owner", "two", "owner/two", "main", NOW, NOW))
        # Project display names may collide; canonical repository names disambiguate them.
        db.execute("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)", ("p2", "repo", "r2", "main", "abc", "ENABLED", NOW, NOW))
        agents = [AgentService(db).create_main(pid, actor="test") for pid in ("p", "p2")]
        with self.assertRaises(ConflictError):
            db.execute("UPDATE agent_definition_revisions SET role=? WHERE agent_id=?", ("changed", agents[0].id))
        # A provider session cannot cross the agent's project boundary.
        with self.assertRaises(ConflictError):
            db.execute("INSERT INTO provider_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("s", "p2", agents[0].id, "missing", None, "purpose", "hash", None,
                        "ACTIVE", "{}", NOW, NOW))
        db.close()

    def test_approval_is_bound_to_exact_plan_hash(self):
        db = SQLiteRepository(self.path)
        self.seed_project(db)
        db.execute("INSERT INTO issue_workflows VALUES(?,?,?,?,?,?,?)",
                   ("i", "p", 10, 1, "PLANNING", NOW, NOW))
        db.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)",
                   ("plan", "i", 1, "PROPOSED", "expected", "{}", 2, "catalog", "{}", NOW))
        with self.assertRaises(ConflictError):
            db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",
                       ("approval", "plan", "wrong", 1, "event", NOW))
        db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",
                   ("approval", "plan", "expected", 1, "event", NOW))
        db.close()

    def assert_rejected_unchanged(self, setup, expected):
        setup()
        before = hashlib.sha256(self.path.read_bytes()).digest()
        with self.assertRaises(IncompatibleDatabaseError) as caught:
            SQLiteRepository(self.path)
        self.assertEqual(caught.exception.kind, expected)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), before)

    def create_foreign_schema(self, table):
        connection=sqlite3.connect(self.path)
        try:
            connection.execute(f"CREATE TABLE {table}(id TEXT)");connection.commit()
        finally:connection.close()

    def test_rejects_legacy_unknown_and_corrupt_without_modification(self):
        self.assert_rejected_unchanged(lambda: self.create_foreign_schema("codex_accounts"), DatabaseKind.LEGACY_0_4)
        self.path.unlink()
        self.assert_rejected_unchanged(lambda: self.create_foreign_schema("alien"), DatabaseKind.UNKNOWN)
        self.path.unlink()
        self.assert_rejected_unchanged(lambda: self.path.write_bytes(b"not sqlite"), DatabaseKind.CORRUPT)

    def test_discarded_events_have_no_body_column(self):
        db = SQLiteRepository(self.path)
        columns = {row["name"] for row in db.query_all("PRAGMA table_info(discarded_events)")}
        self.assertNotIn("body", columns)
        db.close()

    def test_migrates_v10_to_v11_without_reclassifying_existing_state(self):
        db=SQLiteRepository(self.path)
        db.execute("INSERT INTO recovery_barriers VALUES('barrier','historical unknown','ACTIVE',?,NULL,NULL)",(NOW,))
        db.close()
        connection=sqlite3.connect(self.path)
        try:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("DROP TABLE workspace_restorations")
            connection.execute("DROP TABLE execution_phase_evidence")
            connection.execute("DROP TABLE runtime_result_handoffs")
            connection.execute("DROP TABLE temporal_event_holds")
            connection.execute("DROP TABLE temporal_diagnostics")
            connection.execute("ALTER TABLE workflow_publications DROP COLUMN remote_created_at")
            connection.execute("DROP TABLE notification_outbox")
            connection.execute("DROP TABLE operational_incidents")
            connection.execute("DROP TABLE planning_validation_proposals")
            connection.execute("DROP TABLE planning_validation_operations")
            for column in ("planning_context_json","invalid_plan_json","planning_diagnostics_json","planning_correction_count"):
                connection.execute(f"ALTER TABLE conversation_requests DROP COLUMN {column}")
            connection.execute("DROP TABLE worker_capacity_reservations")
            connection.execute("DROP TABLE capacity_waits")
            connection.execute("ALTER TABLE schema_metadata RENAME TO schema_metadata_v11")
            connection.execute("""CREATE TABLE schema_metadata (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                schema_version INTEGER NOT NULL CHECK(schema_version=10),
                product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2'))""")
            connection.execute("INSERT INTO schema_metadata VALUES(1,10,'vibecoder-0.0.2')")
            connection.execute("DROP TABLE schema_metadata_v11")
            connection.commit()
        finally:connection.close()
        self.assertEqual(classify_database(self.path),DatabaseKind.MIGRATABLE)
        migrated=SQLiteRepository(self.path)
        self.assertEqual(migrated.schema_version,15)
        self.assertEqual(migrated.query_one("SELECT status FROM recovery_barriers WHERE id='barrier'")["status"],"ACTIVE")
        self.assertEqual(migrated.integrity_check(),["ok"])
        self.assertEqual(migrated.query_all("PRAGMA foreign_key_check"),[])
        migrated.close()

    def test_migrates_v11_to_v12_and_rolls_back_an_interrupted_migration(self):
        root=Path(__file__).parents[1]/"vibecoder"/"migrations"
        connection=sqlite3.connect(self.path)
        try:
            for name in ("0009_schema.sql","0010_unknown_recovery.sql","0011_scheduler_capacity.sql"):
                connection.executescript((root/name).read_text(encoding="utf-8"))
        finally:connection.close()
        bad=Path(self.tmp.name)/"bad-v12.sql"
        bad.write_text("BEGIN IMMEDIATE; CREATE TABLE partial_v12(id); SELECT * FROM absent; COMMIT;",encoding="utf-8")
        with patch("vibecoder.sqlite.MIGRATION_11_12_FILE",bad):
            with self.assertRaises(sqlite3.DatabaseError):SQLiteRepository(self.path)
        check=sqlite3.connect(self.path)
        try:
            self.assertEqual(check.execute("SELECT schema_version FROM schema_metadata").fetchone()[0],11)
            self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='partial_v12'").fetchone())
        finally:check.close()
        migrated=SQLiteRepository(self.path)
        self.assertEqual(migrated.schema_version,15)
        self.assertIsNotNone(migrated.query_one("SELECT name FROM sqlite_master WHERE name='planning_validation_operations'"))
        migrated.close()

    def test_migrates_v12_to_v13_atomically_without_historical_notifications(self):
        root=Path(__file__).parents[1]/"vibecoder"/"migrations"
        connection=sqlite3.connect(self.path)
        try:
            for name in ("0009_schema.sql","0010_unknown_recovery.sql","0011_scheduler_capacity.sql","0012_plan_validation.sql"):
                connection.executescript((root/name).read_text(encoding="utf-8"))
        finally:connection.close()
        bad=Path(self.tmp.name)/"bad-v13.sql";bad.write_text("BEGIN IMMEDIATE; CREATE TABLE partial_v13(id); SELECT * FROM absent; COMMIT;",encoding="utf-8")
        with patch("vibecoder.sqlite.MIGRATION_12_13_FILE",bad):
            with self.assertRaises(sqlite3.DatabaseError):SQLiteRepository(self.path)
        check=sqlite3.connect(self.path)
        try:
            self.assertEqual(check.execute("SELECT schema_version FROM schema_metadata").fetchone()[0],12)
            self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='partial_v13'").fetchone())
        finally:check.close()
        migrated=SQLiteRepository(self.path)
        self.assertEqual(migrated.schema_version,15)
        self.assertEqual(migrated.query_all("SELECT * FROM operational_incidents"),[])
        self.assertEqual(migrated.query_all("SELECT * FROM notification_outbox"),[])
        migrated.close()

    def test_migrates_v13_to_v14_atomically_without_inventing_remote_time(self):
        root=Path(__file__).parents[1]/"vibecoder"/"migrations";connection=sqlite3.connect(self.path)
        try:
            for name in ("0009_schema.sql","0010_unknown_recovery.sql","0011_scheduler_capacity.sql","0012_plan_validation.sql","0013_incident_notifications.sql"):
                connection.executescript((root/name).read_text(encoding="utf-8"))
        finally:connection.close()
        bad=Path(self.tmp.name)/"bad-v14.sql";bad.write_text("BEGIN IMMEDIATE; CREATE TABLE partial_v14(id); SELECT * FROM absent; COMMIT;",encoding="utf-8")
        with patch("vibecoder.sqlite.MIGRATION_13_14_FILE",bad):
            with self.assertRaises(sqlite3.DatabaseError):SQLiteRepository(self.path)
        check=sqlite3.connect(self.path)
        try:
            self.assertEqual(check.execute("SELECT schema_version FROM schema_metadata").fetchone()[0],13)
            self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='partial_v14'").fetchone())
        finally:check.close()
        migrated=SQLiteRepository(self.path)
        self.assertEqual(migrated.schema_version,15);self.assertEqual(migrated.query_all("SELECT * FROM temporal_event_holds"),[])
        self.assertEqual(migrated.query_all("SELECT * FROM temporal_diagnostics"),[]);migrated.close()

    def test_migrates_v14_to_v15_without_inventing_runtime_results(self):
        root=Path(__file__).parents[1]/"vibecoder"/"migrations";connection=sqlite3.connect(self.path)
        try:
            for name in ("0009_schema.sql","0010_unknown_recovery.sql","0011_scheduler_capacity.sql",
                         "0012_plan_validation.sql","0013_incident_notifications.sql","0014_temporal_robustness.sql"):
                connection.executescript((root/name).read_text(encoding="utf-8"))
        finally:connection.close()
        migrated=SQLiteRepository(self.path)
        self.assertEqual(migrated.schema_version,15)
        self.assertEqual(migrated.query_all("SELECT * FROM runtime_result_handoffs"),[])
        self.assertEqual(migrated.query_all("SELECT * FROM workspace_restorations"),[])
        self.assertEqual(migrated.query_all("PRAGMA foreign_key_check"),[])
        migrated.close()

    def test_interrupted_v15_migration_rolls_back_to_v14(self):
        root=Path(__file__).parents[1]/"vibecoder"/"migrations";connection=sqlite3.connect(self.path)
        try:
            for name in ("0009_schema.sql","0010_unknown_recovery.sql","0011_scheduler_capacity.sql",
                         "0012_plan_validation.sql","0013_incident_notifications.sql","0014_temporal_robustness.sql"):
                connection.executescript((root/name).read_text(encoding="utf-8"))
        finally:connection.close()
        bad=Path(self.tmp.name)/"bad-v15.sql"
        bad.write_text("BEGIN IMMEDIATE; CREATE TABLE partial_v15(id); SELECT * FROM absent; COMMIT;",encoding="utf-8")
        with patch("vibecoder.sqlite.MIGRATION_14_15_FILE",bad):
            with self.assertRaises(sqlite3.DatabaseError):SQLiteRepository(self.path)
        check=sqlite3.connect(self.path)
        try:
            self.assertEqual(check.execute("SELECT schema_version FROM schema_metadata").fetchone()[0],14)
            self.assertIsNone(check.execute("SELECT name FROM sqlite_master WHERE name='partial_v15'").fetchone())
        finally:check.close()

