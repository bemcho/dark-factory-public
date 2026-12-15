"""Read-only merge history uses actual pinned Git receipts."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dark_factory.merge_history import MergeHistory
from dark_factory.promotion import verify_delivery


class MergeHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / "integration"
        self.target.mkdir()
        self.source = self.root / "candidate"
        self.git(self.target, "init", "-b", "main")
        self.git(self.target, "config", "user.name", "Fixture")
        self.git(self.target, "config", "user.email", "fixture@example.invalid")
        (self.target / "report.md").write_text("Initial\n")
        self.git(self.target, "add", "report.md")
        self.git(self.target, "commit", "-m", "Base")
        self.base = self.git(self.target, "rev-parse", "HEAD")
        self.git(self.target, "worktree", "add", "-b", "task", str(self.source))
        (self.source / "report.md").write_text("Reviewed\n")
        self.git(self.source, "add", "report.md")
        self.git(self.source, "commit", "-m", "Candidate")
        self.candidate = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.target, "merge", "--no-ff", "task", "-m", "Merge reviewed report")
        self.merge = self.git(self.target, "rev-parse", "HEAD")
        self.tree = self.git(self.target, "rev-parse", "HEAD^{tree}")
        self.record = {"adapter": "git", "source": str(self.source),
                       "destination": str(self.target), "branch": "task",
                       "target_branch": "main", "expected_base": self.base,
                       "identity": self.candidate}
        self.receipt = {"status": "delivered", "identity": self.candidate,
                        "destination": str(self.target), "promoted_identity": self.merge,
                        "tree": self.tree, "verified": True}
        self.history = MergeHistory()

    @staticmethod
    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def task(self, *, record=None, receipt=None, status="delivered"):
        record = self.record if record is None else record
        receipt = self.receipt if receipt is None else receipt
        return {"spec": {"id": "report", "name": "Reviewed report",
                         "delivery": record}, "status": status,
                "delivery_record": record, "receipt": receipt}

    def test_actual_main_commit_and_cache_follow_target_tip(self):
        snapshot = {"tasks": {"report": self.task()}}
        with patch("dark_factory.merge_history.verify_delivery", wraps=verify_delivery) as verify:
            first = self.history.describe(snapshot)
            self.assertEqual(len(first["merged_main"]), 1)
            item = first["merged_main"][0]
            self.assertEqual(item["merge"], self.merge)
            self.assertEqual(item["subject"], "Merge reviewed report")
            self.assertEqual(item["timestamp"], self.git(self.target, "show", "-s", "--format=%cI", self.merge))
            self.assertEqual(item["target_branch"], "main")
            self.assertEqual(item["destination"], str(self.target))
            self.assertEqual(item["task_id"], "report")
            self.assertEqual(self.history.describe(snapshot), first)
            self.assertEqual(verify.call_count, 1)
            snapshot["tasks"]["report"]["agent_id"] = 5
            assigned = self.history.describe(snapshot)["merged_main"][0]
            self.assertEqual(assigned["agent_id"], 5)
            self.assertEqual(assigned["merge"], self.merge)
            self.assertEqual(verify.call_count, 1)
            # Historical evidence survives an unrelated later commit and task
            # worktree retirement; the new target tip invalidates the cache.
            self.git(self.target, "worktree", "remove", str(self.source))
            (self.target / "later").write_text("Independent work")
            self.git(self.target, "add", "later")
            self.git(self.target, "commit", "-m", "Later work")
            later = self.history.describe(snapshot)
            self.assertEqual(later["merged_main"][0]["merge"], self.merge)
            self.assertEqual(verify.call_count, 2)
            self.git(self.target, "switch", "-c", "other")
            self.git(self.target, "branch", "-f", "main", self.base)
            invalid = self.history.describe(snapshot)
            self.assertEqual(invalid["merged_main"], [])
            self.assertEqual(invalid["unverified"][0]["task_id"], "report")
            self.assertEqual(verify.call_count, 3)

    def test_invalid_receipts_other_targets_and_non_git_are_distinct(self):
        self.git(self.target, "branch", "staging", self.merge)
        bad = self.task(receipt=self.receipt | {"promoted_identity": "f" * 40})
        missing = self.task()
        missing.pop("receipt")
        other = self.task(record=self.record | {"target_branch": "staging"})
        files = {"spec": {"id": "files", "delivery": {"adapter": "files",
                           "destination": str(self.root / "report-out")}},
                 "status": "delivered", "receipt": {"promoted_identity": "file-digest"}}
        result = self.history.describe({"tasks": {
            "bad": bad, "missing": missing, "staging": other, "files": files,
            "not-delivered": self.task(status="accepted"),
        }})
        self.assertEqual(result["merged_main"], [])
        self.assertEqual({i["task_id"] for i in result["unverified"]}, {"bad", "missing"})
        self.assertEqual(result["other_git"][0]["task_id"], "staging")
        self.assertEqual(result["non_git"][0]["task_id"], "files")
        self.assertEqual(result["other_git"][0]["merge"], self.merge)
        # Wrong base, tree or target history cannot be presented as a main merge.
        snapshot = {"tasks": {"bad": self.task(receipt=self.receipt | {"tree": "f" * 40})}}
        self.assertEqual(self.history.describe(snapshot)["merged_main"], [])
