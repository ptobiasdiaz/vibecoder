"""Root-owned, fixed-policy systemd worker launcher service."""
from __future__ import annotations
import argparse
import ctypes
import grp
import os
import socket
import stat
import struct
import sys
import threading
import pwd
import re
import subprocess
import shutil
from pathlib import Path
from typing import Any
from .errors import OperationError
from .execution_handoffs import (acknowledge_handoff, build_handoff,
                                 list_handoffs, persist_handoff,
                                 persist_restoration)
from .runtime_protocol import MAX_RUNTIME_MESSAGE, RUNTIME_PROTOCOL_VERSION, decode_runtime, encode_runtime
from .worker_runtime import RuntimeLaunchSpec, SystemdWorkerLauncher

DEFAULT_SOCKET = Path("/run/vibecoder/worker-launch.sock")
_WORKER_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_DEPROVISION_LOCK = threading.Lock()
_ACTIVE_LAUNCHES_LOCK = threading.Lock()
_ACTIVE_LAUNCHES: dict[str,int] = {}
_WORKSPACE_ROOT = Path("/var/lib/vibecoder/workspaces")


class WorkspaceTransferError(ValueError):
    """A workspace tree cannot be transferred without leaving its boundary."""


_AT_EMPTY_PATH = 0x1000
_AT_SYMLINK_NOFOLLOW = 0x100


def _fchown_pinned_symlink(link_fd: int, uid: int, gid: int) -> None:
    """Change ownership of the already-open symlink, never its destination."""
    libc=ctypes.CDLL(None,use_errno=True)
    function=libc.fchownat
    function.argtypes=(ctypes.c_int,ctypes.c_char_p,ctypes.c_uint,ctypes.c_uint,ctypes.c_int)
    function.restype=ctypes.c_int
    if function(link_fd,b"",uid,gid,_AT_EMPTY_PATH|_AT_SYMLINK_NOFOLLOW)==-1:
        value=ctypes.get_errno()
        raise OSError(value,os.strerror(value))


def _active_launch(worker_id: str, delta: int) -> None:
    with _ACTIVE_LAUNCHES_LOCK:
        value=_ACTIVE_LAUNCHES.get(worker_id,0)+delta
        if value>0:_ACTIVE_LAUNCHES[worker_id]=value
        else:_ACTIVE_LAUNCHES.pop(worker_id,None)


def _managed_runtime_link_is_safe(link: Path, worker_uid: int, *,
                                  plugins_root: Path = Path("/var/lib/vibecoder/plugins"),
                                  trusted_uid: int | None = None) -> bool:
    """Accept only worker-owned links into an immutable managed plugin tree.

    Deprovisioning unlinks these entries and never follows them.  Verifying the
    complete destination chain still distinguishes Codex' managed runtime links
    from arbitrary escapes before a root-owned recursive removal begins.
    """
    try:
        if trusted_uid is None:
            trusted_uids={0,pwd.getpwnam("vibecoder").pw_uid}
        else:
            trusted_uids={trusted_uid}
        info=link.lstat()
        if not stat.S_ISLNK(info.st_mode) or info.st_uid!=worker_uid:return False
        root=plugins_root.resolve(strict=True);target=link.resolve(strict=True)
        relative=target.relative_to(root)
        root_info=root.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid not in trusted_uids or stat.S_IMODE(root_info.st_mode)&0o022:return False
        current=root
        for component in relative.parts[:-1]:
            current=current/component;part=current.lstat()
            if stat.S_ISLNK(part.st_mode) or not stat.S_ISDIR(part.st_mode) or part.st_uid not in trusted_uids or stat.S_IMODE(part.st_mode)&0o022:return False
        target_info=target.lstat()
        return stat.S_ISREG(target_info.st_mode) and target_info.st_uid in trusted_uids and not stat.S_IMODE(target_info.st_mode)&0o022
    except (FileNotFoundError,KeyError,RuntimeError,ValueError,OSError):
        return False


def receive_frame(connection: socket.socket) -> bytes:
    """Read exactly one bounded frame; SOCK_STREAM may split any send."""
    header = bytearray()
    while len(header) < 4:
        chunk = connection.recv(4 - len(header))
        if not chunk: raise ValueError("frame truncado")
        header.extend(chunk)
    size = struct.unpack("!I", header)[0]
    if size > MAX_RUNTIME_MESSAGE: raise ValueError("frame demasiado grande")
    body = bytearray()
    while len(body) < size:
        chunk = connection.recv(min(65536, size - len(body)))
        if not chunk: raise ValueError("frame truncado")
        body.extend(chunk)
    return bytes(header + body)


def validate_request(value: dict[str, Any]) -> tuple[RuntimeLaunchSpec, dict[str, Any]]:
    if value.get("version") != RUNTIME_PROTOCOL_VERSION or value.get("operation") != "launch": raise ValueError("petición no válida")
    worker_id, args = value.get("worker_id"), value.get("arguments")
    required={"unix_user","module","storage_path","workspace_path","timeout","runtime_request"}
    if (not isinstance(worker_id,str) or not isinstance(args,dict) or
            frozenset(args) not in {frozenset(required),frozenset(required|{"handoff_context"})}):
        raise ValueError("argumentos no válidos")
    compact = worker_id.replace("-", "")
    if args["unix_user"] != "vibecoder-w-" + compact[:12]: raise ValueError("usuario no corresponde al worker")
    storage = Path(str(args["storage_path"])); expected = Path("/var/lib/vibecoder/workers") / worker_id
    if storage != expected: raise ValueError("storage fuera del worker")
    workspace = Path(str(args["workspace_path"])) if args["workspace_path"] else None
    if workspace and (workspace.parent != Path("/var/lib/vibecoder/workspaces") or workspace.name.replace("-", "") == ""):
        raise ValueError("workspace fuera del área gestionada")
    timeout = float(args["timeout"])
    if not 1 <= timeout <= 1800: raise ValueError("timeout fuera de rango")
    request = args["runtime_request"]
    if not isinstance(request, dict) or request.get("worker_id") != worker_id: raise ValueError("runtime request no correlacionada")
    context=args.get("handoff_context",{})
    if not isinstance(context,dict):raise ValueError("contexto de handoff no válido")
    spec = RuntimeLaunchSpec(worker_id, str(args["unix_user"]), str(args["module"]), storage, workspace, timeout)
    spec.validate(); return spec, request

def _workspace_phase(operation, message: str, category: str):
    """Classify local launcher failures without exposing paths or content."""
    try:return operation()
    except WorkspaceTransferError as exc:
        raise OperationError(message,details={"category":category,"reason":"UNSAFE_WORKSPACE_ENTRY"}) from exc
    except OSError as exc:
        raise OperationError(message,details={"category":category,"errno":exc.errno}) from exc

def provision_worker(worker_id: str) -> dict[str, Any]:
    if not isinstance(worker_id,str) or not _WORKER_ID.fullmatch(worker_id):raise ValueError("worker id no válido")
    user="vibecoder-w-"+worker_id.replace("-","")[:12];storage=Path("/var/lib/vibecoder/workers")/worker_id
    try:account=pwd.getpwnam(user)
    except KeyError:
        result=subprocess.run(("/usr/sbin/useradd","--system","--user-group","--home-dir",str(storage),"--no-create-home","--shell","/usr/sbin/nologin","--groups","vibecoder-runtime","--",user),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
        if result.returncode:raise RuntimeError("no se pudo crear identidad fija de worker")
        account=pwd.getpwnam(user)
    if account.pw_uid in {0,pwd.getpwnam("vibecoder").pw_uid}:raise RuntimeError("UID de worker inseguro")
    storage.mkdir(parents=True,exist_ok=True,mode=0o700);os.chown(storage,account.pw_uid,account.pw_gid);os.chmod(storage,0o700)
    for name in ("tmp","codex-home"):
        path=storage/name
        if path.is_symlink():raise RuntimeError("storage worker contiene symlink")
        path.mkdir(mode=0o700,exist_ok=True);os.chown(path,account.pw_uid,account.pw_gid);os.chmod(path,0o700)
    return {"unix_user":user,"storage_path":str(storage)}

def inspect_worker_processes(worker_id: str, unix_user: str) -> dict[str, Any]:
    """Prove whether the dedicated worker identity can still execute code.

    Only counts identities; command lines and environment data are deliberately
    excluded from the launcher response.
    """
    if not isinstance(worker_id,str) or not _WORKER_ID.fullmatch(worker_id):raise ValueError("worker id no válido")
    expected_user="vibecoder-w-"+worker_id.replace("-","")[:12]
    if unix_user!=expected_user:raise ValueError("identidad de worker no correlacionada")
    try:account=pwd.getpwnam(expected_user)
    except KeyError:
        return {"identity_confirmed":False,"account_absent":True,
                "active_unit_count":0,"process_count":0,"termination_confirmed":False}
    if account.pw_uid in {0,pwd.getpwnam("vibecoder").pw_uid}:raise RuntimeError("UID de worker inseguro")
    prefix=re.escape("vibecoder-worker-"+worker_id[:12]+"-")
    units=subprocess.run(("/usr/bin/systemctl","list-units","--all","--plain","--no-legend","--no-pager",
                          f"vibecoder-worker-{worker_id[:12]}-*"),stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE,text=True,check=False,timeout=30)
    if units.returncode:raise RuntimeError("no se pudo verificar unidades del worker")
    active_units=[]
    for line in units.stdout.splitlines():
        fields=line.split()
        name=fields[0] if fields else ""
        if name and not re.fullmatch(prefix+r"[0-9a-f]{8}\.service",name):raise RuntimeError("unidad systemd inesperada")
        # list-units columns: UNIT LOAD ACTIVE SUB DESCRIPTION
        if name and len(fields)>=4 and fields[2] in {"active","activating","deactivating"}:active_units.append(name)
    process_count=0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():continue
        try:
            fields=(entry/"status").read_text(encoding="ascii",errors="replace").splitlines()
            uid_line=next(line for line in fields if line.startswith("Uid:"))
            real_uid=int(uid_line.split()[1])
        except (FileNotFoundError,PermissionError,StopIteration,ValueError,OSError):continue
        if real_uid==account.pw_uid:process_count+=1
    with _ACTIVE_LAUNCHES_LOCK:privileged_operation_count=_ACTIVE_LAUNCHES.get(worker_id,0)
    return {"identity_confirmed":True,"account_absent":False,
            "active_unit_count":len(active_units),"process_count":process_count,
            "privileged_operation_count":privileged_operation_count,
            "termination_confirmed":not active_units and process_count==0 and privileged_operation_count==0}

def deprovision_worker(worker_id: str, unix_user: str, storage_path: str) -> dict[str, Any]:
    """Remove only resources whose fixed identity and ownership are proven."""
    with _DEPROVISION_LOCK:
        return _deprovision_worker_locked(worker_id,unix_user,storage_path)

def _deprovision_worker_locked(worker_id: str, unix_user: str, storage_path: str) -> dict[str, Any]:
    if not isinstance(worker_id,str) or not _WORKER_ID.fullmatch(worker_id):raise ValueError("worker id no válido")
    expected_user="vibecoder-w-"+worker_id.replace("-","")[:12]
    expected_storage=Path("/var/lib/vibecoder/workers")/worker_id
    if unix_user!=expected_user or Path(storage_path)!=expected_storage:raise ValueError("identidad de retirada no correlacionada")
    try:account=pwd.getpwnam(expected_user)
    except KeyError:account=None
    if account is None and not expected_storage.exists() and not expected_storage.is_symlink():
        try:orphan_group=grp.getgrnam(expected_user)
        except KeyError:orphan_group=None
        if orphan_group is not None:
            if orphan_group.gr_mem:raise RuntimeError("grupo residual contiene miembros y no es exclusivo")
            deleted=subprocess.run(("/usr/sbin/groupdel","--",expected_user),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
            if deleted.returncode:raise RuntimeError("no se pudo eliminar el grupo residual del worker")
        return {"already_absent":orphan_group is None,"storage_removed":True,"user_removed":True,"group_removed":orphan_group is not None,"remote_credentials_revoked":False}
    if account is None:raise RuntimeError("storage presente sin identidad Unix verificable")
    if Path(account.pw_dir)!=expected_storage or account.pw_uid in {0,pwd.getpwnam("vibecoder").pw_uid}:
        raise RuntimeError("identidad Unix incompatible con la retirada")
    prefix=re.escape("vibecoder-worker-"+worker_id[:12]+"-")
    units=subprocess.run(("/usr/bin/systemctl","list-units","--all","--plain","--no-legend","--no-pager",f"vibecoder-worker-{worker_id[:12]}-*"),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
    if units.returncode:raise RuntimeError("no se pudo verificar procesos del worker")
    names=[]
    for line in units.stdout.splitlines():
        name=line.split(maxsplit=1)[0] if line.strip() else ""
        if name and not re.fullmatch(prefix+r"[0-9a-f]{8}\.service",name):raise RuntimeError("unidad systemd inesperada")
        if name:names.append(name)
    for name in names:
        stopped=subprocess.run(("/usr/bin/systemctl","stop",name),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
        if stopped.returncode:raise RuntimeError("no se pudo detener unidad privada del worker")
    if expected_storage.is_symlink():raise RuntimeError("storage del worker es un enlace simbólico")
    if expected_storage.exists():
        root=expected_storage.lstat()
        if not stat.S_ISDIR(root.st_mode) or root.st_uid!=account.pw_uid:raise RuntimeError("propiedad del storage incompatible")
        for current,dirs,files in os.walk(expected_storage,followlinks=False):
            current_path=Path(current);info=current_path.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_uid!=account.pw_uid:raise RuntimeError("recurso privado no verificable")
            for name in dirs+files:
                candidate=current_path/name;entry=candidate.lstat()
                if entry.st_uid!=account.pw_uid:raise RuntimeError("recurso privado inseguro o compartido")
                if stat.S_ISLNK(entry.st_mode) and not _managed_runtime_link_is_safe(candidate,account.pw_uid):
                    raise RuntimeError("enlace privado fuera del runtime gestionado")
        shutil.rmtree(expected_storage)
    removed=subprocess.run(("/usr/sbin/userdel","--",expected_user),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
    if removed.returncode:raise RuntimeError("no se pudo eliminar la identidad Unix del worker")
    try:group=grp.getgrnam(expected_user)
    except KeyError:group=None
    if group is not None:
        if group.gr_mem:raise RuntimeError("grupo del worker contiene miembros y no es exclusivo")
        deleted=subprocess.run(("/usr/sbin/groupdel","--",expected_user),stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True,check=False,timeout=30)
        if deleted.returncode:raise RuntimeError("no se pudo eliminar el grupo exclusivo del worker")
    return {"already_absent":False,"units_stopped":len(names),"storage_removed":True,"user_removed":True,"group_removed":group is not None,"remote_credentials_revoked":False}

def _transfer_workspace_directory(directory_fd: int, uid: int, gid: int, root_device: int) -> None:
    """Transfer one opened tree without resolving or following symlinks."""
    for name in sorted(os.listdir(directory_fd)):
        before=os.stat(name,dir_fd=directory_fd,follow_symlinks=False)
        if stat.S_ISLNK(before.st_mode):
            if not hasattr(os,"O_PATH"):
                raise WorkspaceTransferError("la plataforma no permite fijar enlaces simbólicos")
            link_fd=os.open(name,os.O_PATH|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=directory_fd)
            try:
                opened=os.fstat(link_fd)
                if (opened.st_dev,opened.st_ino,stat.S_IFMT(opened.st_mode)) != \
                        (before.st_dev,before.st_ino,stat.S_IFMT(before.st_mode)):
                    raise WorkspaceTransferError("el workspace cambió durante la transferencia")
                _fchown_pinned_symlink(link_fd,uid,gid)
            finally:os.close(link_fd)
            try:after=os.stat(name,dir_fd=directory_fd,follow_symlinks=False)
            except FileNotFoundError as exc:
                raise WorkspaceTransferError("el workspace cambió durante la transferencia") from exc
            if (after.st_dev,after.st_ino,stat.S_IFMT(after.st_mode)) != \
                    (before.st_dev,before.st_ino,stat.S_IFMT(before.st_mode)):
                raise WorkspaceTransferError("el workspace cambió durante la transferencia")
            continue
        if before.st_dev != root_device:
            raise WorkspaceTransferError("el workspace contiene otro sistema de archivos")
        if stat.S_ISDIR(before.st_mode):
            flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC
            child_fd=os.open(name,flags,dir_fd=directory_fd)
            try:
                opened=os.fstat(child_fd)
                if (opened.st_dev,opened.st_ino,stat.S_IFMT(opened.st_mode)) != \
                        (before.st_dev,before.st_ino,stat.S_IFMT(before.st_mode)):
                    raise WorkspaceTransferError("el workspace cambió durante la transferencia")
                _transfer_workspace_directory(child_fd,uid,gid,root_device)
            finally:os.close(child_fd)
            continue
        if not stat.S_ISREG(before.st_mode):
            raise WorkspaceTransferError("el workspace contiene un tipo de archivo no permitido")
        if before.st_nlink != 1:
            raise WorkspaceTransferError("el workspace contiene un enlace duro no confinado")
        file_fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC,dir_fd=directory_fd)
        try:
            opened=os.fstat(file_fd)
            if ((opened.st_dev,opened.st_ino,stat.S_IFMT(opened.st_mode),opened.st_nlink) !=
                    (before.st_dev,before.st_ino,stat.S_IFMT(before.st_mode),before.st_nlink)):
                raise WorkspaceTransferError("el workspace cambió durante la transferencia")
            mode=stat.S_IMODE(opened.st_mode)&0o700
            os.fchown(file_fd,uid,gid);os.fchmod(file_fd,mode or 0o600)
        finally:os.close(file_fd)
    os.fchown(directory_fd,uid,gid);os.fchmod(directory_fd,0o700)


def _transfer_workspace(path: Path, uid: int, gid: int, *, workspace_root: Path = _WORKSPACE_ROOT) -> None:
    path=Path(path);root=Path(workspace_root)
    if path.parent!=root or not path.name:
        raise WorkspaceTransferError("workspace fuera del área gestionada")
    try:before=path.lstat()
    except OSError:raise
    if not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode):
        raise WorkspaceTransferError("raíz de workspace insegura")
    descriptor=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        opened=os.fstat(descriptor)
        if (opened.st_dev,opened.st_ino,stat.S_IFMT(opened.st_mode)) != \
                (before.st_dev,before.st_ino,stat.S_IFMT(before.st_mode)):
            raise WorkspaceTransferError("la raíz del workspace cambió")
        _transfer_workspace_directory(descriptor,uid,gid,opened.st_dev)
    finally:os.close(descriptor)


def prepare_workspace(path: Path, unix_user: str, *, workspace_root: Path = _WORKSPACE_ROOT) -> None:
    account=pwd.getpwnam(unix_user)
    _transfer_workspace(path,account.pw_uid,account.pw_gid,workspace_root=workspace_root)


def restore_workspace(path: Path, *, workspace_root: Path = _WORKSPACE_ROOT) -> None:
    account=pwd.getpwnam("vibecoder")
    _transfer_workspace(path,account.pw_uid,account.pw_gid,workspace_root=workspace_root)

def _maintenance_path(value: object, *, source: bool, component: str = "workers") -> Path:
    if component not in {"workers","workspaces"}:raise ValueError("componente de mantenimiento no permitido")
    path=Path(str(value))
    root=Path("/var/lib/vibecoder/backups")
    backup_component=(path.parent.parent==root and
        (path.parent.name.startswith(".backup-") or path.parent.name.startswith("backup-")) and
        path.name==component)
    internal_rollback=(source and path.name.startswith(".pre-restore-") and
        path.parent==Path("/var/lib/vibecoder")/component)
    if not backup_component and not internal_rollback:raise ValueError("ruta de mantenimiento fuera del área permitida")
    if path.is_symlink() or (source and not path.is_dir()):raise ValueError("ruta de mantenimiento insegura")
    return path

def snapshot_workers(destination: Path) -> dict[str, Any]:
    source=Path("/var/lib/vibecoder/workers")
    if destination.exists() or destination.is_symlink():raise ValueError("destino de snapshot preexistente")
    # Codex populates CODEX_HOME/tmp with reconstructible links to the managed
    # executable. Dereferencing those links would inflate a backup by gigabytes;
    # preserving them would make the archive depend on paths outside its root.
    def ignore_ephemeral(_directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name=="tmp" or name.startswith((".pre-restore-",".restore-"))}
    shutil.copytree(source,destination,symlinks=False,copy_function=shutil.copy2,
                    ignore=ignore_ephemeral)
    daemon=pwd.getpwnam("vibecoder")
    for current,dirs,files in os.walk(destination,followlinks=False):
        os.chown(current,daemon.pw_uid,daemon.pw_gid);os.chmod(current,0o700)
        for name in files:
            item=Path(current)/name
            if item.is_symlink():raise ValueError("symlink persistente inseguro")
            os.chown(item,daemon.pw_uid,daemon.pw_gid);os.chmod(item,0o600)
    return {"snapshotted":True}


def _copy_workspace_storage(source: Path, destination: Path) -> None:
    """Copy managed workspaces as opaque trees without following symlinks."""
    if source.is_symlink() or not source.is_dir() or destination.exists() or destination.is_symlink():
        raise ValueError("storage de workspaces inseguro")
    root_device=source.stat().st_dev
    def copy_regular(src: str, dst: str, *, follow_symlinks: bool = True) -> str:
        info=os.lstat(src)
        if not stat.S_ISREG(info.st_mode) or info.st_dev!=root_device or info.st_nlink!=1:
            raise ValueError("entrada de workspace no permitida")
        return shutil.copy2(src,dst,follow_symlinks=False)
    shutil.copytree(source,destination,symlinks=True,copy_function=copy_regular)


def snapshot_workspaces(destination: Path) -> dict[str, Any]:
    source=Path("/var/lib/vibecoder/workspaces")
    _copy_workspace_storage(source,destination)
    daemon=pwd.getpwnam("vibecoder")
    descriptor=os.open(destination,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:_transfer_workspace_directory(descriptor,daemon.pw_uid,daemon.pw_gid,destination.stat().st_dev)
    finally:os.close(descriptor)
    return {"snapshotted":True}


def restore_workspaces(source: Path) -> dict[str, Any]:
    destination=Path("/var/lib/vibecoder/workspaces")
    staged=destination/(".restore-"+os.urandom(6).hex())
    try:_copy_workspace_storage(source,staged)
    except Exception:
        shutil.rmtree(staged,ignore_errors=True);raise
    daemon=pwd.getpwnam("vibecoder")
    descriptor=os.open(staged,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:_transfer_workspace_directory(descriptor,daemon.pw_uid,daemon.pw_gid,staged.stat().st_dev)
    finally:os.close(descriptor)
    old=destination/(".pre-restore-"+os.urandom(6).hex());old.mkdir(mode=0o700)
    moved=[]
    try:
        for current in destination.iterdir():
            if current in {staged,old} or current.name.startswith((".restore-",".pre-restore-")):continue
            if current.is_symlink() or not current.is_dir():raise ValueError("workspace gestionado no válido")
            os.replace(current,old/current.name);moved.append(current.name)
        for workspace in list(staged.iterdir()):os.replace(workspace,destination/workspace.name)
        staged.rmdir()
    except Exception:
        for current in list(destination.iterdir()):
            if current in {staged,old} or current.name.startswith((".restore-",".pre-restore-")):continue
            if current.is_dir() and not current.is_symlink():shutil.rmtree(current)
        for name in moved:
            previous=old/name
            if previous.exists():os.replace(previous,destination/name)
        shutil.rmtree(staged,ignore_errors=True);raise
    return {"restored":True,"previous":str(old)}

def restore_workers(source: Path) -> dict[str, Any]:
    destination=Path("/var/lib/vibecoder/workers")
    staged=destination/(".restore-"+os.urandom(6).hex())
    try:shutil.copytree(source,staged,symlinks=False,copy_function=shutil.copy2)
    except Exception:
        shutil.rmtree(staged,ignore_errors=True);raise
    for worker in staged.iterdir():
        if not worker.is_dir() or not _WORKER_ID.fullmatch(worker.name):raise ValueError("worker restaurado no válido")
        account=pwd.getpwnam("vibecoder-w-"+worker.name.replace("-","")[:12])
        for current,dirs,files in os.walk(worker,followlinks=False):
            os.chown(current,account.pw_uid,account.pw_gid);os.chmod(current,0o700)
            for name in files:
                item=Path(current)/name
                if item.is_symlink():raise ValueError("symlink restaurado inseguro")
                os.chown(item,account.pw_uid,account.pw_gid);os.chmod(item,0o600)
    old=destination/(".pre-restore-"+os.urandom(6).hex());old.mkdir(mode=0o700)
    moved=[]
    try:
        # The workers root is a systemd ReadWritePaths mountpoint and cannot be
        # renamed (EBUSY). Exchange its fixed-ID children instead.
        for current in destination.iterdir():
            if current in {staged,old}:continue
            if current.name.startswith((".restore-",".pre-restore-")):continue
            if not current.is_dir() or not _WORKER_ID.fullmatch(current.name):raise ValueError("storage worker no válido")
            os.replace(current,old/current.name);moved.append(current.name)
        for worker in list(staged.iterdir()):os.replace(worker,destination/worker.name)
        staged.rmdir()
    except Exception:
        for current in list(destination.iterdir()):
            if current in {staged,old} or current.name.startswith((".restore-",".pre-restore-")):continue
            if current.is_dir() and _WORKER_ID.fullmatch(current.name):shutil.rmtree(current)
        for name in moved:
            previous=old/name
            if previous.exists():os.replace(previous,destination/name)
        shutil.rmtree(staged,ignore_errors=True);raise
    return {"restored":True,"previous":str(old)}


def _handle(connection: socket.socket, launcher: SystemdWorkerLauncher, allowed_uid: int) -> None:
    with connection:
        value: dict[str, Any] = {}
        phase = "VALIDATION"
        try:
            peer = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", peer)
            if uid != allowed_uid: raise PermissionError("cliente launcher no autorizado")
            raw = receive_frame(connection)
            value = decode_runtime(raw)
            if value.get("operation")=="provision" and value.get("arguments")=={}:
                result=provision_worker(value.get("worker_id"))
            elif value.get("operation")=="deprovision" and set(value.get("arguments",{}))=={"unix_user","storage_path"}:
                result=deprovision_worker(value.get("worker_id"),value["arguments"]["unix_user"],value["arguments"]["storage_path"])
            elif value.get("operation")=="inspect_worker_processes" and set(value.get("arguments",{}))=={"unix_user"}:
                result=inspect_worker_processes(value.get("worker_id"),value["arguments"]["unix_user"])
            elif value.get("operation")=="snapshot_workers" and set(value.get("arguments",{}))=={"destination"}:
                result=snapshot_workers(_maintenance_path(value["arguments"]["destination"],source=False))
            elif value.get("operation")=="restore_workers" and set(value.get("arguments",{}))=={"source"}:
                result=restore_workers(_maintenance_path(value["arguments"]["source"],source=True))
            elif value.get("operation")=="snapshot_workspaces" and set(value.get("arguments",{}))=={"destination"}:
                result=snapshot_workspaces(_maintenance_path(value["arguments"]["destination"],source=False,component="workspaces"))
            elif value.get("operation")=="restore_workspaces" and set(value.get("arguments",{}))=={"source"}:
                result=restore_workspaces(_maintenance_path(value["arguments"]["source"],source=True,component="workspaces"))
            elif value.get("operation")=="list_handoffs" and value.get("arguments")=={}:
                result={"handoffs":list_handoffs()}
            elif value.get("operation")=="ack_handoff" and set(value.get("arguments",{}))=={"handoff_id","content_hash"}:
                result={"acknowledged":acknowledge_handoff(str(value["arguments"]["handoff_id"]),
                    str(value["arguments"]["content_hash"]))}
            elif value.get("operation")=="restore_workspace" and set(value.get("arguments",{}))=={"workspace_path"}:
                workspace=Path(str(value["arguments"]["workspace_path"]))
                restore_workspace(workspace)
                result={"restored":True,"workspace_path":str(workspace)}
            else:
                spec, request = validate_request(value)
                handoff_context=dict(value["arguments"].get("handoff_context",{}))
                phase="WORKSPACE_PREPARE"
                _active_launch(spec.worker_id,1)
                try:
                    if spec.workspace_path:
                        _workspace_phase(lambda:prepare_workspace(spec.workspace_path,spec.unix_user),
                            "no se pudo preparar el workspace aislado","WORKSPACE_PREPARE_FAILED")
                    phase="LAUNCH_REQUESTED"
                    result=_workspace_phase(lambda:launcher.invoke(spec, request),
                        "no se pudo iniciar el runtime aislado","WORKER_LAUNCH_FAILED")
                    phase="RUNTIME_COMPLETED"
                    handoff=None
                    if handoff_context:
                        handoff=build_handoff(handoff_context,result)
                        persist_handoff(handoff)
                    phase="RESULT_CAPTURED"
                    restoration={"state":"SUCCEEDED","generation":1}
                    if spec.workspace_path:
                        try:
                            _workspace_phase(lambda:restore_workspace(spec.workspace_path),
                                "no se pudo restaurar el workspace aislado","WORKSPACE_RESTORE_FAILED")
                        except OperationError as exc:
                            restoration={"state":"FAILED","generation":1,
                                "error_category":str(exc.details.get("category","WORKSPACE_RESTORE_FAILED"))}
                    if handoff is not None:
                        persist_restoration(str(handoff["id"]),str(handoff["content_hash"]),restoration)
                        result={**result,"_vibecoder_handoff":handoff,
                            "_vibecoder_workspace_restoration":restoration}
                finally:
                    _active_launch(spec.worker_id,-1)
            response = {"version": RUNTIME_PROTOCOL_VERSION, "request_id": value.get("request_id"),
                "worker_id": value.get("worker_id"), "ok": True, "result": result}
        except Exception as exc:
            category = getattr(exc, "details", {}).get("category") if hasattr(exc, "details") else None
            print(f"worker launcher: {type(exc).__name__}: category={category}", file=sys.stderr, flush=True)
            # Only request validation and authorization are confirmed before
            # launch. Later ValueErrors must not erase phase evidence.
            if isinstance(exc, PermissionError) or (isinstance(exc,ValueError) and phase=="VALIDATION"):
                category = "PRELAUNCH_REJECTED"
            response = {"version": RUNTIME_PROTOCOL_VERSION, "request_id": value.get("request_id"),
                "worker_id": value.get("worker_id"), "ok": False,
                "error": {"category": category or type(exc).__name__, "message": "lanzamiento rechazado o fallido"}}
        connection.sendall(encode_runtime(response))


def serve(path: Path, group: int, python: str, allowed_uid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0: raise RuntimeError("socket launcher preexistente inseguro")
        path.unlink()
    old = os.umask(0o117)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try: server.bind(str(path))
    finally: os.umask(old)
    os.chown(path, 0, group); os.chmod(path, 0o660); server.listen(8)
    launcher = SystemdWorkerLauncher(python=python)
    while True:
        connection, _ = server.accept()
        threading.Thread(target=_handle, args=(connection, launcher, allowed_uid), daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    parser.add_argument("--group", default="vibecoder"); parser.add_argument("--python", default="/usr/bin/python3")
    args = parser.parse_args()
    if os.geteuid() != 0: raise SystemExit("launcher debe ejecutarse como root")
    gid = int(args.group) if str(args.group).isdigit() else grp.getgrnam(args.group).gr_gid
    serve(args.socket, gid, args.python, pwd.getpwnam("vibecoder").pw_uid); return 0


if __name__ == "__main__": raise SystemExit(main())
