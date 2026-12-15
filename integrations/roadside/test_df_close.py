"""Exercise df-close and the factory CLI against disposable Git histories."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]
TARGET = "release/wave"


class CloseReceiptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.primary, self.target, self.work = (root / name for name in ("repo", "target", "task"))
        self.primary.mkdir()
        self.folder = root / "docs" / "2026-01-01-task-factory"
        self.handoffs = self.folder / "handoffs"
        self.handoffs.mkdir(parents=True)
        home = root / "home"
        home.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "PYTHON", "XDG_"))}
        self.env.update(HOME=str(home), XDG_STATE_HOME=str(root / "state"), GIT_CONFIG_NOSYSTEM="1",
                        DF_DOCS=str(self.folder.parent), DF_FACTORY=str(FACTORY), DF_PYTHON=sys.executable,
                        PYTHONDONTWRITEBYTECODE="1")
        self.git(self.primary, "init", "-b", "primary")
        self.git(self.primary, "config", "user.name", "Fixture")
        self.git(self.primary, "config", "user.email", "fixture@example.invalid")
        self.base = self.commit(self.primary, "base")
        self.git(self.primary, "worktree", "add", "-b", TARGET, str(self.target))
        self.git(self.primary, "worktree", "add", "-b", "task", str(self.work))
        self.candidate = self.commit(self.work, "candidate")
        self.spec = self.folder / "close.json"
        report = self.folder / "review.md"
        report.write_text("Verified the candidate file in the fixture.\n")
        self.spec.write_text(json.dumps({
            "reviewer": "reviewer", "review_reference": str(report), "approver": "operator",
            "authority": "fixture approval", "source": "fixture review",
            "evidence": {"check": {"method": "read candidate", "reference": str(report), "result": "pass"}},
        }))

    def run_command(self, *args, ok=True):
        done = subprocess.run(args, cwd=FACTORY, env=self.env, text=True, capture_output=True, timeout=15)
        if ok:
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        else:
            self.assertNotEqual(done.returncode, 0, done.stdout)
        return done

    def git(self, repo, *args):
        return self.run_command("git", "-C", str(repo), *args).stdout.strip()

    def commit(self, repo, filename):
        (repo / filename).write_text(filename + "\n")
        self.git(repo, "add", filename)
        self.git(repo, "commit", "-m", filename)
        return self.git(repo, "rev-parse", "HEAD")

    def merge(self, repo, rev):
        self.git(repo, "merge", "--no-ff", "-m", "Land " + rev, rev)
        return self.git(repo, "rev-parse", "HEAD")

    def factory(self, *args, ok=True):
        return self.run_command(sys.executable, "-B", "-m", "dark_factory",
                                "--run-dir", str(self.folder / "run"), *args, ok=ok)

    def initialize(self, destination=None):
        manifest = self.folder / "project.json"
        manifest.write_text(json.dumps({
            "id": "fixture", "name": "Fixture", "outcome": "Land the candidate", "revision": "1",
            "inputs": {}, "scope": "One file", "approval_policy": "explicit", "budget": {"paid_calls": 0},
            "tasks": [{"id": "task", "depends_on": [], "checks": ["check"], "artifacts": ["candidate"],
                       "workspace": str(self.work),
                       "delivery": {"adapter": "git", "source": str(self.work), "branch": "task",
                                    "destination": str(destination or self.target), "target_branch": TARGET,
                                    "expected_base": self.base}}],
        }))
        self.factory("init", str(manifest))
        claim = self.handoffs / "01-claim.json"
        claim.write_text(json.dumps({
            "type": "claim", "task_id": "task", "attempt_id": "attempt", "worker": "worker",
        }))
        self.factory("record", str(claim))

    def tool(self, *args, ok=True):
        return self.run_command(sys.executable, "-B", str(KIT / "df-close"), "task", *args, ok=ok)

    def close(self, *args, ok=True):
        return self.tool("--spec", str(self.spec), "--sha", self.candidate, *args, ok=ok)

    def task(self):
        return json.loads(self.factory("packet", "task").stdout)["task"]

    def events(self):
        return json.loads((self.folder / "run" / "events.json").read_text())

    def assert_receipt(self, done, merge):
        task = self.task()
        self.assertEqual(task["status"], "delivered")
        receipt = json.loads(done.stdout[done.stdout.index("{"):])
        self.assertEqual(receipt, task["receipt"])
        self.assertIs(receipt["verified"], True)
        self.assertEqual(receipt["identity"], self.candidate)
        self.assertEqual(receipt["integration_merge"], merge)
        self.assertEqual(receipt["promoted_identity"], merge)
        self.assertEqual(receipt["tree"], self.git(self.target, "rev-parse", f"{merge}^{{tree}}"))
        self.assertIn(f"verified delivery to {TARGET}", done.stdout)

    def test_close_verifies_historical_outer_merge_in_linked_target(self):
        self.initialize()
        self.git(self.primary, "switch", "-c", "batch")
        self.merge(self.primary, "task")
        landing = self.merge(self.target, "batch")
        self.git(self.primary, "switch", "-c", "later", landing)
        self.commit(self.primary, "later")
        self.merge(self.target, "later")
        (self.target / "dirty").write_text("leave this alone")
        refs = self.git(self.target, "show-ref")
        before = self.events()
        self.assertIn("[dry run] approve", self.close("--dry-run").stdout)
        self.assertEqual(self.events(), before)
        self.assert_receipt(self.close(), landing)
        self.assertEqual(self.git(self.target, "show-ref"), refs)
        self.assertEqual(self.git(self.target, "status", "--porcelain"), "?? dirty")

    def test_close_stays_accepted_until_candidate_lands_on_approved_target(self):
        self.initialize()
        self.merge(self.primary, "task")
        out = self.close().stdout
        self.assertIn(f"status accepted; next: merge {self.candidate} into {TARGET} with --no-ff", out)
        self.assertIn("df-close task --reconcile", out)
        events = self.events()
        handoffs = sorted(self.handoffs.iterdir())
        self.assertIn("status accepted", self.tool("--reconcile").stdout)
        self.assertEqual(self.events(), events)
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), self.base)
        landing = self.merge(self.target, "task")
        self.assert_receipt(self.tool("--reconcile"), landing)
        self.assertEqual([event["type"] for event in self.events()[len(events):]],
                         ["begin_delivery", "finish_delivery"])
        events = self.events()
        self.assert_receipt(self.tool("--reconcile"), landing)
        self.assertEqual(self.events(), events)
        self.assertEqual(sorted(self.handoffs.iterdir()), handoffs)

    def test_reconcile_uses_target_ref_when_destination_head_is_elsewhere(self):
        self.initialize(destination=self.primary)
        self.close()
        landing = self.merge(self.target, "task")
        self.commit(self.target, "later")
        self.assertEqual(self.git(self.primary, "rev-parse", "HEAD"), self.base)
        before = self.events()
        out = self.tool("--reconcile", "--dry-run").stdout
        self.assertIn(f"verify {TARGET} merge via factory deliver task --integration-merge {landing}", out)
        self.assertEqual(self.events(), before)

    def test_reconcile_retries_delivery_blocked_by_advanced_target(self):
        self.initialize()
        self.close()
        self.commit(self.target, "advance")
        self.factory("deliver", "task", ok=False)
        self.assertEqual(self.task()["status"], "blocked")
        before = self.events()
        self.assertIn("status blocked", self.tool("--reconcile").stdout)
        self.assertEqual(self.events(), before)
        landing = self.merge(self.target, "task")
        self.assert_receipt(self.tool("--reconcile"), landing)
        self.assertEqual([event["type"] for event in self.events()[len(before):]], ["finish_delivery"])

    def test_fast_forward_to_merge_candidate_has_no_landing_merge(self):
        self.initialize()
        self.commit(self.primary, "side")
        self.candidate = self.merge(self.work, "primary")
        self.git(self.target, "merge", "--ff-only", "task")
        out = self.close().stdout
        self.assertIn(f"status accepted; {self.candidate} is already in {TARGET} without an introducing merge", out)
        self.assertEqual(self.task()["status"], "accepted")
        self.assertNotIn("begin_delivery", [event["type"] for event in self.events()])

    def test_a_merge_cannot_supply_approval(self):
        self.initialize()
        self.merge(self.target, "task")
        before = self.events()
        self.assertIn("requires an approved Git delivery", self.tool("--reconcile", ok=False).stderr)
        spec = json.loads(self.spec.read_text())
        spec["authority"] = " "
        self.spec.write_text(json.dumps(spec))
        self.assertIn("lacks 'authority'", self.close(ok=False).stderr)
        self.assertEqual(self.events(), before)


if __name__ == "__main__":
    unittest.main()
