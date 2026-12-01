from __future__ import annotations

import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from vibecoder.agent_service import (MAIN_RESPONSIBILITIES, AgentService,
                                     instruction_path,
                                     validate_instruction_path)
from vibecoder.cli import build_parser
from vibecoder.domain import AgentKind, AgentOriginKind, AgentStatus
from vibecoder.errors import ConflictError, NotFoundError, ValidationError
from vibecoder.maintenance_v1 import MaintenanceService
from vibecoder.sqlite import SQLiteRepository


NOW = "2026-11-29T10:00:00+00:00"


def seed_project(repository: SQLiteRepository, suffix: str = "", *, create_main: bool = True) -> str:
    project_id = f"project{suffix}"
    repository.execute(
        "INSERT INTO github_repositories VALUES(?,?,?,?,?,?,?,?,?)",
        (f"repo{suffix}", 100 + len(suffix), None, "owner", f"demo{suffix}",
         f"owner/demo{suffix}", "main", NOW, NOW))
    repository.execute(
        "INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",
        (project_id, f"demo{suffix}", f"repo{suffix}", "main", "a" * 40,
         "ENABLED", NOW, NOW))
    if create_main:
        AgentService(repository).create_main(project_id, actor="fixture",
                                             correlation_id=f"seed{suffix}")
    return project_id


def specialist(service: AgentService, project_id: str, identifier: str = "graphics"):
    return service.create_specialist(
        project_id, identifier, name="Motor gráfico",
        role="Responsable del subsistema gráfico.",
        responsibilities=("Renderizado 2D.", "Sprites."),
        exclusions=("Física.", "Red."), origin_kind=AgentOriginKind.INTERNAL,
        provenance={"actor": "test", "operation": "fixture", "correlation_id": identifier})


class AgentDomainPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "state" / "vibecoder.db"
        self.repository = SQLiteRepository(self.path)
        self.project = seed_project(self.repository)
        self.service = AgentService(self.repository)

    def tearDown(self):
        self.repository.close()
        self.temporary.cleanup()

    def test_main_identity_definition_and_provenance(self):
        main = self.service.create_main(self.project, actor="unix:0", correlation_id="register-1")
        self.assertEqual((main.identifier, main.kind, main.status),
                         ("main", AgentKind.MAIN, AgentStatus.ACTIVE))
        self.assertEqual(main.instruction_path, ".vibecoder/agents/main/AGENTS.md")
        uuid.UUID(main.id)
        definition = self.service.current_definition(main.id)
        self.assertEqual(definition.responsibilities, MAIN_RESPONSIBILITIES)
        self.assertEqual(definition.revision, 1)
        self.assertEqual(main.origin["correlation_id"], "seed")
        events = self.service.lifecycle_events(main.id)
        self.assertEqual((events[0].operation, events[0].from_status,
                          events[0].to_status), ("CREATE", None, AgentStatus.ACTIVE))

    def test_main_creation_is_idempotent_and_protected(self):
        first = self.service.create_main(self.project, actor="first")
        second = self.service.create_main(self.project, actor="second")
        self.assertEqual(first.id, second.id)
        self.assertEqual(len(self.service.revisions(first.id)), 1)
        with self.assertRaises(ValidationError):
            specialist(self.service, self.project, "main")
        with self.assertRaises(ConflictError):
            self.service.archive(first.id, provenance={"actor": "test"})
        with self.assertRaises(ConflictError):
            self.repository.execute("DELETE FROM agents WHERE id=?", (first.id,))
        definition = self.service.current_definition(first.id)
        with self.assertRaises(ValidationError):
            self.service.update_definition(
                first.id, expected_revision=1, name=definition.name, role=definition.role,
                responsibilities=("Solo implementar.",), exclusions=(),
                provenance={"actor": "test"})

    def test_project_scope_uniqueness_and_archived_identifier_reservation(self):
        other = seed_project(self.repository, "2")
        left = specialist(self.service, self.project)
        right = specialist(self.service, other)
        self.assertNotEqual(left.id, right.id)
        with self.assertRaises(ConflictError):
            specialist(self.service, self.project)
        self.service.archive(left.id, provenance={"actor": "test"})
        with self.assertRaises(ConflictError):
            specialist(self.service, self.project)

    def test_missing_project_and_immutable_identity(self):
        with self.assertRaises(NotFoundError):
            specialist(self.service, "missing")
        agent = specialist(self.service, self.project)
        for sql, value in (("project_id", "other"), ("identifier", "renamed"),
                           ("kind", "MAIN"), ("instruction_path", "AGENTS.md")):
            with self.assertRaises(ConflictError):
                self.repository.execute(f"UPDATE agents SET {sql}=? WHERE id=?", (value, agent.id))

    def test_identifier_and_instruction_path_validation(self):
        accepted = ("a", "graphics", "render-2d", "x" * 64)
        for value in accepted:
            self.assertEqual(instruction_path(value), f".vibecoder/agents/{value}/AGENTS.md")
        for value in ("", "Main", "-bad", "bad-", "bad_name", "a/b", "..",
                      ".", "a" * 65, "two words"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                instruction_path(value)
        for value in ("/tmp/AGENTS.md", "../AGENTS.md", ".vibecoder/agents/x/../../AGENTS.md"):
            with self.assertRaises(ValidationError):
                validate_instruction_path("graphics", value)

    def test_definition_revisions_are_complete_immutable_and_cas_controlled(self):
        agent = specialist(self.service, self.project)
        first = self.service.current_definition(agent.id)
        second = self.service.update_definition(
            agent.id, expected_revision=1, name="Gráficos", role="Arquitectura gráfica.",
            responsibilities=("Renderizado 2D.", "Animación."), exclusions=("Audio.",),
            provenance={"actor": "planner", "plan_id": "plan-1"})
        self.assertEqual(second.revision, 2)
        self.assertEqual(self.service.revision(agent.id, 1), first)
        self.assertEqual([item.revision for item in self.service.revisions(agent.id)], [1, 2])
        with self.assertRaises(ConflictError):
            self.repository.execute(
                "UPDATE agent_definition_revisions SET role='changed' WHERE id=?", (first.id,))
        with self.assertRaises(ConflictError):
            self.service.update_definition(
                agent.id, expected_revision=1, name="stale", role="stale",
                responsibilities=("x",), exclusions=(), provenance={"actor": "stale"})

    def test_noop_update_and_archived_definition_update_do_not_reactivate(self):
        agent = specialist(self.service, self.project)
        current = self.service.current_definition(agent.id)
        same = self.service.update_definition(
            agent.id, expected_revision=1, name=current.name, role=current.role,
            responsibilities=current.responsibilities, exclusions=current.exclusions,
            provenance={"actor": "test"})
        self.assertEqual(same.id, current.id)
        archived = self.service.archive(agent.id, provenance={"actor": "test"})
        updated = self.service.update_definition(
            agent.id, expected_revision=1, name="Archivado", role=current.role,
            responsibilities=current.responsibilities, exclusions=current.exclusions,
            provenance={"actor": "test"})
        self.assertEqual(updated.revision, 2)
        self.assertEqual(self.service.get(agent.id).status, AgentStatus.ARCHIVED)
        self.assertEqual(self.service.archive(agent.id, provenance={"actor": "again"}).status,
                         AgentStatus.ARCHIVED)
        self.assertEqual([item.identifier for item in self.service.list(
            self.project, status=AgentStatus.ARCHIVED)], ["graphics"])
        self.assertEqual([item.identifier for item in self.service.list(
            self.project, status=AgentStatus.ACTIVE)], ["main"])

    def test_failed_revision_insert_rolls_back_current_pointer(self):
        agent = specialist(self.service, self.project)
        self.repository.execute(
            "CREATE TRIGGER reject_revision_two BEFORE INSERT ON agent_definition_revisions "
            "WHEN NEW.revision=2 BEGIN SELECT RAISE(ABORT,'injected failure'); END")
        with self.assertRaises(ConflictError):
            self.service.update_definition(
                agent.id, expected_revision=1, name="Changed", role="Changed",
                responsibilities=("Changed",), exclusions=(), provenance={"actor": "test"})
        self.assertEqual(self.service.get(agent.id).current_revision, 1)
        self.assertEqual([item.revision for item in self.service.revisions(agent.id)], [1])

    def test_archive_reactivate_preserve_identity_revision_and_audit(self):
        agent = specialist(self.service, self.project)
        archived = self.service.archive(agent.id, provenance={"actor": "planner", "plan_id": "p"})
        reactivated = self.service.reactivate(agent.id, provenance={"actor": "planner", "plan_id": "q"})
        self.assertEqual((archived.id, reactivated.id), (agent.id, agent.id))
        self.assertEqual(reactivated.current_revision, 1)
        self.assertEqual([event.operation for event in self.service.lifecycle_events(agent.id)],
                         ["CREATE", "ARCHIVE", "REACTIVATE"])
        self.assertEqual(self.service.reactivate(agent.id, provenance={"actor": "again"}).status,
                         AgentStatus.ACTIVE)

    def test_archive_blocks_existing_pending_task(self):
        agent = specialist(self.service, self.project)
        self.repository.execute("INSERT INTO issue_workflows VALUES(?,?,?,?,?,?,?)",
                                ("issue", self.project, 1, 1, "APPROVED", NOW, NOW))
        self.repository.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?,?,?,?,?,?)",
                                ("plan", "issue", 1, "APPROVED", "hash", "{}", 2, "catalog", "{}", NOW))
        self.repository.execute("INSERT INTO issue_task_counters VALUES('issue',1,?)",(NOW,))
        self.repository.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                ("task", "plan", "issue", "local", 1, "issue1-t1", "work",
                                 "vibecoder/issue1-p1-t1", "issue1-t1: work", agent.id,
                                 agent.current_revision, "work", "[]", "PENDING", NOW, NOW))
        with self.assertRaises(ConflictError):
            self.service.archive(agent.id, provenance={"actor": "test"})

    def test_reopen_preserves_agents_definitions_and_origin(self):
        agent = specialist(self.service, self.project)
        self.service.update_definition(
            agent.id, expected_revision=1, name="Graphics", role="Graphics lead",
            responsibilities=("Rendering",), exclusions=("Physics",),
            provenance={"actor": "test", "correlation_id": "revision-2"})
        self.repository.close()
        self.repository = SQLiteRepository(self.path)
        self.service = AgentService(self.repository)
        loaded = self.service.get_by_identifier(self.project, "graphics")
        self.assertEqual((loaded.id, loaded.current_revision), (agent.id, 2))
        self.assertEqual(self.service.current_definition(agent.id).provenance["correlation_id"],
                         "revision-2")

    def test_backup_restore_preserves_agent_authority(self):
        agent = specialist(self.service, self.project)
        self.repository.execute("INSERT INTO operational_pauses VALUES(?,?,?,?,?,?,?,?)",
                                ("pause", "GLOBAL", None, "ALL", "test", "test", NOW, None))
        maintenance = MaintenanceService(self.repository, self.path.parent)
        backup = maintenance.create_backup("test")
        self.service.update_definition(
            agent.id, expected_revision=1, name="Changed", role="Changed",
            responsibilities=("Changed",), exclusions=(), provenance={"actor": "test"})
        maintenance.restore(backup["id"], "test")
        restored = AgentService(self.repository).get(agent.id)
        self.assertEqual((restored.identifier, restored.current_revision, restored.status),
                         ("graphics", 1, AgentStatus.ACTIVE))
        self.assertEqual(AgentService(self.repository).current_definition(agent.id).name,
                         "Motor gráfico")
        self.assertEqual(self.repository.integrity_check(), ["ok"])
        self.assertEqual(self.repository.query_all("PRAGMA foreign_key_check"), [])

    def test_definition_and_provenance_limits(self):
        with self.assertRaises(ValidationError):
            self.service.create_specialist(
                self.project, "oversized", name="x" * 201, role="role",
                responsibilities=(), exclusions=(), origin_kind=AgentOriginKind.INTERNAL,
                provenance={"actor": "test"})
        with self.assertRaises(ValidationError):
            self.service.create_specialist(
                self.project, "bad-origin", name="name", role="role",
                responsibilities=(), exclusions=(), origin_kind=AgentOriginKind.INTERNAL,
                provenance={"not-json": object()})

    def test_no_public_agent_mutation_command_exists(self):
        choices = build_parser()._subparsers._group_actions[0].choices
        self.assertIn("agent", choices)
        help_text = choices["agent"].format_help()
        for mutation in ("create", "update", "archive", "reactivate", "delete"):
            self.assertNotIn(mutation, help_text)


class AgentConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "db"
        repository = SQLiteRepository(self.path)
        self.project = seed_project(repository)
        repository.close()

    def tearDown(self):
        self.temporary.cleanup()

    def _parallel(self, operation):
        barrier = threading.Barrier(2); results = []; lock = threading.Lock()
        def run():
            repository = SQLiteRepository(self.path)
            try:
                barrier.wait()
                value = operation(AgentService(repository))
                result = ("ok", value)
            except Exception as exc:  # asserted by callers
                result = (type(exc).__name__, str(exc))
            finally:
                repository.close()
            with lock: results.append(result)
        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        return results

    def test_concurrent_duplicate_identifier_has_one_winner(self):
        results = self._parallel(lambda service: specialist(service, self.project).id)
        self.assertEqual(sorted(kind for kind, _ in results), ["ConflictError", "ok"])
        repository = SQLiteRepository(self.path)
        try:
            self.assertEqual(len(AgentService(repository).list(self.project)), 2)
            self.assertEqual(repository.query_all("PRAGMA foreign_key_check"), [])
        finally:
            repository.close()

    def test_concurrent_main_creation_converges_on_one_identity(self):
        repository = SQLiteRepository(self.path)
        project = seed_project(repository, "fresh", create_main=False)
        repository.close()
        results = self._parallel(lambda service: service.create_main(
            project, actor="concurrent").id)
        self.assertEqual([kind for kind, _ in results], ["ok", "ok"])
        self.assertEqual(len({value for _, value in results}), 1)

    def test_concurrent_definition_cas_has_one_winner(self):
        repository = SQLiteRepository(self.path)
        agent = specialist(AgentService(repository), self.project)
        repository.close()
        def update(service):
            return service.update_definition(
                agent.id, expected_revision=1, name="Updated", role="Updated",
                responsibilities=("Updated",), exclusions=(),
                provenance={"actor": "concurrent"}).revision
        results = self._parallel(update)
        self.assertEqual(sorted(kind for kind, _ in results), ["ConflictError", "ok"])
        repository = SQLiteRepository(self.path)
        try:
            self.assertEqual([r.revision for r in AgentService(repository).revisions(agent.id)], [1, 2])
        finally:
            repository.close()


if __name__ == "__main__":
    unittest.main()
