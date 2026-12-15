"""Offline flow-to-backlog synchronization tests."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import df_sync


class DfSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = os.environ | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "commit", "--allow-empty", "-m", "base")
        self.integration = self.root / "integration"
        self.git(self.repo, "worktree", "add", "-b", "integration", str(self.integration))
        self.todo = self.integration / "todo-new.md"
        self.original = (
            "# Queue\n\n"
            "- [ ] **[task/old-branch]** **B008** Keep the prose exactly. Manually edited.\n"
            "- [ ] **[agent-1]** **B009** Keep another item.\n"
        )
        self.todo.write_text(self.original)
        self.manifest = {
            "integration": str(self.integration), "todo": str(self.todo),
            "jobs": [{"id": "B008", "name": "b008-report"}, {"id": "B009", "name": "b009-other"}],
        }
        self.state = {"group": "fixture", "jobs": {
            "b008-report": {"phase": "verified", "reason": "", "updated": 1,
                           "attempt": 1, "revision": "abc123"},
            "b009-other": {"phase": "blocked", "reason": "waiting on input", "updated": 1,
                           "attempt": 1, "revision": ""},
        }}

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def test_sync_updates_exact_claim_and_terminal_status_preserving_text(self):
        changed = df_sync.sync(self.manifest, self.state)
        self.assertEqual(changed, 2)
        result = self.todo.read_text()
        self.assertIn("**[task/b008-report]** **B008** Keep the prose exactly. Manually edited.", result)
        self.assertIn("<!-- df-flow: verified abc123 -->", result)
        self.assertIn("**[agent-1]** **[task/b009-other]** **B009** Keep another item.", result)
        self.assertIn("<!-- df-flow: blocked waiting on input -->", result)
        self.assertTrue(result.endswith("\n"))
        self.assertEqual(df_sync.sync(self.manifest, self.state), 0)
        self.assertEqual(self.git(self.integration, "status", "--porcelain"), "?? todo-new.md")
        self.assertEqual(len([line for line in result.splitlines() if "B008" in line]), 1)

    def test_nonterminal_phase_clears_only_owned_status_annotation(self):
        df_sync.sync(self.manifest, self.state)
        self.state["jobs"]["b009-other"]["phase"] = "working"
        self.state["jobs"]["b009-other"]["reason"] = ""
        df_sync.sync(self.manifest, self.state)
        result = self.todo.read_text()
        self.assertNotIn("df-flow: blocked", result)
        self.assertIn("Keep another item.", result)
        self.assertIn("**[task/b009-other]**", result)

    def test_opt_out_and_missing_or_ambiguous_ids_do_not_delete_rows(self):
        self.assertEqual(df_sync.sync({"integration": str(self.integration), "jobs": []}, self.state), 0)
        self.assertEqual(self.todo.read_text(), self.original)
        self.manifest["jobs"].append({"id": "B404", "name": "missing"})
        self.state["jobs"]["missing"] = {"phase": "verified", "revision": "deadbeef"}
        self.assertEqual(df_sync.sync(self.manifest, self.state), 2)
        self.assertIn("B009", self.todo.read_text())
        self.assertNotIn("B404", self.todo.read_text())

        self.todo.write_text(self.todo.read_text() + "- [ ] **B008** Duplicate row.\n")
        with self.assertRaisesRegex(ValueError, "appears more than once"):
            df_sync.sync(self.manifest, self.state)

    def test_rejects_nonlinked_integration_and_external_todo(self):
        primary = self.repo / "todo-new.md"
        primary.write_text(self.original)
        with self.assertRaisesRegex(ValueError, "linked Git checkout"):
            df_sync.sync(self.manifest | {"integration": str(self.repo), "todo": str(primary)}, self.state)
        with self.assertRaisesRegex(ValueError, "inside the linked integration"):
            df_sync.sync(self.manifest | {"todo": str(primary)}, self.state)

    def test_preserves_crlf_and_file_mode(self):
        original = self.original.replace("\n", "\r\n").replace("Manually edited.\r\n", "Manually edited.  \r\n")
        self.todo.write_bytes(original.encode())
        self.todo.chmod(0o640)
        df_sync.sync(self.manifest, self.state)
        data = self.todo.read_bytes()
        self.assertIn(b"\r\n", data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertIn(b"Manually edited.  <!-- df-flow: verified abc123 -->\r\n", data)
        self.assertEqual(self.todo.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
