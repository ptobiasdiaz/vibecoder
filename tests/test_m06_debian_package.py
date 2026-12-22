from __future__ import annotations
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from tools.build_deb import ACTIVE_MODULES

ROOT=Path(__file__).resolve().parents[1]

class DebianPackageTests(unittest.TestCase):
    def test_builder_packages_every_product_module(self):
        product={path.stem for path in (ROOT/"vibecoder").glob("*.py")
                 if path.name != "fake_plugin_runtime.py"}
        self.assertEqual(set(ACTIVE_MODULES),product)
        for required in ("agent_service","conversation","github_labels",
                         "history","hybrid_sessions","multi_agent_plans",
                         "task_naming"):
            self.assertIn(required,ACTIVE_MODULES)
    def test_maintainer_scripts_and_units(self):
        for name in ("postinst","prerm","postrm"):
            subprocess.run(("/bin/sh","-n",str(ROOT/"debian"/name)),check=True)
        daemon=(ROOT/"debian/vibecoder.service").read_text()
        launcher=(ROOT/"debian/vibecoder-worker-launcher.service").read_text()
        self.assertIn("User=vibecoder",daemon);self.assertIn("ProtectSystem=strict",daemon)
        self.assertIn("StateDirectoryMode=0711",daemon)
        self.assertNotIn("RuntimeDirectory=vibecoder",daemon)
        self.assertIn("Documentation=file:/usr/share/doc/vibecoder/README.md",daemon)
        self.assertIn("ExecStart=/usr/bin/vibecoder-worker-launcherd",launcher)
        self.assertIn("ExecStartPre=/usr/bin/install -d -o vibecoder -g vibecoder-runtime -m 0711 /run/vibecoder",launcher)
        self.assertIn("ExecStartPre=/usr/bin/install -d -o root -g root -m 0700 /var/lib/vibecoder/runtime-handoffs",launcher)
        self.assertIn("/var/lib/vibecoder/backups",launcher)
        self.assertIn("/var/lib/vibecoder/runtime-handoffs",launcher)
        self.assertNotIn("RuntimeDirectory=vibecoder",launcher)
        tmpfiles=(ROOT/"debian/vibecoder.tmpfiles").read_text()
        self.assertIn("d /run/vibecoder 0711 vibecoder vibecoder-runtime -",tmpfiles)
        self.assertIn("d /var/lib/vibecoder 0711 vibecoder vibecoder -",tmpfiles)
        self.assertIn("d /var/lib/vibecoder/plugins 0755 vibecoder vibecoder -",tmpfiles)
        self.assertIn("d /var/lib/vibecoder/runtime-handoffs 0700 root root -",tmpfiles)
        postinst=(ROOT/"debian/postinst").read_text()
        self.assertIn("-m 0755 /var/lib/vibecoder/plugins",postinst)
        self.assertIn("-o root -g root -m 0700 /var/lib/vibecoder/runtime-handoffs",postinst)
        self.assertIn("/usr/lib/python3/dist-packages/vibecoder",postinst)
        self.assertIn("-name __pycache__",postinst)
        self.assertIn("systemctl restart vibecoder-worker-launcher.service",postinst)
        self.assertLess(postinst.index("systemctl restart vibecoder-worker-launcher.service"),
                        postinst.index("systemctl restart vibecoder.service"))
        postrm=(ROOT/"debian/postrm").read_text()
        self.assertIn("/usr/lib/python3/dist-packages/vibecoder",postrm)
        self.assertIn("-name __pycache__",postrm)
    def test_final_artifact_metadata_and_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifact=Path(temporary)/"vibecoder_0.0.2-2_amd64.deb"
            environment={**os.environ,"VIBECODER_PACKAGE_OUTPUT":str(artifact)}
            subprocess.run(("python3",str(ROOT/"tools/build_deb.py")),check=True,env=environment,
                           stdout=subprocess.DEVNULL)
            fields=subprocess.check_output(("dpkg-deb","-f",str(artifact),"Package","Version","Architecture"),text=True).splitlines()
            self.assertEqual(fields,["Package: vibecoder","Version: 0.0.2-2","Architecture: amd64"])
            contents=subprocess.check_output(("dpkg-deb","-c",str(artifact)),text=True)
            for path in ("./usr/bin/vibecoder","./usr/bin/vibecoderd","./usr/bin/vibecoder-worker-launcherd","./usr/lib/systemd/system/vibecoder.service","./usr/lib/systemd/system/vibecoder-worker-launcher.service","./usr/share/vibecoder/codex-artifacts.json","./usr/share/man/man1/vibecoder.1.gz","./usr/share/doc/vibecoder/changelog.Debian.gz","./usr/lib/python3/dist-packages/vibecoder/recovery.py","./usr/lib/python3/dist-packages/vibecoder/migrations/0009_schema.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0010_unknown_recovery.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0011_scheduler_capacity.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0012_plan_validation.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0013_incident_notifications.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0014_temporal_robustness.sql","./usr/lib/python3/dist-packages/vibecoder/migrations/0015_execution_handoffs.sql"):
                self.assertIn(path,contents)
            self.assertNotIn("vibecoder-admin",contents);self.assertNotIn("supervisor.json",contents)
            self.assertNotIn("./run/vibecoder/",contents)

if __name__=="__main__":unittest.main()
