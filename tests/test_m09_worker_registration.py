import contextlib
import io
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from vibecoder.cli import (ControlClient, OperationResultUnconfirmed,
                           WORKER_ADD_TIMEOUT, main)
from vibecoder.control_protocol import ProtocolTimeout
from vibecoder.errors import ConflictError, OperationError
from vibecoder.plugin_registry import PluginRegistry
from vibecoder.sqlite import SQLiteRepository
from vibecoder.worker_runtime import DirectProcessLauncher
from vibecoder.workers import ProvisionedIdentity, WorkerService


class Provisioner:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def prepare(self, worker_id, root, admin_gid):
        self.calls += 1
        if self.fail:
            raise OperationError("resultado de aprovisionamiento no confirmado")
        path = root / worker_id
        path.mkdir(parents=True, exist_ok=True)
        (path / "tmp").mkdir(exist_ok=True)
        return ProvisionedIdentity("worker-user", path, "TEST", False)


class WorkerRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = SQLiteRepository(self.root / "db")
        self.plugins = PluginRegistry(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def service(self, provisioner=None):
        return WorkerService(self.db, self.plugins, self.root / "workers",
                             DirectProcessLauncher(), provisioner or Provisioner())

    def test_equivalent_success_is_recovered_without_duplicate_resources(self):
        provisioner = Provisioner()
        service = self.service(provisioner)
        first = service.add("fake", "durable", "test")
        repeated = service.add("fake", "durable", "test")
        self.assertEqual(first["id"], repeated["id"])
        self.assertFalse(repeated["changed"])
        self.assertEqual(provisioner.calls, 1)
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM workers")["n"], 1)

    def test_incompatible_request_for_same_name_is_rejected(self):
        service = self.service()
        service.add("fake", "durable", "test", approval_policy="manual")
        with self.assertRaises(ConflictError):
            service.add("fake", "durable", "test", approval_policy="autonomous")

    def test_uncertain_provisioning_is_observable_and_not_repeated(self):
        provisioner = Provisioner(fail=True)
        service = self.service(provisioner)
        with self.assertRaises(OperationError):
            service.add("fake", "uncertain", "test")
        status = service.registration_status("fake", "uncertain")
        self.assertEqual((status["status"], status["registration_operation"]["phase"]),
                         ("UNKNOWN", "RECONCILIATION_REQUIRED"))
        repeated = service.add("fake", "uncertain", "test")
        self.assertEqual(repeated["status"], "UNKNOWN")
        self.assertEqual(provisioner.calls, 1)

    def test_restart_preserves_pending_operation_as_unknown(self):
        service = self.service()
        request = service._registration_request(self.plugins.resolve("fake"), "pending", "manual", None)
        self.db.execute("INSERT INTO worker_registration_operations VALUES"
                        "('op',NULL,?,'PROVISIONING_IDENTITY','RUNNING',NULL,'now','now')",
                        (request["operation_key"],))
        service.close()
        restarted = self.service()
        status = restarted.registration_status("fake", "pending")
        self.assertEqual(status["status"], "UNKNOWN")
        self.assertEqual(status["registration_operation"]["error_category"], "DAEMON_RESTART")

    def test_equivalent_request_observes_pending_operation(self):
        service = self.service()
        request = service._registration_request(self.plugins.resolve("fake"), "pending", "manual", None)
        self.db.execute("INSERT INTO worker_registration_operations VALUES"
                        "('op',NULL,?,'PREPARING_EXECUTABLE','RUNNING',NULL,'now','now')",
                        (request["operation_key"],))
        repeated = service.add("fake", "pending", "test")
        self.assertEqual(repeated["status"], "PENDING")
        self.assertEqual(self.db.query_one("SELECT count(*) n FROM worker_registration_operations")["n"], 1)


class LostResponseTests(unittest.TestCase):
    def invoke(self, argv, effects):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("vibecoder.cli.ControlClient.request", side_effect=effects), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_worker_add_uses_specific_timeout_without_changing_global_default(self):
        observed = []
        result = {"id": "w", "name": "slow", "plugin_id": "fake", "plugin_version": "1",
                  "status": "READY", "changed": True}

        def request(client, operation, arguments):
            observed.append((operation, client.timeout))
            return result

        with patch.object(ControlClient, "request", autospec=True, side_effect=request):
            self.assertEqual(main(["worker", "add", "fake", "--name", "slow"]), 0)
        self.assertEqual(observed, [("worker.add", WORKER_ADD_TIMEOUT)])

    def test_protocol_timeout_after_submission_is_an_unconfirmed_result(self):
        connection = MagicMock()
        with patch("vibecoder.cli.socket.socket", return_value=connection), \
             patch("vibecoder.cli.receive_frame",
                   side_effect=ProtocolTimeout("tiempo de espera agotado")):
            with self.assertRaises(OperationResultUnconfirmed):
                ControlClient(timeout=0.01).request(
                    "worker.add", {"plugin": "fake", "name": "slow"})
        connection.close.assert_called_once_with()

    def test_lost_response_is_reconciled_to_confirmed_success(self):
        lost = OperationResultUnconfirmed("worker.add", "request", socket.timeout())
        success = {"id": "w", "name": "slow", "plugin_id": "fake", "plugin_version": "1",
                   "status": "READY", "changed": False,
                   "registration_operation": {"id": "op", "status": "SUCCEEDED",
                                                "phase": "COMPLETED"}}
        code, output, _ = self.invoke(["worker", "add", "fake", "--name", "slow"],
                                      [lost, success])
        self.assertEqual(code, 0)
        self.assertIn("READY", output)

    def test_lost_response_with_pending_or_unknown_result_uses_exit_six(self):
        for state in ("PENDING", "UNKNOWN"):
            lost = OperationResultUnconfirmed("worker.add", "request", socket.timeout())
            result = {"name": "slow", "plugin_id": "fake", "status": state, "changed": False,
                      "registration_operation": {"id": "op", "status": state,
                                                   "phase": "PROBING"}}
            code, output, _ = self.invoke(["worker", "add", "fake", "--name", "slow"],
                                          [lost, result])
            self.assertEqual(code, 6)
            self.assertIn(state, output)

    def test_lost_response_without_explicit_name_is_not_reported_as_failure(self):
        lost = OperationResultUnconfirmed("worker.add", "request", socket.timeout())
        code, output, _ = self.invoke(["worker", "add", "fake"], [lost])
        self.assertEqual(code, 6)
        self.assertIn("UNKNOWN", output)

    def test_confirmed_registration_failure_uses_exit_five(self):
        failed = {"name": "broken", "plugin_id": "fake", "status": "FAILED", "changed": False,
                  "registration_operation": {"id": "op", "status": "FAILED",
                                               "phase": "PREPARING_EXECUTABLE",
                                               "error_category": "DOWNLOAD_FAILED"}}
        code, output, _ = self.invoke(["worker", "add", "fake", "--name", "broken"], [failed])
        self.assertEqual(code, 5)
        self.assertIn("FAILED", output)
