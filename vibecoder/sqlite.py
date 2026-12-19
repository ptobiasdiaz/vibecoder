"""SQLite adapter for the clean vibecoder 0.0.2 development schema."""
from __future__ import annotations
import contextlib
import sqlite3
from collections.abc import Iterator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any
from .errors import ConflictError, NotFoundError, ValidationError

SCHEMA_VERSION = 15
PRODUCT_LINE = "vibecoder-0.0.2"
SCHEMA_FILE = Path(__file__).with_name("migrations") / "0009_schema.sql"
MIGRATION_9_10_FILE = Path(__file__).with_name("migrations") / "0010_unknown_recovery.sql"
MIGRATION_10_11_FILE = Path(__file__).with_name("migrations") / "0011_scheduler_capacity.sql"
MIGRATION_11_12_FILE = Path(__file__).with_name("migrations") / "0012_plan_validation.sql"
MIGRATION_12_13_FILE = Path(__file__).with_name("migrations") / "0013_incident_notifications.sql"
MIGRATION_13_14_FILE = Path(__file__).with_name("migrations") / "0014_temporal_robustness.sql"
MIGRATION_14_15_FILE = Path(__file__).with_name("migrations") / "0015_execution_handoffs.sql"

class DatabaseKind(StrEnum):
    NEW = "NEW"
    CURRENT = "CURRENT"
    MIGRATABLE = "MIGRATABLE"
    LEGACY_0_4 = "LEGACY_0_4"
    UNKNOWN = "UNKNOWN"
    CORRUPT = "CORRUPT"

class IncompatibleDatabaseError(ValidationError):
    def __init__(self, kind: DatabaseKind, message: str):
        self.kind = kind
        super().__init__(message)

def classify_database(path: str | Path) -> DatabaseKind:
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return DatabaseKind.NEW
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            check = connection.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                return DatabaseKind.CORRUPT
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "schema_metadata" in tables:
                row = connection.execute("SELECT schema_version,product_line FROM schema_metadata WHERE singleton=1").fetchone()
                if row == (SCHEMA_VERSION, PRODUCT_LINE):
                    return DatabaseKind.CURRENT
                if row in {(9, PRODUCT_LINE),(10, PRODUCT_LINE),(11, PRODUCT_LINE),(12, PRODUCT_LINE),(13, PRODUCT_LINE),(14, PRODUCT_LINE)}:
                    return DatabaseKind.MIGRATABLE
                return DatabaseKind.UNKNOWN
            markers = {"codex_accounts", "administrative_identities", "maintenance_records", "schema_migrations"}
            return DatabaseKind.LEGACY_0_4 if tables & markers else DatabaseKind.UNKNOWN
        finally:
            connection.close()
    except sqlite3.DatabaseError:
        return DatabaseKind.CORRUPT

class SQLiteRepository:
    def __init__(self, path: str | Path, *, initialize: bool = True):
        self.path = Path(path)
        kind = classify_database(self.path)
        if kind is DatabaseKind.NEW and not initialize:
            raise IncompatibleDatabaseError(kind, "base de datos no inicializada")
        if kind not in {DatabaseKind.NEW, DatabaseKind.CURRENT, DatabaseKind.MIGRATABLE}:
            messages = {
                DatabaseKind.LEGACY_0_4: "base de vibecoder 0.4.0 rechazada",
                DatabaseKind.UNKNOWN: "esquema SQLite desconocido",
                DatabaseKind.CORRUPT: "base SQLite corrupta",
            }
            raise IncompatibleDatabaseError(kind, messages[kind])
        if kind is DatabaseKind.NEW:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=30000")
        # Runtime history callbacks use independent authenticated connections.
        # WAL lets their short durable writes coexist with daemon reads; the
        # bounded busy timeout serializes the remaining single-writer windows.
        if self.connection.execute("PRAGMA journal_mode").fetchone()[0].casefold() != "wal":
            self.connection.execute("PRAGMA journal_mode=WAL")
        self._savepoint_index = 0
        if kind is DatabaseKind.NEW:
            try:
                self.connection.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.connection.close()
                raise
            kind = DatabaseKind.MIGRATABLE
        if kind is DatabaseKind.MIGRATABLE:
            try:
                version=int(self.connection.execute("SELECT schema_version FROM schema_metadata WHERE singleton=1").fetchone()[0])
                if version==9:
                    self.connection.executescript(MIGRATION_9_10_FILE.read_text(encoding="utf-8"));version=10
                if version==10:
                    self.connection.executescript(MIGRATION_10_11_FILE.read_text(encoding="utf-8"));version=11
                if version==11:
                    self.connection.executescript(MIGRATION_11_12_FILE.read_text(encoding="utf-8"));version=12
                if version==12:
                    self.connection.executescript(MIGRATION_12_13_FILE.read_text(encoding="utf-8"));version=13
                if version==13:
                    self.connection.executescript(MIGRATION_13_14_FILE.read_text(encoding="utf-8"));version=14
                if version==14:
                    self.connection.executescript(MIGRATION_14_15_FILE.read_text(encoding="utf-8"))
            except Exception:
                if self.connection.in_transaction:
                    self.connection.execute("ROLLBACK")
                self.connection.close()
                raise
        # Keep optional M06-era operational tables idempotent for test fixtures
        # and interrupted initialization.  Schema v7 is clean and performs no
        # migration or backfill from 0.0.1.
        with self.transaction():
            self.connection.execute("CREATE TABLE IF NOT EXISTS worker_approval_policies (worker_id TEXT PRIMARY KEY REFERENCES workers(id) ON DELETE CASCADE, policy TEXT NOT NULL CHECK(policy IN ('autonomous','manual')), updated_at TEXT NOT NULL)")
            self.connection.execute("INSERT OR IGNORE INTO worker_approval_policies(worker_id,policy,updated_at) SELECT id,'manual',updated_at FROM workers")
            # Provider attempts remain separate from logical plan/task
            # operations; this table is part of the clean v2 initialization.
            self.connection.execute("""CREATE TABLE IF NOT EXISTS workflow_attempts (
                id TEXT PRIMARY KEY,
                operation_kind TEXT NOT NULL CHECK(operation_kind IN ('PLAN','TASK')),
                operation_id TEXT NOT NULL,
                attempt_number INTEGER NOT NULL CHECK(attempt_number>0),
                provider_execution_id TEXT REFERENCES provider_executions(id),
                status TEXT NOT NULL CHECK(status IN ('RUNNING','WAITING_RETRY','SUCCEEDED','FAILED','UNKNOWN','CANCELLED')),
                failure_class TEXT CHECK(failure_class IN ('TRANSIENT','FUNCTIONAL','PERMANENT','AMBIGUOUS')),
                error_category TEXT,
                base_sha TEXT,
                base_source TEXT,
                next_retry_at TEXT,
                requested_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                workspace_id TEXT REFERENCES workspaces(id),
                session_id TEXT REFERENCES provider_sessions(id),
                result_sha TEXT,
                UNIQUE(operation_kind,operation_id,attempt_number),
                UNIQUE(provider_execution_id)
            )""")
            self.connection.execute("CREATE INDEX IF NOT EXISTS workflow_attempts_due ON workflow_attempts(status,next_retry_at)")

    @property
    def schema_version(self) -> int:
        row = self.query_one("SELECT schema_version FROM schema_metadata WHERE singleton=1")
        assert row is not None
        return int(row["schema_version"])

    def close(self) -> None:
        self.connection.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        if self.connection.in_transaction:
            self._savepoint_index += 1
            name = f"vibecoder_nested_{self._savepoint_index}"
            self.connection.execute(f"SAVEPOINT {name}")
            try:
                yield
            except Exception:
                self.connection.execute(f"ROLLBACK TO {name}")
                self.connection.execute(f"RELEASE {name}")
                raise
            else:
                self.connection.execute(f"RELEASE {name}")
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        else:
            self.connection.execute("COMMIT")

    def execute(self, sql: str, parameters: Sequence[object] = ()) -> None:
        try:
            self.connection.execute(sql, tuple(parameters))
        except sqlite3.IntegrityError as exc:
            # Report only the operation and target relation. Parameters may
            # contain secret references or private content and must never be
            # copied into diagnostics.
            words=sql.strip().replace("\n"," ").split()
            operation=" ".join(words[:3]) if words else "SQL"
            raise ConflictError(f"{exc} [{operation}]") from exc

    def query_one(self, sql: str, parameters: Sequence[object] = ()) -> dict[str, Any] | None:
        row = self.connection.execute(sql, tuple(parameters)).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, parameters: Sequence[object] = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(sql, tuple(parameters)).fetchall()]

    def remove_project_authorization(self, project_id: str, github_user_id: int) -> None:
        if not self.query_one("SELECT 1 FROM project_authorized_users WHERE project_id=? AND github_user_id=?", (project_id, github_user_id)):
            raise NotFoundError("autorización no encontrada")
        self.execute("DELETE FROM project_authorized_users WHERE project_id=? AND github_user_id=?", (project_id, github_user_id))

    def integrity_check(self) -> list[str]:
        return [str(row[0]) for row in self.connection.execute("PRAGMA integrity_check")]
