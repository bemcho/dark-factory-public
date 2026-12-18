"""Offline cross-project admission tests with explicit budget and launch fakes."""
from contextlib import redirect_stderr, redirect_stdout
from errno import EAGAIN
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import df_flow as flow
import df_resources as resources
from dark_factory.__main__ import main as factory_cli
from dark_factory.state import RunStore


class BudgetFixture(unittest.TestCase):
    def setUp(self):
        self.holds = {}
        self.lookup = Mock(side_effect=lambda cwd: self.holds)
        budgets = ModuleType("dark_factory.budgets")
        budgets.reservations_by_group = self.lookup
        self.enterContext(patch.dict(sys.modules, {"dark_factory.budgets": budgets}))

    def snapshot(self, group, phase, requests, **record):
        return {"group": group,
                "jobs": {"writer": flow.new_job() | {"phase": phase} | record},
                "leases": {"writer": {"resources": requests, "line": "workers"}}}


class ResourceTests(BudgetFixture):
    def test_sync_conflict_reserve_requires_pins_and_preserves_line_guards(self):
        manifest = {"line_limits": {"workers": 1}, "reviewed_backlog_limits": {"workers": 1},
                    "jobs": [{"name": "writer", "approved": True, "independent": True}]}
        job = {"name": "next", "line": "workers"}
        state = self.snapshot("lane", "stage", {}, reason="review PASS", revision="a" * 40,
                              spec={"cwd": "/tmp/reviewed"})
        pins = dict(head="b" * 40, main="c" * 40)
        for sync in ({}, pins, {"conflict": True}, pins | {"conflict": True, "head": "invalid"}):
            state["main_sync"] = sync
            self.assertIn("capacity (1/1)", resources.reason(manifest, job, state))
        state["main_sync"] = pins | {"conflict": True}
        self.assertEqual(resources.reason(manifest, job, state), "")
        self.assertIn("capacity (1/1)", resources.reason(manifest, job, state,
                                                        occupied_workspaces=[Path("/tmp/reviewed")]))
        state["stage_owner"] = "writer"
        self.assertIn("capacity (1/1)", resources.reason(manifest, job, state))
        del state["stage_owner"]
        state["jobs"]["extra"] = {"phase": "working"}
        state["leases"]["extra"] = {"line": "workers"}
        self.assertIn("capacity (2/2)", resources.reason(manifest, job, state))
        del state["main_sync"]
        self.assertIn("capacity (2/1)", resources.reason(manifest, job, state))

    def test_peer_lease_uses_its_own_scheduler_directory(self):
        peer = self.snapshot("peer", "working", {"paths": ["src/file"]})
        peer["leases"]["writer"]["path_base"] = "/another/scheduler"
        job = {"name": "new", "paths": ["/another/scheduler/src/file"]}
        reason = resources.reason({}, job, {"group": "local"}, peers=[("peer", peer)])
        self.assertIn("overlapping job paths", reason)

    def test_peer_usage_is_charged_at_least_once_and_covered_by_its_own_hold(self):
        for key in resources.NUMERIC_RESOURCES:
            with self.subTest(key=key):
                self.holds = {"local": {key: 10}, "reserved": {key: 4}, "idle": {key: 1}}
                state = self.snapshot("local", "working", {key: 2})
                peers = [(group, self.snapshot(group, "working", {key: usage}))
                         for group, usage in (("reserved", 3), ("unreserved", 2))]
                job = {"name": "unassigned", "cwd": "/tmp", "line": "workers",
                       "resources": {key: 1}}
                manifest = {"line_limits": {"workers": 2}}
                self.assertEqual(resources.reason(manifest, job, state, peers=peers, capacities={key: 10}), "")
                job["resources"][key] = 2
                wait = resources.reason(manifest, job, state, peers=peers, capacities={key: 10})
                self.assertIn(f"{key} capacity (2 requested, 7 leased, 2 reserved", wait)

    def test_worker_numeric_lease_stops_charging_after_the_worker_completes(self):
        local = {"group": "local"}
        job = {"name": "writer", "resources": {"cpu": 4}}
        for phase in ("ready", "repair", "check", "checking", "review", "reviewing",
                      "stage", "verify", "verifying", "verified", "blocked"):
            with self.subTest(phase=phase):
                snapshot = self.snapshot("other", phase, {"cpu": 4})
                self.assertEqual(resources.reason({}, job, local, peers=[("other", snapshot)],
                                                  capacities={"cpu": 4}), "")
        for phase, record in (("repair", {"in_flight": "repair"}),
                              ("blocked", {"uncertain_dispatch": True})):
            with self.subTest(phase=phase):
                snapshot = self.snapshot("other", phase, {"cpu": 4}, **record)
                self.assertIn("4 leased", resources.reason({}, job, local, peers=[("other", snapshot)],
                                                           capacities={"cpu": 4}))

    def test_disk_lease_on_another_device_is_ignored(self):
        peer = self.snapshot("peer", "working", {"disk_gb": 10}, spec={"cwd": "/other"})
        job = {"name": "writer", "cwd": "/local", "resources": {"disk_gb": 10}}
        with patch.object(resources.os, "stat", side_effect=lambda path: SimpleNamespace(st_dev=path)):
            self.assertEqual(resources.reason({}, job, {"group": "local"}, peers=[("peer", peer)],
                                              capacities={"disk_gb": 10}), "")

    def test_gpu_measurement_is_opt_in_and_missing_metrics_wait(self):
        job = {"name": "writer", "resources": {"gpu": True}}
        manifest = {"resources": {"vram_gb": 3, "gpu_percent": 65}}
        with patch.object(resources.subprocess, "run") as query:
            self.assertEqual(resources.reason(manifest, job, {"group": "local"}), "")
            query.assert_not_called()
            self.lookup.assert_called_once()
            query.return_value.stdout = "4096, 40\n"
            job["resources"].update(vram_gb=1, gpu_percent=20)
            measured = resources.measure(manifest, job)
            self.assertEqual({key: measured[key] for key in resources.GPU_RESOURCES},
                             {"vram_gb": 4, "gpu_percent": 60})
            query.assert_called_once()
            self.assertEqual(query.call_args.args[0][0], "nvidia-smi")
            query.return_value.stdout = "N/A, 40\n"
            self.assertIn("NVIDIA GPU 0 telemetry unavailable",
                          resources.reason(manifest, job, {"group": "local"}))

    def test_peer_holds_reduce_host_capacity_only_once(self):
        self.holds["peer"] = {"cpu": 4}
        job = {"name": "worker", "resources": {"cpu": 4}}
        with patch.object(resources.os, "cpu_count", return_value=8):
            self.assertEqual(resources.reason({"resources": {"cpu": 4}}, job, {"group": "local"}), "")
            self.lookup.assert_called_once()
            self.assertIn("project ceiling", resources.reason({"resources": {"cpu": 3}}, job, {"group": "local"}))

    def test_exclusive_gpu_respects_reserved_vram(self):
        self.holds["peer"] = {"vram_gb": 1}
        job = {"name": "worker", "resources": {"gpu": True}}
        self.assertIn("reserved", resources.reason({}, job, {"group": "local"}))
        self.assertEqual(resources.reason({}, job, {"group": "peer"}), "")

    def test_numeric_gpu_and_exclusive_gpu_conflict_in_both_directions(self):
        for local, remote in (({"vram_gb": 1}, {"gpu": "primary"}),
                              ({"gpu": True}, {"gpu_percent": 20})):
            with self.subTest(local=local, remote=remote):
                job = {"name": "writer", "resources": local}
                peer = self.snapshot("peer", "working", remote)
                self.assertEqual(resources.reason({}, job, {"group": "local"},
                                                  capacities={"vram_gb": 4}, peers=[("peer", peer)]),
                                 "waiting for GPU lease held by peer/writer")

    def test_rejects_nonfinite_requests_ceilings_leases_and_holds(self):
        state = {"group": "local"}
        job = {"name": "writer", "resources": {"vram_gb": 1}}
        for bad in (float("nan"), float("inf"), -float("inf"), True, 10**400):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "resources.vram_gb must be a finite"):
                    resources.reason({}, job | {"resources": {"vram_gb": bad}}, state)
                with self.assertRaisesRegex(ValueError, "manifest resources.vram_gb must be a finite"):
                    resources.measure({"resources": {"vram_gb": bad}}, job)
                peer = self.snapshot("peer", "working", {"vram_gb": bad})
                with self.assertRaisesRegex(ValueError, "lease peer/writer.vram_gb must be a finite"):
                    resources.reason({}, job, state, capacities={"vram_gb": 4}, peers=[("peer", peer)])
        self.holds["peer"] = {"vram_gb": float("inf")}
        with self.assertRaisesRegex(ValueError, "foreign reservations.vram_gb must be a finite"):
            resources.reason({}, job, state, capacities={"vram_gb": 4})

    def test_missing_budget_dependency_surfaces_on_numeric_admission(self):
        job = {"name": "writer", "resources": {"cpu": 1}}
        with patch.dict(sys.modules, {"dark_factory.budgets": None}):
            with self.assertRaises(ImportError):
                resources.reason({}, job, {"group": "local"}, capacities={"cpu": 4})

    def test_numeric_request_waits_when_cpu_capacity_is_unavailable(self):
        job = {"name": "writer", "resources": {"cpu": 1}}
        self.assertEqual(resources.reason({}, job, {"group": "local"}, capacities={"cpu": None}),
                         "waiting for cpu capacity (host measurement unavailable)")


class FlowAdmissionTests(BudgetFixture):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = flow.RunRegistry(self.root / "dark-factory")
        self.flows = self.registry.root / "flows"
        self.action = Mock(return_value={"phase": "working"})
        modules = {"df_actions": SimpleNamespace(advance=self.action), "df_resources": resources}
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.dict(os.environ, DF_REFILL_HOOK="", DF_ESCALATION_HOOK="",
                                     XDG_STATE_HOME=str(self.root),
                                     ROADSIDE_QUEUE_HOME=str(self.root / "roadside-queue")))
        self.enterContext(patch.object(resources, "measure", return_value={"cpu": 4}))

    def controller(self, group, *, dry_run=False):
        path = self.flows / group / "state.json"
        return flow.Flow(path, flow.load_state(path, group), self.registry, self.root / group, dry_run=dry_run)

    def manifest(self, group, *names):
        return dict(group=group, cap=1, max_attempts=3, integration=str(self.root / group / "integration"),
                    integration_batch_size=1, refill_at=None,
                    jobs=[dict(name=name, cwd=str(self.root / group / name), approved=True, independent=True,
                               depends_on=[], resources={"cpu": 4}) for name in names])

    def test_refill_counts_a_full_line_once_with_or_without_a_global_slot(self):
        local = self.controller("local")
        writers = [f"writer-{index}" for index in range(7)]
        manifest = self.manifest("local", *writers, "m018-reentry") | {
            "cap": 8, "line_limits": {"agent1": 7}, "refill_at": 1,
        }
        for job in manifest["jobs"]:
            job.update(line="agent1", resources={})

        wait = "Wait m018-reentry (waiting for line agent1 capacity (7/7))"
        with patch.dict(os.environ, DF_REFILL_HOOK="/fake"), patch.object(flow, "hook_result", return_value=0) as hook:
            self.assertIn(wait, local.tick(manifest, "release"))
            self.assertEqual(local.state["refill"]["ready"], 1)
            self.assertEqual(hook.call_args.args[1]["ready"], 1)
            self.assertEqual(hook.call_args.args[1]["threshold"], 1)
            self.assertEqual(set(local.state["leases"]), set(writers))

            self.action.return_value = {}
            manifest["cap"] = 7
            self.assertIn(wait, local.tick(manifest, "release"))
            self.assertEqual(local.state["refill"]["ready"], 1)
            self.assertEqual(local.state["jobs"]["m018-reentry"]["phase"], "ready")
            self.assertEqual(set(local.state["leases"]), set(writers))

            manifest["refill_at"] = 0
            local.tick(manifest, "release")
            self.assertNotIn("refill", local.state)
            hook.assert_called_once()

    def test_full_line_refill_excludes_jobs_with_other_blockers(self):
        local = self.controller("local")
        manifest = self.manifest("local", "writer", "unapproved", "dependency", "existing", "exhausted",
                                 "cpu", "path", "key") | {"cap": 1, "line_limits": {"agent1": 1}, "refill_at": 0}
        jobs = {job["name"]: job for job in manifest["jobs"]}
        for job in jobs.values():
            job.update(line="agent1", resources={})
        jobs["writer"].update(paths=["src"], resource_keys=["renderer"], resources={"cpu": 4})
        jobs["unapproved"]["approved"] = False
        jobs["dependency"]["depends_on"] = ["writer"]
        jobs["cpu"]["resources"] = {"cpu": 1}
        jobs["path"]["paths"] = ["src/file"]
        jobs["key"]["resource_keys"] = ["renderer"]
        local.state["jobs"]["exhausted"] = flow.new_job() | {"attempt": manifest["max_attempts"]}

        with patch.object(flow, "admission", return_value=(0, 0, {"existing"}, set())):
            messages = local.tick(manifest, "release")

        self.assertIn("Wait unapproved (requires approval, independence and no manifest blocker)", messages)
        self.assertIn("Wait dependency (awaiting verified dependencies: writer)", messages)
        self.assertIn("Wait existing (existing run)", messages)
        self.assertIn("Block exhausted (attempt limit reached)", messages)
        self.assertTrue(any(message.startswith("Wait cpu (waiting for cpu capacity") for message in messages))
        self.assertIn("Wait path (waiting for line agent1 capacity (1/1))", messages)
        self.assertIn("Wait key (waiting for line agent1 capacity (1/1))", messages)
        self.assertEqual(local.state["refill"]["ready"], 0)
        self.assertEqual(set(local.state["leases"]), {"writer"})
        self.action.assert_called_once()

    def test_relative_leases_record_the_scheduler_directory(self):
        local = self.controller("local")
        manifest = self.manifest("local", "first")
        manifest["jobs"][0]["resources"]["paths"] = ["src/lib.rs"]
        local.tick(manifest, "integration")
        lease = flow.load_state(local.path, "local")["leases"]["first"]
        self.assertEqual(lease["path_base"], str(Path.cwd()))

    def test_scoped_dispatch_uses_persisted_leases_across_linked_worktrees(self):
        def git(checkout, *args):
            subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)

        writer = self.controller("writer")
        reader = self.controller("reader")
        first = self.manifest("writer", "one")["jobs"][0]
        second = self.manifest("reader", "two")["jobs"][0]
        main, linked = Path(first["cwd"]), Path(second["cwd"])
        main.mkdir(parents=True)
        linked.parent.mkdir()
        git(main, "init")
        git(main, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "base")
        git(main, "worktree", "add", "-b", "second", str(linked))
        first.update(resources={}, write_scope=["src/shared"])
        second.update(resources={}, write_scope=["src/shared/util.rs"])
        writer.state["jobs"]["one"] = flow.new_job()
        reader.state["jobs"]["two"] = flow.new_job()
        manifest = {"group": "writer"}
        self.assertEqual(writer.worker_admission(manifest, first, claim=True), "")
        stored = flow.load_state(writer.path, "writer")
        self.assertEqual(stored["leases"]["one"]["scope_repo"], str(main / ".git"))
        manifest = {"group": "reader"}
        self.assertIn("overlapping Git write scope", reader.worker_admission(manifest, second, claim=True))
        second.pop("write_scope")
        self.assertEqual(reader.worker_admission(manifest, second, claim=True),
                         "waiting for undeclared Git write scope of requesting job "
                         "(declared scope held by writer/one)")
        self.assertNotIn("two", reader.state.get("leases", {}))
        second["write_scope"] = ["src/other"]
        with patch.object(reader, "scope_writers", return_value=[resources.JournalWriter("manual-task", main)]):
            self.assertIn("manual-task", reader.worker_admission(manifest, second, claim=True))
        self.assertEqual(reader.worker_admission(manifest, second, claim=True), "")
        self.assertEqual(flow.load_state(reader.path, "reader")["leases"]["two"]["write_scope"], ["src/other"])

    def test_missing_requester_scope_does_not_hide_a_path_dependency(self):
        repository = str(self.root / ".git")
        leases = {"scoped": {"scope_repo": repository, "write_scope": ["other"]},
                  "owner": {"paths": ["todo-new.md"]}}
        conflicts = []
        wait = resources.reason({}, {"name": "pending", "paths": ["todo-new.md"]}, {},
                                peers=[("peer", {"leases": leases})], repository=repository,
                                lease_conflicts=conflicts)
        self.assertEqual(wait, "waiting for overlapping job paths held by peer/owner")
        self.assertEqual(conflicts, [wait, "waiting for undeclared Git write scope of requesting job "
                                     "(declared scope held by peer/scoped)"])

    def test_missing_peer_scope_does_not_hide_a_path_dependency(self):
        repository = str(self.root / ".git")
        leases = {"legacy": {"scope_repo": repository, "paths": ["other"]},
                  "owner": {"paths": ["todo-new.md"]}}
        job = {"name": "pending", "paths": ["todo-new.md"], "write_scope": ["todo-new.md"]}
        conflicts = []
        wait = resources.reason({}, job, {}, peers=[("peer", {"leases": leases})],
                                repository=repository, lease_conflicts=conflicts)
        self.assertEqual(wait, "waiting for overlapping job paths held by peer/owner")
        self.assertEqual(conflicts, [wait, "waiting for undeclared Git write scope of peer/legacy"])
        del leases["owner"]
        self.assertEqual(resources.reason({}, job, {}, peers=[("peer", {"leases": leases})],
                                          repository=repository), conflicts[1])

    def test_scoped_dispatch_ignores_read_only_journal_launches(self):
        controller = self.controller("local")
        checkout = self.root / "review"
        run = {"tasks": {"review": {"spec": {"workspace": str(checkout)}}}}
        event = {"task_id": "review", "launch": {"id": "test", "cwd": str(checkout)}}
        with (patch.object(flow, "group_runs", return_value=[run]),
              patch.object(flow, "journal_occupancy", return_value=([event], [])),
              patch.object(flow, "launch_observation", return_value={"role": "reviewer"})):
            self.assertEqual(list(controller.journal_writers()), [])
            self.assertEqual(list(controller.checkout_writers([checkout])), [checkout])

    def test_removed_legacy_workspace_only_blocks_its_verified_delivery_repository(self):
        controller = self.controller("local")
        controller.state["jobs"]["new"] = flow.new_job()
        gone = self.root / "gone"
        dest = self.root / "destination"
        other = self.root / "other"
        for root in (dest, other):
            subprocess.run(["git", "init", "-q", str(root)], check=True)
        flow._git(dest, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--allow-empty", "-m", "delivered")
        pin = flow._git(dest, "rev-parse", "HEAD")
        receipt = dict(status="delivered", verified=True, destination=str(dest), promoted_identity=pin)
        delivery = dict(adapter="git", source=str(gone), destination=str(dest))
        task = dict(status="delivered", current_attempt="attempt", receipt=receipt, writer_pending=False,
                    spec=dict(workspace=str(gone), delivery=delivery))
        start = dict(task_id="old", attempt_id="attempt", launch=dict(id="id", role="worker", phase="start"))
        finish = dict(type="finish_delivery", task_id="old", attempt_id="attempt", receipt=receipt)
        run = dict(tasks={"old": task}, events=[start, finish], handoffs=self.root / "handoffs")
        run["handoffs"].mkdir()
        self.enterContext(patch.object(flow, "group_runs", return_value=[run]))

        def admission(root=other):
            job = dict(name="new", cwd=str(root), resources={}, write_scope=["src"])
            return controller.worker_admission({"group": "local"}, job, claim=False)

        self.assertEqual(list(controller.journal_writers()), [("old", gone)])
        self.assertEqual(admission(), "")
        self.assertIn("undeclared Git write scope", admission(dest))
        self.assertEqual(list(controller.checkout_writers([gone])), [gone])
        for record, changes in [(receipt, dict(verified=False)), (receipt, dict(promoted_identity="0" * 40)),
                                (task, dict(status="working")), (task, dict(writer_pending=True)),
                                (start, dict(attempt_id="earlier")), (finish, dict(attempt_id="wrong")),
                                (delivery, dict(source=str(other))), (delivery, dict(adapter="files")),
                                (start["launch"], dict(cwd=str(other)))]:
            with self.subTest(changes=changes), patch.dict(record, changes):
                self.assertIn("repository unavailable", admission())
        with (run["handoffs"] / ".launch-attempt.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("repository unavailable", admission())
        lock_path = Path(lock.name)
        lock_path.unlink()
        gone.symlink_to(self.root / "missing")
        self.assertIn("repository unavailable", admission())
        gone.unlink()
        gone.mkdir()
        self.assertIn("repository unavailable", admission())

    def reviewed_peer_fixture(self):
        peer = self.controller("peer")
        requester = self.controller("requester")
        repo = self.root / "repo"
        repo.mkdir()
        checkout = self.root / "reviewed"
        writer = self.root / "writer"

        def git(cwd, *args):
            return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                                  text=True, capture_output=True).stdout.strip()

        git(repo, "init", "-b", "integration-peer")
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "original.txt").write_text("base\n")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "integration base")
        git(repo, "worktree", "add", "-b", "reviewed", str(checkout))
        git(repo, "worktree", "add", "-b", "writer", str(writer))
        (checkout / "reserved").mkdir()
        (checkout / "reserved" / "file.txt").write_text("reviewed\n")
        git(checkout, "add", ".")
        git(checkout, "commit", "-m", "reviewed change")
        lease = {"paths": ["reserved", "future.txt"], "path_base": str(repo)}
        spec = {"cwd": str(checkout), "target": "integration-peer", "paths": lease["paths"].copy()}
        record = flow.new_job() | {"phase": "stage", "reason": "review PASS", "spec": spec,
                                   "revision": git(checkout, "rev-parse", "HEAD")}
        peer.state.update(target=spec["target"], jobs={"reviewed": record}, leases={"reviewed": lease})
        peer.save()
        job = {"name": "next", "cwd": str(writer), "write_scope": ["elsewhere.txt"]}
        requester.state["jobs"]["next"] = flow.new_job()
        return peer, requester, job, git

    def test_scoped_dispatch_uses_proven_legacy_reservations_without_changing_peer_lease(self):
        peer, requester, job, _ = self.reviewed_peer_fixture()
        manifest = {"group": "requester"}
        peer_state = peer.path.read_bytes()
        for path in ("reserved/file.txt", "future.txt"):
            with self.subTest(path=path):
                overlapping = job | {"write_scope": [path]}
                self.assertIn(f"overlapping Git write scope {path} held by peer/reviewed",
                              requester.worker_admission(manifest, overlapping, claim=True))
        self.assertEqual(requester.worker_admission(manifest, job, claim=True), "")
        self.assertEqual(peer.path.read_bytes(), peer_state)
        self.assertEqual(flow.load_state(requester.path, "requester")["leases"]["next"]["write_scope"],
                         job["write_scope"])

    def verifying_peer_fixture(self, *, extra=False):
        peer, requester, job, git = self.reviewed_peer_fixture()
        repo = self.root / "repo"
        integration = self.root / "integration"
        git(repo, "switch", "-c", "main")
        git(repo, "worktree", "add", str(integration), "integration-peer")
        base = git(integration, "rev-parse", "HEAD")
        git(integration, "merge", "--no-ff", "--no-commit", "reviewed")
        if extra:
            (integration / "elsewhere.txt").write_text("outside reservation")
            git(integration, "add", "elsewhere.txt")
        git(integration, "commit", "-m", "stage reviewed job")
        head = git(integration, "rev-parse", "HEAD")
        record = peer.state["jobs"]["reviewed"]
        record.update(phase="verifying", reason="", reviewed_revision=record["revision"],
                      revision=head, merge_revision=head, queue_cwd=str(integration),
                      candidate_check_id="check", job_id="a" * 32, phase_index=0)
        peer.state.update(integration=str(integration), stage_owner="reviewed", stage_phases=["test"],
                          stage_batch=dict(members=["reviewed"], base=base, head=head, merged=1, checks=[]))
        self.receipt = self.root / "roadside-queue" / record["job_id"] / "job.json"
        self.receipt.parent.mkdir(parents=True)
        self.receipt.write_text(json.dumps(dict(id=record["job_id"], checkout=str(integration),
                                                revision=head, kind="test", state="running")))
        peer.save()
        return peer, requester, job, git

    def test_scoped_dispatch_during_peer_batch_retains_full_reservations(self):
        peer, requester, job, git = self.verifying_peer_fixture()
        manifest = {"group": "requester"}
        snapshot = peer.path.read_bytes()
        same_checkout = job | {"cwd": peer.state["integration"]}
        self.assertIn("undeclared Git write scope of peer/reviewed",
                      requester.worker_admission(manifest, same_checkout, claim=False))
        self.assertIn("overlapping Git write scope future.txt held by peer/reviewed",
                      requester.worker_admission(manifest, job | {"write_scope": ["future.txt"]}, claim=True))
        self.assertEqual(requester.worker_admission(manifest, job, claim=True), "")
        self.assertEqual(peer.path.read_bytes(), snapshot)

    def test_peer_verification_preview_leaves_integration_index_intact(self):
        peer, requester, job, git = self.verifying_peer_fixture()
        integration = Path(peer.state["integration"])
        index = Path(git(integration, "rev-parse", "--absolute-git-dir")) / "index"
        os.utime(integration / "original.txt", (1000, 1000))
        before = index.read_bytes(), index.stat().st_mtime_ns
        self.assertEqual(requester.worker_admission({"group": "requester"}, job, claim=False), "")
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)

    def test_verifying_peer_requires_intact_batch_and_quiet_candidate(self):
        peer, requester, job, git = self.verifying_peer_fixture()
        record = peer.state["jobs"]["reviewed"]
        batch = peer.state["stage_batch"]

        def blocked():
            peer.save()
            self.assertIn("undeclared Git write scope of peer/reviewed",
                          requester.worker_admission({"group": "requester"}, job, claim=True))
        receipt = json.loads(self.receipt.read_text())
        self.receipt.unlink()
        blocked()
        for key, value in (("revision", batch["base"]), ("kind", "other"), ("state", "failed"),
                           ("checkout", record["spec"]["cwd"]), ("resource_group", "unrelated")):
            with self.subTest(receipt=key):
                self.receipt.write_text(json.dumps(receipt | {key: value}))
                blocked()
        self.receipt.write_text(json.dumps(receipt))
        for obj, key, value in ((record, "candidate_check_id", ""), (record, "in_flight", "verify"), (record, "uncertain_dispatch", True),
                                (record, "reviewed_revision", batch["base"]), (record, "merge_revision", "x"),
                                (record, "queue_cwd", record["spec"]["cwd"]), (record, "stage_repair", {}),
                                (peer.state, "stage_owner", "different"), (batch, "merged", 0),
                                (batch, "base", batch["head"]), (batch, "members", ["reviewed", "missing"])):
            with self.subTest(key=key), patch.dict(obj, {key: value}):
                blocked()
        checkout = Path(record["spec"]["cwd"])
        with patch.object(requester, "scope_writers", return_value=[resources.JournalWriter("manual-task", checkout)]):
            blocked()
        (checkout / "dirty.txt").touch()
        blocked()
        (checkout / "dirty.txt").unlink()
        git(peer.state["integration"], "commit", "--allow-empty", "-m", "moved tip")
        blocked()

    def test_verifying_batch_checks_each_members_original_candidate_and_merge(self):
        peer, requester, job, git = self.verifying_peer_fixture()
        batch, lead = peer.state["stage_batch"], peer.state["jobs"]["reviewed"]
        integration, checkout = peer.state["integration"], self.root / "second"
        git(integration, "worktree", "add", "-b", "second", str(checkout), batch["base"])
        (checkout / "second.txt").write_text("second job")
        git(checkout, "add", "second.txt")
        git(checkout, "commit", "-m", "second change")
        revision = git(checkout, "rev-parse", "HEAD")
        git(integration, "merge", "--no-ff", "-m", "stage second", "second")
        head = git(integration, "rev-parse", "HEAD")
        batch.update(head=head, members=["reviewed", "second"], merged=2)
        lead["revision"] = head
        self.receipt.write_text(json.dumps(json.loads(self.receipt.read_text()) | {"revision": head}))
        paths = ["second.txt", "later"]
        peer.state["leases"]["second"] = dict(paths=paths, path_base=str(self.root / "repo"))
        second = flow.new_job() | dict(phase="verify", revision=revision, reviewed_revision=revision,
                                      merge_revision=head, candidate_check_id="second-check", queue_cwd=str(checkout),
                                      spec=dict(cwd=str(checkout), paths=paths, target=peer.state["target"]))
        peer.state["jobs"]["second"] = second
        peer.save()
        manifest = {"group": "requester"}
        self.assertIn("overlapping Git write scope later held by peer/second",
                      requester.worker_admission(manifest, job | {"write_scope": ["later"]}, claim=True))
        with patch.dict(second, job_id="unexpected"):
            peer.save()
            self.assertIn("undeclared Git write scope", requester.worker_admission(manifest, job, claim=True))
        peer.save()
        self.assertEqual(requester.worker_admission(manifest, job, claim=True), "")

    def test_verifying_scope_checks_merge_delta_even_when_candidate_is_covered(self):
        peer, requester, job, _ = self.verifying_peer_fixture(extra=True)
        self.assertIn("undeclared Git write scope of peer/reviewed",
                      requester.worker_admission({"group": "requester"}, job, claim=True))

    def test_scoped_dispatch_keeps_unproven_reviewed_peer_blocking(self):
        peer, requester, job, _ = self.reviewed_peer_fixture()
        manifest = {"group": "requester"}
        record = peer.state["jobs"]["reviewed"]
        spec = record["spec"]
        lease = peer.state["leases"]["reviewed"]
        for obj, key, value in ((record, "phase", "mystery"), (record, "phase", "working"),
                                (record, "in_flight", "stage"), (record, "uncertain_dispatch", True),
                                (record, "reason", "review incomplete"), (record, "revision", "a" * 40),
                                (spec, "paths", ["reserved"]), (lease, "paths", ["./reserved", "future.txt"]),
                                (lease, "path_base", str(self.root)), (spec, "target", "other-branch"),
                                (peer.state, "target", None), (job, "cwd", spec["cwd"])):
            with self.subTest(key=key, value=value), patch.dict(obj, {key: value}):
                peer.save()
                self.assertIn("undeclared Git write scope of peer/reviewed",
                              requester.worker_admission(manifest, job, claim=True))
        peer.save()
        checkout = Path(spec["cwd"])
        with patch.object(requester, "scope_writers", return_value=[resources.JournalWriter("manual-task", checkout)]):
            self.assertIn("undeclared Git write scope of peer/reviewed",
                          requester.worker_admission(manifest, job, claim=True))
        (checkout / "dirty.txt").touch()
        self.assertIn("undeclared Git write scope of peer/reviewed",
                      requester.worker_admission(manifest, job, claim=True))
        self.assertNotIn("leases", flow.load_state(requester.path, "requester"))

    def test_scoped_dispatch_proof_checks_both_ends_of_a_rename(self):
        peer, requester, job, git = self.reviewed_peer_fixture()
        record = peer.state["jobs"]["reviewed"]
        checkout = Path(record["spec"]["cwd"])
        git(checkout, "mv", "original.txt", "reserved/moved.txt")
        git(checkout, "commit", "-m", "rename outside reservation")
        record["revision"] = git(checkout, "rev-parse", "HEAD")
        peer.save()
        self.assertIn("undeclared Git write scope of peer/reviewed",
                      requester.worker_admission({"group": "requester"}, job, claim=True))

    def repair_fixture(self, *, dry_run=False, phases=None, failed_phase="test", last_merge=True, cancelled=False):
        owner, member, banners, fix = "m012-frame", "m014-atlas", "m019-banners", "steam-fix"
        controller = self.controller("demogame-agent1", dry_run=dry_run)
        manifest = self.manifest("demogame-agent1", owner, member, banners, fix)
        phases = phases or ["build", "test", "gate", "verify"]
        manifest.update(integration_batch_size=3, phases=phases, line_limits={"agent1": 1})
        jobs = {job["name"]: job for job in manifest["jobs"]}
        lease = dict(line="agent1", paths=["src/steam.rs"])
        for name in (banners, fix):
            jobs[name].update(lease)
        jobs[fix]["repair_for"] = owner
        repo = Path(tempfile.mkdtemp(dir=self.root))
        checkout = manifest["integration"] = str(repo / "integration")

        def git(*args, input=None):
            return subprocess.run(["git", *args], cwd=repo, input=input, check=True,
                                  text=True, capture_output=True).stdout.strip()

        git("init", "--quiet")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        tree = git("mktree", input="")
        base = git("commit-tree", tree, "-m", "base")
        records = {name: flow.new_job() for name in jobs}
        head = base
        for name in (owner, member):
            jobs[name]["target"] = "integration"
            reviewed = git("commit-tree", tree, "-p", base, "-m", name)
            parents = ("-p", reviewed) if name == owner or last_merge else ()
            head = git("commit-tree", tree, "-p", head, *parents, "-m", f"Integrate {name}")
            records[name].update(spec=flow.identity(jobs[name]), revision=reviewed,
                                 reviewed_revision=reviewed, merge_revision=head)
        git("worktree", "add", "--quiet", "-b", "integration", checkout, head)
        failure_index = phases.index(failed_phase)
        checks = []
        for i, phase in enumerate(phases[:failure_index + 1]):
            ident = f"{i + 1:032x}"
            checks.append(dict(phase=phase, submission=dict(id=ident, revision=head, state="queued"),
                               result=dict(id=ident, revision=head, state="failed" if i == failure_index else "passed")))
        failure = f"{owner}: pwq failed: steam regression"
        failed_id = checks[-1]["result"]["id"]
        receipt = self.root / "roadside-queue" / failed_id / "job.json"
        receipt_fields = dict(kind=failed_phase, checkout=checkout, error="steam regression")
        if cancelled:
            failure = f"{owner}: pwq interrupted: cancelled"
            checks[-1].update(submission_key=failed_id, queue_home=str(receipt.parent.parent))
            checks[-1]["result"]["state"] = "interrupted"
            receipt_fields.update(submission_key=failed_id, resource_group=manifest["group"], ended=1,
                                  error="cancelled")
        records[owner].update(phase="blocked", reason=failure, revision=head,
                              job_id=failed_id, phase_index=failure_index, queue_cwd=checkout)
        records[member].update(phase="blocked", reason=failure, queue_cwd=jobs[member]["cwd"])
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps(checks[-1]["result"] | receipt_fields))
        records[banners].update(phase="stage", reason="review PASS", revision="c" * 40,
                                spec=flow.identity(jobs[banners]), attempt=1)
        subprocess.run(["git", "init", "--quiet", jobs[banners]["cwd"]], check=True, capture_output=True)
        controller.state.update(integration=manifest["integration"], target="integration",
                                jobs=records, leases={banners: lease}, stage_owner=owner,
                                stage_batch=dict(members=[owner, member], base=base, head=head, merged=2, checks=checks),
                                stage_phases=phases)
        return controller, manifest, jobs[fix], banners

    def test_pinned_batch_repair_can_start_despite_staged_line_and_path_holder(self):
        controller, manifest, fix, banners = self.repair_fixture()
        normal = {key: value for key, value in fix.items() if key != "repair_for"}
        self.assertIn("line agent1 capacity", resources.reason(manifest, normal, controller.state))
        self.assertIn(f"overlapping job paths held by {banners}",
                      resources.reason(manifest | {"line_limits": {}}, normal, controller.state))
        lease = controller.state["leases"][banners].copy()
        batch = controller.state["stage_batch"].copy()
        controller.tick(manifest, "integration")
        self.action.assert_called_once()
        saved = flow.load_state(controller.path, manifest["group"])
        self.assertEqual(saved["jobs"][fix["name"]]["phase"], "working")
        self.assertEqual(saved["jobs"][fix["name"]]["spec"]["repair_for"], "m012-frame")
        self.assertEqual(saved["jobs"][banners]["phase"], "stage")
        self.assertEqual(saved["leases"][banners], lease)
        self.assertEqual(saved["stage_batch"], batch)

    def test_scoped_repair_worker_requires_cancelled_test_evidence(self):
        controller, manifest, fix, banners = self.repair_fixture(cancelled=True)
        batch = controller.state["stage_batch"]
        check = batch["checks"][-1]
        check["result"]["state"] = "failed"
        messages = controller.tick(manifest, "integration")
        self.assertIn("inconsistent saved test receipt evidence", "\n".join(messages))
        self.assertNotIn(fix["name"], controller.state["leases"])
        self.action.assert_not_called()

        check["result"]["state"] = "interrupted"
        controller.tick(manifest, "integration")
        self.action.assert_called_once()
        saved = flow.load_state(controller.path, manifest["group"])
        self.assertEqual(saved["jobs"][fix["name"]]["phase"], "working")
        self.assertEqual(saved["jobs"][banners]["phase"], "stage")
        self.assertEqual(saved["stage_batch"], batch)

    def test_scoped_repair_uses_only_proven_local_legacy_reservations(self):
        controller, manifest, repair, banners = self.repair_fixture()
        integration = Path(manifest["integration"])
        repo = integration.parent
        record = controller.state["jobs"][banners]
        checkout = integration.parent / "reviewed"
        writer = integration.parent / "writer"

        def git(root, *args):
            return subprocess.run(["git", "-C", str(root), *args], check=True,
                                  text=True, capture_output=True).stdout.strip()

        git(integration, "worktree", "add", "-b", "reviewed", str(checkout))
        git(integration, "worktree", "add", "-b", "writer", str(writer))
        (checkout / "reviewed.txt").write_text("reviewed\n")
        git(checkout, "add", "reviewed.txt")
        git(checkout, "commit", "-m", "reviewed candidate")
        reserved_paths = ["reviewed.txt", "reserved.txt"]
        record["spec"].update(cwd=str(checkout), target="integration", paths=reserved_paths)
        record["revision"] = git(checkout, "rev-parse", "HEAD")
        lease = {"line": "agent1", "paths": reserved_paths, "path_base": str(repo)}
        controller.state["leases"][banners] = lease
        repair.update(cwd=str(writer), paths=["repair.txt"], write_scope=["repair.txt"])
        controller.save()
        batch = controller.state["stage_batch"].copy()

        unproven = f"undeclared Git write scope of {banners}"
        ordinary = {key: value for key, value in repair.items() if key != "repair_for"}
        self.assertIn(unproven, controller.worker_admission(manifest, ordinary, claim=True))
        with patch.dict(record["spec"], target="different"):
            self.assertIn(unproven, controller.worker_admission(manifest, repair, claim=True))
        with patch.object(controller, "scope_writers", return_value=[resources.JournalWriter("active", checkout)]):
            self.assertIn(unproven, controller.worker_admission(manifest, repair, claim=True))
        dirty = checkout / "dirty.txt"
        dirty.touch()
        self.assertIn(unproven, controller.worker_admission(manifest, repair, claim=True))
        dirty.unlink()
        for path in reserved_paths:
            with self.subTest(path=path):
                overlap = repair | {"write_scope": [path]}
                self.assertIn(f"overlapping Git write scope {path} held by {banners}",
                              controller.worker_admission(manifest, overlap, claim=True))
        self.assertNotIn(repair["name"], controller.state["leases"])

        self.assertEqual(controller.worker_admission(manifest, repair, claim=True), "")
        saved = flow.load_state(controller.path, manifest["group"])
        self.assertEqual(saved["leases"][banners], lease)
        self.assertEqual(saved["jobs"][banners], record)
        self.assertEqual(saved["stage_batch"], batch)
        self.assertEqual(saved["leases"][repair["name"]]["write_scope"], ["repair.txt"])

    def test_reviewed_backlog_admits_only_one_extra_and_keeps_stage_leases(self):
        controller, manifest, repair, banners = self.repair_fixture()
        manifest["jobs"].remove(repair)
        manifest["jobs"].extend(self.manifest(manifest["group"], "first", "next")["jobs"])
        for job in manifest["jobs"][-2:]:
            job.update(line="agent1", resources={})
        first, next_job = manifest["jobs"][-2:]
        record = controller.state["jobs"][banners].copy()
        lease = controller.state["leases"][banners].copy()
        self.assertIn("capacity (1/1)", resources.reason(manifest, first, controller.state))

        manifest.update(cap=3, reviewed_backlog_limits={"agent1": 1})
        self.assertIn("overlapping job paths", resources.reason(
            manifest, first | {"paths": lease["paths"]}, controller.state))
        self.assertIn("capacity (1/1)", resources.reason(
            manifest, first, controller.state, occupied_workspaces=[Path(record["spec"]["cwd"])]))
        candidate = next(job for job in manifest["jobs"] if job["name"] == banners)
        candidate["approved"] = False
        self.assertIn("capacity (1/1)", resources.reason(manifest, first, controller.state))
        candidate["approved"] = True
        controller.tick(manifest, "integration")
        self.action.assert_called_once()
        saved = flow.load_state(controller.path, manifest["group"])
        self.assertEqual(saved["jobs"]["first"]["phase"], "working")
        self.assertEqual(saved["jobs"]["next"]["phase"], "ready")
        self.assertIn("capacity (2/2)", resources.reason(manifest, next_job, saved))
        self.assertEqual(saved["jobs"][banners], record)
        self.assertEqual(saved["leases"][banners], lease)
        saved["jobs"][saved["stage_owner"]]["phase"] = "verifying"
        self.assertIn("capacity (2/1)", resources.reason(manifest, next_job, saved))

    def test_scoped_repair_precedes_fresh_backlog_admission(self):
        controller, manifest, repair, _ = self.repair_fixture()
        manifest["reviewed_backlog_limits"] = {"agent1": 1}
        ordinary, = self.manifest(manifest["group"], "ordinary")["jobs"]
        ordinary.update(line="agent1", resources={})
        manifest["jobs"].insert(0, ordinary)
        controller.tick(manifest, "integration")
        self.action.assert_called_once()
        self.assertEqual(controller.state["jobs"][repair["name"]]["phase"], "working")
        self.assertEqual(controller.state["jobs"]["ordinary"]["phase"], "ready")

    def test_repair_rejects_single_parent_failed_head_despite_matching_receipts(self):
        controller, manifest, fix, _ = self.repair_fixture(last_merge=False)
        self.assertEqual(flow.df_stage.integration_head(manifest, "integration"), controller.state["stage_batch"]["head"])
        self.assertIn("must be a two-parent merge", controller.worker_admission(manifest, fix, claim=True))
        self.assertNotIn(fix["name"], controller.state["leases"])
        self.assertNotIn("in_flight", controller.state["jobs"][fix["name"]])
        self.assertFalse(controller.path.exists())
        self.action.assert_not_called()

    def test_repair_waits_if_integration_checkout_moved(self):
        controller, manifest, _, _ = self.repair_fixture()
        with patch.object(flow.df_stage, "integration_head", return_value="d" * 40):
            self.assertIn("pinned failed batch head", "\n".join(controller.tick(manifest, "integration")))
        self.action.assert_not_called()

    def test_repair_rejects_failed_receipt_from_another_checkout(self):
        controller, manifest, fix, banners = self.repair_fixture()
        owner = controller.state["jobs"][fix["repair_for"]]
        receipt = self.root / "roadside-queue" / owner["job_id"] / "job.json"
        receipt.write_text(json.dumps(json.loads(receipt.read_text()) | {
            "checkout": controller.state["jobs"][banners]["spec"]["cwd"]}))
        with patch.object(flow.df_stage, "integration_head", return_value=owner["revision"]):
            messages = controller.tick(manifest, "integration")
        self.assertIn("pwq receipt does not match the failed integration phase, revision and checkout",
                      "\n".join(messages))
        self.assertNotIn(fix["name"], flow.load_state(controller.path, manifest["group"])["leases"])
        self.action.assert_not_called()

    def test_repair_rejects_batch_member_with_a_different_block_reason(self):
        controller, manifest, fix, _ = self.repair_fixture()
        batch = controller.state["stage_batch"]
        controller.state["jobs"][batch["members"][1]]["reason"] += " (different failure)"
        with patch.object(flow.df_stage, "integration_head", return_value=batch["head"]):
            messages = controller.tick(manifest, "integration")
        self.assertIn("batch block reason differs from its owner", "\n".join(messages))
        self.assertNotIn(fix["name"], flow.load_state(controller.path, manifest["group"])["leases"])
        self.action.assert_not_called()

    def test_repair_rechecks_failure_before_launching_another_attempt(self):
        controller, manifest, fix, _ = self.repair_fixture()
        name = fix["name"]
        controller.state["jobs"][name].update(phase="repair", attempt=1, spec=flow.identity(fix))
        controller.state["stage_batch"]["checks"].pop()
        self.assertIn("pinned failed integration batch", "\n".join(controller.tick(manifest, "integration")))
        self.assertEqual(controller.state["jobs"][name]["phase"], "repair")
        self.assertNotIn(name, controller.state["leases"])
        self.action.assert_not_called()

    def writer_run(self, cwd, group, *, register=True, delivery=None, checks=None):
        registry_run = self.root / "external" / group / "2026-01-01-manual-factory" / "run"
        store = RunStore(registry_run)
        task = dict(id="manual", depends_on=[], checks=checks or ["test"], workspace=cwd, artifacts=["file"],
                    delivery=delivery or dict(adapter="files", source=cwd, destination=str(self.root / "out"),
                                              expected_base=None))
        store.append(dict(type="init", project=dict(id="manual", name="Manual", outcome="Fixture",
                                                    revision="1", inputs={}, scope="local", budget={},
                                                    approval_policy="explicit", tasks=[task],
                                                    project_group=dict(id=group, name=group))))
        if register:
            self.registry.register(registry_run)
        return store, dict(task_id="manual", attempt_id="manual-attempt-1")

    def test_native_candidate_releases_writer_until_coordinated_rebase(self):
        controller = self.controller("local", dry_run=True)
        manifest = self.manifest("local", "next")
        job = manifest["jobs"][0]
        job.update(write_scope=["src/other"], resources={})
        controller.state["jobs"]["next"] = flow.new_job()
        main, linked = self.root / "main", Path(job["cwd"])
        subprocess.run(["git", "init", "-q", str(main)], check=True)
        flow._git(main, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "--allow-empty", "-m", "base")
        flow._git(main, "worktree", "add", "-b", "next", str(linked))
        delivery = dict(adapter="git", source=str(main), destination=str(self.root / "out"),
                        expected_base="a" * 40, branch="native", target_branch="main")
        checks = ["check", "review", "integration"]
        store, attempt = self.writer_run(str(main), "external", delivery=delivery, checks=checks)
        store.append(dict(type="claim", worker="native", **attempt))

        def wait():
            return controller.worker_admission(manifest, job, claim=False)

        blocked = f"waiting for undeclared Git write scope of manual in {main}"
        self.assertEqual(wait(), blocked)
        pin = flow._git(main, "rev-parse", "HEAD")
        evidence = dict(check_id="check", candidate_identity=pin, method="check", result="pass",
                        reference="check.log", source="queue", timestamp="2026-01-01T10:00:00Z")
        store.append(dict(type="candidate", identity=pin, evidence=[evidence], **attempt))
        self.assertEqual(wait(), "")
        with self.assertRaisesRegex(ValueError, "Required acceptance evidence"):
            store.append(dict(type="review", identity=pin, delivery=delivery, reviewer="independent",
                              decision="accept", checks=dict.fromkeys(checks, "pass"), **attempt))
        store.append(dict(type="rebase", expected_base="b" * 40, reason="target advanced", **attempt))
        self.assertEqual(wait(), blocked)
        task = store.snapshot()["tasks"]["manual"]
        self.assertEqual(task["current_attempt"], attempt["attempt_id"])
        self.assertEqual(task["attempts"][-1]["superseded"][0]["candidate"]["identity"], pin)
        self.action.assert_not_called()

    def test_repair_rechecks_peer_checkout_intent_after_the_journal_scan(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = Path(controller.state["jobs"][banners]["spec"]["cwd"])
        peer = self.controller("peer")
        writer = flow.new_job() | {"in_flight": "ready", "spec": {"cwd": str(cwd / "nested")}}
        peer.state.update(jobs={"writer": writer}, leases={"writer": {"paths": [str(self.root / "other")]}})
        scan = flow.group_runs

        def scan_then_publish(registry, docs, group):
            yield from scan(registry, docs, group)
            if group is None:
                with flow.flow_state_lock(self.flows):
                    peer.save()

        head = controller.state["stage_batch"]["head"]
        with patch.object(flow.df_stage, "integration_head", return_value=head):
            with patch.object(flow, "group_runs", side_effect=scan_then_publish):
                self.assertIn("waiting for line agent1 capacity",
                              controller.worker_admission(manifest, fix, claim=True))
            writer.pop("in_flight")
            writer.update(phase="blocked", uncertain_dispatch=True)
            with flow.flow_state_lock(self.flows):
                peer.save()
            self.assertIn("overlapping job paths",
                          controller.worker_admission(manifest | {"line_limits": {}}, fix, claim=True))
            writer.pop("spec")
            with flow.flow_state_lock(self.flows):
                peer.save()
            self.assertTrue(controller.worker_admission(manifest, fix, claim=True))
            self.assertNotIn(fix["name"], controller.state["leases"])
            self.assertNotIn("in_flight", controller.state["jobs"][fix["name"]])
            self.assertFalse(controller.path.exists())
            writer["spec"] = {"cwd": str(self.root / "separate")}
            with flow.flow_state_lock(self.flows):
                peer.save()
            self.assertEqual(controller.worker_admission(manifest, fix, claim=True), "")
        self.assertIn(fix["name"], flow.load_state(controller.path, manifest["group"])["leases"])

    def test_repair_serializes_public_claim_and_run_registration_through_save(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = controller.state["jobs"][banners]["spec"]["cwd"]
        store, event = self.writer_run(cwd, "direct")
        incoming, incoming_event = self.writer_run(cwd, "incoming", register=False)
        incoming.append(dict(type="claim", worker="fixture", **incoming_event))
        handoff = self.root / "claim.json"
        handoff.write_text(json.dumps(dict(type="claim", worker="fixture", **event)))
        original_save = flow.save_state
        flock = fcntl.flock

        def invoke(run, *args):
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = factory_cli(["--run-dir", str(run.root), *args])
            return result, stderr.getvalue()

        def save(path, state):
            if state["jobs"][fix["name"]].get("in_flight"):
                # Probe the real lock without waiting on this save to release it.
                with patch.object(fcntl, "flock", side_effect=lambda fd, mode: flock(fd, mode | fcntl.LOCK_NB)):
                    claim = invoke(store, "record", str(handoff))
                    registration = invoke(incoming, "register", "--allow-temp")
                for code, error in (claim, registration):
                    self.assertEqual(code, 1, error)
                    self.assertIn(os.strerror(EAGAIN), error)
                self.assertEqual(store.snapshot()["tasks"][event["task_id"]]["status"], "ready")
                self.assertNotIn(str(incoming.root), {row["path"] for row in self.registry.records()})
            original_save(path, state)

        with patch.object(flow, "save_state", side_effect=save), patch.object(
                flow.df_stage, "integration_head", return_value=controller.state["stage_batch"]["head"]):
            self.assertEqual(controller.worker_admission(manifest, fix, claim=True), "")
        self.assertIn(fix["name"], flow.load_state(controller.path, manifest["group"])["leases"])
        self.assertEqual(invoke(store, "record", str(handoff)), (0, ""))
        self.assertEqual(invoke(incoming, "register", "--allow-temp"), (0, ""))

    def test_repair_sees_foreign_writer_claim_published_during_measurement(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = controller.state["jobs"][banners]["spec"]["cwd"]
        store, event = self.writer_run(cwd, "another-group")

        def measure(manifest, job):
            with flow.df_stage.staging_lock(Path(cwd), blocking=False):
                store.append(dict(type="claim", worker="fixture", workspace=cwd, **event))
            return {"cpu": 4}

        with patch.object(resources, "measure", side_effect=measure), patch.object(
                flow.df_stage, "integration_head", return_value=controller.state["stage_batch"]["head"]):
            messages = controller.tick(manifest, "integration")
        self.assertIn(f"Wait {fix['name']} (waiting for line agent1 capacity", "\n".join(messages))
        saved = flow.load_state(controller.path, manifest["group"])
        self.assertNotIn(fix["name"], saved["leases"])
        self.assertNotIn("in_flight", saved["jobs"][fix["name"]])
        self.action.assert_not_called()

    def test_repair_sees_active_run_registered_during_measurement(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = controller.state["jobs"][banners]["spec"]["cwd"]
        store, event = self.writer_run(cwd, "incoming", register=False)
        store.append(dict(type="claim", worker="fixture", **event))

        def measure(manifest, job):
            self.registry.register(store.root)
            return {"cpu": 4}

        with patch.object(resources, "measure", side_effect=measure):
            self.assertIn("waiting for line agent1 capacity",
                          controller.worker_admission(manifest, fix, claim=True))
        self.assertNotIn(fix["name"], controller.state["leases"])
        self.assertFalse(controller.path.exists())

    def test_repair_waits_for_busy_checkout_and_holds_lock_through_claim(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = Path(controller.state["jobs"][banners]["spec"]["cwd"])
        original_save = flow.save_state

        def save(path, state):
            if state["jobs"][fix["name"]].get("in_flight"):
                with self.assertRaisesRegex(RuntimeError, "staging lock is busy"):
                    with flow.df_stage.staging_lock(cwd, blocking=False):
                        self.fail("checkout lock was released before the repair claim")
            original_save(path, state)

        with patch.object(flow.df_stage, "integration_head", return_value=controller.state["stage_batch"]["head"]):
            with flow.df_stage.staging_lock(cwd, blocking=False):
                messages = controller.tick(manifest, "integration")
                self.assertIn("waiting for repair checkout ownership", "\n".join(messages))
                self.assertNotIn(fix["name"], controller.state["leases"])
                self.action.assert_not_called()
            with patch.object(flow, "save_state", side_effect=save):
                controller.tick(manifest, "integration")
        self.action.assert_called_once()

    def test_repair_keeps_leases_for_registered_writers_across_groups(self):
        controller, manifest, fix, banners = self.repair_fixture()
        cwd = controller.state["jobs"][banners]["spec"]["cwd"]
        head = controller.state["stage_batch"]["head"]
        controller.path.parent.mkdir(parents=True)
        scan = flow.group_runs

        def unlocked_scan(registry, docs, group):
            if group is None:
                fd = os.open(self.flows, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
            yield from scan(registry, docs, group)

        for group in (manifest["group"], "another-group"):
            with self.subTest(group=group):
                store, event = self.writer_run(cwd, group)
                store.append(dict(type="claim", worker="fixture", workspace=cwd, **event))
                manifest["cap"] = 2 if group == manifest["group"] else 1
                local_pending = int(group == manifest["group"])
                with patch.object(flow, "group_runs", side_effect=unlocked_scan), patch.object(
                        flow.df_stage, "integration_head", return_value=head):
                    messages = controller.tick(manifest, "integration")
                    self.assertIn(f"0 active, {local_pending} pending writers, cap {manifest['cap']}", messages[0])
                    self.assertIn(f"Wait {fix['name']} (waiting for line agent1 capacity", "\n".join(messages))
                    store.append(dict(type="progress", message="Started", **event,
                                      launch=dict(id="writer", role="worker", phase="start")))
                    messages = controller.tick(manifest | {"line_limits": {}}, "integration")
                    self.assertIn(f"{local_pending} active, 0 pending writers, cap {manifest['cap']}", messages[0])
                    self.assertIn(f"overlapping job paths held by {banners}", "\n".join(messages))
                    self.action.assert_not_called()
                store.append(dict(type="interrupt", reason="Finished fixture", confirmed_stopped=True, **event))
        with patch.object(flow.df_stage, "integration_head", return_value=head):
            controller.tick(manifest, "integration")
        self.action.assert_called_once()

    def test_repair_keeps_lease_for_actual_launch_cwd_override_until_exit(self):
        controller, manifest, fix, banners = self.repair_fixture()
        checkout = Path(controller.state["jobs"][banners]["spec"]["cwd"])
        declared = self.root / "declared"
        declared.mkdir()
        store, event = self.writer_run(str(declared), "another-group")
        store.append(dict(type="claim", worker="fixture", **event))
        folder = store.root.parent
        (folder / "handoffs").mkdir()
        brief = folder / "brief.md"
        brief.write_text("Fixture")
        ready, release = self.root / "runtime-cwd", self.root / "release"
        runtime = self.root / "fake-codex"
        runtime.write_text(f"#!{sys.executable}\n"
                           "from pathlib import Path\nimport sys\nimport time\n"
                           f"ready = Path({str(ready)!r})\n"
                           "record = ready.with_suffix('.tmp')\n"
                           "record.write_text(str(Path.cwd()))\n"
                           "record.replace(ready)\n"
                           "for _ in range(500):\n"
                           f"    if Path({str(release)!r}).exists():\n"
                           "        Path(sys.argv[sys.argv.index('-o') + 1]).write_text('Fixture report')\n"
                           "        sys.exit(0)\n"
                           "    time.sleep(0.02)\n"
                           "sys.exit(1)\n")
        runtime.chmod(0o755)
        args = [sys.executable, str(flow.HERE / "df-launch"), "manual", "--foreground",
                "--runtime", "codex", "--brief", str(brief), "--cwd", str(checkout)]
        env = dict(os.environ, DF_LAUNCH_CODEX=str(runtime), DF_DOCS=str(folder.parent),
                   DF_WT=str(self.root), DF_GAME=str(declared), DF_FACTORY=str(flow.HERE.parents[1]),
                   DF_PYTHON=sys.executable)
        self.assertEqual(controller.worker_admission(manifest, fix, claim=False), "")
        with subprocess.Popen(args, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and launcher.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.is_file(), "stub runtime did not start")
                self.assertEqual(ready.read_text(), str(checkout))
                journal = store.snapshot()
                start = next(event for event in journal["events"] if event.get("launch", {}).get("phase") == "start")
                self.assertEqual(start["launch"]["cwd"], str(checkout))
                self.assertEqual(flow.occupied_slots(journal), (1, 0))
                self.assertIn("line agent1 capacity", controller.worker_admission(manifest, fix, claim=True))
                path_only = manifest | {"line_limits": {}}
                overlap = f"overlapping job paths held by {banners}"
                self.assertIn(overlap, controller.worker_admission(path_only, fix, claim=True))

                # Exercise compatibility with older df-launch journal entries and their request file.
                start["launch"].pop("cwd")
                with patch.object(flow, "group_runs", return_value=iter([journal])):
                    self.assertIn(overlap, controller.worker_admission(path_only, fix, claim=True))
                self.assertNotIn(fix["name"], controller.state["leases"])
            finally:
                release.touch()
                stdout, stderr = launcher.communicate(timeout=10)
        self.assertEqual(launcher.returncode, 0, stdout + stderr)
        self.assertEqual(flow.occupied_slots(store.snapshot()), (0, 0))
        self.assertEqual(controller.worker_admission(manifest, fix, claim=True), "")
        self.assertIn(fix["name"], flow.load_state(controller.path, manifest["group"])["leases"])

    def test_repair_requires_supported_failure_and_saved_build_phase(self):
        for phases, failed in ((["test", "verify"], "test"),
                               (["build", "verify", "gate"], "verify"), (["build", "walk"], "walk")):
            with self.subTest(phases=phases, failed=failed):
                controller, manifest, fix, _ = self.repair_fixture(phases=phases, failed_phase=failed)
                self.assertIn("pinned failed integration batch", resources.reason(manifest, fix, controller.state))
        for failed in ("build", "test", "gate", "verify"):
            with self.subTest(failed=failed):
                controller, manifest, fix, _ = self.repair_fixture(failed_phase=failed)
                self.assertEqual(resources.reason(manifest, fix, controller.state), "")

    def test_repair_requires_all_earlier_passed_receipts_pinned_to_the_failed_head(self):
        controller, manifest, fix, _ = self.repair_fixture()
        controller.state["stage_batch"]["checks"][0] = {}
        self.assertIn("pinned failed integration batch", resources.reason(manifest, fix, controller.state))

        controller, manifest, fix, _ = self.repair_fixture(failed_phase="gate")
        batch = controller.state["stage_batch"]
        build, test, gate = batch["checks"]
        duplicate = test | {field: test[field] | {"id": build[field]["id"]} for field in ("submission", "result")}
        for checks in ([{}, test, gate], [build, gate], [test, build, gate], [build, duplicate, gate],
                       [build, test | {"result": test["result"] | {"state": "failed"}}, gate],
                       [build, test | {"submission": test["submission"] | {"state": "passed"}}, gate],
                       [build, test | {"result": test["result"] | {"revision": batch["base"]}}, gate]):
            with self.subTest(checks=checks), patch.dict(batch, checks=checks):
                self.assertIn("pinned failed integration batch", resources.reason(manifest, fix, controller.state))

    def test_repair_requires_a_current_pinned_failure_even_with_no_conflicts(self):
        for changed in ("cleared", "resumed", "other owner", "partial merge", "moved pin", "wrong receipt",
                        "missing receipt", "interrupted owner", "already a member"):
            with self.subTest(changed=changed):
                controller, manifest, fix, _ = self.repair_fixture()
                state = controller.state
                state["leases"].clear()
                batch = state["stage_batch"]
                owner = state["jobs"][state["stage_owner"]]
                if changed == "cleared":
                    controller.release_stage()
                elif changed == "resumed":
                    owner["phase"] = "verify"
                elif changed == "other owner":
                    state["stage_owner"] = "m014-atlas"
                elif changed == "partial merge":
                    batch["merged"] -= 1
                elif changed == "moved pin":
                    batch["head"] = "d" * 40
                elif changed == "wrong receipt":
                    batch["checks"][-1]["result"]["revision"] = batch["base"]
                elif changed == "missing receipt":
                    batch["checks"].pop()
                elif changed == "interrupted owner":
                    owner["reason"] = "interrupted during verify"
                elif changed == "already a member":
                    batch["members"][-1] = fix["name"]
                self.assertIn("pinned failed integration batch", resources.reason(manifest, fix, state))

    def test_repair_admission_preserves_worker_and_non_path_leases(self):
        controller, manifest, fix, banners = self.repair_fixture()
        state = controller.state
        record, lease = state["jobs"][banners], state["leases"][banners]
        for fields in (dict(phase="working"), dict(phase="checking"), dict(reason=""),
                       dict(uncertain_dispatch=True), dict(in_flight="stage")):
            with self.subTest(fields=fields), patch.dict(record, fields):
                self.assertIn("line agent1 capacity", resources.reason(manifest, fix, state))
                self.assertIn("overlapping job paths", resources.reason(manifest | {"line_limits": {}}, fix, state))
        peer = {"jobs": {banners: record}, "leases": {banners: lease}}
        self.assertIn(f"peer/{banners}", resources.reason(manifest, fix, state, peers=[("peer", peer)]))
        for fields, reason in (({"resource_keys": ["queue"]}, "resource key queue"),
                               ({"resources": {"gpu": True}}, "GPU lease"),
                               ({"resources": {"lane": "build-a"}}, "lane build-a lease")):
            with self.subTest(fields=fields), patch.dict(lease, fields), patch.dict(fix, fields):
                self.assertIn(reason, resources.reason(manifest, fix, state))
        self.assertIn("cpu capacity", resources.reason(manifest, fix, state, capacities={"cpu": 3}))

    def test_repair_respects_approval_and_cap(self):
        for fields, wait in (({"approved": False}, "requires approval"),
                             ({"independent": False}, "requires approval"),
                             ({"blocked": True}, "requires approval"),
                             ({}, "worker and reviewer capacity is full")):
            with self.subTest(fields=fields):
                controller, manifest, fix, _ = self.repair_fixture(dry_run=True)
                fix.update(fields)
                controller.state["jobs"]["another-writer"] = flow.new_job() | {"phase": "working"}
                with patch.object(flow.df_stage, "integration_head",
                                  return_value=controller.state["stage_batch"]["head"]):
                    self.assertIn(wait, "\n".join(controller.tick(manifest, "integration")))
        self.action.assert_not_called()

    def test_claim_is_written_under_lock_and_visible_before_process_starts(self):
        first = self.controller("first")
        other = self.controller("other")
        original_save = flow.save_state

        def lock_available():
            fd = os.open(self.flows, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    return False
            finally:
                os.close(fd)

        def save(path, state):
            if path == first.path and state["jobs"]["writer"].get("in_flight"):
                self.assertFalse(lock_available())
            original_save(path, state)

        def spawn(manifest, job, state):
            self.assertTrue(lock_available())
            self.assertEqual(flow.load_state(first.path, "first")["jobs"]["writer"]["in_flight"], "ready")
            self.assertIn("Wait writer (waiting for cpu capacity", "\n".join(
                other.tick(self.manifest("other", "writer"), "integration")))
            return {"phase": "working"}

        self.action.side_effect = spawn
        with patch.object(flow, "save_state", side_effect=save):
            first.tick(self.manifest("first", "writer"), "integration")
        self.action.assert_called_once()
        self.assertEqual(flow.load_state(first.path, "first")["jobs"]["writer"]["phase"], "working")
        self.assertEqual(flow.load_state(other.path, "other")["jobs"]["writer"]["phase"], "ready")

    def test_dry_run_checks_holds_without_locking_creating_state_or_spawning(self):
        self.holds["reserved"] = {"cpu": 1}
        manifest = self.manifest("local", "writer") | {"cap": 15}
        with patch.object(flow, "flow_state_lock") as lock:
            messages = self.controller("local", dry_run=True).tick(manifest, "integration")
        self.assertIn("1 reserved for other projects", "\n".join(messages))
        self.assertFalse(self.registry.root.exists())
        lock.assert_not_called()
        self.action.assert_not_called()

    def test_dry_run_lists_incompatible_lease_owners_without_changing_primary_wait(self):
        manifest = self.manifest("local", "candidate")
        job = manifest["jobs"][0]
        source = self.root / "repo" / "src"
        repository = str(source.parent / ".git")
        job.update(resources={}, write_scope=["src/tool.rs"], paths=[str(source / "tool.rs")])
        legacy = self.controller("legacy")
        peers = self.controller("peers")
        for controller, name, phase, lease in (
            (legacy, "unknown", "working", {"scope_repo": repository}),
            (peers, "path", "working", {"paths": [str(source)], "scope_repo": repository}),
            (peers, "scope", "working", {"write_scope": ["src"], "scope_repo": repository}),
            (peers, "disjoint", "working", {"write_scope": ["README.md"], "scope_repo": repository}),
            (peers, "finished", "verified", {"write_scope": ["src"], "scope_repo": repository}),
        ):
            controller.state["jobs"][name] = flow.new_job() | {"phase": phase}
            controller.state.setdefault("leases", {})[name] = lease
        legacy.save()
        peers.save()
        saved = {controller.path: controller.path.read_bytes() for controller in (legacy, peers)}
        local = self.controller("local", dry_run=True)
        unknown = "waiting for undeclared Git write scope of legacy/unknown"
        path = "waiting for overlapping job paths held by peers/path"
        scope = "waiting for overlapping Git write scope src/tool.rs held by peers/scope"
        manual = self.root / "manual"
        journal = f"waiting for undeclared Git write scope of manual-test in {manual}"
        with (patch.object(flow, "scope_repository", return_value=repository),
              patch.object(resources, "scope_repository", return_value=repository),
              patch.object(local, "scope_writers", return_value=[resources.JournalWriter("manual-test", manual)]),
              patch.object(flow, "flow_state_lock") as lock):
            messages = local.tick(manifest, "integration")
            self.assertEqual(local.worker_admission(manifest, job, claim=False), path)
            job["resources"] = {"cpu": 5}
            capacity_wait = local.tick(manifest, "integration")
        self.assertIn(f"Wait candidate ({path})", messages)
        self.assertEqual([line for line in messages if line.startswith("Lease conflict")],
                         [f"Lease conflict for candidate ({reason})" for reason in (scope, unknown, journal)])
        self.assertTrue(any(line.startswith("Wait candidate (waiting for cpu capacity")
                            for line in capacity_wait))
        self.assertEqual([line for line in capacity_wait if line.startswith("Lease conflict")],
                         [f"Lease conflict for candidate ({reason})"
                          for reason in (path, scope, unknown, journal)])
        self.assertFalse(local.path.exists())
        self.assertEqual({file: file.read_bytes() for file in saved}, saved)
        lock.assert_not_called()
        self.action.assert_not_called()

    def test_transient_read_failure_retries_without_losing_approval(self):
        self.lookup.side_effect = [OSError("snapshot unavailable"), {}]
        local = self.controller("local")
        manifest = self.manifest("local", "first")
        self.assertIn("snapshot unavailable", str(local.tick(manifest, "integration")))
        self.assertEqual(local.state["jobs"]["first"]["phase"], "ready")
        local.tick(manifest, "integration")
        self.assertEqual(local.state["jobs"]["first"]["phase"], "working")

    def test_known_launch_failure_releases_capacity_for_next_job(self):
        self.action.side_effect = [OSError("cannot start df-task"), {"phase": "working"}]
        local = self.controller("local")
        local.tick(self.manifest("local", "first", "second"), "integration")
        state = flow.load_state(local.path, "local")
        self.assertEqual(state["jobs"]["first"]["phase"], "blocked")
        self.assertNotIn("uncertain_dispatch", state["jobs"]["first"])
        self.assertEqual(state["jobs"]["second"]["phase"], "working")
        self.assertEqual(set(state["leases"]), {"second"})

    def test_missing_action_module_releases_the_unstarted_claim(self):
        local = self.controller("local")
        with patch.dict(sys.modules, {"df_actions": None}):
            messages = local.tick(self.manifest("local", "writer"), "integration")
        self.assertIn("cannot load df_actions", "\n".join(messages))
        self.assertNotIn("writer", local.state["leases"])

    def test_repair_handoff_interruption_keeps_the_lease_across_recovery(self):
        local = self.controller("local")
        local.state["jobs"]["writer"] = flow.new_job() | {"phase": "repair", "attempt": 1}
        self.action.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            local.tick(self.manifest("local", "writer"), "integration")
        local = self.controller("local")
        local.recover()
        self.assertTrue(local.state["jobs"]["writer"]["uncertain_dispatch"])
        self.assertIn("writer", local.state["leases"])
        other = self.controller("other")
        self.assertIn("4 leased", "\n".join(other.tick(self.manifest("other", "writer"), "integration")))
        self.action.assert_called_once()

    def test_invalid_launch_receipt_keeps_the_lease_for_reconciliation(self):
        self.action.return_value = {"phase": "ready"}
        local = self.controller("local")
        local.tick(self.manifest("local", "writer"), "integration")
        state = flow.load_state(local.path, "local")
        self.assertTrue(state["jobs"]["writer"]["uncertain_dispatch"])
        self.assertIn("writer", state["leases"])

    def test_worker_handoff_timeout_keeps_the_lease_for_reconciliation(self):
        local = self.controller("local")
        manifest = self.manifest("local", "writer", "peer") | {"cap": 2}
        with patch.object(resources, "measure", return_value={"cpu": 8}):
            local.tick(manifest, "integration")
        self.action.return_value = {"phase": "blocked", "reason": "worker handoff timed out before journal start"}
        messages = local.tick(manifest, "integration")
        state = flow.load_state(local.path, "local")
        ids = []
        for name, record in state["jobs"].items():
            self.assertTrue(record["uncertain_dispatch"])
            self.assertIn(name, state["leases"])
            ident = record["handoff_transition_id"]
            self.assertRegex(ident, r"^[0-9a-f]{32}$")
            self.assertIn(f"{name} advanced to blocked ({record['reason']}) [handoff transition {ident}]", messages)
            ids.append(ident)
        self.assertEqual(len(set(ids)), 2)
        self.assertNotIn("handoff transition", "\n".join(local.tick(manifest, "integration")))
        self.assertEqual(state["jobs"], flow.load_state(local.path, "local")["jobs"])

    def test_confirmed_worker_exit_with_dirty_draft_releases_the_lease(self):
        local = self.controller("local")
        manifest = self.manifest("local", "writer")
        local.tick(manifest, "integration")
        self.action.side_effect = RuntimeError("worktree is not clean: draft")
        local.tick(manifest, "integration")
        state = flow.load_state(local.path, "local")
        self.assertNotIn("uncertain_dispatch", state["jobs"]["writer"])
        self.assertNotIn("writer", state["leases"])
        self.action.side_effect = None
        manifest["finish_drafts"] = {"writer": 1}
        local.tick(manifest, "integration")
        self.assertEqual(local.state["jobs"]["writer"]["phase"], "working")


if __name__ == "__main__":
    unittest.main()
