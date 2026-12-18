"""Isolated linked-worktree tests for the automatic staging helper."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

MODULE_PATH = Path(__file__).with_name("df_stage.py")
spec = importlib.util.spec_from_file_location("df_stage", MODULE_PATH)
df_stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(df_stage)


class DfStageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.integration = self.root / "integration"
        self.candidate = self.root / "candidate"
        self.env = os.environ | {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        self.git(self.root, "init", "-b", "base", str(self.repo))
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        (self.repo / "base.txt").write_text("base\n")
        self.git(self.repo, "add", "base.txt")
        self.git(self.repo, "commit", "-m", "base")
        self.git(self.repo, "worktree", "add", "-b", "integration", str(self.integration))
        self.git(self.repo, "worktree", "add", "-b", "candidate", str(self.candidate))
        self.job = {"name": "fixture", "cwd": str(self.candidate)}
        self.manifest = {"integration": str(self.integration), "phases": ["build", "test"]}
        self.state = {"group": "fixture", "jobs": {"fixture": {
            "phase": "check", "reason": "", "updated": 0, "attempt": 0, "revision": ""}}}

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              text=True, capture_output=True).stdout.strip()

    def commit_candidate(self, name="candidate.txt", content="candidate\n"):
        (self.candidate / name).write_text(content)
        self.git(self.candidate, "add", name)
        self.git(self.candidate, "commit", "-m", "candidate")
        return self.git(self.candidate, "rev-parse", "HEAD")

    def test_check_pins_revision_and_polls_persisted_queue_id(self):
        revision = self.commit_candidate()
        with patch.object(df_stage, "_queue", return_value={"id": "durable-job", "revision": revision}) as queue:
            update = df_stage.advance(self.manifest, self.job, self.state)
        self.assertEqual(update["phase"], "checking")
        self.assertEqual(update["job_id"], "durable-job")
        self.assertEqual(update["revision"], revision)
        self.assertNotIn("attempt", update)
        self.assertEqual(queue.call_args.args[2:], ("--task", "fixture", "check"))
        self.state["jobs"]["fixture"].update(update)

        with patch.object(df_stage, "_queue", return_value={"id": "durable-job", "state": "queued"}) as queue:
            self.assertEqual(df_stage.advance(self.manifest, self.job, self.state), {})
        self.assertEqual(queue.call_args.args[2:], ("status", "durable-job"))

        with patch.object(df_stage, "_queue", return_value={
                "id": "durable-job", "state": "passed", "revision": revision}):
            self.assertEqual(df_stage.advance(self.manifest, self.job, self.state)["phase"], "review")

    def test_reviewed_revision_is_merged_no_ff_then_verification_is_serial(self):
        revision = self.commit_candidate()
        entry = self.state["jobs"]["fixture"]
        entry.update(phase="stage", revision=revision, reason="review PASS")
        staged = df_stage.advance(self.manifest, self.job, self.state)
        entry.update(staged)
        self.assertEqual(staged["phase"], "verify")
        self.assertEqual(self.git(self.integration, "rev-list", "--parents", "-n", "1", "HEAD").split()[2], revision)

        queue_updates = [
            {"id": "build-id", "revision": staged["revision"]},
            {"id": "build-id", "state": "passed", "revision": staged["revision"]},
            {"id": "test-id", "revision": staged["revision"]},
            {"id": "test-id", "state": "passed", "revision": staged["revision"]},
        ]
        calls = []

        def fake_queue(manifest, cwd, *args):
            calls.append((Path(cwd), args))
            return queue_updates.pop(0)

        with patch.object(df_stage, "_queue", side_effect=fake_queue):
            for expected in ("verifying", "verify", "verifying", "verified"):
                entry.update(df_stage.advance(self.manifest, self.job, self.state))
                self.assertEqual(entry["phase"], expected)
        self.assertEqual([args for _, args in calls], [
            ("build", "--single", df_stage.SINGLE_REASON),
            ("status", "build-id"),
            ("test", "--single", df_stage.SINGLE_REASON),
            ("status", "test-id")])
        self.assertTrue(all(path == self.integration for path, _ in calls))

    def test_numbered_lane_builds_can_route_automatically_but_verify_stays_serial(self):
        revision = self.commit_candidate()
        self.git(self.integration, "branch", "-m", "integration-agent2")
        manifest = self.manifest | {"lane": "agent2", "check_lane": "b"}
        entry = {"revision": revision}
        with patch.object(df_stage, "_queue", return_value={"id": "job", "revision": revision}) as queue:
            for phase in ("build", "test", "gate", "verify"):
                df_stage._submit(manifest, self.job, entry, self.integration, phase, "verifying", integration=True)
        self.assertEqual([call.args[2:] for call in queue.call_args_list], [
            ("build",), ("test",), ("gate",), ("verify", "--single", df_stage.SINGLE_REASON)])

    def test_landed_stage_requires_exact_parents_and_tree(self):
        revision = self.commit_candidate()
        base = self.git(self.integration, "rev-parse", "HEAD")
        self.assertIsNone(df_stage.landed_stage(self.manifest, "integration", base, revision))
        entry = {"phase": "stage", "revision": revision, "reason": "review PASS"}
        _, merged = df_stage.stage_candidate(self.manifest, entry, self.job, branch="integration", head=base)
        recovered = df_stage.landed_stage(self.manifest, "integration", base, revision)
        self.assertEqual((recovered["phase"], recovered["revision"]), ("verify", merged))
        self.assertIsNone(df_stage.landed_stage(self.manifest, "integration", base, merged))
        self.git(self.integration, "commit", "--allow-empty", "-m", "subsequent change")
        self.assertIsNone(df_stage.landed_stage(self.manifest, "integration", base, revision))

    def test_poll_updates_wait_when_receipt_admission_changes(self):
        entry = self.state["jobs"]["fixture"]
        entry.update(phase="checking", job_id="job", revision="fixture-sha")
        queued = dict(id="job", revision="fixture-sha", state="queued",
                      admission_wait="waiting for this queue slot to become available")
        with patch.object(df_stage, "_queue", return_value=queued):
            reason = df_stage.advance(self.manifest, self.job, self.state)
            self.assertEqual(reason, {"queue_wait_reason": queued["admission_wait"]})
            entry.update(reason)
            self.assertEqual(df_stage.advance(self.manifest, self.job, self.state), {})
        with patch.object(df_stage, "_queue", return_value={**queued, "state": "running"}):
            self.assertEqual(df_stage.advance(self.manifest, self.job, self.state), {"queue_wait_reason": ""})

    def test_conflict_preflight_leaves_integration_unchanged(self):
        (self.candidate / "base.txt").write_text("candidate value\n")
        self.git(self.candidate, "add", "base.txt")
        self.git(self.candidate, "commit", "-m", "candidate change")
        revision = self.git(self.candidate, "rev-parse", "HEAD")
        (self.integration / "base.txt").write_text("integration value\n")
        self.git(self.integration, "commit", "-am", "integration change")
        before = self.git(self.integration, "rev-parse", "HEAD")
        self.state["jobs"]["fixture"].update(phase="stage", revision=revision, reason="review PASS")
        with self.assertRaisesRegex(df_stage.MergeConflict, "merge conflict") as failed:
            df_stage.advance(self.manifest, self.job, self.state)
        self.assertEqual(failed.exception.paths, ["base.txt"])
        self.assertEqual(failed.exception.head, before)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), before)

    def test_same_tip_branch_switch_around_merge_is_rejected(self):
        revision = self.commit_candidate()
        entry = self.state["jobs"]["fixture"]
        entry.update(phase="stage", revision=revision, reason="review PASS")
        self.state["target"] = "integration"
        initial = self.git(self.integration, "rev-parse", "HEAD")
        git = df_stage._git

        for action in ("merge-tree", "merge"):
            with self.subTest(action=action):
                other = f"switch-after-{action}"

                def switch_after(cwd, *args, **kwargs):
                    result = git(cwd, *args, **kwargs)
                    if cwd == self.integration and args[0] == action:
                        self.git(cwd, "switch", "-c", other)
                    return result

                with patch.object(df_stage, "_git", side_effect=switch_after):
                    with self.assertRaisesRegex(RuntimeError, "integration branch changed"):
                        df_stage.advance(self.manifest, self.job, self.state)
                if action == "merge-tree":
                    self.assertEqual(self.git(self.integration, "rev-parse", "integration"), initial)
                    self.assertEqual(self.git(self.integration, "rev-parse", other), initial)
                    self.git(self.integration, "switch", "integration")
                else:
                    self.assertEqual(self.git(self.integration, "rev-parse", "integration^2"), revision)

    def test_refuses_main_target_and_candidate_moved_after_review(self):
        revision = self.commit_candidate()
        self.state["jobs"]["fixture"].update(phase="stage", revision=revision, reason="review PASS")
        self.git(self.integration, "checkout", "-b", "main")
        with self.assertRaisesRegex(ValueError, "main or master"):
            df_stage.advance(self.manifest, self.job, self.state)
        self.git(self.integration, "checkout", "integration")

        (self.candidate / "later.txt").write_text("later\n")
        self.git(self.candidate, "add", "later.txt")
        self.git(self.candidate, "commit", "-m", "later")
        with self.assertRaisesRegex(RuntimeError, "moved after review"):
            df_stage.advance(self.manifest, self.job, self.state)

    def test_rejects_missing_queue_id_and_wrong_completed_revision(self):
        revision = self.commit_candidate()
        self.state["jobs"]["fixture"].update(phase="checking", job_id="job", revision=revision,
                                              queue_cwd=str(self.candidate))
        with patch.object(df_stage, "_queue", return_value={"id": "job", "state": "passed",
                                                             "revision": "other"}):
            with self.assertRaisesRegex(RuntimeError, "different pinned revision"):
                df_stage.advance(self.manifest, self.job, self.state)

    def test_check_refuses_candidate_drift_after_revision_was_pinned(self):
        revision = self.commit_candidate()
        (self.candidate / "later.txt").write_text("later\n")
        self.git(self.candidate, "add", "later.txt")
        self.git(self.candidate, "commit", "-m", "later")
        self.state["jobs"]["fixture"].update(revision=revision)
        with patch.object(df_stage, "_queue") as queue:
            with self.assertRaisesRegex(RuntimeError, "moved after its revision was pinned"):
                df_stage.advance(self.manifest, self.job, self.state)
        queue.assert_not_called()

    def test_plan_never_uses_another_revisions_failed_check(self):
        entry = dict(job_id="check-id", revision="a" * 40, plan_origin={"branch": "task/example"})
        with patch.object(df_stage, "_queue", return_value={
                "id": "check-id", "state": "failed", "revision": "b" * 40}):
            with self.assertRaisesRegex(RuntimeError, "different pinned revision"):
                df_stage._poll(self.manifest, entry, "repair")

    def test_failed_check_repairs_but_failed_integration_verification_blocks(self):
        entry = self.state["jobs"]["fixture"]
        revision = self.commit_candidate()
        entry.update(phase="checking", job_id="check-id", revision=revision,
                     queue_cwd=str(self.candidate))
        with patch.object(df_stage, "_queue", return_value={
                "id": "check-id", "state": "failed", "revision": revision, "error": "check failed"}):
            self.assertEqual(df_stage.advance(self.manifest, self.job, self.state)["phase"], "repair")

        revision = self.git(self.integration, "rev-parse", "HEAD")
        entry.update(phase="verifying", job_id="verify-id", revision=revision,
                     queue_cwd=str(self.integration))
        with patch.object(df_stage, "_queue", return_value={
                "id": "verify-id", "state": "interrupted", "revision": revision}):
            blocked = df_stage.advance(self.manifest, self.job, self.state)
        self.assertEqual(blocked["phase"], "blocked")


if __name__ == "__main__":
    unittest.main()
