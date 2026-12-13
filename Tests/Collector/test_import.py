import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import collector


class ImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        home = patch.object(collector, "HOME", temp.name)
        home.start()
        self.addCleanup(home.stop)
        self.target = Path(collector._state_path())
        self.source = self.target.with_name("Tokei Fork")
        self.source.mkdir(parents=True)
        self.target.mkdir()
        self.ledger = self.source / "ledger.json"
        self.ledger.write_text(json.dumps({"v": 1, "tools": {
            "codex": {}, "codex_reserve": {}, "other": {"token": "private"}}}))
        (self.source / "config.json").write_text("private")
        (self.source / "snapshot.json").write_text('{"activity":[],"auth_key":"private"}')
        (self.source / "codex_quota_history.json").write_text('{"v":1,"readings":{},"cycles":{}}')
        (self.source / "codex_quota_cache.json").write_text(json.dumps({
            "auth_key": "private", "limits": {"primary": {"used_percent": 7, "access_token": "private"}}}))

    def launch(self, check=True):
        return subprocess.run([sys.executable, "-IB", collector.__file__],
                              env={"HOME": str(self.home), "PATH": os.defpath},
                              check=check, capture_output=True, timeout=30)

    def test_only_private_copies_and_no_second_import(self):
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.source.iterdir()}
        collector._import_state()
        for name in before.keys() - {"config.json"}:
            copy = self.target / name
            self.assertFalse(copy.samefile(self.source / name))
            self.assertNotIn("private", copy.read_text())
            self.assertEqual(copy.stat().st_mode & 0o077, 0)
        self.assertFalse((self.target / "config.json").exists())
        copy = self.target / "codex_quota_cache.json"
        self.assertEqual(json.loads(copy.read_text())["limits"]["primary"]["used_percent"], 7)
        copy.unlink()
        self.launch()
        self.assertFalse(copy.exists())
        self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.source.iterdir()})
        self.source.rename(self.source.with_name("absent"))
        self.launch()

    def test_resume_keeps_existing_data(self):
        existing = self.target / "ledger.json"
        existing.write_text('{"v":1,"tools":{"codex":{}}}')
        snapshot = self.source / "snapshot.json"
        snapshot.write_text("{")
        self.assertNotEqual(self.launch(False).returncode, 0)
        self.assertFalse((self.target / ".imported").exists())
        snapshot.write_text('{"activity":[]}')
        collector._import_state()
        self.assertEqual(existing.read_text(), '{"v":1,"tools":{"codex":{}}}')
        self.assertTrue((self.target / ".imported").exists())

    def test_refuse_links_in_both_directions(self):
        original = self.ledger.read_bytes()
        link = self.target / "cache"
        link.symlink_to(self.source)
        self.assertNotEqual(self.launch(False).returncode, 0)
        self.assertEqual(original, self.ledger.read_bytes())
        link.unlink()
        (self.source / "snapshot.json").unlink()
        (self.source / "snapshot.json").symlink_to(self.ledger)
        self.assertNotEqual(self.launch(False).returncode, 0)
        self.assertFalse((self.target / ".imported").exists())

    def test_archived_zstd_and_active_copy_count_once(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("Requires Python 3.14 compression.zstd for fixture generation")
        active = self.home / ".codex/sessions/rollout-test.jsonl"
        archived = self.home / ".codex/archived_sessions/rollout-test.jsonl.zst"
        active.parent.mkdir(parents=True)
        archived.parent.mkdir(parents=True)
        raw = b'{"timestamp":"2026-11-20T12:00:00Z","type":"session_meta","payload":{"id":"test"}}\n' \
              b'{"timestamp":"2026-11-20T12:00:01Z","type":"token_usage_record","payload":{"thread_id":"test","response_id":"r","usage":{"input_tokens":123}}}\n'
        active.write_bytes(raw)
        archived.write_bytes(zstd.compress(raw))
        for _ in range(2):
            self.launch()
            data = json.loads((self.target / "snapshot.json").read_text())
            self.assertEqual(sum(r["tokens"] for r in data["activity"]), 123)
            active.unlink(missing_ok=True)
