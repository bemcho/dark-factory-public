"""Offline command tests using temporary Git worktrees and local pwq receipts."""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))
import df_flow as flow
import df_stage


class RetryVerifyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.integration = self.root / "integration"
        self.queue = self.root / "roadside-queue"
        self.registry = flow.RunRegistry(self.root / "state" / "dark-factory")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON", "ROADSIDE_QUEUE_"))}
        self.env.update(HOME=str(self.root), PATH=os.defpath,
                        XDG_STATE_HOME=str(self.registry.root.parent), ROADSIDE_QUEUE_HOME=str(self.queue),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "commit", "--allow-empty", "-m", "base")
        self.git(self.repo, "worktree", "add", "-b", "integration", str(self.integration))
        self.revision = self.git(self.integration, "rev-parse", "HEAD")

        self.job = dict(name="feature", cwd=str(self.root / "feature"), target="integration",
                        destination=str(self.repo), brief=str(self.root / "brief.md"),
                        outcome="Implement fixture", approved=True, independent=True)
        self.manifest_path = self.root / "flow.json"
        self.manifest = dict(group="fixture", cap=1, integration=str(self.integration),
                             phases=["build", "gate", "verify"], jobs=[self.job])
        self.write(self.manifest_path, self.manifest)
        self.state_path = self.registry.root / "flows" / "fixture" / "state.json"
        self.ident = "a" * 32
        self.receipt_path = self.queue / self.ident / "job.json"
        self.receipt = dict(id=self.ident, state="failed", kind="gate", revision=self.revision,
                            checkout=str(self.integration), error="temporary resource error")
        self.write(self.receipt_path, self.receipt)

        job = flow.read_manifest(self.manifest_path)["jobs"][0]
        self.record = flow.new_job() | dict(
            phase="verifying", attempt=1, revision=self.revision, spec=flow.identity(job), phase_index=1,
            integration=str(self.integration), queue_cwd=str(self.integration), job_id=self.ident)
        self.state = dict(group="fixture", integration=str(self.integration), target="integration",
                          jobs={"feature": self.record}, stage_owner="feature",
                          stage_phases=list(self.manifest["phases"]), leases={})
        scheduler = flow.Flow(self.state_path, self.state, self.registry, self.root)
        with patch.object(df_stage, "_queue", return_value=self.receipt):
            scheduler.advance(self.manifest, job)
        self.record = self.state["jobs"]["feature"]
        self.assertEqual(self.record["phase"], "blocked")

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              text=True, capture_output=True).stdout.strip()

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def cli(self, *, name="feature", ident=None, reason="Resource issue resolved"):
        return subprocess.run([str(KIT / "df-retry-verify"), str(self.manifest_path),
                               "--job", name, "--receipt", self.ident if ident is None else ident, "--reason", reason],
                              cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)

    def assert_rejected(self, message, **options):
        before = self.state_path.read_bytes()
        result = self.cli(**options)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_retry_respects_only_the_recorded_cosmetic_hold(self):
        hold = dict(by="agent1", since="2026-01-01T00:00:00Z", reason="Caption spacing",
                    until="impact threshold", defer_text=dict(issue="M023", proof="Walk 42 passed"))
        self.job["blocked"] = hold
        self.write(self.manifest_path, self.manifest)
        job = flow.read_manifest(self.manifest_path)["jobs"][0]
        self.assert_rejected("manifest blocker")
        self.state["deferred_text"] = {flow.text_key(job): dict(hold=hold, priority="low")}
        self.write(self.state_path, self.state)
        self.job["blocked"] = hold | {"reason": "Recheck caption"}
        self.write(self.manifest_path, self.manifest)
        self.assert_rejected("manifest blocker")
        self.job["blocked"] = hold
        self.write(self.manifest_path, self.manifest)
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("Rearmed gate", result.stdout)

    def test_rearms_only_failed_phase_and_controller_polls_replacement(self):
        receipt_before = self.receipt_path.read_bytes()
        manifest_before = self.manifest_path.read_bytes()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("Rearmed gate", result.stdout)
        state = flow.load_state(self.state_path, "fixture")
        record = state["jobs"]["feature"]
        retry = record["verify_retries"][0]
        self.assertEqual(retry, dict(receipt=self.receipt, phase_index=1, time=record["updated"],
                                     reason="Resource issue resolved", blocked_reason=self.record["reason"]))
        expected = deepcopy(self.state)
        expected["jobs"]["feature"].update(phase="verify", reason="", job_id="",
                                           verify_retries=[retry], updated=retry["time"])
        self.assertEqual(state, expected)
        self.assertEqual(self.receipt_path.read_bytes(), receipt_before)
        self.assertEqual(self.manifest_path.read_bytes(), manifest_before)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(self.git(self.integration, "status", "--porcelain"), "")
        self.assert_rejected("blocked integration stage owner")

        scheduler = flow.Flow(self.state_path, state, self.registry, self.root)
        job = flow.read_manifest(self.manifest_path)["jobs"][0]
        next_id = "b" * 32
        replacement = dict(id=next_id, revision=self.revision)
        with patch.object(df_stage, "_queue", side_effect=[replacement, replacement | {"state": "passed"}]) as queue:
            scheduler.advance(self.manifest, job)
            self.assertEqual(queue.call_args.args[2:], ("gate", "--single", df_stage.SINGLE_REASON))
            submitted = state["jobs"]["feature"]
            self.assertEqual((submitted["phase"], submitted["phase_index"], submitted["job_id"]),
                             ("verifying", 1, next_id))
            scheduler.advance(self.manifest, job)
            self.assertEqual(queue.call_args.args[2:], ("status", next_id))
        advanced = state["jobs"]["feature"]
        self.assertEqual((advanced["phase"], advanced["phase_index"]), ("verify", 2))
        self.assertEqual(advanced["verify_retries"], [retry])

    def test_appends_history_for_a_new_failure_in_another_lane(self):
        self.assertEqual(self.cli().returncode, 0)
        state = flow.load_state(self.state_path, "fixture")
        record = state["jobs"]["feature"]
        first = record["verify_retries"][0]
        next_id = "b" * 32
        lane = self.queue.with_name("roadside-queue-b")
        receipt = self.receipt | dict(id=next_id, error="second failure")
        self.write(lane / next_id / "job.json", receipt)
        (lane / "lane.lock").touch()
        record.update(phase="blocked", job_id=next_id, reason="pwq failed: second failure")
        self.write(self.state_path, state)
        self.assert_rejected("receipt ID does not match")
        result = self.cli(ident=next_id, reason="Second failure investigated")
        self.assertEqual(result.returncode, 0, result)
        first_retry, second_retry = flow.load_state(self.state_path, "fixture")["jobs"]["feature"]["verify_retries"]
        self.assertEqual(first_retry, first)
        self.assertEqual(second_retry["receipt"], receipt)
        self.assertEqual(second_retry["reason"], "Second failure investigated")

    def test_refuses_wrong_job_receipt_or_blank_reason(self):
        self.assert_rejected("blocked integration stage owner", name="other")
        self.assert_rejected("receipt ID does not match", ident="b" * 32)
        self.assert_rejected("invalid pwq receipt ID", ident="../receipt")
        self.assert_rejected("retry reason must be nonempty", reason=" ")

    def test_refuses_changed_spec_approval_and_phases(self):
        cases = [
            ({"jobs": [self.job | {"outcome": "Different scope"}]}, "saved execution spec"),
            ({"jobs": [self.job | {"approved": False}]}, "requires approval"),
            ({"jobs": [self.job | {"independent": False}]}, "requires approval"),
            ({"jobs": [self.job | {"blocked": True}]}, "requires approval"),
            ({"jobs": []}, "saved execution spec"),
            ({"phases": ["gate", "build", "verify"]}, "saved phase list"),
            ({"phases": []}, "nonempty list"),
        ]
        for changes, message in cases:
            with self.subTest(changes=changes):
                self.write(self.manifest_path, self.manifest | changes)
                self.assert_rejected(message)

    def test_accepts_an_alias_of_the_canonical_queue_helper(self):
        alias = self.root / "queue-helper"
        alias.symlink_to(df_stage.PWQ)
        self.write(self.manifest_path, self.manifest | {"pwq": str(alias)})
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)

        state = flow.load_state(self.state_path, "fixture")
        scheduler = flow.Flow(self.state_path, state, self.registry, self.root)
        manifest = flow.read_manifest(self.manifest_path)
        with patch.object(df_stage, "_queue", return_value={"id": "b" * 32, "revision": self.revision}) as queue:
            scheduler.advance(manifest, manifest["jobs"][0])
        self.assertEqual(queue.call_args.args[0]["pwq"], str(df_stage.PWQ.resolve()))

    def test_refuses_overrides_that_cannot_be_verified_as_canonical(self):
        helper = self.root / "custom-pwq"
        helper.touch(mode=0o755)
        for override in (str(helper), str(self.root / "missing-pwq"), "pwq", None):
            with self.subTest(override=override):
                self.write(self.manifest_path, self.manifest | {"pwq": override})
                self.assert_rejected("requires the canonical pwq helper")

    def test_controller_rejects_queue_override_added_after_retry(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        helper = self.root / "custom-pwq"
        helper.touch(mode=0o755)
        self.write(self.manifest_path, self.manifest | {"pwq": str(helper)})
        manifest = flow.read_manifest(self.manifest_path)
        for phase in ("verify", "verifying"):
            with self.subTest(phase=phase):
                state = flow.load_state(self.state_path, "fixture")
                state["jobs"]["feature"].update(phase=phase, job_id="b" * 32 if phase == "verifying" else "")
                before = deepcopy(state)
                with self.assertRaisesRegex(ValueError, "requires the canonical pwq helper"):
                    flow.validate_reload(manifest, "integration", state)
                self.assertEqual(state, before)

    def test_refuses_invalid_phase_index_and_missing_pins(self):
        cases = [
            ({"phase_index": True}, "phase index"),
            ({"phase_index": -1}, "phase index"),
            ({"phase_index": 3}, "phase index"),
            ({"phase_index": None}, "phase index"),
            ({"phase_index": 0}, "does not match the failed integration phase"),
            ({"spec": None}, "saved execution spec"),
            ({"queue_cwd": str(self.repo)}, "saved flow and queue paths"),
        ]
        for changes, message in cases:
            with self.subTest(changes=changes):
                state = self.state | {"jobs": {"feature": self.record | changes}}
                self.write(self.state_path, state)
                self.assert_rejected(message)

    def test_refuses_unsatisfied_dependency(self):
        dependency = self.job | {"name": "dependency", "cwd": str(self.root / "dependency")}
        dependent = self.job | {"depends_on": ["dependency"]}
        self.write(self.manifest_path, self.manifest | {"jobs": [dependency, dependent]})
        job = flow.read_manifest(self.manifest_path)["jobs"][1]
        self.record["spec"] = flow.identity(job)
        self.state["jobs"]["dependency"] = flow.new_job()
        self.write(self.state_path, self.state)
        self.assert_rejected("dependencies must already be verified")

    def test_refuses_missing_or_invalid_flow_state(self):
        self.write(self.state_path, self.state | {"group": "other"})
        self.assert_rejected("invalid group or jobs")
        self.state_path.unlink()
        result = self.cli()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("existing flow state is required", result.stderr)
        self.assertFalse(self.state_path.exists())

    def test_refuses_missing_or_mismatched_failure_evidence(self):
        for changes in ({"id": "b" * 32}, {"state": "passed"}, {"state": "running"},
                        {"state": "interrupted"}, {"kind": "build"}, {"revision": "b" * 40},
                        {"checkout": str(self.repo)}):
            with self.subTest(changes=changes):
                self.write(self.receipt_path, self.receipt | changes)
                self.assert_rejected("pwq receipt does not match")
        self.write(self.receipt_path, self.receipt | {"error": "different error"})
        self.assert_rejected("flow block reason does not match")
        self.receipt_path.unlink()
        self.assert_rejected("expected one local pwq receipt")

    def test_refuses_ambiguous_receipt_across_lanes(self):
        lane = self.queue.with_name("roadside-queue-b")
        self.write(lane / self.ident / "job.json", self.receipt)
        (lane / "submit.lock").touch()
        self.assert_rejected("expected one local pwq receipt")

    def test_refuses_in_flight_or_uncertain_operations(self):
        for entry in ({"phase": "ready", "in_flight": "ready"}, {"phase": "checking"},
                      {"phase": "blocked", "uncertain_dispatch": True},
                      {"phase": "blocked", "reason": "interrupted during verify; reconcile existing effects"}):
            with self.subTest(entry=entry):
                state = self.state | {"jobs": self.state["jobs"] | {"other": flow.new_job() | entry}}
                self.write(self.state_path, state)
                self.assert_rejected("in-flight or uncertain")
        self.write(self.state_path, self.state | {"refill": {"status": "uncertain"}})
        self.assert_rejected("uncertain refill")

    def test_refuses_batch_configuration_and_recorded_batch(self):
        self.write(self.manifest_path, self.manifest | {"integration_batch_size": 2})
        self.assert_rejected("outside a batch")
        self.write(self.manifest_path, self.manifest)
        self.write(self.state_path, self.state | {"stage_batch": {"members": ["feature", "other"]}})
        self.assert_rejected("invalid integration batch")

    def test_refuses_running_controller(self):
        with flow.controller_lock(self.registry, "fixture"):
            self.assert_rejected("another controller is running")

    @contextmanager
    def stage_lock(self):
        fd = os.open(self.git(self.integration, "rev-parse", "--absolute-git-dir"), os.O_RDONLY)
        try:
            yield fd
        finally:
            os.close(fd)

    def test_refuses_busy_staging_lock_before_checking_the_checkout(self):
        (self.integration / "untracked").touch()
        with self.stage_lock() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assert_rejected("integration staging lock is busy")

    def test_holds_staging_lock_through_state_write(self):
        rearm = runpy.run_path(str(KIT / "df-retry-verify"))["rearm"]
        save_state = flow.save_state

        def save_while_locked(path, state):
            with self.stage_lock() as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            save_state(path, state)

        with patch.dict(os.environ, self.env, clear=True), patch.object(flow, "save_state", side_effect=save_while_locked):
            self.assertEqual(rearm(self.manifest_path, "feature", self.ident, "Resource issue resolved"), "gate")

    def test_refuses_dirty_moved_or_busy_integration_checkout(self):
        stray = self.integration / "untracked"
        stray.touch()
        self.assert_rejected("checkout is not clean")
        stray.unlink()
        marker = Path(self.git(self.integration, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
        marker.write_text(self.revision + "\n", encoding="ascii")
        self.assert_rejected("unfinished Git operation")
        marker.unlink()
        self.git(self.integration, "switch", "-c", "different")
        self.assert_rejected("cannot change a flow's integration checkout or branch")
        self.git(self.integration, "switch", "integration")
        self.git(self.integration, "commit", "--allow-empty", "-m", "advanced")
        self.assert_rejected("moved from the failed revision")


if __name__ == "__main__":
    unittest.main()
