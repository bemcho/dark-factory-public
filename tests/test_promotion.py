import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from dark_factory.promotion import (
    STALE_GIT_BASE, identify, reconcile_delivery, stage_delivery, verify_delivery,
    verify_staged_delivery, verify_stale_git_base,
)


class FilePromotionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "attempt"
        self.source.mkdir()
        (self.source / "report.md").write_text("Reviewed report")
        self.destination = self.root / "release-2"
        self.record = {
            "adapter": "files",
            "source": str(self.source),
            "destination": str(self.destination),
            "identity": identify(self.source),
            "expected_base": None,
        }

    def test_candidate_changed(self):
        (self.source / "report.md").write_text("Changed")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertFalse(self.destination.exists())

    def test_destination_changed(self):
        self.destination.mkdir()
        (self.destination / "report.md").write_text("Unrelated")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertEqual((self.destination / "report.md").read_text(), "Unrelated")

    def test_publication_and_reconciliation_without_receipt(self):
        previous = self.root / "release-1"
        previous.mkdir()
        (previous / "report.md").write_text("Prior")
        self.assertEqual(reconcile_delivery(self.record)["status"], "pending")
        receipt = stage_delivery(self.record)
        self.assertEqual(receipt["status"], "delivered")
        inode = self.destination.stat().st_ino
        self.assertEqual(reconcile_delivery(self.record), receipt)
        self.assertEqual(stage_delivery(self.record), receipt)
        self.assertTrue(verify_delivery(self.record))
        self.assertEqual(self.destination.stat().st_ino, inode)
        self.assertEqual((previous / "report.md").read_text(), "Prior")
        self.assertEqual(identify(self.source), self.record["identity"])

    def test_receipt_must_match_published_identity(self):
        receipt = stage_delivery(self.record)
        self.assertTrue(verify_delivery(self.record | receipt))
        self.assertFalse(verify_delivery(self.record | receipt | {"promoted_identity": "wrong"}))

    def test_race_at_final_publication_does_not_replace_empty_directory(self):
        from dark_factory import promotion
        real_rename = promotion._rename_noreplace
        original_inode = []

        def race(source, destination):
            destination.mkdir()
            original_inode.append(destination.stat().st_ino)
            real_rename(source, destination)

        with patch.object(promotion, "_rename_noreplace", side_effect=race):
            self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertEqual(self.destination.stat().st_ino, original_inode[0])
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_overlapping_source_and_destination_refused(self):
        self.record["destination"] = str(self.source / "release")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")

    def test_symlink_not_candidate(self):
        (self.source / "linked").symlink_to(self.root)
        with self.assertRaises(ValueError):
            identify(self.source)
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")


class GitPromotionTest(unittest.TestCase):
    def git(self, path, *args):
        return subprocess.run(
            ["git", "-C", str(path), *args], check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.target = root / "integration"
        self.target.mkdir()
        self.git(self.target, "init", "-b", "pilot-integration")
        self.git(self.target, "config", "user.name", "Pilot")
        self.git(self.target, "config", "user.email", "pilot@example.invalid")
        (self.target / "report").write_text("Base")
        self.git(self.target, "add", "report")
        self.git(self.target, "commit", "-m", "Base")
        base = self.git(self.target, "rev-parse", "HEAD")
        self.source = root / "candidate"
        self.git(self.target, "worktree", "add", "-b", "pilot-task", str(self.source))
        (self.source / "report").write_text("Candidate")
        self.git(self.source, "add", "report")
        self.git(self.source, "commit", "-m", "Candidate")
        self.record = {
            "adapter": "git",
            "destination": str(self.target),
            "source": str(self.source),
            "identity": identify(self.source),
            "expected_base": base,
            "branch": "pilot-task",
            "target_branch": "pilot-integration",
        }

    def test_changed_base_refused(self):
        (self.target / "report").write_text("Conflicting base")
        self.git(self.target, "add", "report")
        self.git(self.target, "commit", "-m", "Changed")
        head = self.git(self.target, "rev-parse", "HEAD")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), head)

    def test_record_rebase_can_recover_a_stale_undelivered_git_attempt(self):
        import json
        import sys

        root = Path(self.tmp.name)
        run = root / "run"
        path = root / "event.json"
        delivery = {key: value for key, value in self.record.items() if key != "identity"}

        def cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "dark_factory", "--run-dir", str(run), *args],
                capture_output=True, text=True,
            )

        def handoff(command, event):
            path.write_text(json.dumps(event))
            return cli(command, str(path))

        result = handoff("init", {
            "id": "stale-base", "name": "Stale base recovery", "revision": "1",
            "outcome": "Recover an undelivered candidate", "scope": "local fixture",
            "inputs": {}, "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "change", "depends_on": [], "checks": ["artifact"],
                       "workspace": str(self.source), "artifacts": ["report"],
                       "delivery": delivery}],
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        attempt = {"task_id": "change", "attempt_id": "first"}

        def accept(identity, spec):
            for event in (
                {"type": "candidate", "identity": identity, "evidence": [
                    {"check_id": "artifact", "candidate_identity": identity, "method": "inspection",
                     "result": "pass", "reference": "report", "source": "worker",
                     "timestamp": "2026-12-05T00:00:00Z"}]},
                {"type": "review", "identity": identity, "reviewer": "reviewer",
                 "decision": "accept", "checks": {"artifact": "pass"}, "delivery": spec},
                {"type": "approve", "identity": identity, "approver": "operator", "delivery": spec},
            ):
                result = handoff("record", attempt | event)
                self.assertEqual(result.returncode, 0, result.stderr)

        result = handoff("record", attempt | {"type": "claim", "worker": "worker"})
        self.assertEqual(result.returncode, 0, result.stderr)
        accept(self.record["identity"], delivery)
        (self.target / "queue").write_text("Queue updated")
        self.git(self.target, "add", "queue")
        self.git(self.target, "commit", "-m", "Advance integration")
        new_base = identify(self.target)
        result = cli("deliver", "change")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("integration base changed", result.stderr)
        self.git(self.source, "merge", "--no-ff", "--no-edit", new_base)
        repin = attempt | {"type": "rebase", "reason": "Queue updated", "expected_base": new_base}
        result = handoff("record", repin | {"expected_base": self.record["identity"]})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("current integration tip", result.stderr)
        dirty = self.target / "unstaged"
        dirty.write_text("Another writer's work")
        result = handoff("record", repin)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checkout is not clean", result.stderr)
        self.assertEqual(dirty.read_text(), "Another writer's work")
        dirty.unlink()
        result = handoff("record", repin)
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(cli("packet", "change").stdout)["task"]
        self.assertEqual(task["status"], "running")
        self.assertNotIn("delivery_record", task)
        old = task["attempts"][0]["superseded"][0]
        self.assertEqual(old["delivery_record"], self.record)
        self.assertEqual(old["candidate"]["identity"], self.record["identity"])
        self.assertEqual(identify(self.target), new_base)
        self.assertNotEqual(cli("deliver", "change").returncode, 0)
        candidate = identify(self.source)
        accept(candidate, delivery | {"expected_base": new_base})
        result = cli("deliver", "change")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertTrue(receipt["verified"])
        self.assertEqual(receipt["identity"], candidate)

    def test_stale_recovery_preserves_delivery_already_in_integration_history(self):
        receipt = stage_delivery(self.record)
        self.assertEqual(receipt["status"], "delivered")
        self.git(self.target, "commit", "--allow-empty", "-m", "Advance integration")
        with self.assertRaisesRegex(ValueError, "candidate is in the integration history"):
            verify_stale_git_base(self.record, identify(self.target),
                                  f"delivery effect uncertain: {STALE_GIT_BASE}")

    def test_stale_recovery_refuses_an_authorization_failure(self):
        self.git(self.target, "commit", "--allow-empty", "-m", "Advance integration")
        with self.assertRaisesRegex(ValueError, "Only a blocked Git base change"):
            verify_stale_git_base(self.record, identify(self.target),
                                  "delivery effect uncertain: protected target requires operator merge")

    def test_already_integrated(self):
        self.assertEqual(reconcile_delivery(self.record)["status"], "pending")
        receipt = stage_delivery(self.record)
        self.assertEqual(receipt["status"], "delivered")
        self.assertEqual(receipt["tree"], self.git(self.target, "rev-parse", "HEAD^{tree}"))
        head = self.git(self.target, "rev-parse", "HEAD")
        self.assertNotEqual(head, self.record["identity"])
        self.assertEqual(reconcile_delivery(self.record), receipt)
        self.assertEqual(stage_delivery(self.record), receipt)
        self.assertTrue(verify_delivery(self.record))
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), head)

    def test_dirty_candidate_refused(self):
        (self.source / "report").write_text("Not reviewed")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")

    def test_protected_target_requires_external_authority(self):
        self.git(self.target, "branch", "-m", "main")
        self.record["target_branch"] = "main"
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), self.record["expected_base"])

    def test_receipt_must_match_actual_merge_and_tree(self):
        receipt = stage_delivery(self.record)
        self.assertTrue(verify_delivery(self.record | receipt))
        self.assertFalse(verify_delivery(self.record | receipt | {"promoted_identity": "wrong"}))
        self.assertFalse(verify_delivery(self.record | receipt | {"tree": "wrong"}))

    def test_historical_receipt_survives_later_delivery_and_worktree_removal(self):
        receipt = stage_delivery(self.record)
        second_source = Path(self.tmp.name) / "second-candidate"
        self.git(self.target, "worktree", "add", "-b", "second-task", str(second_source))
        (second_source / "other-report").write_text("Next")
        self.git(second_source, "add", "other-report")
        self.git(second_source, "commit", "-m", "Second task")
        second_record = self.record | {
            "source": str(second_source), "identity": identify(second_source),
            "expected_base": receipt["promoted_identity"], "branch": "second-task",
        }
        self.assertEqual(stage_delivery(second_record)["status"], "delivered")
        self.git(self.target, "worktree", "remove", str(self.source))
        self.assertTrue(verify_delivery(self.record | receipt))
        self.assertFalse(verify_staged_delivery(self.record | receipt))
        self.assertEqual(reconcile_delivery(self.record)["status"], "blocked")

    def test_historical_receipt_requires_target_history(self):
        receipt = stage_delivery(self.record)
        self.git(self.target, "switch", "-c", "other-branch")
        self.assertTrue(verify_delivery(self.record | receipt))
        self.git(self.target, "branch", "-f", "pilot-integration", self.record["expected_base"])
        self.assertFalse(verify_delivery(self.record | receipt))

    def merge_on_integration_branch(self):
        """Two tasks merged on one branch, then into the target as one merge."""
        second = Path(self.tmp.name) / "second-candidate"
        self.git(self.target, "worktree", "add", "-b", "second-task", str(second),
                 self.record["expected_base"])
        (second / "other-report").write_text("Next")
        self.git(second, "add", "other-report")
        self.git(second, "commit", "-m", "Second task")
        self.git(self.target, "switch", "-c", "batch")
        self.git(self.target, "merge", "--no-ff", "-m", "Batch one", "pilot-task")
        self.git(self.target, "merge", "--no-ff", "-m", "Batch two", "second-task")
        self.git(self.target, "switch", "pilot-integration")
        self.git(self.target, "merge", "--no-ff", "-m", "Integrate batch", "batch")
        return self.git(self.target, "rev-parse", "HEAD")

    def test_integration_merge_delivers_a_task_merged_with_others(self):
        merge = self.merge_on_integration_branch()
        record = self.record | {"integration_merge": merge}
        receipt = reconcile_delivery(record)
        self.assertEqual(receipt["status"], "delivered")
        self.assertEqual(receipt["promoted_identity"], merge)
        self.assertEqual(receipt["tree"], self.git(self.target, "rev-parse", merge + "^{tree}"))
        self.assertTrue(verify_staged_delivery(record | receipt))
        self.git(self.target, "worktree", "remove", str(self.source))
        self.assertTrue(verify_delivery(record | receipt))

    def dirty_other_sessions_files(self):
        (self.target / "tracked-elsewhere").write_text("another session")
        (self.target / "report").write_text("another session's edit")

    def test_a_merge_already_in_history_verifies_in_a_checkout_with_other_work(self):
        stage_delivery(self.record)
        self.dirty_other_sessions_files()
        receipt = reconcile_delivery(self.record)
        self.assertEqual(receipt["status"], "delivered")
        self.assertTrue(verify_staged_delivery(self.record | receipt))

    def test_an_integration_merge_verifies_in_a_checkout_with_other_work(self):
        merge = self.merge_on_integration_branch()
        self.dirty_other_sessions_files()
        self.assertEqual(reconcile_delivery(self.record | {"integration_merge": merge})["status"], "delivered")

    def use_linked_integration_checkout(self, main_tip):
        self.git(self.target, "switch", "-c", "main", main_tip)
        integration = Path(self.tmp.name) / "linked-integration"
        self.git(self.target, "worktree", "add", str(integration), "pilot-integration")
        return integration

    def test_explicit_integration_merge_uses_the_linked_target_ref(self):
        base = self.record["expected_base"]
        merge = self.merge_on_integration_branch()
        integration = self.use_linked_integration_checkout(base)
        self.git(integration, "commit", "--allow-empty", "-m", "Later integration work")
        integration_tip = identify(integration)
        self.dirty_other_sessions_files()
        record = self.record | {"integration_merge": merge}

        receipt = stage_delivery(record)
        self.assertEqual(receipt["status"], "delivered", receipt)
        self.assertEqual(receipt["promoted_identity"], merge)
        self.assertEqual(receipt["tree"], self.git(integration, "rev-parse", merge + "^{tree}"))
        self.assertTrue(verify_staged_delivery(record | receipt))
        self.assertTrue(verify_delivery(record | receipt))
        self.assertEqual(self.git(self.target, "branch", "--show-current"), "main")
        self.assertEqual(identify(self.target), base)
        self.assertEqual(identify(integration), integration_tip)
        self.assertEqual((self.target / "report").read_text(), "another session's edit")
        self.assertFalse((self.target / ".git" / "factory-promotion.lock").exists())

    def test_ordinary_git_paths_still_require_the_target_checkout(self):
        base = self.record["expected_base"]
        self.use_linked_integration_checkout(base)
        receipt = stage_delivery(self.record)
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["reason"], "checkout is not on the approved branch")
        self.assertEqual(identify(self.target), base)
        with self.assertRaisesRegex(ValueError, "checkout is not on the approved branch"):
            verify_stale_git_base(self.record, base, f"delivery effect uncertain: {STALE_GIT_BASE}")

    def test_explicit_integration_merge_requires_history_on_the_approved_ref(self):
        merge = self.merge_on_integration_branch()
        integration = self.use_linked_integration_checkout(merge)
        self.git(integration, "reset", "--hard", self.record["expected_base"])
        receipt = reconcile_delivery(self.record | {"integration_merge": merge})
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["reason"], STALE_GIT_BASE)

    def test_explicit_integration_merge_requires_a_literal_local_branch_name(self):
        merge = self.merge_on_integration_branch()
        self.use_linked_integration_checkout(merge)
        self.git(self.target, "tag", "refs/heads/tag-only", merge)
        record = self.record | {"integration_merge": merge}
        receipt = {"promoted_identity": merge, "tree": self.git(self.target, "rev-parse", "HEAD^{tree}")}
        for branch in ("pilot-integration^{commit}", "@{-1}", "tag-only", ""):
            with self.subTest(branch=branch):
                invalid = record | {"target_branch": branch}
                self.assertEqual(reconcile_delivery(invalid)["status"], "blocked")
                self.assertFalse(verify_delivery(invalid | receipt))

    def test_exact_landing_survives_source_advancing_to_next_job(self):
        merge = stage_delivery(self.record)["promoted_identity"]
        record = self.record | {"integration_merge": merge}
        self.git(self.source, "commit", "--allow-empty", "-m", "Next job")
        self.assertEqual(reconcile_delivery(self.record)["status"], "blocked")
        receipt = reconcile_delivery(record)
        self.assertEqual(receipt["status"], "delivered")
        self.assertTrue(verify_delivery(record | receipt))
        self.git(self.source, "reset", "--hard", self.record["expected_base"])
        self.assertEqual(reconcile_delivery(record)["status"], "blocked")

    def test_explicit_integration_merge_still_checks_the_source_branch_and_commit(self):
        merge = self.merge_on_integration_branch()
        self.use_linked_integration_checkout(self.record["expected_base"])
        record = self.record | {"integration_merge": merge}
        self.git(self.source, "commit", "--allow-empty", "-m", "Changed after review")
        receipt = reconcile_delivery(record)
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["reason"], "candidate commit changed since review")
        self.git(self.source, "branch", "-m", "other-task")
        receipt = reconcile_delivery(record)
        self.assertEqual(receipt["status"], "blocked")
        self.assertEqual(receipt["reason"], "checkout is not on the approved branch")

    def test_a_pending_delivery_still_needs_clean_checkouts_and_writes_no_merge(self):
        self.dirty_other_sessions_files()
        head = self.git(self.target, "rev-parse", "HEAD")
        self.assertEqual(reconcile_delivery(self.record)["status"], "blocked")
        self.assertEqual(stage_delivery(self.record)["status"], "blocked")
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), head)

    def test_a_merge_with_a_later_first_parent_is_reconciled_by_integration_merge(self):
        # Main moved on before the branch was merged: the merge's first parent is not the approved base.
        self.git(self.target, "commit", "--allow-empty", "-m", "Main moved")
        self.git(self.target, "merge", "--no-ff", "-m", "Merge task", "pilot-task")
        merge = self.git(self.target, "rev-parse", "HEAD")
        self.assertEqual(reconcile_delivery(self.record)["status"], "blocked")
        receipt = reconcile_delivery(self.record | {"integration_merge": merge})
        self.assertEqual(receipt["status"], "delivered")
        self.assertEqual(receipt["promoted_identity"], merge)

    def test_integration_merge_must_be_a_full_merge_commit_that_brought_the_candidate(self):
        merge = self.merge_on_integration_branch()
        for wrong in (merge[:10], self.record["expected_base"],
                      self.git(self.target, "rev-parse", "batch~1")):
            record = self.record | {"integration_merge": wrong}
            self.assertEqual(reconcile_delivery(record)["status"], "blocked", wrong)

    def commit_on_branch(self, branch, name):
        """A commit on a new branch from the original base, in its own worktree."""
        path = Path(self.tmp.name) / name
        self.git(self.target, "worktree", "add", "-b", branch, str(path), self.record["expected_base"])
        (path / name).write_text(name)
        self.git(path, "add", name)
        self.git(path, "commit", "-m", name)
        return path

    def blocked_by(self, **changes):
        return reconcile_delivery(self.record | changes)["status"] == "blocked"

    def test_integration_merge_refused_when_the_candidate_was_already_in_its_first_parent(self):
        self.git(self.target, "merge", "--no-ff", "-m", "Candidate first", "pilot-task")
        self.commit_on_branch("third-task", "third")
        self.git(self.target, "merge", "--no-ff", "-m", "Third", "third-task")
        later = self.git(self.target, "rev-parse", "HEAD")
        # The candidate is reachable from this merge, but it did not bring it in.
        self.assertTrue(self.blocked_by(integration_merge=later))

    def test_integration_merge_refused_when_it_brought_only_another_task(self):
        self.commit_on_branch("third-task", "third")
        self.git(self.target, "merge", "--no-ff", "-m", "Third", "third-task")
        other = self.git(self.target, "rev-parse", "HEAD")
        self.assertTrue(self.blocked_by(integration_merge=other))

    def test_integration_merge_refused_when_its_first_parent_lacks_the_approved_base(self):
        (self.source / "second").write_text("Second commit")
        self.git(self.source, "add", "second")
        self.git(self.source, "commit", "-m", "Candidate two")
        merge = self.merge_on_integration_branch()
        # The base is the candidate's own first commit: it descends from it, the target's line does not.
        first = self.git(self.source, "rev-parse", "HEAD~1")
        record = self.record | {"identity": identify(self.source), "expected_base": first}
        self.assertEqual(reconcile_delivery(record | {"integration_merge": merge})["status"], "blocked")
        base = self.record["expected_base"]
        self.assertEqual(
            reconcile_delivery(record | {"expected_base": base, "integration_merge": merge})["status"],
            "delivered")

    def test_integration_merge_must_be_a_full_hash_of_a_merge_commit(self):
        merge = self.merge_on_integration_branch()
        (self.target / "later").write_text("Later")
        self.git(self.target, "add", "later")
        self.git(self.target, "commit", "-m", "Later")
        plain = self.git(self.target, "rev-parse", "HEAD")
        for wrong in (merge[:10], self.record["expected_base"], plain, "batch", ""):
            self.assertTrue(self.blocked_by(integration_merge=wrong), wrong)

    def test_integration_receipt_must_match_the_merge_and_its_tree(self):
        merge = self.merge_on_integration_branch()
        record = self.record | {"integration_merge": merge}
        receipt = reconcile_delivery(record)
        self.assertTrue(verify_delivery(record | receipt))
        other_tree = self.git(self.target, "rev-parse", "pilot-task^{tree}")
        self.assertFalse(verify_delivery(record | receipt | {"tree": other_tree}))
        self.assertFalse(verify_delivery(record | receipt | {"promoted_identity": record["identity"]}))

    def test_integration_receipt_requires_target_history(self):
        merge = self.merge_on_integration_branch()
        record = self.record | {"integration_merge": merge}
        receipt = reconcile_delivery(record)
        self.git(self.target, "switch", "-c", "other-branch")
        self.assertTrue(verify_delivery(record | receipt))
        self.git(self.target, "branch", "-f", "pilot-integration", self.record["expected_base"])
        self.assertFalse(verify_delivery(record | receipt))

    def test_authoritative_guard_allows_protected_merge(self):
        # Exercise the boundary decision only, never simulate authority for a real protected write.
        from dark_factory.promotion import _merge_authority
        self.git(self.target, "branch", "-m", "main")
        identity = self.record["identity"]
        home = Path(self.tmp.name) / "home"
        guard = home / "Projects/agentic/agentic-tooling/git/vcs-write-guard/guard.py"
        guard.parent.mkdir(parents=True)
        guard.write_text("def decide(command, repo): return None")
        calls = []

        def approved(command, repo):
            calls.append((command, repo))
            return None  # Guard's documented verdict for ordinary permitted operations.

        with patch("pathlib.Path.home", return_value=home), patch(
                "runpy.run_path", return_value={"decide": approved}):
            _merge_authority(self.target, identity, "main")
        import shlex
        self.assertEqual(shlex.split(calls[0][0]), [
            "git", "-C", str(self.target), "merge", "--no-ff", "--no-edit",
            "--no-overwrite-ignore", identity])
        self.assertEqual(calls[0][1], str(self.target))
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), self.record["expected_base"])

    def test_protected_branch_without_guard_refused(self):
        from dark_factory.promotion import _merge_authority
        self.git(self.target, "branch", "-m", "main")
        with patch("pathlib.Path.home", return_value=Path(self.tmp.name)):
            with self.assertRaises(ValueError):
                _merge_authority(self.target, self.record["identity"], "main")
