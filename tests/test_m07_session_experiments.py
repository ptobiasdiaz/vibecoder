from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from experiments.m07_codex_sessions.session_bundle import (
    BundleError, create_bundle, restore_rollout, validate_bundle,
)


THREAD = "11111111-2222-3333-4444-555555555555"


class SessionBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.rollout = self.root / "source.jsonl"
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": THREAD, "cwd": "/synthetic"}}) + "\n" +
            json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": "synthetic"}}) + "\n",
            encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_bundle_is_atomic_private_and_contains_no_auth_files(self):
        destination = self.root / "bundle"
        manifest = create_bundle(self.rollout, destination, THREAD)
        self.assertFalse(manifest["contains_credentials"])
        self.assertEqual({"manifest.json", "rollout.jsonl"},
                         {item.name for item in destination.iterdir()})
        self.assertEqual(manifest, validate_bundle(destination))
        restored = self.root / "receiver" / "rollout.jsonl"
        restore_rollout(destination, restored)
        self.assertEqual(self.rollout.read_bytes(), restored.read_bytes())

    def test_interruption_never_publishes_partial_bundle(self):
        destination = self.root / "bundle"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            create_bundle(self.rollout, destination, THREAD,
                          failure_hook=lambda phase: (_ for _ in ()).throw(
                              RuntimeError("interrupted")) if phase == "rollout" else None)
        self.assertFalse(destination.exists())
        self.assertEqual([], list(self.root.glob(".bundle.*")))

    def test_rejects_wrong_identity_and_tampering(self):
        with self.assertRaises(BundleError):
            create_bundle(self.rollout, self.root / "wrong", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        destination = self.root / "bundle"
        create_bundle(self.rollout, destination, THREAD)
        with (destination / "rollout.jsonl").open("a", encoding="utf-8") as stream:
            stream.write("{}\n")
        with self.assertRaises(BundleError):
            validate_bundle(destination)


if __name__ == "__main__":
    unittest.main()
