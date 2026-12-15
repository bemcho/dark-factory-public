"""Exercise df-lanes and the lane manifest contract in temporary repositories."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

KIT = Path(__file__).resolve().parent


class LaneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "project"
        self.integration = self.root / "integration"
        self.worktrees = self.root / "agent worktrees"
        self.source = self.root / "project-flow.json"
        self.state = self.root / "state"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(HOME=str(self.root), DF_DOCS=str(self.root / "runs"),
                        DF_WT=str(self.root), XDG_STATE_HOME=str(self.state))
        self.base = self.init_repo(self.repo)
        self.git("worktree", "add", "-b", "integration", str(self.integration))
        self.project = dict(group="project", integration=str(self.integration), cap=5,
                            resources={"cpu": 5, "ram_gb": 3.5, "gpu_percent": 10, "vram_gb": 0},
                            line_limits={"agent1": 1}, phases=["verify"], max_attempts=2,
                            jobs=[self.job("shared", "integration", self.integration)],
                            todo=str(self.integration / "todo"), finish_drafts={"shared": 1})
        self.write(self.source, self.project)

    def init_repo(self, path):
        self.git("init", "-b", "main", str(path), cwd=self.root)
        self.git("config", "user.name", "Fixture", cwd=path)
        self.git("config", "user.email", "fixture@example.invalid", cwd=path)
        self.git("commit", "--allow-empty", "-m", path.name, cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env,
                              check=True, capture_output=True, text=True).stdout.strip()

    def cli(self, name, *args):
        return subprocess.run([sys.executable, "-B", str(KIT / name), *map(str, args)],
                              cwd=self.root, env=self.env, capture_output=True, text=True, timeout=15)

    def lanes(self, *args, count=2, base=None):
        return self.cli("df-lanes", self.source, "--count", count, "--base", base or self.base,
                        "--worktree-root", self.worktrees, *args)

    def path(self, index):
        return self.root / f"project-agent{index}-flow.json"

    def checkout(self, index):
        return self.worktrees / f"integration-agent{index}"

    def job(self, line, target, destination):
        return dict(name="shared" if line == "shared" else "task",
                    cwd=str(self.root / f"task-{line}"), line=line, target=target,
                    destination=str(destination), brief=str(self.root / "brief.md"),
                    outcome="Fixture task", approved=True, independent=True, id="backlog-id")

    def write(self, path, value):
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")

    def read(self, index):
        return json.loads(self.path(index).read_text(encoding="utf-8"))

    def success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    def refused(self, result, reason):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.state.exists())

    def test_preview_and_apply_create_isolated_empty_flows(self):
        original = self.source.read_bytes()
        preview = self.lanes(count=3)
        self.success(preview)
        self.assertIn("Would create integration-agent2", preview.stdout)
        self.assertFalse(self.worktrees.exists())
        self.assertFalse(self.path(1).exists())
        self.assertEqual(self.git("branch", "--list", "integration-agent*"), "")
        result = self.lanes("--apply", count=3)
        self.success(result)
        configs = [self.read(i) for i in range(1, 4)]
        self.assertEqual([config["cap"] for config in configs], [2, 2, 1])
        for i, config in enumerate(configs, 1):
            lane = f"agent{i}"
            with self.subTest(lane=lane):
                self.assertEqual(config["group"], f"project-{lane}")
                self.assertEqual(config["lane"], lane)
                self.assertEqual(config["integration"], str(self.checkout(i)))
                self.assertEqual(config["line_limits"], {lane: [1, 2, 1][i - 1]})
                self.assertEqual(config["phases"], ["verify"])
                self.assertEqual(config["max_attempts"], 2)
                self.assertIsNone(config["refill_at"])
                self.assertEqual(config["jobs"], [])
                self.assertTrue(config.keys().isdisjoint({"todo", "finish_drafts", "attempts", "approvals"}))
                self.assertEqual(self.git("branch", "--show-current", cwd=self.checkout(i)), f"integration-{lane}")
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.checkout(i)), self.base)
                self.assertIn(shlex.join([str(KIT / "df-flow"), str(self.path(i)), "--watch"]), result.stdout)
                self.success(self.cli("df-flow", self.path(i), "--dry-run"))
        for key, total in self.project["resources"].items():
            allocated = sum(config["resources"][key] for config in configs)
            self.assertLessEqual(allocated, total)
            self.assertAlmostEqual(allocated, total)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(self.state.exists())

    def test_reuses_advanced_lane_manifest_and_allocates_remaining_budget(self):
        self.git("worktree", "add", "-b", "integration-agent1", str(self.checkout(1)), self.base)
        self.git("commit", "--allow-empty", "-m", "lane progress", cwd=self.checkout(1))
        tip = self.git("rev-parse", "HEAD", cwd=self.checkout(1))
        original = dict(group="project-agent1", lane="agent1", integration=str(self.checkout(1)), cap=1,
                        line_limits={"agent1": 1}, resources={"cpu": 2.5, "ram_gb": 1, "gpu_percent": 5, "vram_gb": 0},
                        jobs=[self.job("agent1", "integration-agent1", self.checkout(1))])
        self.write(self.path(1), original)
        before = self.path(1).read_bytes()
        applied = self.lanes("--apply")
        self.success(applied)
        self.assertIn("Reuse integration-agent1", applied.stdout)
        self.assertEqual(self.read(2)["cap"], 4)
        self.assertEqual(self.read(2)["resources"], {"cpu": 2.5, "ram_gb": 2.5, "gpu_percent": 5, "vram_gb": 0})
        again = self.lanes("--apply")
        self.success(again)
        self.assertIn("Reuse integration-agent2", again.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.checkout(1)), tip)
        self.assertEqual(self.path(1).read_bytes(), before)
        self.refused(self.lanes(count=1), "outside the requested count")
        self.refused(self.lanes(count=3), "insufficient project cap")

    def test_conflicts_in_later_lane_are_checked_before_writes(self):
        self.worktrees.mkdir()
        self.checkout(2).mkdir()
        self.refused(self.lanes("--apply"), str(self.checkout(2)))
        self.checkout(2).rmdir()
        self.git("branch", "integration-agent2", self.base)
        self.refused(self.lanes("--apply"), "lane branch already exists")
        self.assertEqual(self.git("rev-parse", "integration-agent2"), self.base)
        self.assertFalse(self.checkout(1).exists())
        self.assertFalse(self.path(1).exists())
        self.assertEqual(self.git("branch", "--list", "integration-agent1"), "")

    def test_wrong_worktree_repo_is_refused_even_with_matching_branch(self):
        other = self.root / "other repo"
        self.init_repo(other)
        self.git("worktree", "add", "-b", "integration-agent2", str(self.checkout(2)), cwd=other)
        self.refused(self.lanes("--apply"), "not in the project repository")
        self.assertFalse(self.checkout(1).exists())

    def test_invalid_count_and_base_fail_before_writes(self):
        foreign = self.init_repo(self.root / "other")
        for count in (0, -1, 6, "two"):
            with self.subTest(count=count):
                self.refused(self.lanes("--apply", count=count), "count")
        for base, reason in (("HEAD", "full Git commit SHA"), (self.base[:12], "full Git commit SHA"),
                             (foreign, "not a commit in the project repository"),
                             (self.git("rev-parse", "HEAD^{tree}"), "not a commit in the project repository")):
            with self.subTest(base=base):
                self.refused(self.lanes("--apply", base=base), reason)
        self.assertFalse(self.worktrees.exists())
        self.assertFalse(self.path(1).exists())

    def test_mismatched_manifest_or_branch_is_refused_without_edits(self):
        self.success(self.lanes("--apply"))
        config = self.read(2)
        for edits, reason in (({"group": "other-agent2"}, "must match project-agent2"),
                              ({"integration": str(self.checkout(1))}, "canonical integration-agent2 path"),
                              ({"lane": "agent1"}, "group must end in -agent1"),
                              ({"line_limits": {"agent1": 2}}, "limit for agent2 only"),
                              ({"resources": {"cpu": 1}}, "missing project resource ceilings"),
                              ({"resources": config["resources"] | {"ram_gb": 3}}, "exceed project resource ceilings"),
                              ({"cap": 3}, "insufficient project cap")):
            with self.subTest(edits=edits):
                self.write(self.path(2), config | edits)
                before = self.path(2).read_bytes()
                self.refused(self.lanes("--apply"), reason)
                self.assertEqual(self.path(2).read_bytes(), before)
        self.write(self.path(2), config)
        self.git("switch", "-c", "unexpected", cwd=self.checkout(2))
        self.refused(self.lanes("--apply"), "sole checkout of integration-agent2")

    def test_wrong_lines_and_targets_fail_before_dispatch(self):
        self.success(self.lanes("--apply"))
        config = self.read(1)
        job = self.job("agent1", "integration-agent1", self.checkout(1))
        for edited, reason in ((job | {"line": "agent2"}, "job line must be agent1"),
                               ({key: value for key, value in job.items() if key != "line"}, "job line must be agent1"),
                               (job | {"target": "integration-agent2"}, "job target must be integration-agent1")):
            with self.subTest(edited=edited):
                self.write(self.path(1), config | {"jobs": [edited]})
                self.refused(self.cli("df-flow", self.path(1), "--once"), reason)
                self.refused(self.lanes("--apply"), reason)
        self.write(self.path(1), config | {"jobs": [job]})
        result = self.cli("df-flow", self.path(1), "--dry-run")
        self.success(result)
        self.assertIn("Would ready task", result.stdout)

    def test_partial_apply_can_finish_matching_worktree_without_manifest(self):
        self.git("worktree", "add", "-b", "integration-agent1", str(self.checkout(1)), self.base)
        self.path(2).symlink_to(self.root / "missing.json")
        self.refused(self.lanes("--apply"), "lane manifest collides")
        self.assertFalse(self.path(1).exists())
        self.path(2).unlink()
        self.success(self.lanes("--apply"))
        self.assertEqual(self.read(1)["integration"], str(self.checkout(1)))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.checkout(1)), self.base)


if __name__ == "__main__":
    unittest.main()
