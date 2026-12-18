"""One-shot drain tests use private state, journals, queue roots and channels."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import df_drain as drain
from dark_factory import channel
from dark_factory.work_queue import durable_json


class DrainTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.folder = self.root / "dark-factory/flows/demo"
        self.folder.mkdir(parents=True)
        (self.root / "dark-factory").chmod(0o700)
        self.queue = self.root / "roadside-queue"
        self.docs = self.root / "runs"
        self.docs.mkdir()
        self.enterContext(patch.dict(os.environ, dict(XDG_STATE_HOME=temp, DF_DOCS=str(self.docs),
                                                     ROADSIDE_QUEUE_HOME=str(self.queue))))
        self.path = self.root / "manifest.json"
        self.manifest = dict(group="demo", integration=str(self.root / "integration"), jobs=[])
        durable_json(self.path, self.manifest)
        self.state = dict(group="demo", docs_root=str(self.docs), jobs={})
        self.save()
        durable_json(self.folder / "heartbeat.json", dict(group="demo", timestamp=int(time.time())))
        self.ident = "a" * 32

    def save(self):
        durable_json(self.folder / "state.json", self.state)

    def notify(self, jobs=(), **options):
        return drain.notify(self.path, "DF-orc-1", "release-1", 10, jobs, **options)

    def parked_fixture(self, *, sync=True, resolution=False):
        integration = Path(self.manifest["integration"])
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "branch base")
        git("worktree", "add", "-q", "-b", "integration", str(integration))
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "local main")
        self.manifest["jobs"] = [dict(name="next", cwd=str(self.root / "next"), brief=str(self.root / "brief"),
                                      destination=str(self.root / "destination"), target="integration",
                                      outcome="Continue work", approved=True, independent=True)]
        reason = "waiting for undeclared Git write scope of peer/job"
        now = int(time.time())
        self.state.update(integration=str(integration), target="integration",
                          jobs={"next": drain.flow.new_job() | {"reason": reason}},
                          scheduler={"waiting_jobs": {"next": {"phase": "ready", "reason": reason, "since": now}}})
        if sync:
            head = git("rev-parse", "refs/heads/integration")
            main = git("rev-parse", "refs/heads/main")
            self.state["main_sync"] = dict(head=head, main=main, conflict=True, retry_at=now + 60,
                                           reason=drain.MAIN_CONFLICT)
            if resolution:
                pin = dict(head=head, main=main, revision="c" * 40)
                self.manifest["sync_resolution"] = pin
                self.state["main_sync"].pop("retry_at")
                self.state["main_sync"].update(reason="resolution ready for an approved stage", resolution=pin)
        durable_json(self.path, self.manifest)
        self.save()
        self.beat = dict(group="demo", timestamp=int(time.time()), manifest_job_ids=["next"],
                         main_sync=self.state.get("main_sync"), waiting_jobs=self.state["scheduler"]["waiting_jobs"])
        durable_json(self.folder / "heartbeat.json", self.beat)

    def observe(self, *, allow_idle_waits=True):
        return drain.observe(drain.flow.RunRegistry(), self.folder, self.manifest, {}, set(),
                             allow_idle_waits=allow_idle_waits)

    def receipt(self, state):
        path = self.queue / self.ident / "job.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        durable_json(path, dict(id=self.ident, resource_group="demo", state=state))
        return path

    @contextmanager
    def changes(self, action):
        @contextmanager
        def wake(paths):
            yield lambda seconds: action(paths)
        with patch.object(drain, "wake_on_change", wake):
            yield

    def test_retirement_request_cannot_follow_a_reload_or_manifest_edit(self):
        import hashlib
        from df_lane_retirement import handle_request
        self.parked_fixture(resolution=True)
        controller = drain.flow.Flow(self.folder / "state.json", self.state, drain.flow.RunRegistry(),
                                     self.docs, manifest_path=self.path)
        mailbox = self.folder / "retire-request.json"
        request = dict(status="pending", session=controller.retirement_session, expires=time.time() + 15,
                       manifest=hashlib.sha256(self.path.read_bytes()).hexdigest())
        durable_json(mailbox, request | dict(session="old"))
        self.assertFalse(handle_request(controller, self.fail))
        durable_json(mailbox, request | dict(expires=time.time() - 1))
        self.assertFalse(handle_request(controller, self.fail))
        self.assertIn("expired", json.loads(mailbox.read_text())["reason"])
        durable_json(mailbox, request)
        durable_json(self.path, self.manifest | dict(cap=2))
        self.assertFalse(handle_request(controller, self.fail))
        self.assertIn("manifest changed", json.loads(mailbox.read_text())["reason"])
        self.assertFalse((self.folder / "retired.json").exists())

    def test_retirement_requires_verified_jobs_and_a_quiet_controller(self):
        from df_lane_retirement import retire
        self.parked_fixture(resolution=True)
        self.beat.update(event="heartbeat", retirement_session="a" * 32)
        durable_json(self.folder / "heartbeat.json", self.beat)
        for phase in ("ready", "blocked", "working"):
            self.state["jobs"]["next"]["phase"] = phase
            self.save()
            with self.assertRaisesRegex(ValueError, "next"):
                retire(self.path, apply=True)
        self.state["jobs"]["next"]["phase"] = "verified"
        self.save()
        self.assertEqual(retire(self.path, apply=False)["main_sync"], self.state["main_sync"])
        pending = self.root / "dark-factory/supervisors/handoffs/demo.json"
        pending.parent.mkdir(parents=True)
        for source, owner in (("demo", "peer"), ("peer", "demo")):
            durable_json(pending, dict(status="pending", source=source, next_owner=owner))
            with self.assertRaisesRegex(ValueError, "pending verification handoff"):
                retire(self.path, apply=True)
        pending.unlink()
        with patch.object(drain.flow, "group_runs", return_value=[{}]), patch.object(
                drain.flow, "occupied_slots", return_value=(0, 1)):
            with self.assertRaisesRegex(ValueError, "handoff"):
                retire(self.path, apply=True)
        receipt = self.receipt("running")
        with self.assertRaisesRegex(ValueError, "pending"):
            retire(self.path, apply=True)
        receipt.unlink()
        self.state["leases"] = {"next": {}}
        self.save()
        with self.assertRaisesRegex(ValueError, "leases"):
            retire(self.path, apply=True)
        self.assertFalse((self.folder / "retire-request.json").exists())

    def test_cli_deduplicates_without_starting_controller(self):
        args = [str(Path(__file__).with_name("df-flow")), str(self.path),
                "--notify-drain", "DF-orc-1", "--rollout", "release-1"]
        self.assertIn("drained", subprocess.check_output(args, text=True))
        self.assertEqual(self.notify(), "already notified")
        self.assertEqual(len(channel.recent("demo")), 1)
        self.assertFalse(list((self.root / "dark-factory").glob("pool-*")))
        self.assertEqual(json.loads((self.folder / "state.json").read_text()), self.state)

    def test_idle_wait_cli_reports_quiescence_with_parked_resolution(self):
        self.parked_fixture(resolution=True)
        self.assertIn("synchronization pending", self.observe(allow_idle_waits=False)[0])
        args = [str(Path(__file__).with_name("df-flow")), str(self.path),
                "--notify-drain", "DF-orc-1", "--rollout", "release-1", "--allow-idle-waits"]
        self.assertEqual(subprocess.check_output(args, text=True).strip(), "Controller quiescent for reload.")
        self.assertIn("quiescent for reload", channel.recent("demo")[0]["text"])
        self.assertEqual(self.notify(allow_idle_waits=True), "already notified")
        self.assertEqual(json.loads((self.folder / "state.json").read_text()), self.state)

    def test_idle_wait_requires_matching_parked_sync_pins_and_free_checkout(self):
        self.parked_fixture()
        self.assertEqual(self.observe(), ("", [], True))
        integration = Path(self.manifest["integration"])
        with drain.flow.df_stage.staging_lock(integration, blocking=False):
            self.assertIn("checkout unavailable", self.observe()[0])
        sync = self.state["main_sync"]
        with patch.dict(sync, main="b" * 40):
            self.save()
            self.assertIn("synchronization pending", self.observe()[0])
            durable_json(self.folder / "heartbeat.json", self.beat)
            self.assertIn("pins changed", self.observe()[0])

    def test_idle_wait_requires_current_admission_proof_for_each_ready_job(self):
        self.parked_fixture(sync=False)
        self.assertIn("eligible for admission", self.observe(allow_idle_waits=False)[0])
        self.assertEqual(self.observe(), ("", [], True))
        for update in (dict(waiting_jobs={}), dict(manifest_job_ids=[]),
                       dict(waiting_jobs={"next": {"phase": "ready", "reason": "awaiting scheduler admission"}})):
            with self.subTest(update=update):
                durable_json(self.folder / "heartbeat.json", self.beat | update)
                self.assertIn("eligible for admission", self.observe()[0])
        durable_json(self.folder / "heartbeat.json", self.beat)
        with patch.dict(self.state["jobs"]["next"], reason=""):
            self.save()
            self.assertIn("eligible for admission", self.observe()[0])

    def repair_fixture(self):
        self.parked_fixture(sync=False)
        repo = self.root / "repo"
        cwd = self.root / "next"
        subprocess.check_call(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "task", str(cwd)])
        revision = subprocess.check_output(["git", "-C", str(cwd), "rev-parse", "HEAD"], text=True).strip()
        self.manifest["jobs"][0].update(paths=["file"], write_scope=["file"])
        durable_json(self.path, self.manifest)
        self.manifest = drain.flow.read_manifest(self.path)
        job = self.manifest["jobs"][0]
        lease = {key: job[key] for key in drain.flow.LEASE_FIELDS if key in job}
        lease.update(scope_repo=str(repo / ".git"), path_base=str(Path.cwd()))
        self.state["leases"] = {"next": lease}
        self.state["jobs"]["next"].update(phase="repair", reason="review requested repair", attempt=1,
                                          revision=revision, spec=drain.flow.identity(job),
                                          job_id=self.ident, queue_cwd=str(cwd))
        self.beat["waiting_jobs"]["next"]["phase"] = "repair"
        durable_json(self.folder / "heartbeat.json", self.beat)
        self.save()
        self.check = dict(id=self.ident, resource_group="demo", state="passed", kind="check",
                          checkout=str(cwd), revision=revision)
        self.check_path = self.receipt("passed")
        durable_json(self.check_path, self.check)
        return cwd

    def held_fixture(self):
        # Supply just the launch events. Pool replay uses its own full journal fixtures.
        self.enterContext(patch.object(drain.flow, "group_runs", return_value=[]))
        cwd = self.repair_fixture()
        self.manifest["jobs"][0]["blocked"] = True
        row = self.state["jobs"]["next"]
        row.pop("queue_cwd")
        row.pop("job_id")
        row.update(reason="worker launch failed", run_name="next-retry-2", attempt=2)
        self.beat["waiting_jobs"]["next"]["reason"] = "manifest blocker present"
        self.check_path.unlink()
        self.save()
        durable_json(self.folder / "heartbeat.json", self.beat)
        self.journal = self.docs / "2026-01-02-next-retry-2-factory/run/events.json"
        self.journal.parent.mkdir(parents=True)
        event = dict(task_id=row["run_name"], attempt_id=row["run_name"] + "-attempt-1")
        launch = dict(id="worker-id", role="worker", cwd=str(cwd))
        self.events = [event | dict(launch=launch | dict(phase="start")),
                       event | dict(launch=launch | dict(phase="end", outcome="exited",
                                                         completion="failed", exit_code=143, returncode=143))]
        durable_json(self.journal, self.events)
        return cwd

    def test_idle_held_worker_preserves_hold_and_requires_matching_failed_exit(self):
        cwd = self.held_fixture()
        self.assertIn("active leases", self.observe(allow_idle_waits=False)[0])
        self.assertEqual(self.observe(), ("", [], True))
        self.assertEqual(json.loads((self.folder / "state.json").read_text()), self.state)
        self.assertIs(self.manifest["jobs"][0]["blocked"], True)
        row = self.state["jobs"]["next"]
        wait = self.beat["waiting_jobs"]["next"]
        for obj, change in (
            (self.manifest["jobs"][0], dict(blocked=False)), (self.manifest["jobs"][0], dict(approved=False)),
            (row, dict(run_name="next")), (row, dict(job_id=self.ident)), (row, dict(in_flight="repair")),
            (row, dict(uncertain_dispatch=True)), (row, dict(revision="1" * 40)),
            (wait, dict(since=row["updated"] - 1)), (self.state["leases"]["next"], dict(paths=["other"])),
        ):
            with self.subTest(change=change), patch.dict(obj, change):
                self.save()
                durable_json(self.folder / "heartbeat.json", self.beat)
                self.assertTrue(self.observe()[0])
        self.save()
        durable_json(self.folder / "heartbeat.json", self.beat)
        with patch.object(drain.flow, "active_checkout_run", return_value="writer"):
            self.assertTrue(self.observe()[0])
        (cwd / "dirty").touch()
        self.assertTrue(self.observe()[0])
        (cwd / "dirty").unlink()
        durable_json(self.check_path, self.check | dict(resource_group="foreign", state="running"))
        self.assertTrue(self.observe()[0])

    def test_held_worker_rejects_missing_ambiguous_or_different_journal(self):
        self.held_fixture()
        with patch.object(drain.flow, "active_checkout_run",
                          side_effect=lambda *args: durable_json(self.journal, self.events[:1])):
            self.assertIn("evidence or checkout changed", self.observe()[0])
        end = self.events[-1]["launch"]
        for change in (dict(id="other"), dict(role="reviewer"), dict(outcome="unknown"),
                       dict(cwd="/other"), dict(exit_code=0, returncode=0), dict(completion="reported")):
            with self.subTest(change=change), patch.dict(end, change):
                durable_json(self.journal, self.events)
                self.assertTrue(self.observe()[0])
        for events in (self.events[:1], self.events * 2, []):
            durable_json(self.journal, events)
            self.assertTrue(self.observe()[0])
        self.journal.unlink()
        self.assertTrue(self.observe()[0])

    def test_idle_repair_preserves_lease_and_requires_idle_checkout(self):
        cwd = self.repair_fixture()
        self.assertIn("active leases", self.observe(allow_idle_waits=False)[0])
        self.assertEqual(self.observe(), ("", [], True))
        self.assertEqual(json.loads((self.folder / "state.json").read_text()), self.state)
        with drain.flow.df_stage.staging_lock(cwd, blocking=False):
            self.assertTrue(self.observe()[0])
        with patch.object(drain.flow, "active_checkout_run", return_value="other"):
            self.assertTrue(self.observe()[0])
        (cwd / "dirty").touch()
        self.assertTrue(self.observe()[0])
        (cwd / "dirty").unlink()
        (self.queue / ("b" * 32)).mkdir()
        durable_json(self.queue / ("b" * 32) / "job.json",
                     self.check | dict(id="b" * 32, resource_group="other", state="running"))
        self.assertTrue(self.observe()[0])

    def test_idle_repair_rejects_mismatched_state_wait_or_check(self):
        self.repair_fixture()
        row = self.state["jobs"]["next"]
        wait = self.beat["waiting_jobs"]["next"]
        for obj, change in (
            (row, dict(reason="retry-worker")), (row, dict(in_flight="repair")),
            (row, dict(uncertain_dispatch=True)), (row, dict(spec={})),
            (self.state["leases"]["next"], dict(paths=["other"])),
            (self.state["leases"], dict(other={})),
            (self.state, dict(refill={"status": "uncertain"})),
            (self.state, dict(escalation={"request": {"status": "uncertain"}})),
            (wait, dict(phase="ready")), (wait, dict(reason="waiting for worker")),
            (wait, dict(since=row["updated"] - 1)),
            (self.manifest["jobs"][0], dict(approved=False)),
        ):
            with self.subTest(change=change), patch.dict(obj, change):
                self.save()
                durable_json(self.folder / "heartbeat.json", self.beat)
                self.assertTrue(self.observe()[0])
        self.save()
        durable_json(self.folder / "heartbeat.json", self.beat)
        for change in (dict(revision="c" * 40), dict(checkout="/other"), dict(kind="verify"),
                       dict(resource_group="foreign"), dict(state="running"), dict(state="failed")):
            with self.subTest(change=change):
                durable_json(self.check_path, self.check | change)
                self.assertTrue(self.observe()[0])
        self.check_path.unlink()
        self.assertTrue(self.observe()[0])

    def test_idle_wait_still_requires_no_leases_handoffs_stage_journal_or_queue(self):
        self.parked_fixture()
        for obj, change, reason in (
            (self.state, dict(leases={"next": {}}), "active leases"),
            (self.state["jobs"]["next"], dict(in_flight="ready"), "unresolved handoff"),
            (self.state["jobs"]["next"], dict(uncertain_dispatch=True), "unresolved handoff"),
            (self.state, dict(stage_owner="next"), "integration stage owned"),
        ):
            with self.subTest(change=change), patch.dict(obj, change):
                if "stage_owner" in change:
                    with patch.dict(self.state["jobs"]["next"], phase="stage"):
                        self.save()
                else:
                    self.save()
                self.assertIn(reason, self.observe()[0])
        self.save()
        with patch.object(drain.flow, "group_runs", return_value=[{}]), \
             patch.object(drain.flow, "occupied_slots", return_value=(0, 1)):
            self.assertIn("journal launch or handoff", self.observe()[0])
        self.receipt("queued")
        self.assertIn("queue job", self.observe()[0])
        self.receipt("passed")
        self.assertEqual(self.observe(), ("", [], True))

    def test_stage_lease_handoff_and_pending_work_prevent_drain(self):
        for fields in [dict(stage_owner="test"), dict(stage_batch={"members": ["test"]}),
                       dict(leases={"test": {}}), dict(main_sync={"reason": "busy"})]:
            self.assertTrue(drain.busy_reason(self.state | fields, self.manifest))
        for phase in ["working", "reviewing", "stage", "verify", "verifying", "checking", "check", "repair"]:
            self.assertTrue(drain.busy_reason(dict(jobs={"job": dict(phase=phase)}), self.manifest))
        for field in ("in_flight", "uncertain_dispatch"):
            row = dict(phase="ready") | {field: True}
            self.assertTrue(drain.busy_reason(dict(jobs={"job": row}), self.manifest))
        job = dict(name="job", approved=True)
        self.assertTrue(drain.busy_reason(self.state, dict(jobs=[job])))
        self.assertFalse(drain.busy_reason(self.state, dict(jobs=[job | {"blocked": True}])))

    def test_existing_queue_job_survives_flow_transition(self):
        receipt = self.receipt("running")
        self.state["jobs"]["test"] = drain.flow.new_job() | dict(phase="checking", job_id=self.ident)
        self.save()
        def advance(paths):
            self.assertIn(receipt, paths)
            if self.state["jobs"]:
                self.state["jobs"].clear()
                self.save()
            else:
                self.receipt("passed")
        with self.changes(advance):
            self.assertEqual(self.notify(), "Controller drained.")
        self.assertEqual(json.loads(receipt.read_text())["state"], "passed")

    def test_group_job_outside_current_flow_fails(self):
        self.receipt("queued")
        with self.changes(lambda paths: self.receipt("failed")):
            self.assertIn("failed", self.notify())
        self.assertIn(self.ident, channel.recent("demo")[0]["text"])

    def test_invalid_group_receipt_reports_failure(self):
        self.receipt([])
        self.assertIn("invalid or unrelated queue receipt", self.notify())
        self.assertEqual(len(channel.recent("demo")), 1)

    def test_missing_explicit_pin_is_not_quiet(self):
        self.assertIn("missing", self.notify([self.ident]))

    def test_stale_heartbeat_is_not_quiet(self):
        durable_json(self.folder / "heartbeat.json", dict(group="demo", timestamp=1))
        self.assertIn("stale heartbeat", self.notify())

    def test_new_stage_failure_sends_once_and_leaves_lease(self):
        self.state["leases"] = {"test": {}}
        self.save()
        def block(paths):
            self.state["stage_owner"] = "test"
            self.state["jobs"]["test"] = drain.flow.new_job() | dict(phase="blocked")
            self.save()
        with self.changes(block):
            self.assertIn("test blocked", self.notify())
        self.assertEqual(json.loads((self.folder / "state.json").read_text()), self.state)

    def test_pending_journal_prevents_quiet_until_deadline(self):
        with patch.object(drain.flow, "group_runs", return_value=[{}]), \
             patch.object(drain.flow, "occupied_slots", return_value=(0, 1)), \
             patch.object(drain.time, "monotonic", side_effect=[0, 11]):
            self.assertIn("deadline", self.notify())
        self.assertIn("handoff", channel.recent("demo")[0]["text"])

    def test_new_rollout_or_replaced_manifest_cancels(self):
        self.state["leases"] = {"test": {}}
        self.save()
        for path in (self.folder / "drain-notice.json", self.path):
            with self.changes(lambda paths: durable_json(path, {"replacement": True})):
                self.assertEqual(self.notify(), "superseded")
        self.assertEqual(channel.recent("demo"), [])

    def test_invalid_args_cannot_launch_or_send(self):
        for args in (["--rollout", "example"], ["--allow-idle-waits"], ["--notify-drain", "all"],
                     ["--notify-drain", "agent1", "--dry-run"]):
            result = subprocess.run([str(Path(__file__).with_name("df-flow")), str(self.path), *args],
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        self.assertEqual(channel.recent("demo"), [])
