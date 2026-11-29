"""Conservative, credential-free rollout bundle proof of concept.

This module deliberately supports one immutable Codex rollout JSONL file only.
It is an experiment, not a production session migration API.  In particular it
does not copy any CODEX_HOME database, configuration, cache or authentication
material.
"""
from __future__ import annotations

import hashlib
import argparse
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Callable


BUNDLE_FORMAT = 1
_THREAD_ID = re.compile(r"[0-9a-fA-F-]{32,36}\Z")


class BundleError(ValueError):
    """The requested bundle operation is unsafe or inconsistent."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _regular_private_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise BundleError("el rollout debe ser un archivo regular sin symlinks")
    if info.st_nlink != 1:
        raise BundleError("el rollout no puede ser un hardlink")
    return info


def _validate_jsonl(path: Path, thread_id: str) -> int:
    if not _THREAD_ID.fullmatch(thread_id):
        raise BundleError("identificador de thread no válido")
    count = 0
    observed_id: str | None = None
    with path.open("r", encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if len(line) > 8 * 1024 * 1024:
                raise BundleError(f"línea JSONL demasiado grande: {number}")
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BundleError(f"rollout JSONL inválido en línea {number}") from exc
            if not isinstance(value, dict):
                raise BundleError(f"evento JSONL no es objeto en línea {number}")
            payload = value.get("payload")
            if value.get("type") == "session_meta" and isinstance(payload, dict):
                candidate = payload.get("id")
                if isinstance(candidate, str):
                    observed_id = candidate
            count += 1
    if not count:
        raise BundleError("rollout vacío")
    if observed_id != thread_id:
        raise BundleError("el rollout no pertenece al thread declarado")
    return count


def create_bundle(rollout: Path, destination: Path, thread_id: str,
                  *, failure_hook: Callable[[str], None] | None = None) -> dict[str, object]:
    """Publish an immutable private bundle atomically.

    ``failure_hook`` exists solely to prove interruption recovery in tests.
    """
    rollout = rollout.resolve(strict=True)
    _regular_private_file(rollout)
    events = _validate_jsonl(rollout, thread_id)
    if destination.exists() or destination.is_symlink():
        raise BundleError("el destino ya existe")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(destination.parent, 0o700)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.",
                                    dir=destination.parent))
    os.chmod(staging, 0o700)
    try:
        target = staging / "rollout.jsonl"
        with rollout.open("rb") as source, target.open("xb") as output:
            os.chmod(target, 0o600)
            for block in iter(lambda: source.read(1024 * 1024), b""):
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if failure_hook:
            failure_hook("rollout")
        manifest: dict[str, object] = {
            "format": BUNDLE_FORMAT,
            "thread_id": thread_id,
            "event_count": events,
            "rollout_sha256": _sha256(target),
            "contains_credentials": False,
            "support_status": "experimental-internal-format",
        }
        manifest_path = staging / "manifest.json"
        with manifest_path.open("x", encoding="utf-8") as output:
            os.chmod(manifest_path, 0o600)
            json.dump(manifest, output, sort_keys=True, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if failure_hook:
            failure_hook("manifest")
        directory_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        os.replace(staging, destination)
        parent_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        return manifest
    except Exception:
        for child in staging.iterdir():
            child.unlink()
        staging.rmdir()
        raise


def validate_bundle(bundle: Path) -> dict[str, object]:
    if bundle.is_symlink() or not bundle.is_dir():
        raise BundleError("bundle inseguro")
    allowed = {"manifest.json", "rollout.jsonl"}
    if {item.name for item in bundle.iterdir()} != allowed:
        raise BundleError("contenido de bundle inesperado")
    manifest_path, rollout = bundle / "manifest.json", bundle / "rollout.jsonl"
    _regular_private_file(manifest_path)
    _regular_private_file(rollout)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise BundleError("manifiesto inválido") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != BUNDLE_FORMAT:
        raise BundleError("formato de bundle no soportado")
    thread_id = manifest.get("thread_id")
    if not isinstance(thread_id, str):
        raise BundleError("thread ausente")
    count = _validate_jsonl(rollout, thread_id)
    if manifest.get("event_count") != count or manifest.get("rollout_sha256") != _sha256(rollout):
        raise BundleError("bundle inconsistente")
    if manifest.get("contains_credentials") is not False:
        raise BundleError("bundle no declara separación de credenciales")
    return manifest


def restore_rollout(bundle: Path, destination: Path) -> None:
    """Atomically materialize a validated rollout without replacing a target."""
    validate_bundle(bundle)
    if destination.exists() or destination.is_symlink():
        raise BundleError("rollout receptor ya existe")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.",
                                             dir=destination.parent)
    temp_path = Path(temporary)
    try:
        os.fchmod(descriptor, 0o600)
        with (bundle / "rollout.jsonl").open("rb") as source, \
                os.fdopen(descriptor, "wb", closefd=True) as output:
            descriptor = -1
            for block in iter(lambda: source.read(1024 * 1024), b""):
                output.write(block)
            output.flush()
            os.fsync(output.fileno())
        os.link(temp_path, destination)
        temp_path.unlink()
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temp_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="operation", required=True)
    create = subparsers.add_parser("create")
    create.add_argument("--rollout", type=Path, required=True)
    create.add_argument("--destination", type=Path, required=True)
    create.add_argument("--thread-id", required=True)
    validate = subparsers.add_parser("validate")
    validate.add_argument("--bundle", type=Path, required=True)
    restore = subparsers.add_parser("restore")
    restore.add_argument("--bundle", type=Path, required=True)
    restore.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    if args.operation == "create":
        result = create_bundle(args.rollout, args.destination, args.thread_id)
    elif args.operation == "validate":
        result = validate_bundle(args.bundle)
    else:
        restore_rollout(args.bundle, args.destination)
        result = validate_bundle(args.bundle)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
