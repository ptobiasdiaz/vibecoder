#!/usr/bin/python3
"""Build the binary Debian artifact without mutating the host Python."""
from __future__ import annotations
import hashlib
import gzip
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PACKAGE_VERSION=os.environ.get("VIBECODER_PACKAGE_VERSION", "0.0.2-2")
OUTPUT=Path(os.environ.get("VIBECODER_PACKAGE_OUTPUT", str(ROOT/"builds"/f"vibecoder_{PACKAGE_VERSION}_amd64.deb")))
CONTROL=f"""Package: vibecoder
Version: {PACKAGE_VERSION}
Section: admin
Priority: optional
Architecture: amd64
Maintainer: Tobias Diaz <tobias.diaz@uclm.es>
Depends: adduser, ca-certificates, git, python3 (>= 3.11), python3-httpx (>= 0.26), systemd-sysv
Homepage: https://github.com/ptobiasdiaz/vibecoder
Description: provider-neutral GitHub development orchestrator
 Coordinates authorized Issues, human-approved plans, isolated AI workers,
 Git workspaces and human-merged pull requests.
"""
WRAPPERS={
 "vibecoder":"vibecoder.cli",
 "vibecoderd":"vibecoder.daemon",
 "vibecoder-worker-launcherd":"vibecoder.worker_launcher_service",
}
# The Debian artifact is an installation of the package, not a hand-maintained
# subset of an older milestone.  Keep the deliberately test-only fake runtime
# out, while packaging every source module that production entrypoints may
# import now or through a scheduled operation recovered after restart.
ACTIVE_MODULES=tuple(sorted(
    path.stem for path in (ROOT/"vibecoder").glob("*.py")
    if path.name != "fake_plugin_runtime.py"
))

def copy(source: Path, destination: Path, mode: int | None=None):
    destination.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,destination)
    if mode is not None:destination.chmod(mode)

def compress(path: Path) -> None:
    destination=path.with_suffix(path.suffix+".gz")
    with path.open("rb") as source, destination.open("wb") as raw:
        with gzip.GzipFile(filename="",mode="wb",fileobj=raw,mtime=0) as output:shutil.copyfileobj(source,output)
    path.unlink();destination.chmod(0o644)

def main() -> int:
    OUTPUT.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vibecoder-deb-") as temporary:
        stage=Path(temporary)/f"vibecoder_{PACKAGE_VERSION}_amd64";(stage/"DEBIAN").mkdir(parents=True)
        package=stage/"usr/lib/python3/dist-packages/vibecoder";package.mkdir(parents=True)
        for module in ACTIVE_MODULES:copy(ROOT/"vibecoder"/f"{module}.py",package/f"{module}.py",0o644)
        shutil.copytree(ROOT/"vibecoder/migrations",package/"migrations",ignore=shutil.ignore_patterns("__pycache__","*.pyc"))
        (package/"plugin_descriptors").mkdir()
        copy(ROOT/"vibecoder/plugin_descriptors/codex.json",package/"plugin_descriptors/codex.json",0o644)
        for name,module in WRAPPERS.items():
            target=stage/"usr/bin"/name;target.parent.mkdir(parents=True,exist_ok=True)
            target.write_text(f"#!/usr/bin/python3\nfrom {module} import main\nraise SystemExit(main())\n",encoding="utf-8");target.chmod(0o755)
        copy(ROOT/"debian/vibecoder.service",stage/"usr/lib/systemd/system/vibecoder.service",0o644)
        copy(ROOT/"debian/vibecoder-worker-launcher.service",stage/"usr/lib/systemd/system/vibecoder-worker-launcher.service",0o644)
        copy(ROOT/"debian/vibecoder.tmpfiles",stage/"usr/lib/tmpfiles.d/vibecoder.conf",0o644)
        copy(ROOT/"integration/codex/codex-artifacts.json",stage/"usr/share/vibecoder/codex-artifacts.json",0o644)
        copy(ROOT/"debian/vibecoder.1",stage/"usr/share/man/man1/vibecoder.1",0o644)
        copy(ROOT/"README.md",stage/"usr/share/doc/vibecoder/README.md",0o644)
        copy(ROOT/"docs/tutorial.md",stage/"usr/share/doc/vibecoder/tutorial.md",0o644)
        copy(ROOT/"docs/administration/cli-0.0.2.md",stage/"usr/share/doc/vibecoder/cli.md",0o644)
        copy(ROOT/"docs/operations/backup-restore.md",stage/"usr/share/doc/vibecoder/backup-restore.md",0o644)
        copy(ROOT/"docs/releases/v0.0.2.md",stage/"usr/share/doc/vibecoder/release-notes.md",0o644)
        copy(ROOT/"debian/copyright",stage/"usr/share/doc/vibecoder/copyright",0o644)
        copy(ROOT/"debian/changelog",stage/"usr/share/doc/vibecoder/changelog.Debian",0o644)
        compress(stage/"usr/share/man/man1/vibecoder.1");compress(stage/"usr/share/doc/vibecoder/changelog.Debian")
        for name in ("postinst","prerm","postrm"):
            target=stage/"DEBIAN"/name
            target.write_text((ROOT/"debian"/name).read_text().replace("#DEBHELPER#\n",""),encoding="utf-8")
            target.chmod(0o755)
        files=[]
        for path in sorted(x for x in stage.rglob("*") if x.is_file() and "DEBIAN" not in x.parts):
            if not (path.stat().st_mode & 0o111):path.chmod(0o644)
            digest=hashlib.md5(path.read_bytes()).hexdigest();files.append(f"{digest}  {path.relative_to(stage).as_posix()}")
            os.utime(path,(1794330000,1794330000),follow_symlinks=False)
        (stage/"DEBIAN/md5sums").write_text("\n".join(files)+"\n",encoding="ascii")
        size=sum(x.stat().st_size for x in stage.rglob("*") if x.is_file())//1024+1
        (stage/"DEBIAN/control").write_text(CONTROL+f"Installed-Size: {size}\n",encoding="utf-8")
        for path in stage.rglob("*"):
            if path.is_dir():path.chmod(0o755)
            os.utime(path,(1794330000,1794330000),follow_symlinks=False)
        for path in (stage/"DEBIAN").iterdir():path.chmod(0o755 if path.name in {"postinst","prerm","postrm"} else 0o644)
        environment=dict(os.environ);environment["SOURCE_DATE_EPOCH"]="1794330000"
        subprocess.run(("dpkg-deb","--root-owner-group","--build",str(stage),str(OUTPUT)),check=True,env=environment)
    print(OUTPUT)
    return 0
if __name__=="__main__":raise SystemExit(main())
