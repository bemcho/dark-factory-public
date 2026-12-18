"""Offline stage repair tests with disposable Git worktrees and queue receipts."""
from copy import deepcopy
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))
import df_drain
import df_flow as flow
import df_stage
from dark_factory.state import RunStore


class StageRepairFixture(unittest.TestCase):
    owner = "b117-labels"
    repair = "b011-vigil-proof"
    ident = "a" * 32
    reason = "The reviewed fix addresses the failed proof"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "project"
        self.integration = self.root / "integration"
        self.source = self.root / self.repair
        self.docs = self.root / "docs"
        self.docs.mkdir()
        self.registry = flow.RunRegistry(self.root / "state" / "dark-factory")
        self.state_path = self.registry.root / "flows" / "fixture" / "state.json"
        self.manifest_path = self.root / "flow.json"
        self.lane = self.root / "roadside-queue"
        self.receipt_path = self.lane / self.ident / "job.json"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON", "ROADSIDE_QUEUE_"))}
        self.env.update(HOME=str(self.root), PATH=os.defpath, XDG_STATE_HOME=str(self.registry.root.parent),
                        ROADSIDE_QUEUE_HOME=str(self.lane), DF_DOCS=str(self.docs), DF_WT=str(self.root),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.git(self.repo, "commit", "--allow-empty", "-m", "base")
        self.base = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "worktree", "add", "-b", "integration", str(self.integration))
        owner_source = self.root / self.owner
        self.git(self.repo, "worktree", "add", "-b", self.owner, str(owner_source))
        self.git(self.repo, "worktree", "add", "-b", self.repair, str(self.source))
        self.owner_revision = self.commit(owner_source, "labels", "owner")
        self.fix = self.commit(self.source, "proof", "fix")

    def configure(self, names, size, *, automatic_receipt=None):
        jobs = [dict(name=name, cwd=str(self.root / name), target="integration", destination=str(self.repo),
                     brief=str(self.root / f"{name}.md"), outcome=name, approved=True, independent=True)
                for name in names]
        options = {}
        if automatic_receipt is not None:
            next(job for job in jobs if job["name"] == self.repair)["repair_for"] = self.owner
            options["auto_stage_repairs"] = {self.repair: automatic_receipt}
        self.write(self.manifest_path, dict(group="fixture", cap=1, integration=str(self.integration),
                                           integration_batch_size=size, jobs=jobs, refill_at=None, **options))
        self.manifest = flow.read_manifest(self.manifest_path)
        self.phases = self.manifest["phases"]

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              text=True, capture_output=True).stdout.strip()

    def commit(self, cwd, path, text):
        (cwd / path).write_text(text)
        self.git(cwd, "add", path)
        self.git(cwd, "commit", "-m", text)
        return self.git(cwd, "rev-parse", "HEAD")

    def git_merge(self, revision):
        self.git(self.integration, "merge", "--no-ff", "--no-edit", revision)
        return self.git(self.integration, "rev-parse", "HEAD")

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def cli(self, *, owner=None, repair=None, ident=None, reason=None, follow_up=False, resume=False):
        return subprocess.run(
            [str(KIT / "df-stage-repair"), str(self.manifest_path),
             "--job", self.owner if owner is None else owner,
             "--repair", self.repair if repair is None else repair,
             "--receipt", self.ident if ident is None else ident,
             "--reason", self.reason if reason is None else reason,
             *(["--resume"] if resume else []),
             *(["--follow-up"] if follow_up else [])],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)

    def write_heartbeat(self, *, timestamp=None):
        beat = dict(group="fixture", timestamp=int(time.time()) if timestamp is None else timestamp,
                    manifest_job_ids=sorted(job["name"] for job in self.manifest["jobs"]))
        self.write(self.state_path.with_name("heartbeat.json"), beat)
        return beat

    def stage_status(self):
        return subprocess.run([str(KIT / "df-flow"), str(self.manifest_path), "--failed-stage-status"],
                              cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)

    def report(self):
        result = self.stage_status()
        self.assertEqual(result.returncode, 0, result)
        return json.loads(result.stdout)

    def assert_rejected(self, message, **options):
        before = self.state_path.read_bytes()
        result = self.cli(**options)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def prepare(self, **options):
        result = self.cli(**options)
        self.assertEqual(result.returncode, 0, result)
        return flow.load_state(self.state_path, "fixture")

    def tick(self):
        state = flow.load_state(self.state_path, "fixture")
        flow.validate_reload(self.manifest, "integration", state)
        with patch.dict(os.environ, self.env, clear=True):
            flow.Flow(self.state_path, state, self.registry, self.docs,
                      manifest_path=self.manifest_path).tick(self.manifest, "integration")
        return state

    def held_stage(self):
        manifest = flow.read_json(self.manifest_path)
        job = manifest["jobs"][1]
        job.update(blocked=True, paths=["proof"], write_scope=["proof"])
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)
        job = self.manifest["jobs"][1]
        self.state["leases"][self.repair] = flow.worker_lease(job, str(self.repo / ".git")) | {
            "path_base": str(self.root)}
        self.candidate.update(spec=flow.identity(job), run_name=self.repair, queue_cwd=str(self.source))
        beat = self.write_heartbeat()
        waits = {self.repair: dict(phase="stage", reason="manifest blocker present", since=beat["timestamp"])}
        self.state["scheduler"] = {"waiting_jobs": waits}
        self.write(self.state_path, self.state)
        self.write(self.state_path.with_name("heartbeat.json"), beat | {"waiting_jobs": waits})

        run = self.docs / f"2000-01-01-{self.repair}-factory" / "run"
        store = RunStore(run)
        delivery = dict(adapter="git", source=str(self.source), destination=str(self.integration),
                        expected_base=self.base, branch=self.repair, target_branch="integration")
        store.append(dict(type="init", project=dict(
            id=f"fixture-{self.repair}", name=self.repair, outcome=self.repair, revision="1", inputs={}, scope="local",
            approval_policy="explicit", budget={}, project_group=dict(id="fixture", name="fixture"),
            tasks=[dict(id=self.repair, depends_on=[], checks=["review"], workspace=str(self.source),
                        artifacts=["."], delivery=delivery)])))
        attempt = dict(task_id=self.repair, attempt_id=f"{self.repair}-attempt-1")
        store.append(attempt | dict(type="claim", worker="fixture"))
        launch = dict(id="completed-worker", role="worker", cwd=str(self.source))
        store.append(attempt | dict(type="progress", message="started", launch=launch | dict(phase="start")))
        store.append(attempt | dict(type="progress", message="exited", launch=launch | dict(
            phase="end", outcome="exited", exit_code=0, seconds=1)))

        ident = self.candidate["job_id"]
        check_path = self.lane / ident / "job.json"
        receipt = dict(id=ident, resource_group="fixture", kind="check", state="passed", revision=self.fix,
                       checkout=str(self.source), checkout_branch=self.repair, exit_code=0,
                       task_link=attempt | {"run_dir": str(run)})
        self.write(check_path, receipt)
        return store, check_path, receipt

    def test_batch_recovers_lost_submission_response_with_saved_key(self):
        self.configure([self.owner], 2)
        head = self.git_merge(self.owner_revision)
        job = self.manifest["jobs"][0]
        lead = flow.new_job() | dict(attempt=1, phase="verify", revision=head,
                                     phase_index=0, spec=flow.identity(job))
        batch = dict(members=[self.owner], base=self.base, head=head, merged=1, checks=[])
        self.write(self.state_path, dict(group="fixture", jobs={self.owner: lead}, stage_owner=self.owner,
                                         stage_phases=self.phases, stage_batch=batch, target="integration",
                                         integration=str(self.integration)))
        requests = []

        def queue(manifest, cwd, *args):
            requests.append(args)
            actual = flow.load_state(self.state_path, "fixture")
            check = actual["stage_batch"]["checks"][0]
            key = check["submission_key"]
            self.assertEqual(actual["jobs"][self.owner]["in_flight"], "verify")
            self.assertEqual(args[-2:], ("--submission-key", key))
            if len(requests) == 1:
                raise RuntimeError("lost pwq response")
            return dict(id=key, revision=head, state="passed", submission_key=key)

        with patch.object(df_stage, "_queue", side_effect=queue):
            pending = self.tick()
            self.assertIn("reconciling verification submission", pending["jobs"][self.owner]["reason"])
            recovered = self.tick()
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        lead = recovered["jobs"][self.owner]
        self.assertEqual(lead["phase"], "verifying")
        self.assertNotIn("in_flight", lead)
        self.assertEqual(recovered["stage_batch"]["checks"][0]["submission"],
                         dict(id=lead["job_id"], revision=head, state="queued"))

    def failed_receipt(self, ident, head, *, phase="verify", error="proof failed"):
        return dict(id=ident, state="failed", kind=phase, revision=head,
                    checkout=str(self.integration), error=error)

    def run_checks(self, head, *, failed_id=None, failed_phase="verify", start=1, error="proof failed",
                   cancelled=False):
        steps = []
        for index, phase in enumerate(self.phases):
            failed = failed_id and phase == failed_phase
            ident = failed_id if failed else f"{start + index:032x}"
            receipt = dict(id=ident, revision=head, state="queued", submission_key=ident)
            submission = (self.integration, phase, "--single", df_stage.SINGLE_REASON, "--submission-key", ident)
            if failed:
                result = self.failed_receipt(ident, head, phase=phase, error=error) | {"submission_key": ident}
                if cancelled:
                    result.update(state="interrupted", error="cancelled", ended=time.time(), resource_group="fixture")
            else:
                result = receipt | {"state": "passed"}
            steps.append((submission, receipt, result))
            if failed:
                break

        with (patch.object(df_stage, "_queue", side_effect=[steps[0][1]]) as queue,
              patch.object(flow, "new_submission_key", side_effect=[item[1]["id"] for item in steps])):
            state = self.tick()
            self.assertEqual([call.args[1:] for call in queue.call_args_list], [steps[0][0]])
            for index, (_, receipt, result) in enumerate(steps):
                ident = receipt["id"]
                self.assertEqual(state["jobs"][self.owner]["job_id"], ident)
                if result["state"] != "passed":
                    self.write(self.lane / ident / "job.json", result)
                queue.reset_mock()
                calls = [(str(self.integration), "status", ident)]
                responses = [result]
                if index + 1 < len(steps):
                    submission, next_receipt, _ = steps[index + 1]
                    calls.append(submission)
                    responses.append(next_receipt)
                queue.side_effect = responses
                state = self.tick()
                self.assertEqual([call.args[1:] for call in queue.call_args_list], calls)
        return state


class StageRepairTests(StageRepairFixture):
    def setUp(self):
        super().setUp()
        self.configure((self.owner, self.repair), size=2)
        self.head = self.git_merge(self.owner_revision)
        record = flow.new_job() | dict(attempt=1, phase="verifying", revision=self.head, job_id=self.ident,
                                       phase_index=len(self.phases) - 1, integration=str(self.integration),
                                       queue_cwd=str(self.integration), spec=flow.identity(self.manifest["jobs"][0]))
        candidate = flow.new_job() | dict(attempt=1, phase="stage", reason="review PASS", revision=self.fix,
                                         job_id="b" * 32, spec=flow.identity(self.manifest["jobs"][1]))
        self.state = dict(group="fixture", integration=str(self.integration), target="integration",
                          jobs={self.owner: record, self.repair: candidate}, stage_owner=self.owner,
                          stage_phases=list(self.phases), leases={self.repair: {"line": "fixture"}})
        self.receipt = self.failed_receipt(self.ident, self.head)
        self.write(self.receipt_path, self.receipt)
        scheduler = flow.Flow(self.state_path, self.state, self.registry, self.docs)
        with patch.object(df_stage, "_queue", return_value=self.receipt):
            scheduler.advance(self.manifest, self.manifest["jobs"][0])
        self.record = self.state["jobs"][self.owner]
        self.candidate = self.state["jobs"][self.repair]
        self.assertEqual(self.record["phase"], "blocked")

    def test_failed_stage_status_preserves_parked_failure_and_state(self):
        self.write_heartbeat()
        paths = (self.manifest_path, self.state_path, self.receipt_path)
        before = {path: path.read_bytes() for path in paths}
        entries = set(self.root.rglob("*"))
        self.assertEqual(self.report(), dict(owner=self.owner, receipt=self.ident, revision=self.head,
                         phase="blocked", failure=self.record["reason"], quiescent=True))
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertEqual(set(self.root.rglob("*")), entries)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)

    def test_failed_stage_status_accepts_a_held_reviewed_lease_and_preserves_every_pin(self):
        store, path, _ = self.held_stage()
        pins = (self.manifest_path, self.state_path, self.state_path.with_name("heartbeat.json"),
                self.receipt_path, path, store.root / "events.json")
        saved = {pin: pin.read_bytes() for pin in pins}
        self.assertEqual(self.report(), dict(owner=self.owner, receipt=self.ident, revision=self.head,
                         phase="blocked", failure=self.record["reason"], quiescent=True))
        self.assertEqual({pin: pin.read_bytes() for pin in pins}, saved)
        self.assertEqual(df_drain.busy_reason(self.state, self.manifest), "integration stage owned")
        self.assert_rejected("no manifest blocker")

    def test_failed_stage_status_rejects_inexact_held_stage_approval_wait_scope_or_check(self):
        store, path, receipt = self.held_stage()
        manifest = flow.read_json(self.manifest_path)
        job = manifest["jobs"][1]
        for change, reason in (
            (dict(approved=False), "approved independent"), (dict(independent=False), "approved independent"),
            (dict(blocked=dict(by="fixture", since="2000-01-01T00:00:00+00:00", reason="held", until="release")),
             "no manifest blocker"),
        ):
            with self.subTest(change=change), patch.dict(job, change):
                self.write(self.manifest_path, manifest)
                report = self.report()
                self.assertFalse(report["quiescent"])
                self.assertIn(reason, report["reason"])
        self.write(self.manifest_path, manifest)
        for record, change, reason in (
            (self.state["scheduler"], dict(waiting_jobs={}), "stage hold wait"),
            (self.state["leases"][self.repair], dict(write_scope=["other"]), "approved job scope"),
            (self.candidate, dict(run_name="other-attempt"), "held stage attempt changed"),
        ):
            with self.subTest(change=change), patch.dict(record, change):
                self.write(self.state_path, self.state)
                report = self.report()
                self.assertFalse(report["quiescent"])
                self.assertIn(reason, report["reason"])
        self.write(self.state_path, self.state)
        journal = store.root / "events.json"
        events = journal.read_bytes()
        journal.unlink()
        self.assertIn("missing held stage journal", self.report()["reason"])
        journal.write_bytes(events)
        for change in (dict(revision=self.base), dict(resource_group="foreign"), dict(state="failed"),
                       dict(kind="verify"), dict(task_link={}), dict(exit_code=1), dict(checkout=str(self.integration))):
            with self.subTest(change=change):
                self.write(path, receipt | change)
                report = self.report()
                self.assertFalse(report["quiescent"])
                self.assertIn("held stage check", report["reason"])

    def test_failed_stage_status_rejects_held_checkout_with_a_writer_or_changed_pin(self):
        store, _, _ = self.held_stage()
        dirty = self.source / "untracked"
        dirty.touch()
        self.assertIn("checkout is not clean", self.report()["reason"])
        dirty.unlink()
        peer = self.state_path.parent.parent / "peer" / "state.json"
        peer_work = dict(phase="worker", in_flight="worker", spec={"cwd": str(self.source)})
        self.write(peer, dict(group="peer", jobs={"active": peer_work}))
        self.assertIn("held stage checkout has active peer flow work", self.report()["reason"])
        peer.unlink()
        other = self.lane / ("c" * 32) / "job.json"
        self.write(other, dict(resource_group="another-flow", state="queued", checkout=str(self.source)))
        self.assertEqual(self.report()["reason"], f"queue job {other.parent.name} pending")
        other.unlink()
        with patch.dict(os.environ, self.env, clear=True), df_stage.staging_lock(self.source):
            self.assertIn("staging lock is busy", self.report()["reason"])
        attempt = dict(task_id=self.repair, attempt_id=f"{self.repair}-attempt-1")
        store.append(attempt | dict(type="progress", message="review started", launch=dict(
            id="active-reviewer", role="reviewer", cwd=str(self.source), phase="start")))
        self.assertIn("unresolved journal launch", self.report()["reason"])
        store.append(attempt | dict(type="progress", message="review exited", launch=dict(
            id="active-reviewer", role="reviewer", phase="end", outcome="exited", exit_code=0, seconds=1)))
        self.commit(self.source, "other", "moved")
        self.assertIn("held stage checkout moved", self.report()["reason"])

    def test_failed_stage_status_excludes_moved_head_and_stale_heartbeat(self):
        self.write_heartbeat(timestamp=0)
        self.assertIn("stale heartbeat", self.report()["reason"])
        self.write_heartbeat()
        self.commit(self.integration, "unrelated", "moved")
        report = self.report()
        self.assertFalse(report["quiescent"])
        self.assertIn("moved from the failed revision", report["reason"])
        self.assertEqual(report["phase"], "blocked")

    def test_failed_stage_status_excludes_queue_work_and_staging_writer(self):
        self.write_heartbeat()
        other = self.lane / ("c" * 32) / "job.json"
        # A writer on this checkout matters even if it belongs to another group.
        self.write(other, dict(resource_group="another-flow", state="running", checkout=str(self.integration)))
        report = self.report()
        self.assertFalse(report["quiescent"])
        self.assertEqual(report["reason"], f"queue job {other.parent.name} pending")
        other.write_text("{", encoding="utf-8")
        self.assertIn(f"unable to confirm queue job {other.parent.name}", self.report()["reason"])
        other.unlink()
        with patch.dict(os.environ, self.env, clear=True), df_stage.staging_lock(self.integration):
            self.assertIn("staging lock is busy", self.report()["reason"])

    def test_failed_stage_status_excludes_new_launch_and_changed_approval(self):
        self.write_heartbeat()
        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(flow, "group_runs", return_value=[{}]),
              patch.object(flow, "journal_occupancy", return_value=([{"task_id": "new-writer"}], []))):
            report = df_drain.failed_stage_status(self.manifest_path)
            self.assertFalse(report["quiescent"])
            self.assertIn("new-writer", report["reason"])
        manifest = flow.read_json(self.manifest_path)
        manifest["jobs"][1]["approved"] = False
        self.write(self.manifest_path, manifest)
        report = self.report()
        self.assertFalse(report["quiescent"])
        self.assertIn(self.repair, report["reason"])
        self.assertEqual(report["failure"], self.record["reason"])

    def test_failed_stage_status_accepts_heartbeat_refresh_without_changed_evidence(self):
        beat = self.write_heartbeat(timestamp=int(time.time()) - 1)
        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(df_drain, "fresh_heartbeat",
                           side_effect=[beat, beat | {"timestamp": beat["timestamp"] + 1}])):
            self.assertTrue(df_drain.failed_stage_status(self.manifest_path)["quiescent"])

    def test_failed_stage_status_requires_a_saved_blocked_stage(self):
        self.state_path.unlink()
        result = self.stage_status()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("no saved blocked integration stage", result.stderr)

    def test_recover_repair_before_and_after_merge_and_reject_missing_receipt(self):
        state = self.prepare()
        state["jobs"][self.repair]["in_flight"] = "stage"

        def recover():
            scheduler = flow.Flow(self.state_path, deepcopy(state), self.registry, self.docs)
            with patch.dict(os.environ, self.env, clear=True):
                messages = scheduler.recover(self.manifest)
            return scheduler.state, messages[0]

        before, message = recover()
        self.assertIn("Resuming batch stage", message)
        self.assertEqual(before["stage_batch"]["merged"], 1)
        tip = self.git_merge(self.fix)
        after, message = recover()
        self.assertIn("Recovered landed batch", message)
        self.assertEqual(after["stage_batch"]["head"], tip)
        self.assertEqual(after["stage_batch"]["merged"], 2)
        self.receipt_path.unlink()
        blocked, message = recover()
        self.assertIn("interrupted during stage", message)
        self.assertEqual(blocked["leases"], state["leases"])
        self.assertEqual(blocked["stage_batch"], state["stage_batch"])

    def test_prepared_repair_keeps_leases_if_failed_receipt_disappears_before_merge(self):
        prepared = self.prepare()
        self.receipt_path.unlink()
        stalled = self.tick()
        self.assertEqual(stalled["stage_batch"], prepared["stage_batch"])
        self.assertEqual(stalled["leases"], prepared["leases"])
        self.assertIn("repair evidence changed", stalled["jobs"][self.owner]["reason"])
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)

    def test_controller_merges_only_the_fix_and_rechecks_the_combined_head(self):
        manifest_before = self.manifest_path.read_bytes()
        receipt_before = self.receipt_path.read_bytes()
        state = self.prepare()
        self.assertEqual(state["stage_batch"], dict(members=[self.owner, self.repair], base=self.base,
                                                   head=self.head, merged=1, checks=[]))
        record = state["jobs"][self.owner]
        expected = deepcopy(self.state)
        expected["stage_batch"] = state["stage_batch"]
        evidence = dict(receipt=self.receipt, phase_index=len(self.phases) - 1, reason=self.reason,
                        blocked_reason=self.record["reason"], repair=self.repair, repair_revision=self.fix,
                        time=record["updated"])
        expected["jobs"][self.owner].update(phase="verify", reason="", job_id="", phase_index=0,
                                            merge_revision=self.head, reviewed_revision=self.owner_revision,
                                            stage_repair=evidence, updated=record["updated"])
        self.assertEqual(state, expected)
        self.assertEqual(self.manifest_path.read_bytes(), manifest_before)
        self.assertEqual(self.receipt_path.read_bytes(), receipt_before)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)
        self.assert_rejected("blocked integration stage owner")

        def tick():
            saved = flow.load_state(self.state_path, "fixture")
            flow.validate_reload(self.manifest, "integration", saved)
            flow.Flow(self.state_path, saved, self.registry, self.docs).tick(self.manifest, "integration")
            return saved

        with patch.dict(os.environ, self.env, clear=True), patch.object(df_stage, "_queue") as queue:
            with patch.dict(os.environ, {"GIT_INDEX_FILE": str(self.root / "wrong-index")}):
                merged = tick()
            self.assertFalse((self.root / "wrong-index").exists())
            self.assertFalse(self.git(self.integration, "status", "--porcelain"))
            queue.assert_not_called()
            combined = merged["stage_batch"]["head"]
            self.assertEqual(self.git(self.integration, "rev-list", "--parents", "-n", "1", combined).split(),
                             [combined, self.head, self.fix])
            self.assertEqual(merged["stage_batch"]["merged"], 2)

        state = self.run_checks(combined, start=2)

        self.assertNotIn("stage_batch", state)
        self.assertNotIn("stage_owner", state)
        record, candidate = (state["jobs"][name] for name in (self.owner, self.repair))
        self.assertEqual(record["stage_repair"], evidence)
        self.assertEqual(record["merge_revision"], self.head)
        self.assertEqual(candidate["reviewed_revision"], self.fix)
        self.assertEqual(candidate["candidate_check_id"], self.candidate["job_id"])
        self.assertEqual(candidate["integration_checks"], record["integration_checks"])
        self.assertEqual([item["phase"] for item in record["integration_checks"]], self.phases)
        for item in (record, candidate):
            self.assertEqual((item["phase"], item["revision"]), ("verified", combined))

    def test_fix_conflict_retains_the_batch_and_failed_evidence(self):
        self.candidate["revision"] = self.commit(self.source, "labels", "conflict")
        self.write(self.state_path, self.state)
        state = self.prepare()
        with patch.dict(os.environ, self.env, clear=True), patch.object(df_stage, "_queue") as queue:
            flow.Flow(self.state_path, state, self.registry, self.docs).tick(self.manifest, "integration")
            queue.assert_not_called()
        self.assertEqual(state["stage_owner"], self.owner)
        self.assertEqual(state["stage_batch"]["members"], [self.owner, self.repair])
        self.assertEqual(state["stage_batch"]["merged"], 1)
        self.assertEqual(state["jobs"][self.owner]["stage_repair"]["receipt"], self.receipt)
        for name in (self.owner, self.repair):
            self.assertEqual(state["jobs"][name]["phase"], "blocked")
            self.assertIn("merge conflict", state["jobs"][name]["reason"])
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)

    def test_requires_exact_failure_receipt(self):
        self.assert_rejected("blocked integration stage owner", owner=self.repair, repair=self.owner)
        self.assert_rejected("distinct job", repair=self.owner)
        self.assert_rejected("receipt ID does not match", ident="c" * 32)
        self.assert_rejected("invalid pwq receipt ID", ident="../receipt")
        self.assert_rejected("nonempty", reason=" ")
        for change in (dict(id="b" * 32), dict(state="interrupted"), dict(kind="gate"),
                       dict(revision=self.base), dict(checkout=str(self.repo))):
            with self.subTest(change=change):
                self.write(self.receipt_path, self.receipt | change)
                self.assert_rejected("pwq receipt does not match")
        self.write(self.receipt_path, self.receipt | {"error": "another error"})
        self.assert_rejected("flow block reason does not match")
        self.write(self.receipt_path, self.receipt)
        self.record["phase_index"] -= 1
        self.write(self.state_path, self.state)
        self.assert_rejected("pwq receipt does not match")

    def test_follow_up_requires_a_previously_repaired_batch(self):
        self.assert_rejected("requires a previously repaired integration batch", follow_up=True)

    def test_repairs_a_single_merge_after_build_test_or_gate_failure(self):
        for phase in ("build", "test", "gate"):
            with self.subTest(phase=phase):
                index = self.phases.index(phase)
                receipt = self.failed_receipt(self.ident, self.head, phase=phase)
                self.write(self.receipt_path, receipt)
                self.record["phase_index"] = index
                self.write(self.state_path, self.state)
                prepared = self.prepare()
                record = prepared["jobs"][self.owner]
                self.assertEqual(record["stage_repair"]["receipt"], receipt)
                self.assertEqual(record["stage_repair"]["phase_index"], index)
                self.assertEqual(record["phase_index"], 0)
                self.assertEqual(prepared["stage_phases"], self.phases)

    def test_requires_a_supported_failure_and_saved_build_phase(self):
        for phases, phase in ((["build", "check"], "check"),
                              (["build", "verify", "test"], "verify"), (["test", "gate"], "gate")):
            with self.subTest(phases=phases, phase=phase):
                self.write(self.manifest_path, self.manifest | {"phases": phases})
                self.record["phase_index"] = phases.index(phase)
                self.state["stage_phases"] = phases
                self.write(self.state_path, self.state)
                self.write(self.receipt_path, self.failed_receipt(self.ident, self.head, phase=phase))
                self.assert_rejected("failed build, test, gate or final verify and a saved build phase")

    def test_requires_saved_specs_current_approvals_and_verified_dependencies(self):
        for index in range(2):
            for change, message in ((dict(outcome="edited"), "saved execution spec"),
                                    (dict(approved=False), "requires approval"),
                                    (dict(independent=False), "requires approval"),
                                    (dict(blocked=True), "requires approval")):
                with self.subTest(index=index, change=change):
                    jobs = list(self.manifest["jobs"])
                    jobs[index] = jobs[index] | change
                    self.write(self.manifest_path, self.manifest | {"jobs": jobs})
                    self.assert_rejected(message)
        jobs = deepcopy(self.manifest["jobs"])
        jobs[1]["depends_on"] = [self.owner]
        self.candidate["spec"] = flow.identity(jobs[1])
        self.write(self.manifest_path, self.manifest | {"jobs": jobs})
        self.write(self.state_path, self.state)
        self.assert_rejected("dependencies must already be verified")
        jobs[1].update(depends_on=[], target="main")
        self.candidate["spec"] = flow.identity(jobs[1])
        self.write(self.manifest_path, self.manifest | {"jobs": jobs})
        self.write(self.state_path, self.state)
        self.assert_rejected("integration branch does not match")

    def test_requires_batch_capacity_and_a_reviewed_stage_job(self):
        self.write(self.manifest_path, self.manifest | {"integration_batch_size": 1})
        self.assert_rejected("integration_batch_size >= 2")
        self.write(self.manifest_path, self.manifest)
        for phase, reason in (("ready", ""), ("stage", "review REPAIR")):
            self.candidate.update(phase=phase, reason=reason)
            self.write(self.state_path, self.state)
            self.assert_rejected("staged job with a recorded review PASS")

    def test_requires_the_canonical_queue_before_and_after_preparing_the_batch(self):
        edited = self.manifest | {"pwq": str(self.root / "other-queue")}
        self.write(self.manifest_path, edited)
        self.assert_rejected("requires the canonical pwq helper")
        self.write(self.manifest_path, self.manifest)
        state = self.prepare()
        with self.assertRaisesRegex(ValueError, "requires the canonical pwq helper"):
            flow.validate_reload(edited, "integration", state)

    def test_rejects_dirty_or_unpinned_checkouts(self):
        for checkout in (self.integration, self.source):
            with self.subTest(checkout=checkout):
                untracked = checkout / "untracked"
                untracked.touch()
                self.assert_rejected("checkout is not clean")
                untracked.unlink()
                git_dir = Path(self.git(checkout, "rev-parse", "--absolute-git-dir"))
                marker = git_dir / "MERGE_HEAD"
                marker.write_text(self.head)
                self.assert_rejected("unfinished Git operation")
                marker.unlink()
        self.commit(self.source, "changed", "moved repair")
        self.assert_rejected("pinned to the reviewed revision")
        self.commit(self.integration, "changed", "moved integration")
        self.assert_rejected("moved from the failed revision")

    def test_rejects_in_flight_or_uncertain_work(self):
        for record in (dict(in_flight="ready"), dict(phase="reviewing"), dict(uncertain_dispatch=True),
                       dict(phase="blocked", reason="interrupted during verify")):
            with self.subTest(record=record):
                jobs = self.state["jobs"] | {"other": flow.new_job() | record}
                self.write(self.state_path, self.state | {"jobs": jobs})
                self.assert_rejected("in-flight or uncertain")
        self.write(self.state_path, self.state | {"refill": {"status": "uncertain"}})
        self.assert_rejected("uncertain refill")
        self.write(self.state_path, self.state | {"escalation": {"request": {"status": "uncertain"}}})
        self.assert_rejected("uncertain escalation")

    def test_requires_both_locks_and_holds_them_through_the_write(self):
        with flow.controller_lock(self.registry, "fixture"):
            self.assert_rejected("another controller is running")
        with df_stage.staging_lock(self.integration):
            self.assert_rejected("staging lock is busy")
            with patch.dict(self.env, {"GIT_DIR": str(self.repo / ".git")}):
                self.assert_rejected("staging lock is busy")

        prepare = runpy.run_path(str(KIT / "df-stage-repair"))["prepare"]
        save = flow.save_state

        def save_while_locked(path, state):
            with (self.assertRaisesRegex(ValueError, "another controller is running"),
                  flow.controller_lock(self.registry, "fixture")):
                self.fail("controller lock was released")
            with (self.assertRaisesRegex(RuntimeError, "staging lock is busy"),
                  df_stage.staging_lock(self.integration, blocking=False)):
                self.fail("staging lock was released")
            save(path, state)

        with (patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs),
              patch.object(flow, "save_state", side_effect=save_while_locked)):
            prepare(self.manifest_path, self.owner, self.repair, self.ident, self.reason)


class BatchStageRepairTests(StageRepairFixture):
    def failed_batch(self, size=2, *, spares=(), failed_phase="verify", automatic_receipt=None, cancelled=False):
        revisions = {self.owner: self.owner_revision}
        for index in range(size - 1):
            name = f"member-{index}"
            source = self.root / name
            self.git(self.repo, "worktree", "add", "-b", name, str(source))
            revisions[name] = self.commit(source, f"member-{index}.txt", name)
        self.members = list(revisions)
        if size > 1:
            revisions[self.repair] = self.fix
        for name in spares:
            source = self.root / name
            self.git(self.repo, "worktree", "add", "-b", name, str(source))
            revisions[name] = self.commit(source, f"{name}.txt", name)
        self.configure(revisions, size if size > 1 else 3, automatic_receipt=automatic_receipt)
        records = {}
        for index, job in enumerate(self.manifest["jobs"]):
            name = job["name"]
            records[name] = flow.new_job() | dict(attempt=1, phase="stage", reason="review PASS",
                revision=revisions[name], job_id=f"{100 + index:032x}", spec=flow.identity(job))
        self.write(self.state_path, dict(group="fixture", jobs=records))
        with patch.object(df_stage, "_queue") as queue:
            merged = self.tick()["stage_batch"]
            queue.assert_not_called()
        self.assertEqual(merged["members"], self.members)
        self.head = merged["head"]
        self.failed = self.run_checks(self.head, failed_id=self.ident, failed_phase=failed_phase, cancelled=cancelled)
        self.assertNotIn("integration", self.failed["jobs"][self.owner])
        self.assertEqual(self.failed["stage_batch"]["merged"], size)
        self.assertTrue(all(self.failed["jobs"][name]["phase"] == "blocked" for name in self.members))

    def test_failed_stage_status_preserves_batch_and_excludes_authorized_repair(self):
        self.failed_batch(failed_phase="build", automatic_receipt="f" * 32)
        self.write_heartbeat()
        self.assertTrue(self.report()["quiescent"])
        manifest = flow.read_json(self.manifest_path)
        for option in ("auto_stage_repairs", "auto_stage_followups"):
            with self.subTest(option=option):
                authorization = dict(manifest)
                del authorization["auto_stage_repairs"]
                authorization[option] = {self.repair: self.ident}
                self.write(self.manifest_path, authorization)
                original = self.state_path.read_bytes()
                report = self.report()
                self.assertFalse(report["quiescent"])
                self.assertIn("authorized automatic integration repair", report["reason"])
                self.assertEqual(report["receipt"], self.ident)
                self.assertEqual(self.state_path.read_bytes(), original)

    def test_operator_cancelled_batch_test_allows_only_reviewed_manual_repair(self):
        self.failed_batch(failed_phase="test", cancelled=True, automatic_receipt=self.ident)
        self.write_heartbeat()
        original = self.state_path.read_bytes()
        receipt = self.receipt_path.read_bytes()
        self.assertTrue(self.report()["quiescent"])
        self.assertEqual(self.state_path.read_bytes(), original)
        self.assertNotEqual(self.retry_batch().returncode, 0)
        self.assertEqual(self.state_path.read_bytes(), original)
        with patch.object(df_stage, "_queue") as queue:
            stalled = self.tick()
            queue.assert_not_called()
        self.assertEqual(stalled["jobs"], self.failed["jobs"])
        self.assertEqual(stalled["stage_batch"], self.failed["stage_batch"])

        prepared = self.prepare()
        evidence = prepared["jobs"][self.owner]["stage_repair"]
        self.assertEqual(evidence["receipt"], json.loads(receipt))
        self.assertEqual(evidence["batch"], self.failed["stage_batch"])
        with patch.object(df_stage, "_queue") as queue:
            merged = self.tick()["stage_batch"]
            queue.assert_not_called()
        self.assertEqual(merged["members"], [*self.members, self.repair])
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD^1"), self.head)
        verified = self.run_checks(merged["head"], start=20)
        self.assertTrue(all(verified["jobs"][name]["phase"] == "verified" for name in merged["members"]))
        self.assertEqual(self.receipt_path.read_bytes(), receipt)

    def test_cancelled_batch_test_requires_matching_saved_and_durable_evidence(self):
        self.failed_batch(failed_phase="test", cancelled=True)
        self.write_heartbeat()
        receipt = flow.read_json(self.receipt_path)
        for field, value in (("error", "worker stopped without recording a result"), ("ended", None),
                             ("submission_key", "b" * 32), ("resource_group", "another-flow"),
                             ("revision", self.base)):
            with self.subTest(field=field):
                self.write(self.receipt_path, receipt | {field: value})
                self.assertFalse(self.report()["quiescent"])
                self.assertNotEqual(self.cli().returncode, 0)
        self.write(self.receipt_path, receipt)
        case = deepcopy(self.failed)
        for member in self.members:
            case["jobs"][member]["reason"] = f"{self.owner}: pwq failed: cancelled"
        self.write(self.state_path, case)
        self.assertIn("flow block reason", self.report()["reason"])
        self.assert_rejected("flow block reason")
        for field, value in (("queue_home", str(self.root / "other-queue")),
                             ("result", {"id": self.ident, "revision": self.head, "state": "failed"})):
            with self.subTest(field=field):
                case = deepcopy(self.failed)
                case["stage_batch"]["checks"][-1][field] = value
                self.write(self.state_path, case)
                self.assertFalse(self.report()["quiescent"])
                self.assertNotEqual(self.cli().returncode, 0)

    def test_cancelled_batch_build_does_not_allow_status_or_repair(self):
        self.failed_batch(failed_phase="build", cancelled=True)
        self.write_heartbeat()
        self.assertFalse(self.report()["quiescent"])
        self.assert_rejected("only a cancelled batch test")

    def test_resume_external_dependency_rechecks_pins_and_preserves_leases(self):
        self.failed_batch(spares=("external",))
        jobs = self.failed["jobs"]
        jobs["external"]["phase"] = "verified"
        self.failed["leases"] = {self.repair: {"line": "fixture"}}
        member = self.manifest["jobs"][1]
        member["depends_on"] = ["external"]
        jobs[member["name"]]["spec"] = flow.identity(member)
        self.write(self.manifest_path, self.manifest)
        self.write(self.state_path, self.failed)
        prepared = self.prepare()
        batch = prepared["stage_batch"]
        reason = f"{self.repair}: repair evidence changed ({member['name']}: job dependencies must already be verified)"
        for name in batch["members"]:
            prepared["jobs"][name].update(phase="blocked", reason=reason)
        self.write(self.state_path, prepared)
        self.assert_rejected("original prepared repair", resume=True, ident="d" * 32)
        changed = deepcopy(prepared)
        changed["jobs"]["external"]["phase"] = "blocked"
        self.write(self.state_path, changed)
        self.assert_rejected("dependencies must already be verified", resume=True)
        del changed["jobs"]["external"]
        self.write(self.state_path, changed)
        self.assert_rejected("dependencies must already be verified", resume=True)
        changed = deepcopy(prepared)
        changed["jobs"][self.owner]["stage_repair"]["repair_revision"] = "0" * 40
        self.write(self.state_path, changed)
        self.assert_rejected("repair evidence", resume=True)
        self.write(self.state_path, prepared)
        resumed = self.prepare(resume=True)
        self.assertEqual(resumed["stage_batch"], batch)
        self.assertEqual(resumed.get("leases"), prepared.get("leases"))
        self.assertEqual(resumed["jobs"][self.owner]["stage_repair"], prepared["jobs"][self.owner]["stage_repair"])
        self.assertEqual(resumed["jobs"][self.repair]["phase"], "stage")
        with patch.object(df_stage, "_queue"):
            merged = self.tick()["stage_batch"]
        self.assertEqual(merged["merged"], len(batch["members"]))
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD^1"), self.head)

    def retry_batch(self):
        return subprocess.run(
            [str(KIT / "df-retry-verify"), str(self.manifest_path),
             "--job", self.owner, "--receipt", self.ident, "--reason", self.reason],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)

    def test_recovery_uses_controller_docs_and_rejects_mismatched_environment(self):
        self.failed_batch()
        self.assertEqual(self.failed["docs_root"], str(self.docs.resolve()))
        before = self.state_path.read_bytes()
        self.env["DF_DOCS"] = str(self.root)
        self.assert_rejected("DF_DOCS differs")
        self.assertIn("DF_DOCS differs", self.retry_batch().stderr)
        self.assertEqual(self.state_path.read_bytes(), before)
        del self.env["DF_DOCS"]
        self.assertEqual(self.retry_batch().returncode, 0)
        self.write(self.state_path, self.failed)
        self.prepare()
        del self.failed["docs_root"]
        self.write(self.state_path, self.failed)
        before = self.state_path.read_bytes()
        self.assert_rejected("set DF_DOCS")
        self.assertIn("set DF_DOCS", self.retry_batch().stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_retry_one_member_in_three_slot_batch(self):
        self.failed_batch(size=1)
        result = self.retry_batch()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = flow.load_state(self.state_path, "fixture")
        self.assertEqual(state["stage_batch"]["members"], [self.owner])
        self.assertEqual(state["jobs"][self.owner]["phase"], "verify")
        self.assertEqual(state["stage_batch"]["head"], self.head)

    def test_retry_resumes_only_failed_batch_phase(self):
        self.failed_batch()
        original = self.failed["stage_batch"]["checks"]
        result = self.retry_batch()
        self.assertEqual(result.returncode, 0, result.stderr)
        state = flow.load_state(self.state_path, "fixture")
        self.assertEqual(state["stage_batch"]["checks"], original[:-1])
        self.assertEqual(state["jobs"][self.owner]["verify_retries"][0]["check"], original[-1])
        replacement = dict(id="d" * 32, revision=self.head, state="queued", submission_key="d" * 32)
        with (patch.object(df_stage, "_queue", return_value=replacement) as queue,
              patch.object(flow, "new_submission_key", return_value=replacement["id"])):
            self.tick()
            self.assertEqual(queue.call_args.args[2], "verify")
            queue.return_value = replacement | {"state": "passed"}
            final = self.tick()
        for name in self.members:
            self.assertEqual(final["jobs"][name]["phase"], "verified")
            self.assertEqual(final["jobs"][name]["integration_checks"][:-1], original[:-1])

    def test_retry_refuses_mismatched_batch_receipts(self):
        self.failed_batch()
        self.failed["stage_batch"]["checks"][0]["result"]["revision"] = "0" * 40
        self.write(self.state_path, self.failed)
        before = self.state_path.read_bytes()
        self.assertIn("inconsistent saved build", self.retry_batch().stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_included_repair(self):
        prior = "earlier-fix"
        source = self.root / prior
        sha = self.fix
        self.git(self.repo, "worktree", "add", "-b", prior, str(source), sha)
        self.fix = self.commit(self.source, "second.txt", "combined")
        self.failed_batch(failed_phase="build", automatic_receipt=self.ident)
        head = self.tick()["stage_batch"]["head"]
        verified = self.run_checks(head, start=20)
        manifest = flow.read_json(self.manifest_path)
        job = next(j for j in manifest["jobs"] if j["name"] == self.repair)
        manifest["jobs"].append(dict(job, name=prior, cwd=str(source),
                                     brief=str(self.root / f"{prior}.md"), outcome=prior))
        manifest["included_repairs"] = {prior: head}
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)
        verified["jobs"][prior] = flow.new_job() | dict(
            attempt=1, phase="stage", reason="review PASS", revision=sha,
            job_id="b" * 32, spec=flow.identity(self.manifest["jobs"][-1]))
        verified["leases"] = {prior: {"line": "fixture"}}

        for invalid in ("receipt", "uncertain", "checkout", "stale", "approval"):
            with self.subTest(invalid=invalid):
                state = deepcopy(verified)
                if invalid == "receipt":
                    for member in (self.repair, self.owner):
                        state["jobs"][member]["integration_checks"][0]["result"]["state"] = "failed"
                elif invalid == "approval":
                    self.manifest["jobs"][-1]["approved"] = False
                elif invalid == "uncertain":
                    state["jobs"][prior]["uncertain_dispatch"] = True
                elif invalid == "checkout":
                    state["jobs"][prior]["revision"] = self.base
                else:
                    self.manifest["included_repairs"][prior] = self.head
                self.write(self.state_path, state)
                waiting = self.tick()
                self.assertEqual(waiting["jobs"][prior]["phase"], "stage")
                self.assertEqual(waiting["leases"], state["leases"])
                self.manifest["included_repairs"][prior] = head
                self.manifest["jobs"][-1]["approved"] = True

        self.write(self.state_path, verified)
        result = self.tick()
        record = result["jobs"][prior]
        self.assertEqual(record["phase"], "verified", result.get("scheduler"))
        self.assertEqual(record["included_by"], self.repair)
        self.assertEqual(record["reviewed_revision"], sha)
        self.assertEqual(record["revision"], head)
        self.assertFalse(record.get("merge_revision"))
        self.assertNotIn(prior, result["leases"])
        self.assertEqual(self.tick()["jobs"][prior], record)
        verified["jobs"][prior]["revision"] = self.commit(source, "extra", "unrelated")
        self.write(self.state_path, verified)
        self.assertEqual(self.tick()["jobs"][prior]["phase"], "stage")
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), head)

    def test_automatic_repair_merges_and_rechecks_after_current_receipt_is_authorized(self):
        stale_id = "f" * 32
        self.failed_batch(failed_phase="build", automatic_receipt=stale_id)
        self.failed["leases"] = {self.repair: {"line": "fixture"}}
        self.write(self.state_path, self.failed)
        blocked = self.tick()
        self.assertEqual(blocked["stage_batch"], self.failed["stage_batch"])
        self.assertEqual(blocked["jobs"], self.failed["jobs"])
        self.assertEqual(blocked["leases"], self.failed["leases"])
        self.assertIn("receipt ID does not match",
                      blocked["scheduler"]["waiting_jobs"][self.repair]["reason"])
        manifest = flow.read_json(self.manifest_path)
        manifest["auto_stage_repairs"][self.repair] = self.ident
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)

        with patch.object(df_stage, "_queue") as queue:
            merged = self.tick()
            queue.assert_not_called()
        batch = merged["stage_batch"]
        self.assertEqual(batch["members"], [*self.members, self.repair])
        self.assertEqual(batch["merged"], len(batch["members"]))
        self.assertEqual(merged["leases"], self.failed["leases"])
        self.assertEqual(merged["jobs"][self.owner]["stage_repair"]["batch"], blocked["stage_batch"])
        self.assertEqual(merged["jobs"][self.owner]["stage_repair"]["receipt"]["id"], self.ident)
        self.assertEqual(self.git(self.integration, "rev-list", "--parents", "-n", "1", batch["head"]).split(),
                         [batch["head"], self.head, self.fix])
        verified = self.run_checks(batch["head"], start=20)
        self.assertNotIn("stage_owner", verified)
        self.assertTrue(all(verified["jobs"][name]["phase"] == "verified" for name in batch["members"]))

    def test_withdrawing_automatic_authorization_keeps_repair_out_of_normal_staging(self):
        self.configure([self.owner, self.repair], 2, automatic_receipt=self.ident)
        owner, repair = self.manifest["jobs"]
        jobs = {self.owner: flow.new_job() | dict(phase="verified", spec=flow.identity(owner)),
                self.repair: flow.new_job() | dict(phase="stage", reason="review PASS",
                    revision=self.fix, spec=flow.identity(repair))}
        self.write(self.state_path, dict(group="fixture", jobs=jobs))
        for authorized in (True, False):
            with self.subTest(authorized=authorized):
                if not authorized:
                    manifest = flow.read_json(self.manifest_path)
                    del manifest["auto_stage_repairs"]
                    self.write(self.manifest_path, manifest)
                    self.manifest = flow.read_manifest(self.manifest_path)
                state = self.tick()
                self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.base)
                self.assertNotIn("stage_owner", state)
                self.assertEqual(state["jobs"][self.repair]["phase"], "stage")

    def test_automatic_repair_waits_for_uncertain_dispatch(self):
        self.failed_batch(failed_phase="build", automatic_receipt=self.ident, spares=("second-fix",))
        self.failed["jobs"]["second-fix"].update(phase="blocked", uncertain_dispatch=True)
        self.failed["leases"] = {"second-fix": {"line": "fixture"}}
        self.write(self.state_path, self.failed)
        stalled = self.tick()
        self.assertEqual(stalled["stage_batch"], self.failed["stage_batch"])
        self.assertEqual(stalled["leases"], self.failed["leases"])
        self.assertIn("in-flight or uncertain operation",
                      stalled["scheduler"]["waiting_jobs"][self.repair]["reason"])

    def test_repairs_full_eight_member_batch_and_verifies_every_member_on_the_new_head(self):
        self.assert_repair_verifies_every_member("verify", size=8)

    def test_repairs_build_failure_and_restarts_the_entire_phase_list(self):
        self.assert_repair_verifies_every_member("build")

    def test_repairs_test_failure_and_runs_the_unrun_gate_and_verify(self):
        self.assert_repair_verifies_every_member("test")

    def test_repairs_gate_failure_and_runs_the_unrun_verify(self):
        self.assert_repair_verifies_every_member("gate")

    def assert_repair_verifies_every_member(self, failed_phase, size=2):
        self.failed_batch(size=size, spares=("second-fix",), failed_phase=failed_phase)
        manifest_before = self.manifest_path.read_bytes()
        receipt_before = self.receipt_path.read_bytes()
        original = self.failed["stage_batch"]
        failed_index = self.phases.index(failed_phase)
        self.assertEqual([check["phase"] for check in original["checks"]], self.phases[:failed_index + 1])
        prepared = self.prepare()
        members = [*self.members, self.repair]
        self.assertEqual(prepared["stage_batch"], original | {"members": members, "checks": []})
        self.assertEqual(prepared["stage_owner"], self.owner)
        self.assertEqual(prepared["stage_phases"], self.phases)
        evidence = prepared["jobs"][self.owner]["stage_repair"]
        self.assertEqual(evidence["batch"], original)
        self.assertEqual(evidence["receipt"], self.failed_receipt(self.ident, self.head, phase=failed_phase)
                         | {"submission_key": self.ident})
        self.assertEqual(evidence["phase_index"], failed_index)
        self.assertEqual(evidence["blocked_reason"], self.failed["jobs"][self.owner]["reason"])
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)

        with patch.object(df_stage, "_queue") as queue:
            merged = self.tick()["stage_batch"]
            queue.assert_not_called()
        combined = merged["head"]
        self.assertEqual(merged["merged"], len(members))
        self.assertEqual(self.git(self.integration, "rev-list", "--parents", "-n", "1", combined).split(),
                         [combined, self.head, self.fix])
        final = self.run_checks(combined, start=20)
        self.assertNotIn("stage_batch", final)
        self.assertNotIn("stage_owner", final)
        self.assertEqual(final["jobs"][self.owner]["stage_repair"], evidence)
        checks = final["jobs"][self.owner]["integration_checks"]
        self.assertEqual([item["phase"] for item in checks], self.phases)
        self.assertEqual([item["result"]["revision"] for item in checks], [combined] * len(self.phases))
        for name in members:
            record, before = final["jobs"][name], self.failed["jobs"][name]
            self.assertEqual((record["phase"], record["revision"], record["integration_checks"]),
                             ("verified", combined, checks))
            self.assertEqual(record["spec"], before["spec"])
            if name == self.repair:
                before = before | dict(reviewed_revision=self.fix, merge_revision=combined,
                                       candidate_check_id=before["job_id"])
            for key in ("reviewed_revision", "merge_revision", "candidate_check_id"):
                self.assertEqual(record[key], before[key])
        self.assertEqual(final["jobs"]["second-fix"], self.failed["jobs"]["second-fix"])
        self.assertEqual(self.manifest_path.read_bytes(), manifest_before)
        self.assertEqual(self.receipt_path.read_bytes(), receipt_before)

    def test_rejects_missing_extra_or_inconsistent_receipts_in_a_failed_test_prefix(self):
        self.failed_batch(failed_phase="test")
        batch = self.failed["stage_batch"]
        build, test = batch["checks"]
        gate = dict(phase="gate", submission=dict(id="c" * 32, revision=self.head, state="queued"),
                    result=dict(id="c" * 32, revision=self.head, state="passed"))
        wrong_id = test | {field: test[field] | {"id": "b" * 32} for field in ("submission", "result")}
        for checks, message in (
                ([test], "exactly the saved verification checks through failure"),
                ([build, test, gate], "exactly the saved verification checks through failure"),
                ([test, build], "inconsistent saved build receipt evidence"),
                ([build | {"result": build["result"] | {"state": "failed"}}, test],
                 "inconsistent saved build receipt evidence"),
                ([build, wrong_id], "inconsistent saved test receipt evidence"),
                ([build, test | {"result": test["result"] | {"state": "passed"}}],
                 "inconsistent saved test receipt evidence")):
            with self.subTest(checks=checks):
                self.write(self.state_path, self.failed | {"stage_batch": batch | {"checks": checks}})
                self.assert_rejected(message)

    def test_maximum_batch_allows_one_extra_member_and_refuses_a_second_repair(self):
        self.failed_batch(size=flow.MAX_BATCH_SIZE, spares=("second-fix",))
        prepared = self.prepare()
        self.assertEqual(len(prepared["stage_batch"]["members"]), flow.MAX_BATCH_SIZE + 1)
        with patch.object(df_stage, "_queue"):
            head = self.tick()["stage_batch"]["head"]
        failed_id = "f" * 32
        failed_again = self.run_checks(head, failed_id=failed_id, start=20)
        self.assertEqual(failed_again["jobs"][self.owner]["stage_repair"]["batch"], self.failed["stage_batch"])
        self.assert_rejected("integration repair is already recorded", repair="second-fix", ident=failed_id)
        self.assert_rejected("would exceed the repaired integration batch maximum size", repair="second-fix",
                             ident=failed_id, follow_up=True)
        del failed_again["jobs"][self.owner]["stage_repair"]
        self.write(self.state_path, failed_again)
        self.assert_rejected("integration batch exceeds the maximum size", repair="second-fix", ident=failed_id)

    def failed_repair(self, *, spares=("second-fix",)):
        self.failed_batch(spares=spares)
        self.prepare()
        with patch.object(df_stage, "_queue") as queue:
            head = self.tick()["stage_batch"]["head"]
            queue.assert_not_called()
        return self.run_checks(head, failed_id="f" * 32, failed_phase="gate", start=20,
                               error="another assertion failed")

    def test_live_follow_up_requires_separate_fresh_authorization(self):
        failed = self.failed_repair()
        owner = failed["jobs"][self.owner]
        manifest = flow.read_json(self.manifest_path)
        job = manifest["jobs"][-1]
        name = job["name"]
        job["repair_for"] = self.owner
        manifest["auto_stage_repairs"] = {name: owner["job_id"]}
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)
        failed["jobs"][name]["spec"] = flow.identity(self.manifest["jobs"][-1])
        self.write(self.state_path, failed)
        self.assertEqual(self.tick()["stage_batch"], failed["stage_batch"])
        manifest["auto_stage_followups"] = {name: self.ident}
        self.write(self.manifest_path, manifest)
        with self.assertRaisesRegex(ValueError, "both"):
            flow.read_manifest(self.manifest_path)
        del manifest["auto_stage_repairs"]
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)
        self.assertEqual(self.tick()["stage_batch"], failed["stage_batch"])
        manifest["auto_stage_followups"][name] = owner["job_id"]
        self.write(self.manifest_path, manifest)
        self.manifest = flow.read_manifest(self.manifest_path)
        with patch.object(df_stage, "_queue") as queue:
            merged = self.tick()
            queue.assert_not_called()
        self.assertEqual(merged["stage_batch"]["members"], [*failed["stage_batch"]["members"], name])
        self.assertEqual(merged["jobs"][self.owner]["stage_repair_history"], [owner["stage_repair"]])
        self.assertEqual(merged["jobs"][self.owner]["stage_repair"]["receipt"]["id"], owner["job_id"])

    def test_recover_follow_up_requires_complete_prior_repair_chain(self):
        failed = self.failed_repair(spares=("second-fix",))
        ident = failed["jobs"][self.owner]["job_id"]
        state = self.prepare(repair="second-fix", ident=ident, follow_up=True)
        record = state["jobs"]["second-fix"]
        record["in_flight"] = "stage"
        tip = self.git_merge(record["revision"])
        with patch.dict(os.environ, self.env, clear=True):
            scheduler = flow.Flow(self.state_path, deepcopy(state), self.registry, self.docs)
            self.assertIn("Recovered landed batch", scheduler.recover(self.manifest)[0])
            self.assertEqual(scheduler.state["stage_batch"]["head"], tip)
            state["jobs"][self.owner]["stage_repair_history"][0]["repair_revision"] = tip
            scheduler = flow.Flow(self.state_path, state, self.registry, self.docs)
            self.assertIn("interrupted during stage", scheduler.recover(self.manifest)[0])

    def test_follow_ups_preserve_all_failures_and_verify_every_member(self):
        failed = self.failed_repair(spares=("second-fix", "third-fix"))
        manifest_before = self.manifest_path.read_bytes()
        receipts = {self.receipt_path: self.receipt_path.read_bytes()}
        history = []
        for name in ("second-fix", "third-fix"):
            batch_before = failed["stage_batch"]
            owner_before = failed["jobs"][self.owner]
            history.append(owner_before["stage_repair"])
            ident = owner_before["job_id"]
            receipt_path = self.lane / ident / "job.json"
            receipts[receipt_path] = receipt_path.read_bytes()
            with patch.object(df_stage, "_queue") as queue:
                still_blocked = self.tick()
                queue.assert_not_called()
            self.assertEqual(still_blocked["stage_batch"], batch_before)
            self.assertEqual(still_blocked["jobs"][self.owner], owner_before)
            self.assert_rejected("integration repair is already recorded", repair=name, ident=ident)
            prepared = self.prepare(repair=name, ident=ident, follow_up=True)
            evidence = prepared["jobs"][self.owner]["stage_repair"]
            members = [*batch_before["members"], name]
            self.assertEqual(prepared["stage_batch"], batch_before | {"members": members, "checks": []})
            self.assertEqual(prepared["jobs"][self.owner]["stage_repair_history"], history)
            self.assertEqual(evidence["batch"], batch_before)
            self.assertEqual(evidence["receipt"], json.loads(receipts[receipt_path]))
            self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), batch_before["head"])
            with patch.object(df_stage, "_queue") as queue:
                merged = self.tick()["stage_batch"]
                queue.assert_not_called()
            self.assertEqual(self.git(self.integration, "rev-list", "--parents", "-n", "1", merged["head"]).split(),
                             [merged["head"], batch_before["head"], evidence["repair_revision"]])
            if name == "second-fix":
                failed = self.run_checks(merged["head"], failed_id="e" * 32, start=30, error="third assertion failed")

        final = self.run_checks(merged["head"], start=40)
        self.assertNotIn("stage_owner", final)
        owner = final["jobs"][self.owner]
        self.assertEqual(owner["stage_repair_history"], history)
        self.assertEqual(owner["stage_repair"], evidence)
        self.assertEqual([item["phase"] for item in owner["integration_checks"]], self.phases)
        self.assertEqual(self.manifest_path.read_bytes(), manifest_before)
        for path, before in receipts.items():
            self.assertEqual(path.read_bytes(), before)
        for name in members:
            record = final["jobs"][name]
            self.assertEqual((record["phase"], record["revision"], record["integration_checks"]),
                             ("verified", merged["head"], owner["integration_checks"]))
            if name in failed["stage_batch"]["members"]:
                for key in ("reviewed_revision", "merge_revision", "candidate_check_id"):
                    self.assertEqual(record[key], failed["jobs"][name][key])

    def test_follow_up_refuses_replayed_evidence_or_invalid_prior_merge(self):
        failed = self.failed_repair()
        options = dict(repair="second-fix", ident="f" * 32, follow_up=True)
        for change, message in (({"id": options["ident"]}, "distinct failed receipt"),
                                ({"revision": failed["stage_batch"]["head"]}, "distinct failed head"),
                                ({"revision": self.base}, "prior pinned repair chain")):
            with self.subTest(change=change):
                state = deepcopy(failed)
                state["jobs"][self.owner]["stage_repair"]["receipt"].update(change)
                self.write(self.state_path, state)
                self.assert_rejected(message, **options)
        state = deepcopy(failed)
        state["jobs"][self.owner]["stage_repair"]["repair_revision"] = self.owner_revision
        self.write(self.state_path, state)
        self.assert_rejected("prior pinned repair chain", **options)

        state = deepcopy(failed)
        prior = state["jobs"][self.owner]["stage_repair"]["batch"]
        state["stage_batch"].update(merged=prior["merged"], head=prior["head"])
        self.write(self.state_path, state)
        self.assert_rejected("fully merged integration batch", **options)

    def test_follow_up_requires_a_new_approved_review_pass_fix_and_valid_batch_checks(self):
        failed = self.failed_repair()
        options = dict(repair="second-fix", ident="f" * 32, follow_up=True)
        self.assert_rejected("already an integration batch member", **(options | {"repair": self.repair}))
        state = deepcopy(failed)
        state["jobs"]["second-fix"]["reason"] = "review REPAIR"
        self.write(self.state_path, state)
        self.assert_rejected("recorded review PASS", **options)
        self.write(self.state_path, failed)
        for key in ("approved", "independent"):
            with self.subTest(key=key):
                manifest = deepcopy(self.manifest)
                manifest["jobs"][-1][key] = False
                self.write(self.manifest_path, manifest)
                self.assert_rejected("requires approval, independence", **options)
        self.write(self.manifest_path, self.manifest)
        state = deepcopy(failed)
        state["stage_batch"]["checks"].pop()
        self.write(self.state_path, state)
        self.assert_rejected("exactly the saved verification checks through failure", **options)

    def test_prepared_batch_keeps_failed_evidence_if_the_fix_moves_before_resume(self):
        self.failed_batch()
        self.prepare()
        self.commit(self.source, "later", "moved fix")
        with patch.object(df_stage, "_queue") as queue:
            state = self.tick()
            queue.assert_not_called()
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)
        self.assertEqual(state["stage_batch"]["merged"], len(self.members))
        self.assertEqual(state["stage_owner"], self.owner)
        lead = state["jobs"][self.owner]
        self.assertIn("candidate checkout moved after review", lead["reason"])
        self.assertEqual(lead["stage_repair"]["batch"], self.failed["stage_batch"])
        self.assertTrue(all(state["jobs"][name]["phase"] == "blocked" for name in state["stage_batch"]["members"]))

    def test_rejects_partial_duplicate_or_unproven_batch_and_wrong_receipts(self):
        self.failed_batch(size=3)
        member = self.members[1]
        for key, value, message in (
                ("merged", 2, "fully merged"),
                ("members", [self.owner, member, member], "invalid integration batch"),
                ("members", [self.owner, self.members[2], member], "saved merge chain"),
                ("base", self.owner_revision, "saved merge chain"),
                ("head", self.base, "saved base and head pins"),
                ("checks", [], "exactly the saved verification checks through failure")):
            with self.subTest(key=key, value=value):
                batch = self.failed["stage_batch"] | {key: value}
                self.write(self.state_path, self.failed | {"stage_batch": batch})
                self.assert_rejected(message)
        for index, field, changes in ((0, "result", {"state": "failed"}),
                                      (0, "submission", {"state": "unknown"}),
                                      (-1, "result", {"revision": self.base}),
                                      (-1, "submission", {"id": "f" * 32}),
                                      (-1, "submission", {"revision": self.base})):
            with self.subTest(index=index, field=field, changes=changes):
                state = deepcopy(self.failed)
                state["stage_batch"]["checks"][index][field].update(changes)
                self.write(self.state_path, state)
                self.assert_rejected("inconsistent saved")
        state = deepcopy(self.failed)
        checks = state["stage_batch"]["checks"]
        checks[1].update(submission=checks[0]["submission"], result=checks[0]["result"])
        self.write(self.state_path, state)
        self.assert_rejected("inconsistent saved test receipt evidence")
        for key in ("reviewed_revision", "merge_revision", "revision"):
            with self.subTest(key=key):
                state = deepcopy(self.failed)
                state["jobs"][member][key] = self.base
                self.write(self.state_path, state)
                self.assert_rejected("two-parent merge" if key == "merge_revision" else "saved merge chain")
        self.write(self.state_path, self.failed)
        self.assert_rejected("already an integration batch member", repair=member)
        self.write(self.receipt_path, self.failed_receipt(self.ident, self.base))
        self.assert_rejected("pwq receipt does not match")
        self.write(self.receipt_path, self.failed_receipt(self.ident, self.head))
        self.commit(self.integration, "moved", "moved integration")
        self.assert_rejected("moved from the failed revision")

    def test_rejects_changed_member_approval_spec_or_phases_and_ambiguous_launches(self):
        self.failed_batch()
        jobs = deepcopy(self.manifest["jobs"])
        jobs[1]["approved"] = False
        self.write(self.manifest_path, self.manifest | {"jobs": jobs})
        self.assert_rejected("requires approval")
        jobs[1].update(approved=True, outcome="changed")
        self.write(self.manifest_path, self.manifest | {"jobs": jobs})
        self.assert_rejected("cannot remove or change the execution fields")
        self.write(self.manifest_path, self.manifest | {"phases": ["build", "verify"]})
        self.assert_rejected("saved phase list")
        self.write(self.manifest_path, self.manifest)

        prepare = runpy.run_path(str(KIT / "df-stage-repair"))["prepare"]
        event = {"task_id": "other", "attempt_id": "other-attempt-1",
                 "launch": {"id": "writer", "role": "worker", "phase": "start"}}
        before = self.state_path.read_bytes()
        for events, message in (([event], "active launch"), ([event, event], "ambiguous launch sequence")):
            with (patch.dict(os.environ, self.env, clear=True),
                  patch.object(flow, "group_runs", return_value=[dict(events=events, tasks={})]),
                  self.assertRaisesRegex(ValueError, message)):
                prepare(self.manifest_path, self.owner, self.repair, self.ident, self.reason)
            self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)


if __name__ == "__main__":
    unittest.main()
