import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dark_factory.promotion import identify

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/report-pilot"


class ReportPilotTests(unittest.TestCase):
    def non_git_tempdir(self):
        # A configured temp root or even /tmp can have a .git marker.
        for candidate in (tempfile.gettempdir(), "/tmp", "/var/tmp"):
            parent = Path(candidate).resolve()
            if any((path / ".git").exists() for path in (parent, *parent.parents)):
                continue
            try:
                return tempfile.TemporaryDirectory(dir=parent)
            except OSError:
                continue
        self.skipTest("No writable temporary directory outside Git ancestry")

    def test_non_git_recovery(self):
        with self.non_git_tempdir() as temp:
            root = Path(temp) / "report"
            proc = subprocess.run([sys.executable, str(EXAMPLE / "run.py"), str(root)],
                                  cwd=temp, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads((root / "delivered-status.json").read_text())
            task = state["tasks"]["report"]
            self.assertEqual(task["status"], "delivered")
            self.assertEqual([a["review"]["decision"] for a in task["attempts"]],
                             ["reject", "accept"])
            for attempt in task["attempts"]:
                for evidence in attempt["candidate"]["evidence"]:
                    self.assertTrue(Path(evidence["reference"]).is_file())
                self.assertTrue(Path(attempt["review"]["reference"]).is_file())
                self.assertEqual(identify(Path(attempt["candidate"]["artifact_reference"])),
                                 attempt["candidate"]["identity"])
            self.assertEqual(json.loads((root / "rejected/totals.json").read_text())["total"], 9)
            self.assertEqual(json.loads((root / "published/v2/totals.json").read_text()),
                             {"books": 7, "tools": 3, "total": 10})
            self.assertEqual((root / "input.csv").read_bytes(), (EXAMPLE / "input.csv").read_bytes())
            self.assertIn(hashlib.sha256((root / "input.csv").read_bytes()).hexdigest(),
                          (root / "published/v2/brief.md").read_text())
            self.assertEqual([e["type"] for e in state["events"]].count("finish_delivery"), 1)
            self.assertEqual([p.name for p in (root / "published").iterdir() if p.is_dir()], ["v2"])
            self.assertEqual(task["receipt"]["promoted_identity"], identify(root / "published/v2"))
            self.assertEqual(task["receipt"]["identity"], task["attempts"][-1]["candidate"]["identity"])
            metrics = json.loads((root / "metrics.json").read_text())
            self.assertFalse(metrics["git_available_on_path"])
            self.assertTrue(metrics["published_inode_unchanged_after_retry"])
            self.assertEqual(json.loads((root / "delivery.json").read_text()),
                             json.loads((root / "repeat-delivery.json").read_text()))
            for status, expected in [("rejected", "revision-required"), ("accepted", "accepted"),
                                     ("interrupted", "delivering"), ("blocked", "blocked"),
                                     ("delivered", "delivered")]:
                snapshot = json.loads((root / f"{status}-status.json").read_text())
                self.assertEqual(snapshot["tasks"]["report"]["status"], expected)
