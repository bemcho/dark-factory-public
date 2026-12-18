"""Compare complete Git snapshots without operating on a live project."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from df_retire_equivalence import compare_to_main


class EquivalenceTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.filemode", "true")
        (self.repo / "script").write_text("base\n")
        (self.repo / "old").write_text("removed by task\n")
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, msg):
        self.git("add", "--all")
        self.git("commit", "--allow-empty", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def task(self):
        self.git("switch", "-c", "task/example")

    def compare(self, head, main):
        return compare_to_main(self.repo, head, main)

    def test_exact_tree_despite_different_commit_ids(self):
        self.task()
        (self.repo / "new").write_text("task\n")
        head = self.commit("task")
        self.git("switch", "main")
        self.git("merge", "--squash", "task/example")
        main = self.commit("squashed")
        self.assertNotEqual(head, main)
        self.assertEqual(self.compare(head, main), "task tree matches local main exactly")

    def test_squashed_changes_with_other_main_edits_and_dirty_checkout(self):
        self.task()
        (self.repo / "old").unlink()
        first = self.commit("remove old")
        weird_name = "name\nwith newline"
        (self.repo / weird_name).symlink_to("script")
        head = self.commit("add symlink")
        self.assertNotEqual(first, head)
        self.git("switch", "main")
        (self.repo / "unrelated").write_text("another task\n")
        self.commit("other change")
        self.git("merge", "--squash", "task/example")
        main = self.commit("squash task")
        (self.repo / weird_name).unlink()
        (self.repo / weird_name).write_text("uncommitted draft\n")
        before_index = (self.repo / ".git/index").stat().st_mtime_ns
        before_refs = self.git("for-each-ref")
        self.assertEqual(self.compare(head, main), "all task-changed paths match local main")
        self.assertEqual((self.repo / ".git/index").stat().st_mtime_ns, before_index)
        self.assertEqual(self.git("for-each-ref"), before_refs)
        self.assertEqual((self.repo / weird_name).read_text(), "uncommitted draft\n")

    def test_mode_change_counts_until_cherry_pick_lands(self):
        self.task()
        (self.repo / "script").chmod(0o755)
        head = self.commit("make executable")
        self.git("switch", "main")
        (self.repo / "elsewhere").touch()
        main = self.commit("unrelated")
        self.assertEqual(self.compare(head, main), "1 of 1 task-changed paths differ from local main")
        self.git("cherry-pick", head)
        self.assertEqual(self.compare(head, self.git("rev-parse", "HEAD")),
                         "all task-changed paths match local main")

    def test_partial_match_and_empty_net_change(self):
        self.task()
        (self.repo / "old").unlink()
        first = self.commit("remove old")
        (self.repo / "script").write_text("task\n")
        head = self.commit("change script")
        self.git("switch", "main")
        self.commit("main advanced independently")
        self.git("cherry-pick", first)
        main = self.git("rev-parse", "HEAD")
        self.assertEqual(self.compare(head, main), "1 of 2 task-changed paths differ from local main")

        self.git("switch", "-c", "task/empty", self.base)
        empty = self.commit("no change")
        self.assertEqual(self.compare(empty, main),
                         "task has no net changes since its merge base with local main")

    def test_missing_and_unrelated_ancestry(self):
        self.assertIn("expected full commit IDs", self.compare("--help", self.base))
        self.assertIn("comparison unavailable", self.compare("d" * 40, self.base))
        self.git("switch", "--orphan", "new-history")
        (self.repo / "different").write_text("different root\n")
        head = self.commit("new root")
        self.assertEqual(self.compare(head, self.base), "comparison unavailable: no common ancestor")

    def test_gitlink_changes_are_counted_even_if_local_git_ignores_submodules(self):
        self.git("config", "diff.ignoreSubmodules", "all")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},module")
        self.git("commit", "-m", "record gitlink")
        main = self.git("rev-parse", "HEAD")
        self.task()
        self.git("update-index", "--cacheinfo", f"160000,{main},module")
        self.git("commit", "-m", "update gitlink")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.compare(head, main), "1 of 1 task-changed paths differ from local main")
