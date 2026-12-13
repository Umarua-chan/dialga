import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class DialgaIsolationTests(unittest.TestCase):
    def test_snapshot_keeps_original_app_state_intact(self):
        script = Path(__file__).resolve().parents[2] / "collector.py"
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            original = home / ".tokei"
            original.mkdir()
            marker = original / "config.json"
            marker.write_text('{"device_id":"original"}')
            environment = {
                "HOME": str(home),
                "PATH": os.defpath,
                "TOKEI_CACHE_DIR": str(original / "cache"),
                "TOKEI_CODEX_LIVE_QUOTA": "0",
            }
            subprocess.run([sys.executable, "-I", "-B", str(script)],
                           env=environment, check=True, capture_output=True, timeout=45)
            state = home / "Library" / "Application Support" / "Dialga"
            snapshot = state / "snapshot.json"
            report = json.loads(snapshot.read_text())
            self.assertEqual(report["projects"], [])
            self.assertEqual(report["tiers"], [])
            self.assertEqual(len(report["quota"]), 2)
            self.assertEqual(report["scan_errors"], [])
            self.assertTrue((state / "ledger.json").is_file())
            self.assertEqual(snapshot.stat().st_mode & 0o077, 0)
            self.assertEqual(list(original.iterdir()), [marker])
            self.assertEqual(marker.read_text(), '{"device_id":"original"}')


if __name__ == "__main__":
    unittest.main()
