"""Operator CLI boundary tests (no external repo or service)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_dir = self.root / "run"

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "dark_factory", "--run-dir",
             str(self.run_dir), *args], capture_output=True, text=True,
        )

    def test_malformed_handoff(self):
        event = self.root / "event.json"
        event.write_text("{not json}")
        result = self.cli("record", str(event))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid JSON", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.run_dir.exists())

    def test_inspection_of_absent_run_does_not_create_it(self):
        result = self.cli("status")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not initialized", result.stderr)
        self.assertFalse(self.run_dir.exists())

    def test_internal_delivery_events_cannot_be_imported(self):
        event = self.root / "event.json"
        event.write_text(json.dumps({"type": "finish_delivery", "task_id": "count"}))
        result = self.cli("record", str(event))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a public event", result.stderr)
        self.assertFalse(self.run_dir.exists())

    def project(self, delivery=None):
        path = self.root / "brief.json"
        path.write_text(json.dumps({
            "id": "count-pilot", "name": "Count Pilot",
            "outcome": "Correct pluralization", "revision": "1",
            "inputs": {}, "scope": "local fixture only",
            "approval_policy": "explicit", "budget": {},
            "tasks": [{
                "id": "count", "depends_on": [], "checks": ["plural"],
                "workspace": str(self.root / "work"),
                "artifacts": ["format.py"],
                "delivery": delivery or {"adapter": "files", "source": str(self.root / "draft"),
                             "destination": str(self.root / "final"), "expected_base": None},
            }],
        }))
        result = self.cli("init", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_record_agent_assignment(self):
        self.project()
        event = self.root / "assignment.json"
        event.write_text(json.dumps({"type": "assign_agent", "task_id": "count",
                                     "agent_id": 22, "actor": "supervisor",
                                     "reason": "Verified task lane"}))
        result = self.cli("record", str(event))
        self.assertEqual(result.returncode, 0, result.stderr)
        packet = self.cli("packet", "count")
        self.assertEqual(json.loads(packet.stdout)["task"]["agent_id"], 22)

    def test_record_worker_model_annotation_and_rebase(self):
        self.project(delivery={"adapter": "git", "source": str(self.root / "work"),
                               "destination": str(self.root / "repo"), "branch": "task",
                               "target_branch": "main", "expected_base": "a" * 40})
        event = self.root / "worker.json"
        event.write_text(json.dumps({"type": "claim", "task_id": "count",
                                     "attempt_id": "first", "worker": "/root/worker"}))
        result = self.cli("record", str(event))
        self.assertEqual(result.returncode, 0, result.stderr)
        event.write_text(json.dumps({"type": "annotate_worker_model", "task_id": "count",
                                     "attempt_id": "first", "model": "Model X",
                                     "actor": "supervisor", "reason": "Verified model"}))
        result = self.cli("record", str(event))
        self.assertEqual(result.returncode, 0, result.stderr)
        packet = self.cli("packet", "count")
        attempt = json.loads(packet.stdout)["task"]["attempts"][0]
        self.assertEqual(attempt["model"], "Model X")
        self.assertEqual(attempt["worker"], "/root/worker")
        event.write_text(json.dumps({"type": "rebase", "task_id": "count",
                                     "attempt_id": "first", "expected_base": "b" * 40,
                                     "reason": "Independent target advanced"}))
        result = self.cli("record", str(event))
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(self.cli("packet", "count").stdout)["task"]
        self.assertEqual(task["attempts"][0]["model"], "Model X")
        self.assertEqual(task["spec"]["delivery"]["expected_base"], "b" * 40)

    def test_deliver_requires_approval(self):
        self.project()
        result = self.cli("deliver", "count")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "final").exists())

    def test_status_and_packet_do_not_run_project_commands(self):
        self.project()
        from dark_factory.__main__ import main
        from unittest.mock import patch
        from contextlib import redirect_stdout
        import io

        with patch("subprocess.Popen", side_effect=AssertionError("executed command")):
            for args in [("status",), ("packet", "count")]:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["--run-dir", str(self.run_dir), *args]), 0)
                self.assertIsInstance(json.loads(output.getvalue()), dict)

    def test_git_pilot_keeps_rejected_commit_and_merges_only_once(self):
        script = Path(__file__).resolve().parents[1] / "examples/git-pilot/run.py"
        output = self.root / "pilot"
        result = subprocess.run([sys.executable, str(script), str(output)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        factory = output / "factory"
        task = json.loads((factory / "final.json").read_text())["tasks"]["format-count"]
        self.assertEqual(task["status"], "delivered")
        self.assertEqual([item["review"]["decision"] for item in task["attempts"]],
                         ["reject", "accept"])
        rejected = task["attempts"][0]["candidate"]["identity"]
        accepted = task["attempts"][1]["candidate"]["identity"]
        self.assertNotEqual(rejected, accepted)
        self.assertEqual(task["receipt"]["identity"], accepted)
        self.assertIn("zero: actual='0 item' expected='0 items' fail",
                      (factory / "evidence/review-1.txt").read_text())
        self.assertIn("Ran 3 tests", (factory / "evidence/merged-tests.txt").read_text())
        self.assertIn("FAIL: test_one", (factory / "evidence/worker-1-red.txt").read_text())
        self.assertIn("FAIL: test_zero", (factory / "evidence/worker-2-red.txt").read_text())
        merges = subprocess.check_output(
            ["git", "-C", str(factory / "integration"), "rev-list", "--count", "--merges", "HEAD"],
            text=True).strip()
        self.assertEqual(merges, "1")
        retained = subprocess.check_output(
            ["git", "-C", str(factory / "worker"), "show", f"{rejected}:count.py"], text=True)
        self.assertIn("n <= 1", retained)
        # Recorded delivery remains auditable after an unrelated later commit
        # and ordinary retirement of the clean task worktree.
        target = factory / "integration"
        subprocess.run(["git", "-C", str(target), "worktree", "remove",
                        str(factory / "worker")], check=True, capture_output=True)
        (target / "later.txt").write_text("Later work\n")
        subprocess.run(["git", "-C", str(target), "add", "later.txt"], check=True)
        subprocess.run(["git", "-C", str(target), "commit", "-m", "Later work"],
                       check=True, capture_output=True)
        later_head = subprocess.check_output(
            ["git", "-C", str(target), "rev-parse", "HEAD"], text=True)
        journal = factory / "run" / "events.json"
        prior = journal.read_bytes()
        repeated = subprocess.run(
            [sys.executable, "-m", "dark_factory", "--run-dir", str(factory / "run"),
             "deliver", "format-count"], capture_output=True, text=True)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout), task["receipt"])
        self.assertEqual(journal.read_bytes(), prior)
        self.assertEqual(subprocess.check_output(
            ["git", "-C", str(target), "rev-parse", "HEAD"], text=True), later_head)

    def test_delivery_block_is_not_retried_when_pending(self):
        from dark_factory.promotion import identify
        self.project()
        draft = self.root / "draft"
        final = self.root / "final"
        draft.mkdir()
        (draft / "format.py").write_text("accepted bytes\n")
        identity = identify(draft)
        task = json.loads(self.cli("packet", "count").stdout)["task"]["spec"]
        records = [
            {"type": "claim", "worker": "worker"},
            {"type": "candidate", "identity": identity, "evidence": [
                {"check_id": "plural", "candidate_identity": identity, "method": "inspection",
                 "result": "pass", "reference": str(draft / "format.py"), "source": "worker",
                 "timestamp": "2026-12-04T00:00:00Z"}]},
            {"type": "review", "identity": identity, "reviewer": "reviewer",
             "decision": "accept", "checks": {"plural": "pass"}, "delivery": task["delivery"]},
            {"type": "approve", "identity": identity, "approver": "operator",
             "delivery": task["delivery"]},
        ]
        path = self.root / "event.json"
        for record in records:
            path.write_text(json.dumps(record | {"task_id": "count", "attempt_id": "a"}))
            result = self.cli("record", str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
        final.mkdir()
        self.assertNotEqual(self.cli("deliver", "count").returncode, 0)
        self.assertEqual(json.loads(self.cli("status").stdout)["tasks"]["count"]["status"],
                         "blocked")
        final.rmdir()  # The operator removed the unrelated empty directory.
        self.assertNotEqual(self.cli("deliver", "count").returncode, 0)
        self.assertFalse(final.exists())  # No automatic approval to retry the effect.
        # A separately authorized operator publishes the known accepted bytes.
        import shutil
        shutil.copytree(draft, final)
        self.assertEqual(self.cli("deliver", "count").returncode, 0)
        task = json.loads(self.cli("status").stdout)["tasks"]["count"]
        self.assertEqual(task["status"], "delivered")
        self.assertEqual(task["receipt"]["promoted_identity"], identity)
