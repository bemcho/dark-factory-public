"""Offline flow scheduler fixtures. Helpers never launch workers or queue jobs."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))
import df_flow as flow
from dark_factory.state import RunStore


class HeartbeatTests(unittest.TestCase):
    def test_batch_verification_failure_is_visible_without_queue_log(self):
        jobs = {"lead": {"phase": "blocked", "reason": "lead: pwq failed: private log"}}
        state = {"group": "test", "jobs": jobs, "stage_owner": "lead", "stage_batch": {"members": ["lead"]}}
        event = flow.df_heartbeat.snapshot(state, {"cap": 1, "jobs": [{"name": "lead"}]}, jobs)
        self.assertEqual(event["blockers"], {"queue": 1})
        self.assertNotIn("private", event["summary"])

    def test_heartbeat_marks_only_drained_delivered_refills(self):
        refill = {"id": "a" * 32, "ready": 0, "status": "delivered"}
        state = {"group": "test", "jobs": {}, "refill": refill}
        manifest = {"cap": 4, "refill_at": 1, "jobs": []}
        snapshot = flow.df_heartbeat.snapshot
        with patch.dict(os.environ, {"DF_REFILL_HOOK": "/fixture/refill"}):
            self.assertEqual(snapshot(state, manifest, {})["idle_refill_id"], refill["id"])
            self.assertIsNone(snapshot(state, manifest | {"refill_at": None}, {})["idle_refill_id"])
            self.assertIsNone(snapshot(state, manifest, {}, issue="invalid manifest")["idle_refill_id"])
            for change in ({"status": "uncertain"}, {"ready": 1}, {"replenished": True}):
                self.assertIsNone(snapshot(state | {"refill": refill | change}, manifest, {})["idle_refill_id"])
            failed = {"phase": "blocked", "reason": "attempt limit reached"}
            job = {"name": "task", "blocked": False, "approved": True, "independent": True}
            state["jobs"]["task"] = failed
            manifest["jobs"] = [job]
            self.assertEqual(snapshot(state, manifest, {"task": failed})["idle_refill_id"], refill["id"])
            failed["uncertain_dispatch"] = True
            self.assertIsNone(snapshot(state, manifest, {"task": failed})["idle_refill_id"])
            state["jobs"]["task"] = {"phase": "ready"}
            self.assertIsNone(snapshot(state, manifest, {})["idle_refill_id"])
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(snapshot(state | {"jobs": {}}, manifest | {"jobs": []}, {})["idle_refill_id"])

    def test_idle_refill_allows_explicit_holds_but_defers_pending_dependencies(self):
        refill = {"id": "a" * 32, "ready": 0, "status": "delivered"}
        held = {"name": "held", "blocked": True, "approved": True, "independent": True}
        failed = {"phase": "blocked", "reason": "attempt limit reached"}
        state = {"group": "test", "jobs": {"held": {"phase": "ready"}}, "refill": refill}
        manifest = {"cap": 4, "refill_at": 1, "jobs": [held]}
        snapshot = flow.df_heartbeat.snapshot
        with patch.dict(os.environ, {"DF_REFILL_HOOK": "/fixture/refill"}):
            self.assertEqual(snapshot(state, manifest, {})["idle_refill_id"], refill["id"])
            state["jobs"]["failed"] = failed
            blocked = {"failed": failed}
            manifest["jobs"].append({"name": "failed", "blocked": False})
            self.assertEqual(snapshot(state, manifest, blocked)["idle_refill_id"], refill["id"])
            state["jobs"]["pending"] = {"phase": "ready"}
            manifest["jobs"].append({"name": "pending", "blocked": False, "depends_on": ["failed"]})
            self.assertIsNone(snapshot(state, manifest, blocked)["idle_refill_id"])

    def test_mailbox_hook_and_stale_reader(self):
        hb = flow.df_heartbeat
        self.assertEqual(hb.INTERVAL, 5)
        draft = {"phase": "blocked", "reason": "worktree is not clean: private"}
        state = {"group": "test", "jobs": {"a": draft, "b": {"phase": "review"}, "c": {"phase": "repair"}}}
        manifest = {"cap": 15, "jobs": [{"name": "b"}, {"name": "a", "id": "backlog-a"}]}
        event = hb.snapshot(state, manifest, {"a": draft})
        self.assertEqual(event["cap"], 15)
        self.assertEqual(event["manifest_job_ids"], ["a", "b"])
        self.assertIn("1 pending", event["summary"])
        self.assertIn("1 draft", event["summary"])
        self.assertNotIn("private", event["summary"])
        with tempfile.TemporaryDirectory() as root, patch.object(hb.subprocess, "run") as run:
            path = Path(root) / "heartbeat.json"
            hb.deliver(path, event | {"timestamp": 1}, "/bin/hook")
            self.assertEqual(json.loads(run.call_args.kwargs["input"]), json.loads(path.read_text()))
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(hb.follow(path, False, lambda: False), 1)
            self.assertIn("stale", out.getvalue())
            with self.assertRaises(ValueError):
                hb.deliver(path, event, "relative")

    def test_snapshot_scopes_pending_records_to_manifest(self):
        current = {"one": "ready", "two": "ready", "three": "review", "four": "repair"}
        retired = {"claims-a597f": "ready", "claims-ec808": "ready",
                   "old-review": "review", "old-repair": "repair"}
        retained = {phase: phase for phase in ("working", "reviewing", "checking", "stage", "verify", "verifying", "verified")}
        jobs = {name: {"phase": phase} for name, phase in (current | retired | retained).items()}
        jobs["verified"]["revision"] = "fixture-sha"
        state = {"group": "test", "jobs": jobs, "stage_owner": "verifying"}
        before = deepcopy(state)
        manifest = {"cap": 15, "jobs": [{"name": name} for name in current]}

        event = flow.df_heartbeat.snapshot(state, manifest, {})

        self.assertEqual(event["counts"], {"ready": 2, "review": 1, "repair": 1} |
                         dict.fromkeys(retained, 1))
        self.assertEqual(event["summary"],
                         "DF test | 1 work · 1 review · 4 pending · 1 check · 1 staged"
                         " · 1 awaiting verification · 1 verifying · 0 blocked · 1 verified | verifying")
        self.assertEqual(state, before)

    def test_snapshot_counts_fresh_manifest_jobs_before_state_initialization(self):
        state = {"group": "test", "jobs": {"existing": {"phase": "review"}}}
        manifest = {"cap": 15, "jobs": [{"name": "fresh"}, {"name": "existing"}]}
        before = deepcopy(state)

        event = flow.df_heartbeat.snapshot(state, manifest, {})

        self.assertEqual(event["counts"], {"ready": 1, "review": 1})
        self.assertIn("2 pending", event["summary"])
        self.assertEqual(state, before)
        state["jobs"]["fresh"] = flow.new_job()
        self.assertEqual(flow.df_heartbeat.snapshot(state, manifest, {}), event)


class FlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.registry = flow.RunRegistry(self.root / "state" / "dark-factory")
        self.docs = self.root / "runs"
        self.path = self.registry.root / "flows" / "fixture" / "state.json"
        self.manifest_path = self.root / "manifest.json"
        self.repository = self.root / "repo"
        self.integration = self.root / "integration"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(HOME=str(self.root), DF_DOCS=str(self.docs), DF_WT=str(self.root),
                        XDG_STATE_HOME=str(self.registry.root.parent), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.git("init", "-b", "main", str(self.repository))
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "fixture")
        self.git("-C", str(self.repository), "worktree", "add", "-b", "integration", str(self.integration))
        self.state = {"group": "fixture", "jobs": {}}
        self.scheduler = flow.Flow(self.path, self.state, self.registry, self.docs)
        self.calls = []
        self.synced = []
        self.actions = SimpleNamespace(advance=self.stub)
        self.stage = SimpleNamespace(advance=self.stub)
        self.resources = SimpleNamespace(measure=lambda manifest, job: {},
                                         reason=lambda manifest, job, state, **kwargs: "")
        modules = {"df_actions": self.actions, "df_stage": self.stage, "df_resources": self.resources,
                   "df_sync": SimpleNamespace(sync=self.sync)}
        self.enterContext(patch.dict(sys.modules, modules))

    def git(self, *args):
        return subprocess.run(["git", *args], env=self.env, cwd=self.root, check=True, capture_output=True)

    def job(self, name, **overrides):
        return dict(name=name, cwd=str(self.root / name), destination=str(self.repository),
                    brief=str(self.root / "brief.md"), target="integration", outcome=f"Implement {name}",
                    approved=True, independent=True) | overrides

    def manifest(self, *jobs, **overrides):
        self.manifest_path.write_text(json.dumps(dict(group="fixture", cap=12,
                                                     integration=str(self.integration), jobs=jobs) | overrides))
        return flow.read_manifest(self.manifest_path)

    def planned(self, phase):
        policy = dict(plan="Milestone 2", strategy="Reuse the existing helper", brief_sha256="b" * 64)
        manifest = self.manifest(self.job("alpha", write_scope=["file"], plan_recovery=policy))
        job, = manifest["jobs"]
        entry = flow.new_job() | dict(phase=phase, attempt=3, revision="a" * 40, job_id="b" * 32,
                                     spec=flow.identity(job), run_name="alpha-retry-3",
                                     plan_origin=dict(branch="task/alpha", revision="c" * 40))
        self.state.update(jobs={"alpha": entry}, leases={"alpha": flow.worker_lease(job, None)},
                          target="integration")
        return manifest, job

    def test_plan_repair_after_limit_is_durable_and_single_use(self):
        manifest, job = self.planned("reviewing")
        self.actions.advance = lambda *_: dict(phase="blocked", feedback="use helper",
                                                reason="review requested repair; retry limit reached")
        self.scheduler.advance(manifest, job)
        entry = flow.read_json(self.path)["jobs"]["alpha"]
        self.assertTrue(flow.df_plan.pending(entry))
        self.assertEqual(entry["plan_repair"]["feedback"], "use helper")
        self.assertIn("alpha", self.state["leases"])
        self.state["jobs"]["alpha"] = entry | dict(phase="reviewing", attempt=4)
        self.scheduler.advance(manifest, job)
        self.assertEqual(self.phases()["alpha"], "blocked")
        self.assertFalse(self.state["leases"])
        with self.assertRaises(ValueError):
            flow.validate_record(flow.new_job() | dict(attempt=4))

    def test_plan_check_recovery_preserves_receipt_and_respects_holds(self):
        for hold in (False, True):
            manifest, job = self.planned("checking")
            job["blocked"] = hold
            self.stage.advance = lambda *_: dict(phase="repair", reason="pwq failed: lint")
            self.scheduler.advance(manifest, job)
            entry = self.state["jobs"]["alpha"]
            if hold:
                self.assertNotIn("plan_repair", entry)
            else:
                self.assertEqual(entry["plan_repair"]["receipt"], "b" * 32)
                self.assertEqual(entry["plan_repair"]["failure"], "pwq failed: lint")

    def test_plan_conflict_only_releases_unchanged_single_stage_for_exact_files(self):
        for paths in (["file"], ["file", "other"], []):
            manifest, job = self.planned("stage")
            self.state["stage_owner"] = "alpha"

            def conflict(*_):
                raise flow.df_stage.MergeConflict("conflict", head="b" * 40, paths=paths)

            self.stage.advance = conflict
            self.scheduler.advance(manifest, job)
            if paths == ["file"]:
                self.assertNotIn("stage_owner", self.state)
                self.assertEqual(self.state["jobs"]["alpha"]["plan_repair"]["integration"], "b" * 40)
            else:
                self.assertEqual(self.phases()["alpha"], "blocked")
                self.assertEqual(self.state["stage_owner"], "alpha")

    def test_plan_requires_frozen_scope_and_explicit_strategy(self):
        for policy in ({}, dict(plan="p", strategy="s", brief_sha256="x")):
            with self.assertRaisesRegex(ValueError, "plan_recovery"):
                self.manifest(self.job("alpha", plan_recovery=policy))
        with self.assertRaisesRegex(ValueError, "write_scope"):
            self.manifest(self.job("alpha", plan_recovery=dict(plan="p", strategy="s", brief_sha256="a"*64)))

    def test_closing_failed_launch_at_spent_limit_releases_only_the_old_lease(self):
        old = self.job("alpha", blocked=True)
        new = self.job("beta", blocked=True)
        links = {"alpha": "beta"}
        manifest = self.manifest(old, new, superseded_by=links)
        prior = flow.new_job() | dict(phase="repair", reason="worker launch failed",
                                      attempt=2, run_name="alpha-retry-2", spec=flow.identity(old))
        self.state.update(jobs={"alpha": prior}, leases={"alpha": {"paths": ["queue.md"]}})
        self.tick(manifest)
        self.assertIn("alpha", self.state["leases"])
        self.assertEqual(self.calls, [])

        old["blocked"] = False
        self.tick(self.manifest(old, new, superseded_by=links, max_attempts=2))
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "ready"})
        self.assertEqual(prior["reason"], "attempt limit reached")
        self.assertEqual((prior["attempt"], prior["run_name"]), (2, "alpha-retry-2"))
        self.assertNotIn("alpha", self.state["leases"])
        self.assertEqual(self.calls, [])

        new["blocked"] = False
        self.tick(self.manifest(old, new, superseded_by=links))
        self.assertEqual(self.calls, [("beta", "ready")])
        self.assertEqual(prior["phase"], "blocked")

    def test_successor_must_start_and_cannot_mask_protected_or_needed_work(self):
        old, new = self.job("old"), self.job("new")
        for bad in ({"old": "old"}, {"old": "absent"}, {"old": "new", "new": "old"}):
            with self.assertRaisesRegex(ValueError, "superseded_by"):
                self.manifest(old, new, superseded_by=bad)
        manifest = self.manifest(old, new, superseded_by={"old": "new"})
        prior = flow.new_job() | dict(phase="blocked", reason="worker exited without a new commit")
        current = flow.new_job()
        self.state["jobs"] = {"old": prior, "new": current}
        self.assertIn("old", flow.current_blockers(self.state, manifest))
        current.update(phase="working", attempt=1, run_name="new")
        self.assertEqual(flow.current_blockers(self.state, manifest), {})
        self.assertEqual(self.scheduler.heartbeat_snapshot(manifest)["superseded_by"], {"old": "new"})
        for protection in (dict(stage_owner="old"), dict(leases={"old": {}}),
                           dict(stage_batch={"members": ["old"]})):
            self.assertIn("old", flow.current_blockers(self.state | protection, manifest))
        prior["uncertain_dispatch"] = True
        self.assertIn("old", flow.current_blockers(self.state, manifest))
        del prior["uncertain_dispatch"]
        manifest["jobs"][1]["depends_on"] = ["old"]
        self.assertIn("old", flow.current_blockers(self.state, manifest))
        current["phase"] = "verified"
        self.scheduler.update_waits(manifest, {}, "", "")
        self.assertIn("no eligible work", self.state["scheduler"]["lane_wait"])
        self.assertEqual(prior["phase"], "blocked")

    def stub(self, manifest, job, state):
        name = job["name"]
        record = state["jobs"][name]
        phase = record["phase"]
        self.calls.append((name, phase))
        if phase not in flow.POLL:
            actual = flow.read_json(self.path)
            self.assertEqual(actual["jobs"][name]["in_flight"], phase)
        next_phase = dict(ready="working", working="check", check="checking", checking="review",
                          review="reviewing", reviewing="stage", stage="verify", verify="verifying",
                          verifying="verified", repair="working")[phase]
        result = {"phase": next_phase, "reason": "", "revision": "fixture-sha"}
        if phase in {"check", "verify"}:
            result["attempt"] = record["attempt"] + 1
        return result

    def sync(self, manifest, state):
        self.assertEqual(flow.read_json(self.path), state)
        self.synced.append(state["jobs"]["alpha"]["phase"])

    def tick(self, manifest):
        return self.scheduler.tick(manifest, "integration")

    def phases(self):
        return {name: record["phase"] for name, record in self.scheduler.state["jobs"].items()}

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(KIT / "df-flow"), str(self.manifest_path), *args],
                              env=self.env, cwd=self.root, text=True, capture_output=True, timeout=10)

    def test_require_relay_checks_startup_and_reports_disconnect(self):
        manifest = self.manifest()
        result = self.cli("--once", "--require-relay")
        self.assertEqual(result.returncode, 1)
        self.assertIn("df-channel --project fixture --lane fixture relay", result.stderr)
        self.assertFalse(self.path.exists())
        self.scheduler.require_relay = True
        with patch.object(flow.channel_relay, "status", return_value={"bound": False}):
            event = self.scheduler.heartbeat_snapshot(manifest)
            self.assertIn("supervisor relay disconnected", event["summary"])
        with patch.object(flow.channel_relay, "status", return_value={"bound": True}):
            self.assertNotIn("disconnected", self.scheduler.heartbeat_snapshot(manifest)["summary"])

    def test_upstream_pin_gates_admission_independently_of_hold(self):
        pin = "c" * 40
        job = self.job("alpha", line="agent2", target="integration-agent2",
                       requires_verified={"agent1/batch": pin})
        manifest = self.manifest(job, group="fixture-agent2", lane="agent2",
                                 integration=str(self.root / "integration-agent2"), line_limits={"agent2": 1})
        self.state["group"] = manifest["group"]
        self.scheduler.path = self.path = self.path.parents[1] / "fixture-agent2/state.json"
        peer = self.path.parents[1] / "fixture-agent1/state.json"
        for phase, revision, expected in [(None, "", "missing"), ("working", "", "working"),
                                          ("verified", "b" * 40, "revision mismatch")]:
            if phase:
                flow.save_state(peer, dict(group="fixture-agent1", jobs={
                    "batch": flow.new_job() | dict(phase=phase, revision=revision)}))
            self.tick(manifest)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.state["refill"]["ready"], 0)
            self.assertIn(expected, self.state["scheduler"]["waiting_jobs"]["alpha"]["reason"])
        flow.save_state(peer, dict(group="fixture-agent1", jobs={
            "batch": flow.new_job() | dict(phase="verified", revision=pin)}))
        manifest["jobs"][0]["blocked"] = True
        self.tick(manifest)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.scheduler.heartbeat_snapshot(manifest)["upstream"]["alpha"][0]["status"], "verified")
        flow.save_state(peer, dict(group="fixture-agent1", jobs={}, archived_jobs={
            "batch": flow.new_job() | dict(phase="verified", revision=pin)}))
        manifest["jobs"][0]["blocked"] = False
        self.tick(manifest)
        self.assertEqual(self.phases()["alpha"], "working")

    def test_invalid_upstream_rejected(self):
        for ref, pin in [("../batch", "a" * 40), ("agent2/batch", "a" * 40), ("agent1/job", "bad")]:
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "requires_verified"):
                self.manifest(self.job("alpha", line="agent2", target="integration-agent2",
                                       requires_verified={ref: pin}), group="fixture-agent2", lane="agent2",
                              integration=str(self.root / "integration-agent2"), line_limits={"agent2": 1})

    def test_lane_startup_asks_for_missing_lead_without_stalling_work(self):
        lane = "agent2"
        checkout = self.root / "integration-agent2"
        self.git("-C", str(self.repository), "worktree", "add", "-b", checkout.name, str(checkout))
        self.manifest(group="fixture-agent2", integration=str(checkout), lane=lane, line_limits={lane: 1})
        self.assertNotIn("dedicated session", self.cli("--dry-run").stderr)
        result = self.cli("--once")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Which dedicated session should serve as DF-orc-1?", result.stderr)

    def test_empty_manifest_uses_checked_out_branch(self):
        self.git("-C", str(self.integration), "switch", "-c", "release")
        self.manifest()
        self.assertEqual(self.cli("--once").returncode, 0)
        self.assertEqual(flow.read_json(self.path)["target"], "release")

    def test_sync_checks_all_groups_again_after_preflight(self):
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "advance")
        run = {"events": [], "tasks": {"other": dict(writer_pending=True, current_attempt="other-1",
                                                      spec={"workspace": str(self.integration)})}}
        with patch.object(flow, "group_runs", side_effect=lambda r, d, g: [run] if g is None else []):
            self.tick(self.manifest())
        self.assertIn("active run", self.state["main_sync"]["reason"])

    def test_branch_switch_before_apply_cannot_redirect_sync(self):
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "advance")
        apply = flow.df_stage.apply_local_main

        def switch(path, *args):
            self.git("-C", str(path), "switch", "-c", "other")
            apply(path, *args)

        with patch.object(flow.df_stage, "apply_local_main", side_effect=switch):
            self.tick(self.manifest())
        self.assertIn("main_sync", self.state)
        for ref in ("other", "integration"):
            self.assertEqual(self.git("-C", str(self.integration), "rev-parse", ref).stdout,
                             self.git("-C", str(self.repository), "rev-parse", "main^").stdout)

    def test_sync_resolution_requires_exact_pins_and_complete_verification(self):
        pins = dict(head="a" * 40, main="b" * 40, revision="c" * 40)
        for invalid in (None, {}, pins | {"main": "main"}, pins | {"revision": "c" * 7}):
            with self.assertRaisesRegex(ValueError, "sync_resolution"):
                self.manifest(sync_resolution=invalid)
        with self.assertRaisesRegex(ValueError, "sync_resolution"):
            self.manifest(sync_resolution=pins, phases=["build", "verify"])

    def test_sync_transaction_rejects_main_move_after_final_preflight(self):
        before = self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "queued main")
        apply = flow.df_stage.apply_local_main

        def move_main(*args):
            self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "concurrent main")
            apply(*args)

        with patch.object(flow.df_stage, "apply_local_main", side_effect=move_main):
            self.tick(self.manifest())
        self.assertIn("main_sync", self.state)
        self.assertEqual(self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout, before)

    def test_idle_sync_rechecks_both_pins_after_preflight(self):
        manifest = self.manifest()
        before = self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "main before preflight")
        prepare = flow.df_stage.prepare_local_main

        def move_main(integration, head, main):
            revision = prepare(integration, head, main)
            self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "newer main")
            return revision

        with patch.object(flow.df_stage, "prepare_local_main", side_effect=move_main):
            self.tick(manifest)
        self.assertIn("moved during preflight", self.state["main_sync"]["reason"])
        self.assertEqual(self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout, before)
        self.tick(manifest)
        self.assertEqual(self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout,
                         self.git("-C", str(self.repository), "rev-parse", "main").stdout)
        self.assertNotIn("main_sync", self.state)

    def test_checkout_lock_lease_and_dispatch_exclude_sync(self):
        manifest = self.manifest()
        before = self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "main update")
        with flow.df_stage.staging_lock(self.integration):
            self.tick(manifest)
        self.assertIn("staging lock is busy", self.state["main_sync"]["reason"])
        peer = self.path.parents[1] / "peer" / "state.json"
        peer_state = {"group": "peer", "jobs": {}, "leases": {
            "lease": {"paths": ["assets"], "path_base": str(self.integration)},
        }}
        prepare = flow.df_stage.prepare_local_main

        def claim_lease(integration, head, main):
            revision = prepare(integration, head, main)
            with flow.flow_state_lock(self.path.parents[1]):
                flow.save_state(peer, peer_state)
            return revision

        with patch.object(flow.df_stage, "prepare_local_main", side_effect=claim_lease):
            self.tick(manifest)
        self.assertIn("leased by peer/lease", self.state["main_sync"]["reason"])
        self.assertEqual(self.scheduler.heartbeat_snapshot(manifest)["main_sync"], self.state["main_sync"])
        self.assertEqual(self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout, before)
        peer_state["leases"].clear()
        peer_state["jobs"]["run"] = flow.new_job() | {"phase": "check", "in_flight": "check",
                                                     "spec": {"cwd": str(self.integration)}}
        flow.save_state(peer, peer_state)
        self.tick(manifest)
        self.assertIn("work in flight on integration checkout for peer/run", self.state["main_sync"]["reason"])
        peer.unlink()
        self.tick(manifest)
        self.assertNotIn("main_sync", self.state)
        self.assertEqual(self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout,
                         self.git("-C", str(self.repository), "rev-parse", "main").stdout)

    def test_failed_preflight_backs_off_across_restart_for_same_tips(self):
        manifest = self.manifest()
        self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "main update")
        with patch.object(flow.df_stage, "prepare_local_main", side_effect=RuntimeError("preflight failed")) as prepare:
            self.tick(manifest)
            self.scheduler.state = flow.load_state(self.path, "fixture")
            self.tick(manifest)
            prepare.assert_called_once()
            self.git("-C", str(self.repository), "commit", "--allow-empty", "-m", "new main tip")
            self.tick(manifest)
            self.assertEqual(prepare.call_count, 2)

    def test_finish_only_selected_blocked_attempt(self):
        manifest = self.manifest(self.job("alpha"), finish_drafts={"alpha": 1})
        self.tick(manifest)
        record = self.state["jobs"]["alpha"]
        record.update(phase="blocked", reason="worktree is not clean: draft")
        self.tick(manifest)
        self.assertEqual(self.calls[-1], ("alpha", "repair"))
        record = self.state["jobs"]["alpha"]
        self.assertEqual(record["attempt"], 2)
        record.update(phase="blocked", reason="worktree is not clean: draft")
        self.tick(manifest)
        self.assertEqual(self.phases()["alpha"], "blocked")
        with self.assertRaises(ValueError):
            self.manifest(self.job("alpha"), finish_drafts={"alpha": 3})

    def test_manifest_validation_and_read_only_preview(self):
        self.manifest(self.job("alpha", target="main"), self.job("beta", depends_on=["alpha"]))
        result = self.cli("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Would ready alpha", result.stdout)
        self.assertIn("Wait beta (awaiting verified dependencies: alpha)", result.stdout)
        self.assertFalse(self.registry.root.exists())
        self.assertFalse(self.docs.exists())
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            self.manifest(self.job("alpha", depends_on=["beta"]), self.job("beta", depends_on=["alpha"]))
        with self.assertRaisesRegex(ValueError, "unknown dependencies"):
            self.manifest(self.job("alpha", depends_on=["missing"]))
        with self.assertRaisesRegex(ValueError, "overlapping worktree"):
            self.manifest(self.job("alpha"), self.job("beta", cwd=str(self.root / "alpha")))
        self.manifest(self.job("alpha"), integration=str(self.repository))
        self.assertIn("must be a linked worktree", self.cli("--dry-run").stderr)
        with self.assertRaisesRegex(ValueError, "single state-directory"):
            self.manifest(self.job("alpha"), group="../escape")

    def test_repair_for_is_optional_pinned_and_names_another_job(self):
        owner, repair = self.job("m012-frame"), self.job("steam-fix")
        manifest = self.manifest(repair, owner)
        saved = flow.identity(manifest["jobs"][0])
        self.assertNotIn("repair_for", saved)
        for value in (None, True, 12, [], {}, "", " m012-frame", "../m012-frame", "missing", "steam-fix"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "repair_for"):
                self.manifest(repair | {"repair_for": value}, owner)
        manifest = self.manifest(repair | {"repair_for": "m012-frame"}, owner)
        self.assertEqual(flow.identity(manifest["jobs"][0]), saved | {"repair_for": "m012-frame"})
        self.state["jobs"]["steam-fix"] = flow.new_job() | {
            "phase": "working", "spec": flow.identity(manifest["jobs"][0])}
        with self.assertRaisesRegex(ValueError, "execution fields of active job steam-fix"):
            flow.validate_reload(self.manifest(repair, owner), "integration", self.state)

    def test_reviewed_backlog_limits_are_opt_in_and_require_a_line_limit(self):
        self.assertNotIn("reviewed_backlog_limits", self.manifest())
        for value in (0, 1, 2):
            manifest = self.manifest(line_limits={"agent1": 4}, reviewed_backlog_limits={"agent1": value})
            self.assertEqual(manifest["reviewed_backlog_limits"], {"agent1": value})
        for value in (None, 1, {"agent2": 1}, {"agent1": -1}, {"agent1": True}, {"agent1": 1.0}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "reviewed_backlog_limits"):
                self.manifest(line_limits={"agent1": 4}, reviewed_backlog_limits=value)

    def test_orchestrator_cap_and_omitted_default(self):
        self.manifest_path.write_text(json.dumps(dict(group="fixture", integration=str(self.integration), jobs=[])))
        self.assertEqual(flow.read_manifest(self.manifest_path)["cap"], 12)
        for cap in (1, 12, 15, 23):
            with self.subTest(cap=cap):
                manifest = self.manifest(cap=cap)
                self.assertEqual(manifest["cap"], cap)
                self.assertEqual(manifest["refill_at"], cap // 4)
        self.assertEqual(self.manifest(cap=15, refill_at=15)["refill_at"], 15)
        with self.assertRaisesRegex(ValueError, "refill_at"):
            self.manifest(cap=15, refill_at=16)
        self.manifest(self.job("alpha"), cap=15)
        result = self.cli("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cap 15", result.stdout)
        self.assertFalse(self.registry.root.exists())
        for cap in (0, True, 15.0, "15", -1):
            with self.subTest(cap=cap), self.assertRaisesRegex(ValueError, "positive integer"):
                self.manifest(cap=cap)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.manifest(cap=None)
        result = self.cli("--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("positive integer", result.stderr)

    def test_integration_batch_size_defaults_to_one_and_caps_at_ten(self):
        self.assertEqual(self.manifest()["integration_batch_size"], 1)
        self.assertEqual(self.manifest(integration_batch_size=10)["integration_batch_size"], 10)
        for value in (0, 11, True, 2.0, "2", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "integration_batch_size"):
                self.manifest(integration_batch_size=value)

    def test_role_settings_are_validated_and_pinned_only_when_supplied(self):
        for role in ("worker", "reviewer"):
            for options in ({"model": "unknown"}, {"effort": []}, {"model": "gpt-6-luna", "effort": "xhigh"},
                            {"model": "gpt-6-luna", "effort": "max"}, {"model": "gpt-6.2-sol", "effort": "medium"},
                            {"model": "gpt-6.3-astra", "effort": "bogus"}, {"model": []}):
                fields = {f"{role}_{key}": value for key, value in options.items()}
                with self.assertRaisesRegex(ValueError, f"invalid {role}_"):
                    self.manifest(self.job("alpha", **fields))
        before = flow.identity(self.manifest(self.job("alpha"))["jobs"][0])
        settings = dict(worker_model="gpt-6-luna", worker_effort="high",
                        reviewer_model="gpt-6.2-sol", reviewer_effort="xhigh")
        after = flow.identity(self.manifest(self.job("alpha", **settings))["jobs"][0])
        self.assertTrue(before.keys().isdisjoint(settings))
        self.assertEqual(after, before | settings)

    def test_role_runtimes_pin_effective_provider_and_preserve_legacy_codex_identity(self):
        old = flow.identity(self.manifest(self.job("alpha"))["jobs"][0])
        for role in ("worker", "reviewer"):
            key = f"{role}_runtime"
            defaults = {key: "claude"}
            self.state["jobs"]["alpha"] = flow.new_job() | {"phase": "working", "spec": old}
            candidate = self.manifest(self.job("alpha"), **defaults)
            with self.assertRaisesRegex(ValueError, "execution fields of active job alpha"):
                flow.validate_reload(candidate, "integration", self.state)
            inherited = candidate["jobs"][0]
            self.assertEqual(flow.identity(inherited), old | defaults | {f"{role}_model": "sonnet"})
            candidate = self.manifest(self.job("alpha", **{key: "codex"}), **defaults)
            flow.validate_reload(candidate, "integration", self.state)
            pinned = candidate["jobs"][0]
            self.assertEqual(flow.identity(pinned), old)
            with self.assertRaisesRegex(ValueError, key):
                self.manifest(self.job("alpha"), **{key: "claude-api"})
            for fields in ({key: "unknown"}, {f"{role}_model": "gpt-6-luna"}, {f"{role}_effort": "xhigh"}):
                with self.assertRaisesRegex(ValueError, f"invalid {role}_"):
                    self.manifest(self.job("alpha", **fields), **defaults)

    def test_claude_model_defaults_preserve_active_sonnet_with_job_pins(self):
        for role in ("worker", "reviewer"):
            with self.subTest(role=role):
                runtime = f"{role}_runtime"
                model = f"{role}_model"
                settings = {runtime: "claude"}
                original = self.manifest(self.job("alpha"), **settings)["jobs"][0]
                self.state["jobs"]["alpha"] = flow.new_job() | {
                    "phase": "working", "spec": flow.identity(original),
                }
                settings[model] = "opus"
                candidate = self.manifest(self.job("alpha"), **settings)
                with self.assertRaisesRegex(ValueError, "execution fields of active job alpha"):
                    flow.validate_reload(candidate, "integration", self.state)
                pinned = self.manifest(self.job("alpha", **{model: "sonnet"}), self.job("beta"),
                                       self.job("gamma", **{runtime: "codex"}), **settings)
                flow.validate_reload(pinned, "integration", self.state)
                self.assertEqual(pinned["jobs"][1][model], "opus")
                self.assertNotIn(model, pinned["jobs"][2])
                for fields in ({f"{role}_effort": "xhigh"}, {f"{role}_effort": "medium"}):
                    with self.assertRaisesRegex(ValueError, f"invalid {role}_effort for opus"):
                        self.manifest(self.job("beta", **fields), **settings)
                with self.assertRaisesRegex(ValueError, f"invalid {model}"):
                    self.manifest(**(settings | {model: "unknown"}))
                with self.assertRaisesRegex(ValueError, f"invalid {model}"):
                    self.manifest(self.job("beta", **{model: "opus"}))

    def test_worker_retry_manifest_requires_a_known_job_at_an_attempt_below_the_cap(self):
        options = {"alpha": 1}
        self.assertEqual(self.manifest(self.job("alpha"), max_attempts=2,
                                       retry_workers=options)["retry_workers"], options)
        for value in ({"alpha": True}, {"alpha": 2}, {"alpha": 0}, {"alpha": "1"}, {"missing": 1}, [1], None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid retry_workers"):
                self.manifest(self.job("alpha"), max_attempts=2, retry_workers=value)

    def test_rereview_manifest_authorizes_a_known_job_at_an_exact_attempt(self):
        options = {"alpha": 2}
        self.assertEqual(self.manifest(self.job("alpha"), max_attempts=2,
                                       rereview_candidates=options)["rereview_candidates"], options)
        for value in ({"alpha": True}, {"alpha": 3}, {"alpha": 0}, {"alpha": "2"}, {"missing": 1}, [2], None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid rereview_candidates"):
                self.manifest(self.job("alpha"), max_attempts=2, rereview_candidates=value)

    def test_blocked_rereview_requires_independence_dependencies_and_certain_dispatch(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta", depends_on=["alpha"]),
                                 rereview_candidates={"beta": 1})
        beta = manifest["jobs"][1]
        self.state["jobs"].update(alpha=flow.new_job(), beta=flow.new_job())
        alpha, record = self.state["jobs"].values()
        alpha.update(phase="blocked")
        record.update(phase="blocked", reason="review requested repair; retry limit reached", attempt=1,
                      spec=flow.identity(beta))
        self.tick(manifest)
        alpha.update(phase="verified")
        for changes in ({"independent": False}, {"blocked": True}, {"outcome": "changed"}):
            original = beta.copy()
            beta.update(changes)
            self.tick(manifest)
            beta.clear()
            beta.update(original)
        record["uncertain_dispatch"] = True
        self.tick(manifest)
        self.assertEqual(record["phase"], "blocked")
        self.assertNotIn("rereviewed_attempt", record)
        self.assertEqual(self.calls, [])

    def test_integration_cannot_be_a_remote_default_branch(self):
        self.manifest(self.job("alpha"))
        self.git("-C", str(self.repository), "update-ref", "refs/remotes/origin/integration", "HEAD")
        self.git("-C", str(self.repository), "symbolic-ref", "refs/remotes/origin/HEAD",
                 "refs/remotes/origin/integration")
        result = self.cli("--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("non-default local branch", result.stderr)

    def test_shared_df_pool_lock_and_read_only_preview(self):
        self.manifest(self.job("alpha"))
        with flow.controller_lock(self.registry, "fixture"):
            result = self.cli("--once")
            self.assertEqual(result.returncode, 1)
            self.assertIn("another controller", result.stderr)
            self.assertEqual(self.cli("--dry-run").returncode, 0)
            pool_config = flow.read_json(self.manifest_path)
            del pool_config["integration"]
            self.manifest_path.write_text(json.dumps(pool_config))
            pool = subprocess.run([sys.executable, "-B", str(KIT / "df-pool"), str(self.manifest_path), "--once"],
                                  env=self.env, cwd=self.root, text=True, capture_output=True, timeout=10)
            self.assertIn("another controller", pool.stderr)
        self.assertFalse(self.path.exists())

    def test_stage_recovery_rechecks_failed_owner_and_preserves_staged_leases(self):
        manifest = self.manifest(self.job("owner", line="agent1", target="integration-agent1"),
                                 group="fixture-agent1", lane="agent1", line_limits={"agent1": 1},
                                 integration=str(self.root / "integration-agent1"))
        self.scheduler.manifest_path = self.manifest_path
        ident = "a" * 32
        owner = dict(phase="blocked", reason="owner: pwq failed: timeout", job_id=ident,
                     revision="e" * 40, updated=1, attempt=1)
        followers = {f"queued{i}": dict(owner, phase="stage", reason="") for i in range(6)}
        journal = dict(covered={"owner": flow.escalation_fingerprint(owner)}, request=dict(status="delivered"))
        self.state.update(group=manifest["group"], stage_owner="owner", escalation=journal,
                          jobs=followers | {"owner": owner}, leases={name: {} for name in followers})
        self.enterContext(patch.dict(os.environ, DF_ESCALATION_HOOK="/test"))
        self.enterContext(patch.object(flow.channel_relay, "status", return_value={"bound": True}))
        self.enterContext(patch.object(flow.credit_wait, "status", return_value=[]))
        hook = self.enterContext(patch.object(flow, "hook_result", return_value=0))
        incident = dict(key="b" * 32, lead="c" * 32, issue={"blocked_stage_id": ident}, wake_at=int(flow.time.time()))
        path = self.registry.root / "supervisors" / "fixture.json"
        path.parent.mkdir(parents=True)
        flow.durable_json(path, {"agent1": incident})
        beat = self.scheduler.heartbeat_snapshot(manifest)
        self.assertEqual(beat["blocked_stage_id"], ident)
        self.assertIsNone(self.scheduler.heartbeat_snapshot(manifest, "slow")["blocked_stage_id"])
        for obj, change in [(owner, {"job_id": "d" * 32}), (owner, {"reason": "unrelated"}),
                            (manifest["jobs"][0], {"blocked": True}), (manifest["jobs"][0], {"approved": False}),
                            (journal["request"], {"status": "uncertain"}), (followers["queued0"], {"phase": "working"}),
                            (self.state["leases"], {"unknown": {}}), (owner, {"in_flight": "verify"})]:
            with patch.dict(obj, change):
                self.assertIsNone(self.scheduler.heartbeat_snapshot(manifest)["blocked_stage_id"])
                self.scheduler.recover_idle(manifest, beat)
        hook.assert_not_called()
        self.scheduler.recover_idle(manifest, beat)
        restored = flow.read_json(self.path)
        self.assertEqual(restored["leases"], {name: {} for name in followers})
        self.assertEqual(restored["jobs"]["owner"]["stage_recovery"]["status"], "delivered")
        restarted = flow.Flow(self.path, restored, self.registry, self.docs, manifest_path=self.manifest_path)
        restarted.recover_idle(manifest, restarted.heartbeat_snapshot(manifest))
        hook.assert_called_once_with("/test", dict(event="escalation", group="fixture-agent1",
                                                  id=incident["key"], stage_for=ident, blockers=[]))

    def test_private_idle_recovery_rechecks_authority_and_never_replays_uncertain_delivery(self):
        manifest = self.manifest(group="fixture-agent1", lane="agent1", line_limits={"agent1": 1},
                                 integration=str(self.root / "integration-agent1"))
        self.scheduler.manifest_path = self.manifest_path
        ident = "a" * 32
        request = dict(id=ident, ready=0, status="delivered")
        self.state.update(group=manifest["group"], refill=request)
        incident = dict(key="b" * 32, lead="c" * 32, issue={"idle_refill_id": ident}, wake_at=100)
        path = self.registry.root / "supervisors" / "fixture.json"
        path.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, DF_REFILL_HOOK="/test", DF_ESCALATION_HOOK="/test"))
        clock = self.enterContext(patch.object(flow.time, "time", return_value=101))
        status = self.enterContext(patch.object(flow.channel_relay, "status", return_value={"bound": True}))
        credits = self.enterContext(patch.object(flow.credit_wait, "status", return_value=[]))
        hook = self.enterContext(patch.object(flow, "hook_result", side_effect=[75, 2]))

        def check():
            self.scheduler.recover_idle(manifest, self.scheduler.heartbeat_snapshot(manifest))

        check()
        for change in ({"wake_at": 102}, {"wake_at": -300}, {"issue": {}}, {"lead": "bad"}):
            flow.durable_json(path, {"agent1": incident | change})
            check()
        flow.durable_json(path, {"agent1": incident})
        path.chmod(0o644)
        check()
        path.chmod(0o600)
        status.return_value = {"bound": False}
        check()
        status.return_value = {"bound": True}
        credits.return_value = [{"scope": "supervisor", "reset": 150, "estimate": False, "notice": None}]
        check()
        credits.return_value = []
        self.state["leases"] = {"other": {}}
        check()
        self.state["leases"] = {}
        original = self.manifest_path.read_bytes()
        self.manifest_path.write_text("{}")
        check()
        self.manifest_path.write_bytes(original)
        hook.assert_not_called()
        check()
        hook.assert_called_once_with("/test", dict(event="escalation", group="fixture-agent1",
                                                  id=incident["key"], recovery_for=ident, blockers=[]))
        check()
        self.assertEqual(hook.call_count, 1)
        clock.return_value = 161
        check()
        self.scheduler.state = flow.load_state(self.path, manifest["group"])
        clock.return_value = 250
        check()
        self.assertEqual(hook.call_count, 2)
        self.assertEqual(request["recovery"]["status"], "uncertain")
        self.assertEqual(request["status"], "delivered")

        # A new refill gets a separate wake, including across controller restarts.
        new_id = "d" * 32
        self.scheduler.state["refill"] = dict(id=new_id, ready=0, status="delivered")
        flow.durable_json(path, {"agent1": incident | dict(key="e" * 32, issue={"idle_refill_id": new_id})})
        hook.side_effect = [0]
        check()
        self.scheduler.state = flow.load_state(self.path, manifest["group"])
        check()
        self.assertEqual(hook.call_count, 3)
        self.assertEqual(self.scheduler.state["refill"]["recovery"]["status"], "delivered")

    def test_refill_low_water_restart_and_rearm(self):
        log = self.root / "notices"
        hook = self.root / "notify"
        hook.write_text(f"#!/bin/sh\ncat >> '{log}'\necho >> '{log}'\n")
        hook.chmod(0o755)
        with patch.dict(os.environ, DF_REFILL_HOOK=str(hook)), patch.object(
                flow, "admission", return_value=(12, 0, set(), set())):
            empty = self.manifest()
            self.scheduler.dry_run = True
            self.tick(empty)
            self.assertFalse(log.exists())
            self.scheduler.dry_run = False
            self.tick(empty)
            self.scheduler.state = flow.load_state(self.path, "fixture")
            self.tick(empty)
            self.assertEqual(len(log.read_text().splitlines()), 1)
            self.assertEqual(self.scheduler.heartbeat_snapshot(empty)["idle_refill_id"],
                             json.loads(log.read_text())["id"])
            jobs = [self.job(name) for name in ("alpha", "beta", "gamma", "delta")]
            self.tick(self.manifest(*jobs))
            self.assertNotIn("refill", self.scheduler.state)
            jobs[0]["approved"] = False
            jobs[1]["depends_on"] = ["alpha"]
            self.tick(self.manifest(*jobs))
            notices = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual([n["ready"] for n in notices], [0, 2])
            self.assertNotEqual(notices[0]["id"], notices[1]["id"])
            self.assertEqual(self.scheduler.state["refill"]["status"], "delivered")
            self.tick(self.manifest(*jobs, refill_at=None))
            self.assertNotIn("refill", self.scheduler.state)

    def test_small_topup_rearms_once_below_half_after_restart(self):
        with patch.dict(os.environ, DF_REFILL_HOOK="/fake"), patch.object(
                flow, "hook_result", return_value=0) as run, patch.object(
                flow, "admission", return_value=(11, 0, set(), set())) as admission:
            self.tick(self.manifest())
            first = self.state["refill"]["id"]
            manifest = self.manifest(self.job("alpha"), self.job("beta", depends_on=["alpha"]))
            self.tick(manifest)
            self.assertEqual(self.state["refill"]["id"], first)
            self.assertEqual(run.call_count, 1)
            self.scheduler.state = flow.load_state(self.path, "fixture")
            admission.return_value = (5, 1, set(), set())
            self.tick(manifest)
            self.assertEqual(self.scheduler.state["refill"]["id"], first)
            admission.return_value = (5, 0, set(), set())
            self.tick(manifest)
            self.assertNotEqual(self.scheduler.state["refill"]["id"], first)
            self.tick(manifest)
            self.assertEqual(run.call_count, 2)

    def test_refill_odd_cap_uses_exact_half(self):
        manifest = self.manifest(cap=15)
        with patch.dict(os.environ, DF_REFILL_HOOK="/fake"), patch.object(
                flow, "hook_result", return_value=0) as run, patch.object(
                flow, "admission", return_value=(7, 1, set(), set())) as admission:
            self.tick(manifest)
            self.state["refill"]["replenished"] = True
            self.tick(manifest)
            self.assertEqual(run.call_count, 1)
            admission.return_value = (7, 0, set(), set())
            self.tick(manifest)
            self.tick(manifest)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[1]["cap"], 15)

    def test_verified_delivery_with_unmatched_start_allows_refill_to_rearm(self):
        manifest = self.manifest(cap=2)
        job = self.job("gesture-order")
        store = RunStore(self.docs / "gesture-order-factory" / "run")
        delivery = {"adapter": "files", "source": str(self.root / "source"),
                    "destination": str(self.root / "destination"), "expected_base": None}
        store.append({"type": "init", "project": {
            "id": job["name"], "name": job["name"], "outcome": job["outcome"], "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "project_group": {"id": "fixture", "name": "fixture"},
            "tasks": [{"id": job["name"], "depends_on": [], "checks": ["test"], "workspace": job["cwd"],
                       "artifacts": ["result"], "delivery": delivery}],
        }})
        attempt = {"task_id": job["name"], "attempt_id": "first"}
        store.append(attempt | {"type": "claim", "worker": "writer"})
        for launch_id, role in (("worker", "worker"), ("reviewer", "reviewer")):
            store.append(attempt | {"type": "progress", "message": "Launch started",
                                    "launch": {"id": launch_id, "role": role, "phase": "start"}})
        candidate = attempt | {"identity": "candidate"}
        evidence = {"check_id": "test", "candidate_identity": "candidate", "method": "test",
                    "result": "pass", "reference": "test result", "source": "fixture", "timestamp": "now"}
        store.append(candidate | {"type": "candidate", "evidence": [evidence]})
        store.append(candidate | {"type": "review", "reviewer": "reviewer", "decision": "accept",
                                  "checks": {"test": "pass"}, "delivery": delivery})
        store.append(candidate | {"type": "approve", "approver": "operator", "delivery": delivery})
        store.begin_delivery(job["name"])

        self.state["refill"] = dict(id="previous", status="delivered", replenished=True, ready=0, threshold=0)
        with patch.dict(os.environ, DF_REFILL_HOOK="/fake"), patch.object(
                flow, "hook_result", return_value=0) as run:
            self.assertIn("2 active, 0 pending writers", self.tick(manifest)[0])
            self.assertEqual(self.state["refill"]["id"], "previous")
            run.assert_not_called()

            store.finish_delivery(job["name"], {"status": "delivered", "identity": "candidate",
                                               "destination": delivery["destination"],
                                               "promoted_identity": "candidate"}, verify=lambda receipt: True)
            journal = store.journal.read_bytes()
            self.assertIn("2 active", self.tick(manifest)[0])
            handoffs = self.docs / "gesture-order-factory" / "handoffs"
            handoffs.mkdir(exist_ok=True)
            with (handoffs / ".launch-first.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertIn("2 active", self.tick(manifest)[0])
                run.assert_not_called()
            self.state["jobs"][job["name"]] = flow.new_job() | {
                "phase": "blocked", "uncertain_dispatch": True, "spec": flow.identity(job),
            }
            self.assertIn("0 active, 1 pending writers", self.tick(manifest)[0])
            self.assertEqual(self.state["refill"]["id"], "previous")
            run.assert_not_called()
            del self.state["jobs"][job["name"]]

            self.assertIn("0 active, 0 pending writers", self.tick(manifest)[0])
            self.assertNotEqual(self.state["refill"]["id"], "previous")
            self.assertEqual(self.state["refill"]["status"], "delivered")
            self.tick(manifest)
            run.assert_called_once()
            self.assertEqual(store.journal.read_bytes(), journal)

        preview = self.cli("--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("0 active, 0 pending writers", preview.stdout)

    def test_capacity_waiting_review_and_repair_count_as_reserve(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"))
        self.tick(manifest)
        self.state["jobs"]["alpha"]["phase"] = "review"
        self.state["jobs"]["beta"]["phase"] = "repair"
        with patch.object(flow, "admission", return_value=(12, 0, set(), set())):
            self.tick(manifest)
        self.assertEqual(self.state["refill"]["ready"], 2)

    def test_refill_hook_busy_retries_and_ambiguous_result_stops(self):
        manifest = self.manifest()
        with patch.dict(os.environ, DF_REFILL_HOOK="/test/notify"), patch.object(
                flow, "hook_result", side_effect=[75, 2]) as run:
            self.tick(manifest)
            self.tick(manifest)
            self.assertEqual(run.call_count, 1)
            self.scheduler.state["refill"]["retry_at"] = 0
            self.tick(manifest)
            self.tick(manifest)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(self.scheduler.state["refill"]["status"], "uncertain")

    def test_pool_admission_includes_active_reviewers_pending_writers_and_existing_runs(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"), self.job("gamma"), cap=3)
        tasks = {
            "manual": dict(writer_pending=True, current_attempt="manual-1",
                           spec={"workspace": str(self.root / "manual")}),
            "alpha": dict(writer_pending=False, current_attempt="alpha-1",
                          spec={"workspace": str(self.root / "alpha")}),
        }
        run = {"events": [{"type": "progress", "task_id": "alpha", "attempt_id": "alpha-1", "launch": {
            "id": "reviewer", "role": "reviewer", "phase": "start"}}], "tasks": tasks}
        with patch.object(flow, "group_runs", return_value=[run]):
            summary = self.tick(manifest)
            self.assertIn("1 active, 1 pending writers, cap 3", summary[0])
            self.assertEqual(self.phases(), {"alpha": "ready", "beta": "working", "gamma": "ready"})
            self.assertEqual(self.scheduler.state["jobs"]["alpha"]["reason"], "existing run alpha")
            self.actions.advance = lambda manifest, job, state: {}
            self.tick(manifest)
            self.assertEqual(self.phases()["gamma"], "ready")

    def test_fifteen_slots_are_shared_by_workers_and_reviewers(self):
        writers = [self.job(f"writer-{index}") for index in range(12)]
        manifest = self.manifest(*writers, self.job("reviewer"), self.job("waiting"), cap=15, refill_at=None)
        self.state["jobs"]["reviewer"] = flow.new_job() | {"phase": "review", "attempt": 1}
        with patch.object(flow, "admission", return_value=(1, 1, set(), set())):
            messages = self.tick(manifest)
        self.assertEqual(self.calls, [("reviewer", "review")] + [(job["name"], "ready") for job in writers])
        self.assertEqual(self.phases()["reviewer"], "reviewing")
        self.assertEqual(self.phases()["waiting"], "ready")
        self.assertIn("Wait waiting (worker and reviewer capacity is full)", messages)

    def test_existing_review_repair_or_retry_gets_the_only_slot_before_new_work(self):
        manifest = self.manifest(self.job("fresh"), self.job("current"), cap=1, refill_at=None)
        for phase in ("review", "repair", "ready"):
            with self.subTest(phase=phase), patch.object(flow, "admission", return_value=(0, 0, set(), set())):
                self.state["jobs"] = {"current": flow.new_job() | {"phase": phase, "attempt": 1}}
                self.calls.clear()
                self.tick(manifest)
                self.assertEqual(self.calls, [("current", phase)])
                self.assertEqual(self.phases()["fresh"], "ready")

    def test_checkout_retry_releases_lease_and_waits_across_restart(self):
        manifest = self.manifest(self.job("alpha", line="fixture"), cap=1, max_attempts=1, refill_at=None)
        reason = "source checkout busy; waiting for one automatic handoff retry"
        self.tick(manifest)
        self.assertIn("alpha", self.state["leases"])

        def actions(manifest, job, state):
            record = state["jobs"]["alpha"]
            if record["phase"] == "working":
                return {"phase": "ready", "reason": reason, "checkout_retry_at": 115}
            self.assertEqual(record["attempt"], 1)
            self.assertEqual(record["checkout_retry_at"], 115)
            return self.stub(manifest, job, state)

        self.actions.advance = actions
        with patch.object(flow.time, "time", return_value=100):
            messages = self.tick(manifest)
        self.assertIn(f"Wait alpha ({reason})", messages)
        self.assertIn("fixture: 0 active, 0 pending writers, cap 1", messages)
        self.assertEqual(self.state["leases"], {})
        self.assertEqual(self.calls, [("alpha", "ready")])
        self.assertNotIn("escalation", self.state)

        self.scheduler = flow.Flow(self.path, flow.load_state(self.path, "fixture"), self.registry, self.docs)
        with patch.object(flow.time, "time", return_value=114):
            self.tick(manifest)
        self.assertEqual(self.calls, [("alpha", "ready")])
        with patch.object(flow.time, "time", return_value=115):
            self.tick(manifest)
        self.assertEqual(self.calls, [("alpha", "ready"), ("alpha", "ready")])
        state = self.scheduler.state
        self.assertEqual(state["jobs"]["alpha"]["attempt"], 1)
        self.assertEqual(state["jobs"]["alpha"]["phase"], "working")
        self.assertIn("alpha", state["leases"])

    def test_completed_check_can_use_free_reviewer_slot_in_the_same_pass(self):
        manifest = self.manifest(self.job("fresh"), self.job("current"), cap=1, refill_at=None)
        self.state["jobs"]["current"] = flow.new_job() | {"phase": "checking", "attempt": 1}
        with patch.object(flow, "admission", return_value=(0, 0, set(), set())):
            self.tick(manifest)
        self.assertEqual(self.calls, [("current", "checking"), ("current", "review")])
        self.assertEqual(self.phases(), {"current": "reviewing", "fresh": "ready"})

    def test_passed_review_can_stage_in_the_same_pass(self):
        manifest = self.manifest(self.job("alpha"))
        self.state["jobs"]["alpha"] = flow.new_job() | {"phase": "reviewing"}

        self.tick(manifest)

        self.assertEqual(self.calls, [("alpha", "reviewing"), ("alpha", "stage")])
        self.assertEqual(self.phases(), {"alpha": "verify"})
        self.assertEqual(self.state["stage_owner"], "alpha")

    def test_completed_verification_phase_can_submit_next_phase_in_the_same_pass(self):
        manifest = self.manifest(self.job("current"), self.job("waiting"), phases=["build", "test"])
        self.state["jobs"]["current"] = flow.new_job() | {"phase": "verifying", "attempt": 1}
        self.state["jobs"]["waiting"] = flow.new_job() | {"phase": "stage", "attempt": 1}
        self.state["stage_owner"] = "current"

        def verify(manifest, job, state):
            if state["jobs"]["current"]["phase"] == "verifying":
                self.calls.append(("current", "verifying"))
                return {"phase": "verify", "phase_index": 1, "reason": ""}
            self.assertEqual(state["jobs"]["current"]["phase_index"], 1)
            self.assertEqual(flow.read_json(self.path)["jobs"]["current"]["in_flight"], "verify")
            return self.stub(manifest, job, state)

        self.stage.advance = verify
        self.tick(manifest)
        self.assertEqual(self.calls, [("current", "verifying"), ("current", "verify")])
        self.assertEqual(self.phases(), {"current": "verifying", "waiting": "stage"})
        self.assertEqual(self.state["stage_owner"], "current")

    def test_verified_dependency_and_restart_during_serial_staging(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"), self.job("gamma", depends_on=["alpha"]))
        for _ in range(5):
            self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "verify", "beta": "stage", "gamma": "ready"})
        self.assertEqual(self.scheduler.state["stage_owner"], "alpha")
        state = flow.load_state(self.path, "fixture")
        self.scheduler = flow.Flow(self.path, state, self.registry, self.docs)
        self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "verifying", "beta": "stage", "gamma": "ready"})
        self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "verified", "beta": "verify", "gamma": "working"})
        self.assertEqual(self.scheduler.state["stage_owner"], "beta")
        self.assertEqual(self.scheduler.state["jobs"]["alpha"]["attempt"], 1)
        self.assertEqual(self.calls.count(("alpha", "stage")), 1)

    def test_optional_sync_observes_saved_terminal_snapshot(self):
        manifest = self.manifest(self.job("alpha", id="B001"), todo=str(self.integration / "todo.md"))
        for _ in range(7):
            self.tick(manifest)
        self.assertEqual(self.synced, ["verified"])

    def test_lease_denial_and_bounded_repair(self):
        manifest = self.manifest(self.job("alpha", resources={"gpu": True}),
                                 self.job("beta", resources={"gpu": True}), max_attempts=2)

        def reason(manifest, job, state, **kwargs):
            return "GPU leased" if any(name != job["name"] for name in state.get("leases", {})) else ""

        def actions(manifest, job, state):
            if state["jobs"][job["name"]]["phase"] == "working":
                self.assertIn(job["name"], state["leases"])
                return {"phase": "repair", "reason": "retry"}
            return self.stub(manifest, job, state)

        self.resources.reason = reason
        self.actions.advance = actions
        for _ in range(3):
            self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "working"})
        self.assertEqual(self.scheduler.state["jobs"]["alpha"]["attempt"], 2)
        self.assertEqual(self.scheduler.state["jobs"]["alpha"]["reason"], "attempt limit reached")
        self.assertEqual(self.scheduler.state["leases"], {"beta": {"resources": {"gpu": True}}})

    def test_failed_verification_holds_integration_slot(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"))

        def advance(manifest, job, state):
            if state["jobs"][job["name"]]["phase"] == "verifying":
                return {"phase": "repair", "reason": "queued gate failed"}
            return self.stub(manifest, job, state)

        self.stage.advance = advance
        for _ in range(10):
            self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "stage"})
        self.assertEqual(self.scheduler.state["stage_owner"], "alpha")
        self.assertEqual(self.scheduler.state["jobs"]["alpha"]["reason"], "queued gate failed")

    def text_hold(self, age=0):
        since = flow.datetime.fromtimestamp(flow.time.time() - age).astimezone().isoformat(timespec="seconds")
        return dict(by="agent1", since=since, reason="Caption spacing", until="impact threshold",
                    defer_text=dict(issue="M023", proof="Walk 42 confirms completion and reward"))

    def test_impact_diamond_defers_once_and_keeps_real_dependencies(self):
        hold = self.text_hold()
        manifest = self.manifest(self.job("alpha", blocked=hold),
                                 self.job("left", depends_on=["alpha"]),
                                 self.job("right", depends_on=["alpha"]),
                                 self.job("last", depends_on=["left", "right"]))
        self.tick(manifest)
        self.assertEqual(self.calls, [("alpha", "ready")])
        self.assertEqual(manifest["jobs"][0]["blocked"], hold)
        saved = flow.load_state(self.path, "fixture")
        entry, = saved["deferred_text"].values()
        self.assertEqual(entry["impact"]["score"], 3)
        self.assertEqual(entry["priority"], "low")
        self.assertEqual(entry["hold"], hold)
        job = manifest["jobs"][0]
        self.assertFalse(flow.effective_job(job, saved)["blocked"])
        changed = job | {"blocked": hold | {"reason": "Needs further review"}}
        self.assertEqual(flow.effective_job(changed, saved), changed)
        self.scheduler.state = saved
        self.tick(manifest)
        self.assertEqual(len(saved["deferred_text"]), 1)
        self.assertEqual(self.calls[-1], ("alpha", "working"))

    def test_impact_age_only_applies_to_reviewed_text(self):
        hold = self.text_hold(1810)
        manual = {k: v for k, v in hold.items() if k != "defer_text"}
        manifest = self.manifest(self.job("manual", blocked=manual), self.job("fresh", blocked=self.text_hold()),
                                 self.job("denied", blocked=hold, approved=False),
                                 self.job("dependent", blocked=hold, depends_on=["manual"]),
                                 self.job("alone", blocked=hold), self.job("alpha", blocked=hold),
                                 self.job("next", depends_on=["alpha"]))
        self.tick(manifest)
        self.assertEqual(self.calls, [("alpha", "ready")])
        self.assertEqual(len(self.state["deferred_text"]), 1)
        for bad in (hold | {"until": "human review"}, hold | {"defer_text": {}},
                    hold | {"defer_text": dict(issue="M023", proof="")}):
            with self.assertRaisesRegex(ValueError, "defer_text"):
                self.manifest(self.job("alpha", blocked=bad))

    def test_impact_counts_same_lane_path_wait_only_while_leased(self):
        manifest = self.manifest(self.job("alpha"), self.job("next"),
                                 self.job("last", depends_on=["next"]))
        self.state["scheduler"] = dict(waiting_jobs={"next": dict(
            phase="ready", reason="waiting for overlapping job paths held by alpha")})
        self.state["leases"] = {"alpha": {}}
        report = flow.impact.assess(manifest, self.state, self.root, "alpha")
        self.assertEqual(report["score"], 2)
        self.state["leases"].clear()
        self.assertEqual(flow.impact.assess(manifest, self.state, self.root, "alpha")["score"], 0)

    def test_impact_peer_wait_age_and_dry_run(self):
        hold = self.text_hold()
        manifest = self.manifest(self.job("alpha", blocked=hold))
        result = self.cli("--impact", "alpha")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["score"], 0)
        self.assertFalse(self.path.exists())
        manifest.update(group="trial-agent1", lane="agent1")
        peer = self.root / "trial-agent2"
        peer.mkdir()
        beat = dict(group=peer.name, event="heartbeat", timestamp=100, manifest_job_ids=["next"],
                    waiting_jobs={"next": dict(phase="ready", reason="awaiting verified dependencies: alpha")},
                    upstream={"next": [dict(source="agent1/alpha", status="ready")] * 2})
        (peer / "heartbeat.json").write_text(json.dumps(beat))
        report = flow.impact.assess(manifest, self.state, self.root, "alpha", now=100)
        self.assertEqual(report["score"], 3)
        self.assertEqual(report["waiting"], ["agent2/next"])
        self.assertEqual(flow.impact.assess(manifest, self.state, self.root, "alpha", now=191)["score"], 0)

        beat["summary"] = "active | slow scheduler"
        (peer / "heartbeat.json").write_text(json.dumps(beat))
        self.assertEqual(flow.impact.assess(manifest, self.state, self.root, "alpha", now=100)["score"], 0)

    def test_structured_hold_retains_owner_age_and_dependencies(self):
        hold = dict(by="agent2", since="2026-01-01T02:00:00+02:00", reason="reserve file", until="peer stages")
        for bad in ({}, "yes", hold | {"since": "2026-01-01"}, hold | {"reason": ""},
                    hold | {"until": "bad\ntext"}, hold | {"since": "invalid"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "blocked"):
                self.manifest(self.job("alpha", blocked=bad))
        with self.assertRaisesRegex(ValueError, "blocked.by"):
            flow.validate_hold(hold, "agent1", "alpha")
        manifest = self.manifest(self.job("alpha", blocked=hold, depends_on=["beta"]), self.job("beta"))
        self.tick(manifest)
        wait = self.scheduler.heartbeat_snapshot(manifest)["waiting_jobs"]["alpha"]
        self.assertEqual(wait["hold"], hold)
        self.assertNotIn("hold_note", wait)
        self.assertEqual(wait["since"], 1767225600)
        self.assertFalse(wait["dependencies_met"])
        self.assertEqual(self.phases()["alpha"], "ready")

    def test_held_ready_jobs_explain_an_idle_lane_until_work_starts(self):
        held = self.job("alpha", blocked=True)
        manifest = self.manifest(held)
        with patch.object(flow.time, "time", return_value=100):
            self.tick(manifest)
        with patch.object(flow.time, "time", return_value=700):
            self.tick(manifest)
        beat = self.scheduler.heartbeat_snapshot(manifest)
        self.assertEqual(beat["lane_wait"], "no ready job can start under current manifest rules")
        wait = beat["waiting_jobs"]["alpha"]
        self.assertEqual(wait["reason"], "manifest blocker present")
        self.assertEqual(wait["since"], 100)
        self.assertTrue(wait["dependencies_met"])
        self.assertNotIn("hold", wait)
        self.assertIn("No hold owner, reason or release condition recorded", wait["hold_note"])
        self.assertIn("Request a hold review", beat["summary"])
        self.assertEqual(self.phases()["alpha"], "ready")
        self.assertFalse(self.calls)
        self.tick(self.manifest(held, self.job("beta")))
        self.assertEqual(self.phases()["beta"], "working")
        self.assertEqual(self.state["scheduler"]["lane_wait"], "")

    def test_status_hook_coalesces_waits_and_reports_drain(self):
        manifest = self.manifest(self.job("alpha", approved=False), self.job("beta", depends_on=["alpha"]))
        with patch.dict(os.environ, {"DF_STATUS_HOOK": "/fixture/status-hook"}), patch.object(
                flow, "hook_result", return_value=0) as hook:
            self.tick(manifest)
            self.tick(manifest)
            hook.assert_called_once()
            first = hook.call_args.args[1]
            wait = first["waiting_jobs"]["alpha"]
            self.assertGreater(wait["since"], 0)
            self.assertEqual(wait, {"phase": "ready", "reason": "approval required", "since": wait["since"]})
            self.assertEqual(first["waiting_jobs"]["beta"]["reason"], "awaiting verified dependencies: alpha")
            heartbeat = self.scheduler.heartbeat_snapshot(manifest)
            self.assertEqual(heartbeat["waiting_jobs"], first["waiting_jobs"])
            self.assertIn("alpha: approval required (+1 more)", heartbeat["summary"])

            for record in self.state["jobs"].values():
                record["phase"] = "verified"
            self.tick(manifest)
            self.tick(manifest)
            self.assertEqual(hook.call_count, 2)
            result = hook.call_args.args[1]
            self.assertEqual(result["changed_jobs"], {"alpha": "verified", "beta": "verified"})
            self.assertEqual(result["waiting_jobs"], {})
            self.assertEqual(result["lane_wait"], "no eligible work remains in the current manifest")

    def test_interrupted_handoff_is_durable_and_not_replayed(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"), cap=1)

        def interrupt(manifest, job, state):
            raise KeyboardInterrupt

        self.actions.advance = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick(manifest)
        state = flow.load_state(self.path, "fixture")
        self.assertEqual(state["jobs"]["alpha"]["in_flight"], "ready")
        self.scheduler = flow.Flow(self.path, state, self.registry, self.docs)
        self.actions.advance = self.stub
        self.tick(manifest)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "ready"})
        self.assertIn("reconcile existing effects", state["jobs"]["alpha"]["reason"])

    def test_interrupted_stage_preserves_integration_owner(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"))
        for _ in range(4):
            self.tick(manifest)

        def interrupt(manifest, job, state):
            raise KeyboardInterrupt

        self.stage.advance = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick(manifest)
        state = flow.load_state(self.path, "fixture")
        self.scheduler = flow.Flow(self.path, state, self.registry, self.docs)
        self.stage.advance = self.stub
        self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "stage"})
        self.assertEqual(state["stage_owner"], "alpha")
        scheduler = state["scheduler"]
        self.assertIn("blocked job alpha · 1 awaiting staging", scheduler["lane_wait"])
        wait = scheduler["waiting_jobs"]["beta"]
        self.assertEqual(wait["reason"], "integration slot held by alpha")
        with patch.object(flow.time, "time", return_value=wait["since"] + 30):
            self.tick(manifest)
        self.assertEqual(state["scheduler"]["waiting_jobs"]["beta"]["since"], wait["since"])

    def test_recover_resumes_a_proven_landed_single_merge(self):
        manifest = self.manifest(self.job("alpha"))
        source = self.root / "alpha"
        self.git("-C", str(self.repository), "worktree", "add", "-b", "candidate", str(source))
        self.git("-C", str(source), "commit", "--allow-empty", "-m", "candidate")
        revision = self.git("-C", str(source), "rev-parse", "HEAD").stdout.decode().strip()
        base = self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout.decode().strip()
        self.git("-C", str(self.integration), "merge", "--no-ff", "--no-edit", revision)
        merged = self.git("-C", str(self.integration), "rev-parse", "HEAD").stdout.decode().strip()
        job = manifest["jobs"][0]
        self.state.update(stage_owner="alpha", stage_base=base, target="integration")
        lease = {"line": "fixture"}
        self.state["leases"] = {"alpha": lease}
        self.state["jobs"]["alpha"] = flow.new_job() | dict(
            phase="stage", reason="review PASS", in_flight="stage", attempt=1,
            revision=revision, spec=flow.identity(job), job_id="original-check")

        self.assertEqual(self.scheduler.recover(manifest), ["Recovered landed integration merge for alpha"])
        record = flow.load_state(self.path, "fixture")["jobs"]["alpha"]
        self.assertEqual((record["phase"], record["revision"]), ("verify", merged))
        self.assertEqual(record["candidate_check_id"], "original-check")
        self.assertNotIn("in_flight", record)
        self.assertEqual(self.state["leases"]["alpha"], lease)

    def test_batch_selects_eligible_jobs_and_keeps_interrupted_owner_on_reload(self):
        self.stage.MergeConflict = type("MergeConflict", (RuntimeError,), {})
        alpha, beta = self.job("alpha"), self.job("beta", approved=False)
        gamma, delta = self.job("gamma", depends_on=["alpha"]), self.job("delta")
        manifest = self.manifest(alpha, beta, gamma, delta, integration_batch_size=4)
        for job in manifest["jobs"]:
            self.state["jobs"][job["name"]] = flow.new_job() | {"phase": "stage", "reason": "review PASS"}
        self.state["jobs"]["delta"]["phase"] = "reviewing"
        merged = []

        def interrupt(manifest, record, job, *, branch, head):
            snapshot = flow.load_state(self.path, "fixture")
            self.assertEqual(snapshot["stage_owner"], "alpha")
            self.assertEqual(snapshot["stage_batch"]["members"], ["alpha", "delta"])
            self.assertEqual(snapshot["jobs"][job["name"]]["in_flight"], "stage")
            merged.append(job["name"])
            if job["name"] == "delta":
                self.assertEqual(head, "merge-alpha")
                raise KeyboardInterrupt
            return self.integration, "merge-alpha"

        self.stage.stage_candidate = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick(manifest)
        state = flow.load_state(self.path, "fixture")
        self.scheduler = flow.Flow(self.path, state, self.registry, self.docs)
        default = self.manifest(alpha, beta, gamma, delta)
        flow.validate_reload(default, "integration", state)
        self.tick(default)
        self.assertEqual(merged, ["alpha", "delta"])
        self.assertEqual(state["stage_owner"], "alpha")
        self.assertEqual(state["jobs"]["alpha"]["merge_revision"], "merge-alpha")
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "stage", "gamma": "stage", "delta": "blocked"})
        self.assertIn("interrupted during stage of delta", state["jobs"]["delta"]["reason"])

    def test_batch_stage_recovery_checks_exact_prefix_and_interrupted_merge(self):
        def git(checkout, *args):
            return self.git("-C", str(checkout), *args).stdout.decode().strip()

        manifest = self.manifest(self.job("alpha"), self.job("beta"), integration_batch_size=2)
        jobs = manifest["jobs"]
        base = git(self.integration, "rev-parse", "HEAD")
        candidates = {}
        for job in jobs:
            name, source = job["name"], job["cwd"]
            git(self.repository, "worktree", "add", "-b", name, source)
            (Path(source) / f"{name}.txt").write_text(f"{name}\n")
            git(source, "add", ".")
            git(source, "commit", "-m", name)
            candidates[name] = git(source, "rev-parse", "HEAD")
        git(self.integration, "merge", "--no-ff", "--no-edit", candidates["alpha"])
        prefix = git(self.integration, "rev-parse", "HEAD")
        self.state.update(integration=str(self.integration), target="integration", stage_owner="alpha",
                          stage_phases=manifest["phases"], stage_batch=dict(
                              members=["alpha", "beta"], base=base, head=prefix, merged=1, checks=[]))
        self.state["leases"] = {name: {"line": "fixture"} for name in candidates}
        self.state["jobs"] = {
            job["name"]: flow.new_job() | dict(attempt=1, spec=flow.identity(job), revision=candidates[job["name"]])
            for job in jobs
        }
        self.state["jobs"]["alpha"].update(phase="verify", reviewed_revision=candidates["alpha"],
                                          merge_revision=prefix, candidate_check_id="check-alpha")
        self.state["jobs"]["beta"].update(phase="stage", reason="review PASS", in_flight="stage", job_id="check-beta")
        original = deepcopy(self.state)

        self.assertIn("unchanged integration tip", self.scheduler.recover(manifest)[0])
        self.assertEqual(self.state["stage_batch"]["merged"], 1)
        self.assertNotIn("in_flight", self.state["jobs"]["beta"])

        self.scheduler.state = deepcopy(original)
        git(self.integration, "merge", "--no-ff", "--no-edit", candidates["beta"])
        head = git(self.integration, "rev-parse", "HEAD")
        self.assertEqual(self.scheduler.recover(manifest), ["Recovered landed batch merge for beta"])
        saved = flow.load_state(self.path, "fixture")
        self.assertEqual((saved["stage_batch"]["merged"], saved["stage_batch"]["head"]), (2, head))
        self.assertEqual(saved["jobs"]["beta"]["candidate_check_id"], "check-beta")
        self.assertEqual(saved["leases"], original["leases"])

        self.scheduler.state = deepcopy(original)
        wrong_tree = git(self.integration, "rev-parse", f"{prefix}^{{tree}}")
        wrong = git(self.integration, "commit-tree", wrong_tree, "-p", prefix, "-p", candidates["beta"], "-m", "bad merge")
        git(self.integration, "reset", "--hard", wrong)
        self.assertIn("reconcile existing effects", self.scheduler.recover(manifest)[0])
        self.assertEqual(self.scheduler.state["stage_batch"]["merged"], 1)
        self.assertEqual(self.scheduler.state["stage_owner"], "alpha")
        self.assertEqual(self.scheduler.state["leases"], original["leases"])

    def test_enabling_batch_keeps_an_existing_blocked_single_owner(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"), integration_batch_size=2)
        self.state.update(stage_owner="alpha", stage_phases=manifest["phases"])
        self.state["jobs"].update(alpha=flow.new_job() | {"phase": "blocked"}, beta=flow.new_job() | {"phase": "stage"})
        self.tick(manifest)
        self.assertEqual(self.state["stage_owner"], "alpha")
        self.assertNotIn("stage_batch", self.state)
        self.assertEqual(self.phases()["beta"], "stage")
        self.assertEqual(self.calls, [])

    def test_snapshot_save_failure_keeps_previous_json_and_corruption_fails_closed(self):
        flow.save_state(self.path, self.state)
        previous = self.path.read_bytes()
        with patch("os.replace", side_effect=OSError("fixture disk failure")):
            with self.assertRaisesRegex(OSError, "fixture disk failure"):
                flow.save_state(self.path, {"group": "fixture", "jobs": {"alpha": flow.new_job()}})
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.path.write_text('{"group":"fixture","jobs":')
        self.manifest(self.job("alpha"))
        self.assertEqual(self.cli("--once").returncode, 1)
        self.assertEqual(self.path.read_text(), '{"group":"fixture","jobs":')

    def test_controller_wakes_on_manifest_journal_and_queue_replacement(self):
        self.manifest()
        key = "a" * 32
        home = self.root / "roadside-queue"
        journal = self.docs / "2026-12-13-worker-factory/run/events.json"
        receipt = home / key / "job.json"
        for path in (journal, receipt):
            path.parent.mkdir(parents=True)
            path.write_text("{}")
        state = {"jobs": {"first": dict(phase="working", run_name="worker"),
                          "second": dict(phase="verifying", job_id=key)}}
        with patch.dict(os.environ, ROADSIDE_QUEUE_HOME=str(home)):
            for path in (journal, receipt, self.manifest_path):
                paths = flow.activity_paths(self.manifest_path, state, self.docs)
                with flow.changes(paths) as fd:
                    self.assertFalse(flow.select.select([fd], [], [], 0)[0])
                    temp = path.with_suffix(".tmp")
                    temp.write_text("{}")
                    temp.replace(path)
                    self.assertTrue(flow.select.select([fd], [], [], 1)[0], path)

    def test_watch_reloads_atomically_after_invalid_edit(self):
        self.manifest(self.job("alpha", approved=False))
        handlers = {}

        def sleep(_):
            if not edits:
                handlers[flow.signal.SIGTERM](None, None)
                return
            self.manifest_path.write_text(edits.pop(0))

        initial = flow.read_json(self.manifest_path)
        approved = initial | {"jobs": [self.job("alpha")]}
        edits = ["{", json.dumps(approved)]
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.object(flow.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(flow, "wait_for_activity", side_effect=sleep), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 0)
        self.assertIn("waiting for a valid manifest", err.getvalue())
        self.assertIn("alpha advanced to working", out.getvalue())
        self.assertEqual(flow.load_state(self.path, "fixture")["jobs"]["alpha"]["phase"], "working")

    def test_watch_waits_for_pool_journal_then_counts_it_before_dispatch(self):
        self.manifest(self.job("alpha"), cap=1)
        store = RunStore(self.docs / "peer-factory" / "run")
        store.root.parent.mkdir(parents=True)
        workspace = str(self.root / "peer")
        peer = {"task_id": "peer", "attempt_id": "peer-1"}
        handlers, beats = {}, []
        issue = f"waiting for run journal publication ({store.root})"

        def wait(_):
            if len(beats) <= 3:
                self.assertEqual(beats[-1]["lane_wait"], issue)
                self.assertIn(issue, beats[-1]["summary"])
                self.assertEqual(self.calls, [])
                with self.assertRaisesRegex(ValueError, "another controller"), \
                        flow.controller_lock(self.registry, "fixture"):
                    self.fail("watch released its group lock")
                if len(beats) == 3:
                    store.append({"type": "init", "project": {
                        "id": "peer", "name": "Peer", "outcome": "Fixture", "revision": "1",
                        "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
                        "project_group": {"id": "fixture", "name": "Fixture"},
                        "tasks": [{"id": "peer", "depends_on": [], "checks": ["test"],
                                   "workspace": workspace, "artifacts": ["result"],
                                   "delivery": {"adapter": "files", "source": str(self.root / "source"),
                                                "destination": str(self.root / "destination"),
                                                "expected_base": None}}],
                    }})
                    store.append(peer | {"type": "claim", "worker": "writer", "workspace": workspace})
            elif len(beats) == 4:
                self.assertNotIn(issue, beats[-1]["summary"])
                self.assertEqual(self.calls, [])
                store.append(peer | {"type": "cancel", "confirmed_stopped": True})
            else:
                handlers[flow.signal.SIGTERM](None, None)

        @contextmanager
        def publisher(path, event):
            beats.append(event)
            yield beats.append

        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.dict(flow.group_runs.__globals__, time=SimpleNamespace(sleep=lambda _: None)), \
             patch.object(flow.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(flow, "wait_for_activity", side_effect=wait), \
             patch.object(flow.df_heartbeat, "publisher", side_effect=publisher), \
             patch.object(flow.Flow, "recover_idle") as recover_idle, \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 0)
        self.assertEqual(err.getvalue().count(issue), 1)
        self.assertIn("0 active, 1 pending writers, cap 1", out.getvalue())
        self.assertEqual(recover_idle.call_count, 2)
        self.assertEqual(self.calls, [("alpha", "ready")])
        self.assertEqual(flow.load_state(self.path, "fixture")["jobs"]["alpha"]["attempt"], 1)

    def test_watch_recovery_only_applies_to_missing_local_pool_journals(self):
        self.manifest(self.job("alpha"))
        path = self.docs / "peer-factory" / "run"
        path.mkdir(parents=True)
        journal = path / "events.json"
        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.dict(flow.group_runs.__globals__, time=SimpleNamespace(sleep=lambda _: None)), \
             patch.object(flow.signal, "signal"), patch.object(flow, "wait_for_activity") as wait:
            for flags in (["--once"], ["--dry-run"], ["--dry-run", "--watch"]):
                with self.subTest(flags=flags), redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(flow.main([str(self.manifest_path), *flags]), 1)
                    self.assertIn("cannot determine pool occupancy", err.getvalue())
            for corrupt in ("{", "[]", None):
                with self.subTest(corrupt=corrupt), redirect_stderr(io.StringIO()) as err:
                    if corrupt is None:
                        journal.unlink()
                        journal.symlink_to(path / "missing.json")
                    else:
                        journal.write_text(corrupt)
                    self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 1)
                    self.assertIn("cannot determine pool occupancy", err.getvalue())
            journal.unlink()
            with self.registry.locked():
                self.registry.write([{"path": str(path), "project_id": "fixture", "name": "Fixture"}])
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 1)
                self.assertIn("cannot determine pool occupancy", err.getvalue())
        wait.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_watch_repeats_notice_only_when_request_id_or_status_changes(self):
        self.manifest(self.job("alpha", approved=False))
        handlers = {}
        snapshots = iter((
            ("one", "pending", "First scheduler update"),
            ("one", "pending", "Second scheduler update"),
            ("one", "delivered", "Second scheduler update"),
            ("two", "delivered", "Second scheduler update"),
            ("two", "delivered", "Last scheduler update"),
        ))

        def tick(scheduler, manifest, branch, stopping):
            ident, status, message = next(snapshots)
            scheduler.state["refill"] = {"id": ident, "status": status}
            scheduler.state["escalation"] = {"request": {"id": "blocker", "status": status}}
            label = "Last supervisor escalation" if ident == "two" else "Supervisor escalation"
            if message == "Last scheduler update":
                handlers[flow.signal.SIGTERM](None, None)
            return message, f"Next batch requested: {status}", f"{label} blocker ({status})"

        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.object(flow.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(flow, "wait_for_activity"), patch.object(flow.Flow, "tick", tick), \
             redirect_stdout(io.StringIO()) as out:
            self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(sum(line.startswith("Next batch requested:") for line in lines), 3)
        self.assertEqual(sum("escalation blocker" in line for line in lines), 2)
        self.assertEqual(sum(line.endswith("scheduler update") for line in lines), 3)

    def test_watch_heartbeat_uses_each_valid_manifest_and_retains_blocked_history(self):
        self.manifest(self.job("alpha"), refill_at=None)
        self.state["jobs"].update(
            alpha=flow.new_job() | dict(phase="blocked", reason="attempt limit reached"),
            beta=flow.new_job() | dict(phase="blocked", reason="review completed without a structured PASS"),
        )
        self.scheduler.save()
        initial = flow.read_json(self.manifest_path)
        edits = iter(("{", json.dumps(initial | {"jobs": [], "group": "other", "cap": 1}),
                      json.dumps(initial | {"jobs": [], "cap": 8}),
                      json.dumps(initial | {"jobs": [self.job("beta")], "cap": 8})))
        handlers, beats = {}, []

        def sleep(_):
            edit = next(edits, None)
            if edit is None:
                handlers[flow.signal.SIGTERM](None, None)
            else:
                self.manifest_path.write_text(edit)

        @contextmanager
        def publisher(path, event):
            beats.append(event)
            yield beats.append

        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.object(flow.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(flow, "wait_for_activity", side_effect=sleep), \
             patch.object(flow.df_heartbeat, "publisher", side_effect=publisher), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 0)

        self.assertEqual([(beat["cap"], beat["counts"], beat["blockers"]) for beat in beats], [
            (12, {"blocked": 1}, {"limit": 1}),  # Initial publication
            (12, {"blocked": 1}, {"limit": 1}),
            (12, {"blocked": 1}, {"limit": 1}),  # Invalid JSON
            (12, {"blocked": 1}, {"limit": 1}),  # Invalid group after parsing
            (8, {}, {}),
            (8, {"blocked": 1}, {"verdict": 1}),
        ])
        self.assertEqual([beat["manifest_job_ids"] for beat in beats],
                         [["alpha"], ["alpha"], ["alpha"], ["alpha"], [], ["beta"]])
        self.assertIn("invalid manifest", beats[2]["summary"])
        self.assertIn("invalid manifest", beats[3]["summary"])
        self.assertIn("0 blocked", beats[4]["summary"])
        self.assertNotIn("invalid manifest", beats[5]["summary"])
        self.assertEqual(flow.load_state(self.path, "fixture")["jobs"], self.state["jobs"])
        self.assertEqual(self.calls, [])

    def test_watch_pins_changed_outcome_and_keeps_dispatching(self):
        self.manifest(self.job("alpha"))
        before = None

        def sleep(_):
            nonlocal before
            if before is None:
                self.manifest(self.job("alpha", outcome="replacement", approved=False),
                              self.job("beta"))
                before = self.manifest_path.read_bytes()
            else:
                handlers[flow.signal.SIGTERM](None, None)

        handlers = {}
        err = io.StringIO()

        def advance(manifest, job, state):
            self.assertEqual(job["outcome"], "Implement " + job["name"])
            return self.stub(manifest, job, state)

        self.actions.advance = advance
        with patch.dict(os.environ, self.env, clear=True), patch.object(flow.df, "DOCS", self.docs), \
             patch.object(flow.signal, "signal", side_effect=handlers.__setitem__), \
             patch.object(flow, "wait_for_activity", side_effect=sleep), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(flow.main([str(self.manifest_path), "--watch"]), 0)
        self.assertIn("ignoring edited outcome for alpha", err.getvalue())
        self.assertEqual(self.calls, [("alpha", "ready"), ("alpha", "working"), ("beta", "ready")])
        self.assertEqual(self.manifest_path.read_bytes(), before)
        self.assertEqual(self.cli("--dry-run").returncode, 1)

    def test_active_execution_identity_is_pinned_and_helper_errors_block_only_the_job(self):
        manifest = self.manifest(self.job("alpha"), self.job("beta"))

        def advance(manifest, job, state):
            if job["name"] == "alpha":
                raise ValueError("fixture refused")
            return self.stub(manifest, job, state)

        self.actions.advance = advance
        self.tick(manifest)
        self.assertEqual(self.phases(), {"alpha": "blocked", "beta": "working"})
        self.assertEqual(self.scheduler.state["jobs"]["alpha"]["reason"], "fixture refused")
        edited = self.manifest(self.job("beta", outcome="changed"))
        with self.assertRaisesRegex(ValueError, "cannot remove or change"):
            flow.validate_reload(edited, "integration", self.scheduler.state)


if __name__ == "__main__":
    unittest.main()
