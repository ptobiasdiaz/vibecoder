import os
import shutil
import stat
import tempfile
import unittest
import venv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vibecoder.errors import OperationError
from vibecoder.worker_launcher_service import (
    WorkspaceTransferError,
    _copy_workspace_storage,
    _workspace_phase,
    prepare_workspace,
    restore_workspace,
)


class WorkspaceTransferTests(unittest.TestCase):
    def account(self, _name):
        return SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())

    def roots(self, temporary):
        root=Path(temporary)/"workspaces";root.mkdir()
        workspace=root/"workspace";workspace.mkdir()
        return root,workspace

    def test_real_venvs_prepare_restore_and_repeat_preserve_links_unicode_and_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root,workspace=self.roots(temporary)
            for name in (".venv",".venv-check"):
                venv.EnvBuilder(with_pip=False).create(workspace/name)
            marker=workspace/"descripción.txt";marker.write_text("máquina ñ\n",encoding="utf-8")
            unicode_link=workspace/"enlace-π";unicode_link.symlink_to("/usr/bin/python3")
            links={str(item.relative_to(workspace)):os.readlink(item)
                   for item in workspace.rglob("*") if item.is_symlink()}
            self.assertTrue(any(target.startswith("/") for target in links.values()))
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                prepare_workspace(workspace,"vibecoder-w-123456781234",workspace_root=root)
                restore_workspace(workspace,workspace_root=root)
                restore_workspace(workspace,workspace_root=root)
            self.assertEqual(links,{str(item.relative_to(workspace)):os.readlink(item)
                                    for item in workspace.rglob("*") if item.is_symlink()})
            self.assertEqual(marker.read_text(encoding="utf-8"),"máquina ñ\n")
            self.assertEqual(stat.S_IMODE(workspace.stat().st_mode),0o700)
            self.assertEqual(stat.S_IMODE(marker.stat().st_mode),0o600)
            self.assertEqual((marker.stat().st_uid,marker.stat().st_gid),(os.getuid(),os.getgid()))

    def test_partial_transfer_can_be_repeated_to_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root,workspace=self.roots(temporary)
            (workspace/"a").mkdir();(workspace/"a"/"first").write_text("one")
            (workspace/"z").mkdir();(workspace/"z"/"last").write_text("two")
            original=os.fchown;calls=0
            def interrupted(fd,uid,gid):
                nonlocal calls
                calls+=1
                if calls==3:raise OSError(5,"controlled interruption")
                return original(fd,uid,gid)
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account), \
                 patch("vibecoder.worker_launcher_service.os.fchown",side_effect=interrupted):
                with self.assertRaises(OSError):restore_workspace(workspace,workspace_root=root)
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                restore_workspace(workspace,workspace_root=root)
            self.assertEqual((workspace/"a"/"first").read_text(),"one")
            self.assertEqual((workspace/"z"/"last").read_text(),"two")
            for directory in (workspace,workspace/"a",workspace/"z"):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode),0o700)
            for file in (workspace/"a"/"first",workspace/"z"/"last"):
                self.assertEqual(stat.S_IMODE(file.stat().st_mode),0o600)

    def test_external_symlink_is_opaque_and_does_not_change_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root,workspace=self.roots(temporary)
            sentinel=Path(temporary)/"sentinel";sentinel.write_text("outside");sentinel.chmod(0o640)
            external_directory=Path(temporary)/"outside-dir";external_directory.mkdir()
            before=(sentinel.stat().st_dev,sentinel.stat().st_ino,sentinel.stat().st_uid,
                    sentinel.stat().st_gid,stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes())
            targets={"external":str(sentinel),"relative":"../../sentinel","broken":"missing",
                     "directory":str(external_directory),"cycle-a":"cycle-b","cycle-b":"cycle-a"}
            for name,target in targets.items():(workspace/name).symlink_to(target)
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                restore_workspace(workspace,workspace_root=root)
            self.assertEqual(targets,{name:os.readlink(workspace/name) for name in targets})
            after=(sentinel.stat().st_dev,sentinel.stat().st_ino,sentinel.stat().st_uid,
                   sentinel.stat().st_gid,stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes())
            self.assertEqual(before,after)

    def test_workspace_root_cannot_be_a_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)/"workspaces";root.mkdir()
            real=Path(temporary)/"real";real.mkdir()
            workspace=root/"workspace";workspace.symlink_to(real,target_is_directory=True)
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                with self.assertRaises(WorkspaceTransferError):restore_workspace(workspace,workspace_root=root)

    def test_hardlinks_and_special_files_are_rejected_without_touching_sentinel(self):
        with tempfile.TemporaryDirectory() as temporary:
            root,workspace=self.roots(temporary)
            sentinel=Path(temporary)/"sentinel";sentinel.write_text("outside");sentinel.chmod(0o640)
            linked=workspace/"linked";os.link(sentinel,linked)
            before=(sentinel.stat().st_uid,sentinel.stat().st_gid,
                    stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes())
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                with self.assertRaises(WorkspaceTransferError):restore_workspace(workspace,workspace_root=root)
            self.assertEqual(before,(sentinel.stat().st_uid,sentinel.stat().st_gid,
                                     stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes()))
            linked.unlink();os.mkfifo(workspace/"pipe")
            with patch("vibecoder.worker_launcher_service.pwd.getpwnam",side_effect=self.account):
                with self.assertRaises(WorkspaceTransferError):restore_workspace(workspace,workspace_root=root)

    def test_workspace_policy_failure_preserves_phase_category(self):
        def fail():raise WorkspaceTransferError("private detail")
        with self.assertRaises(OperationError) as raised:
            _workspace_phase(fail,"restore failed","WORKSPACE_RESTORE_FAILED")
        self.assertEqual(raised.exception.details,
                         {"category":"WORKSPACE_RESTORE_FAILED","reason":"UNSAFE_WORKSPACE_ENTRY"})
        self.assertNotIn("private detail",str(raised.exception))

    def test_workspace_snapshot_preserves_literal_links_without_touching_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/"source";destination=root/"destination";source.mkdir()
            workspace=source/"workspace";workspace.mkdir();(workspace/"data").write_text("payload")
            sentinel=root/"sentinel";sentinel.write_text("outside");sentinel.chmod(0o640)
            (workspace/"python3").symlink_to(sentinel)
            before=(sentinel.stat().st_ino,stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes())
            _copy_workspace_storage(source,destination)
            self.assertTrue((destination/"workspace"/"python3").is_symlink())
            self.assertEqual(os.readlink(destination/"workspace"/"python3"),str(sentinel))
            self.assertEqual((destination/"workspace"/"data").read_text(),"payload")
            self.assertEqual(before,(sentinel.stat().st_ino,stat.S_IMODE(sentinel.stat().st_mode),sentinel.read_bytes()))

    def test_workspace_snapshot_rejects_hardlinks_and_special_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/"source";destination=root/"destination";source.mkdir()
            sentinel=root/"sentinel";sentinel.write_text("outside");os.link(sentinel,source/"linked")
            with self.assertRaises(ValueError):_copy_workspace_storage(source,destination)
            (source/"linked").unlink()
            if destination.exists():shutil.rmtree(destination)
            os.mkfifo(source/"pipe")
            with self.assertRaises((ValueError,shutil.SpecialFileError)):_copy_workspace_storage(source,destination)


if __name__ == "__main__":unittest.main()
