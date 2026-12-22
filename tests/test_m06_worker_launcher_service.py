import os
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from vibecoder.runtime_protocol import encode_runtime
from vibecoder.errors import OperationError
from vibecoder.worker_launcher_service import _maintenance_path, _managed_runtime_link_is_safe, _workspace_phase, deprovision_worker, inspect_worker_processes, receive_frame, validate_request


class WorkerLauncherServiceTests(unittest.TestCase):
    def request(self):
        worker = "12345678-1234-1234-1234-123456789abc"
        return {"version": 1, "operation": "launch", "worker_id": worker, "arguments": {
            "unix_user": "vibecoder-w-123456781234", "module": "vibecoder.fake_plugin_runtime",
            "storage_path": "/var/lib/vibecoder/workers/" + worker, "workspace_path": None,
            "timeout": 30, "runtime_request": {"version": 1, "worker_id": worker}}}

    def test_accepts_fixed_identity_and_storage(self):
        spec, _ = validate_request(self.request()); self.assertEqual(spec.unix_user, "vibecoder-w-123456781234")

    def test_rejects_root_arbitrary_storage_and_module(self):
        for field, value in (("unix_user", "root"), ("storage_path", "/etc"), ("module", "os")):
            request = self.request(); request["arguments"][field] = value
            with self.assertRaises((ValueError, Exception)): validate_request(request)

    def test_receives_fragmented_stream_frame_exactly(self):
        frame = encode_runtime(self.request())
        class FragmentedStream:
            def __init__(self, value): self.value, self.offset = value, 0
            def recv(self, maximum):
                if self.offset == len(self.value): return b""
                result = self.value[self.offset:self.offset + min(maximum, 1)]
                self.offset += len(result); return result
        self.assertEqual(receive_frame(FragmentedStream(frame)), frame)

    def test_maintenance_helper_accepts_only_backup_worker_component(self):
        accepted = Path("/var/lib/vibecoder/backups/.backup-test/workers")
        self.assertEqual(_maintenance_path(accepted, source=False), accepted)
        for rejected in (Path("/etc/workers"),
                         Path("/var/lib/vibecoder/backups/.backup-test/secrets"),
                         Path("/var/lib/vibecoder/workers")):
            with self.assertRaises(ValueError): _maintenance_path(rejected, source=False)
        workspace=Path("/var/lib/vibecoder/backups/.backup-test/workspaces")
        self.assertEqual(_maintenance_path(workspace,source=False,component="workspaces"),workspace)
        with self.assertRaises(ValueError):_maintenance_path(workspace,source=False,component="workers")

    def test_deprovision_rejects_unrelated_identity_and_paths_before_destructive_calls(self):
        worker="12345678-1234-1234-1234-123456789abc"
        for user,path in (("root",f"/var/lib/vibecoder/workers/{worker}"),("vibecoder-w-123456781234","/etc")):
            with self.assertRaises(ValueError):deprovision_worker(worker,user,path)

    def test_worker_process_inspection_confirms_only_exact_empty_identity(self):
        worker="12345678-1234-1234-1234-123456789abc";user="vibecoder-w-123456781234"
        def account(name):
            return SimpleNamespace(pw_uid=1001 if name==user else 999)
        completed=SimpleNamespace(returncode=0,stdout="",stderr="")
        with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=account), \
             patch("vibecoder.worker_launcher_service.subprocess.run",return_value=completed), \
             patch.object(Path,"iterdir",return_value=[]):
            result=inspect_worker_processes(worker,user)
        self.assertEqual(result,{"identity_confirmed":True,"account_absent":False,
            "active_unit_count":0,"process_count":0,"privileged_operation_count":0,"termination_confirmed":True})
        with self.assertRaises(ValueError):inspect_worker_processes(worker,"root")

    def test_managed_runtime_link_requires_owned_immutable_plugin_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);plugins=root/"plugins";version=plugins/"codex"/"1.0";version.mkdir(parents=True)
            for directory in (plugins,plugins/"codex",version):directory.chmod(0o755)
            binary=version/"codex";binary.write_text("binary");binary.chmod(0o555)
            private=root/"private";private.mkdir();safe=private/"apply_patch";safe.symlink_to(binary)
            uid=os.getuid()
            self.assertTrue(_managed_runtime_link_is_safe(safe,uid,plugins_root=plugins,trusted_uid=uid))
            outside=root/"outside";outside.write_text("outside");external=private/"external";external.symlink_to(outside)
            self.assertFalse(_managed_runtime_link_is_safe(external,uid,plugins_root=plugins,trusted_uid=uid))
            binary.chmod(0o775)
            self.assertFalse(_managed_runtime_link_is_safe(safe,uid,plugins_root=plugins,trusted_uid=uid))

    def test_workspace_oserror_is_classified_without_path_disclosure(self):
        def fail():raise OSError(16,"busy","/private/path")
        with self.assertRaises(OperationError) as raised:
            _workspace_phase(fail,"fallo seguro","WORKSPACE_RESTORE_FAILED")
        self.assertEqual(raised.exception.details,{"category":"WORKSPACE_RESTORE_FAILED","errno":16})
        self.assertNotIn("/private/path",str(raised.exception))


if __name__ == "__main__": unittest.main()
