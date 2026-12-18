import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from dark_factory.state import RunStore


def make_run(path, name, task="task", git_destination=None, **metadata):
    delivery = {"adapter": "files", "source": str(path / "source"),
                "destination": str(path / "destination"), "expected_base": None}
    if git_destination is not None:
        delivery.update(adapter="git", destination=str(git_destination), expected_base="0" * 40,
                        branch="task", target_branch="main")
    store = RunStore(path)
    store.append({"type": "init", "project": {
        "id": name, "name": name, "outcome": "Fixture", "revision": "1",
        "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
        **metadata,
        "tasks": [{"id": task, "depends_on": [], "checks": ["test"],
                   "workspace": str(path / "work"), "artifacts": ["file"],
                   "delivery": delivery}],
    }})
    store.append({"type": "claim", "task_id": task, "attempt_id": "attempt", "worker": "worker-" + name})
    return store


class RegistryTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.state = self.root / "state"
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.state))

    def registry(self):
        from dark_factory.registry import RunRegistry
        return RunRegistry(self.state / "dark-factory")

    def test_completed_assignment_is_history_without_delivery_or_rework(self):
        from dark_factory.registry import RunCatalog, read_run

        registry = self.registry()
        store = make_run(self.root / "merged", "merged")
        registry.register(store.root)
        state = read_run(store.root)
        state["tasks"]["task"].update(status="completed", writer_pending=False,
                                      rework_request={"reason": "old request"})
        with patch("dark_factory.registry.read_run", return_value=state):
            row = RunCatalog(registry, store.root).describe_run(registry.records()[0])
        self.assertEqual(row["state"], "history")
        self.assertEqual(row["delivered"], 0)
        self.assertEqual(row["tasks"][0]["rework"], [])
        self.assertNotIn("completed", row["tasks"][0])

    def test_fresh_home_is_private_even_with_group_umask(self):
        previous = os.umask(0o002)
        try:
            with self.registry().locked():
                self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        finally:
            os.umask(previous)

    def test_successor_needs_a_matching_live_heartbeat_for_assignments_and_runs(self):
        from dark_factory.monitor import flow_snapshot
        from dark_factory.registry import RunCatalog

        registry = self.registry()
        group = "suite-agent1"
        destination = self.root / "integration"
        store = make_run(self.root / "old", "old", "old", git_destination=destination,
                         project_group={"id": group, "name": "Suite"})
        store.append(dict(type="block", task_id="old", attempt_id="attempt",
                          reason="Stopped", confirmed_stopped=True))
        registry.register(store.root)
        catalog = RunCatalog(registry, self.root / "old")
        lane = registry.root / "flows" / group
        lane.mkdir(parents=True)
        jobs = {"old": dict(phase="blocked", run_name="old", attempt=1,
                            reason="worker exited without a new commit"),
                "new": dict(phase="working", run_name="new", attempt=1)}
        state = dict(group=group, integration=str(destination), jobs=jobs)
        beat = dict(group=group, event="heartbeat", timestamp=int(time.time()),
                    manifest_job_ids=["old", "new"], superseded_by={"old": "new"})
        for heartbeat, record, archived in ((beat, state, True), (beat | dict(timestamp=1), state, False),
                                             (beat, state | dict(leases={"old": {}}), False)):
            (lane / "state.json").write_text(json.dumps(record))
            (lane / "heartbeat.json").write_text(json.dumps(heartbeat))
            with patch.dict(os.environ, self.env):
                snapshot, = flow_snapshot()
                if archived:
                    self.assertEqual(snapshot["assignments"], ["new"])
                elif snapshot["assignments"] is not None:
                    self.assertIn("old", snapshot["assignments"])
            row, = catalog.describe()["runs"]
            self.assertEqual(row["state"], "history" if archived else "waiting")

    def test_withdrawn_review_leaves_assignments_and_waiting_only_with_matching_evidence(self):
        from dark_factory.monitor import flow_snapshot
        from dark_factory.registry import RunCatalog

        registry = self.registry()
        group = "suite-agent1"
        destination = self.root / "integration"
        store = make_run(self.root / "old", "old", "old", git_destination=destination,
                         project_group={"id": group, "name": "Suite"})
        store.append(dict(type="block", task_id="old", attempt_id="attempt",
                          reason="Stopped", confirmed_stopped=True))
        registry.register(store.root)
        catalog = RunCatalog(registry, self.root / "old")
        lane = registry.root / "flows" / group
        lane.mkdir(parents=True)
        beat = dict(group=group, event="heartbeat", timestamp=int(time.time()), manifest_job_ids=["old"])
        (lane / "heartbeat.json").write_text(json.dumps(beat))
        evidence = dict(group=group, job="old", attempt=1, revision="a"*40, check="b"*32,
                        reason="cancelled", journal="/run/events.json", lease={"paths": ["file"]},
                        review_launch="review", time=70, previous_updated=60)
        job = dict(phase="blocked", run_name="old", attempt=1, reason="owner withdrew reviewed candidate",
                   job_id=evidence["check"], revision=evidence["revision"], withdrawal=evidence, updated=70)
        for changes, other in [({}, {}), ({"revision": "c"*40}, {}), ({"uncertain_dispatch": True}, {}),
                               ({"withdrawal": {}}, {}), ({}, {"leases": {"old": {}}}),
                               ({}, {"stage_owner": "old"}), ({}, {"stage_batch": {"members": ["old"]}})]:
            state = dict(group=group, integration=str(destination), jobs={"old": job | changes}, **other)
            (lane / "state.json").write_text(json.dumps(state))
            archived = not changes and not other
            with patch.dict(os.environ, self.env):
                snapshot, = flow_snapshot()
                self.assertEqual(snapshot["assignments"], [] if archived else ["old"])
            row, = catalog.describe()["runs"]
            self.assertEqual(row["state"], "history" if archived else "waiting")

    def test_explicit_retirement_preserves_history_and_never_masks_a_disconnection(self):
        from dark_factory.monitor import flow_snapshot
        from dark_factory.registry import RunCatalog

        registry = self.registry()
        group = "suite-agent1"
        destination = self.root / "integration"
        store = make_run(self.root / "old", "old", "old", git_destination=destination,
                         project_group={"id": group, "name": "Suite"})
        store.append(dict(type="block", task_id="old", attempt_id="attempt",
                          reason="Stopped", confirmed_stopped=True))
        registry.register(store.root)
        catalog = RunCatalog(registry, self.root / "old")
        lane = registry.root / "flows" / group
        lane.mkdir(parents=True)
        jobs = {"old": dict(phase="blocked", run_name="old", attempt=1), "done": dict(phase="verified")}
        state = dict(group=group, integration=str(destination), jobs=jobs)
        stamp = int(time.time()) - 60
        beat = dict(group=group, event="heartbeat", timestamp=stamp, manifest_job_ids=["done"])
        marker = dict(group=group, last_heartbeat=stamp)

        def check(retired, *, record=state, heartbeat=beat, notice=marker):
            (lane / "state.json").write_text(json.dumps(record))
            (lane / "heartbeat.json").write_text(json.dumps(heartbeat))
            if notice:
                (lane / "retired.json").write_text(json.dumps(notice))
            with patch.dict(os.environ, self.env):
                self.assertEqual(len(flow_snapshot()), 0 if retired else 1)
            row, = catalog.describe()["runs"]
            self.assertEqual(row["state"], "outside" if retired else "waiting")

        check(False, notice=None)
        check(True)
        check(False, notice=marker | dict(group="another"))
        check(False, heartbeat={})
        check(False, heartbeat=beat | dict(blockers={"old": "blocked"}))
        check(False, heartbeat=beat | dict(blocked_stage_id="stage"))
        check(False, heartbeat=beat | dict(timestamp=stamp + 1))
        check(False, heartbeat=beat | dict(manifest_job_ids=["old"]))
        check(False, heartbeat=beat | dict(manifest_job_ids=[None]))
        check(False, record=state | dict(stage_owner="old"))
        check(False, record=state | dict(leases={"old": {}}))
        check(False, record=state | dict(jobs=jobs | {"new": dict(phase="working")}))
        check(False, record=state | dict(jobs=jobs | {"new": dict(phase="ready", in_flight=True)}))
        check(False, record=state | dict(jobs=jobs | {"old": jobs["old"] | dict(uncertain_dispatch=True)}))
        check(False, heartbeat=beat | dict(timestamp=int(time.time()), manifest_job_ids=["old"]))

    def test_catalog_separates_waiting_from_managed_and_outside_runs(self):
        from dark_factory.registry import RunCatalog
        registry = self.registry()
        group = {"id": "suite", "name": "Suite"}
        destination = self.root / "integration"
        journals = {}
        for name in ("blocked", "stage", "old", "verified", "active", "manual", "retired-retry-2",
                     "different", "unknown", "uncertain", "owner", "stage-retry-3", "new"):
            project = {} if name == "manual" else {"project_group": group}
            target = {"different": self.root / "other", "unknown": None}.get(name, destination)
            store = make_run(self.root / name, name, name, git_destination=target, **project)
            if name != "active":
                store.append({"type": "block", "task_id": name, "attempt_id": "attempt",
                              "reason": "Stopped", "confirmed_stopped": True})
            registry.register(store.root)
            journals[store.journal] = store.journal.read_bytes()
        flow = registry.root / "flows" / group["id"] / "state.json"
        flow.parent.mkdir(parents=True)
        jobs = {name: {"run_name": name, "attempt": 1, "phase": name}
                for name in ("blocked", "stage", "verified")}
        jobs.update(retired=dict(jobs["blocked"], run_name="retired-retry-2", attempt=2),
                    uncertain=dict(jobs["blocked"], run_name="uncertain", uncertain_dispatch=True),
                    owner=dict(jobs["blocked"], run_name="owner"))
        state = {"group": group["id"], "integration": str(destination), "jobs": jobs, "stage_owner": "owner"}
        flow.write_text(json.dumps(state))
        catalog = RunCatalog(registry, self.root / "active")
        registry_before = registry.path.read_bytes()

        def rows():
            return {row["name"]: row for row in catalog.describe()["runs"]}

        beat = flow.with_name("heartbeat.json")
        timestamp = int(time.time())
        heartbeat = dict(event="heartbeat", group=group["id"], timestamp=timestamp,
                         manifest_job_ids=["blocked", "stage", "verified", "new"])
        outside = {"old", "retired-retry-2", "different"}
        for label, payload in {
            "missing": None,
            "invalid JSON": "{",
            "stale": json.dumps(heartbeat | {"timestamp": timestamp - 30}),
            "future": json.dumps(heartbeat | {"timestamp": timestamp + 30}),
            "wrong group": json.dumps(heartbeat | {"group": "other"}),
            "wrong event": json.dumps(heartbeat | {"event": "refill"}),
            "invalid IDs": json.dumps(heartbeat | {"manifest_job_ids": ["blocked", None]}),
        }.items():
            with self.subTest(snapshot=label):
                if payload is not None:
                    beat.write_text(payload)
                current = rows()
                for name in outside | {"stage"}:
                    self.assertEqual(current[name]["state"], "waiting", name)

        beat.write_text(json.dumps({key: value for key, value in heartbeat.items() if key != "manifest_job_ids"}))
        current = rows()
        self.assertEqual(current["stage"]["state"], "managed")
        self.assertTrue(all(current[name]["state"] == "waiting" for name in outside))

        beat.write_text(json.dumps(heartbeat))
        current = rows()
        self.assertEqual({name: row["state"] for name, row in current.items()}, {
            "active": "active", "blocked": "waiting", "manual": "waiting", "unknown": "waiting",
            "uncertain": "waiting", "owner": "waiting", "stage-retry-3": "waiting", "new": "waiting",
            "stage": "managed", "old": "outside", "retired-retry-2": "outside", "different": "outside",
            "verified": "history",
        })
        self.assertIn("Outside current manifest", current["retired-retry-2"]["note"])
        self.assertIn("Different Git destination", current["different"]["note"])
        self.assertIn("Unknown Git destination", current["unknown"]["note"])
        jobs["stage"].update(phase="blocked", reason="retry limit reached")
        flow.write_text(json.dumps(state))
        current = rows()
        self.assertEqual(current["stage"]["state"], "waiting")
        self.assertIn("Retry limit reached", current["stage"]["note"])
        waiting = [row for row in current.values() if row["state"] == "waiting"]
        self.assertEqual({row["name"] for row in waiting[:4]}, {"stage", "blocked", "uncertain", "owner"})

        beat.write_text(json.dumps(heartbeat | {"manifest_job_ids": []}))
        self.assertEqual(rows()["blocked"]["state"], "outside")
        beat.unlink()
        self.assertEqual(rows()["retired-retry-2"]["state"], "waiting")
        self.assertEqual(registry.path.read_bytes(), registry_before)
        for path, before in journals.items():
            self.assertEqual(path.read_bytes(), before)

    def test_project_ratings_read_the_registry_once_for_all_selected_paths(self):
        from dark_factory.registry import RunCatalog
        from dark_factory.performance import board_performance

        registry = self.registry()
        group = {"id": "delivery-suite", "name": "Delivery suite"}
        for name in ("one", "two", "three", "four"):
            registry.register(make_run(self.root / name, name, project_group=group).root)
        catalog = RunCatalog(registry, self.root / "one")
        catalog.poll_snapshot()
        with patch.object(registry, "records", wraps=registry.records) as read:
            result = board_performance(catalog, catalog.default_id, "project")
            self.assertEqual(result["runs_read"], 4)
            read.assert_called_once()
        # A stale description must not grant access to an unregistered journal.
        registry.write([])
        self.assertEqual(board_performance(catalog, catalog.default_id, "project")["runs_read"], 1)

    def test_project_groups_span_repositories_and_keep_unavailable_runs(self):
        from dark_factory.registry import RunCatalog
        group = {"id": "delivery-suite", "name": "Delivery suite"}
        first_destination = self.root / "api-repo"
        second_destination = self.root / "worker-repo"
        first = make_run(self.root / "one" / "run", "API", git_destination=first_destination,
                         project_group=group,
                         integrations={"roadside_queue": True})
        second = make_run(self.root / "two" / "run", "Worker", git_destination=second_destination,
                          project_group=group)
        registry = self.registry()
        registry.register(first.root)
        registry.register(second.root)
        catalog = RunCatalog(registry, first.root)
        rows = {row["name"]: row for row in catalog.describe()["runs"]}
        self.assertEqual(rows["API"]["project_group"], group)
        self.assertFalse(rows["API"]["roadside_queue"])
        self.assertEqual(rows["Worker"]["project_group"], group)
        self.assertEqual(rows["API"]["tasks"][0]["git"]["destination"], str(first_destination))
        self.assertEqual(rows["Worker"]["tasks"][0]["git"]["destination"], str(second_destination))
        second.journal.unlink()
        rows = {row["name"]: row for row in catalog.describe()["runs"]}
        self.assertEqual(rows["Worker"]["project_group"], group)
        self.assertEqual(rows["Worker"]["state"], "unavailable")

    def test_legacy_review_layout_groups_distinct_manifest_ids(self):
        from dark_factory.registry import RunCatalog
        reviews = self.root / "superpowers-docs"
        with patch("dark_factory.registry.review_root", return_value=reviews):
            root = reviews / "roadside" / "reviews"
            first = make_run(root / "feature-a" / "run", "roadside-feature-a")
            second = make_run(root / "feature-b" / "run", "roadside-feature-b")
            separate = make_run(self.root / "other", "Other")
            registry = self.registry()
            for run in (first, second, separate):
                registry.register(run.root)
            rows = {row["name"]: row for row in RunCatalog(registry, first.root).describe()["runs"]}
        group = {"id": "roadside", "name": "Roadside Picnic"}
        self.assertEqual(rows["roadside-feature-a"]["project_group"], group)
        self.assertTrue(rows["roadside-feature-a"]["roadside_queue"])
        self.assertEqual(rows["roadside-feature-b"]["project_group"], group)
        self.assertEqual(rows["Other"]["project_group"], {"id": "Other", "name": "Other"})

    def test_invalid_project_group_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Project group"):
            make_run(self.root / "one", "API", project_group={"id": "", "name": "Suite"})

    def test_stable_identity_discovery_and_unavailable_history(self):
        from dark_factory.registry import RunCatalog, run_identity
        first = make_run(self.root / "first", "First")
        second = make_run(self.root / "second", "Second")
        registry = self.registry()
        one = registry.register(first.root)
        self.assertEqual(one, registry.register(first.root))
        self.assertEqual(one, run_identity(first.root))
        registry.register(second.root)
        catalog = RunCatalog(registry, first.root)
        rows = {item["name"]: item for item in catalog.describe()["runs"]}
        self.assertEqual(rows["First"]["tasks"][0]["worker"], "worker-First")
        self.assertIsNone(rows["First"]["tasks"][0]["agent_id"])
        first.append({"type": "assign_agent", "task_id": "task", "agent_id": 7,
                      "actor": "supervisor", "reason": "Verified agent lane"})
        updated = next(row for row in catalog.describe()["runs"] if row["id"] == one)
        self.assertEqual(updated["tasks"][0]["agent_id"], 7)
        self.assertEqual(updated["tasks"][0]["worker"], "worker-First")
        self.assertIsNone(updated["tasks"][0]["model"])
        first.append({"type": "annotate_worker_model", "task_id": "task", "attempt_id": "attempt",
                      "model": "Model X", "reasoning_effort": "medium", "actor": "supervisor", "reason": "Verified model"})
        updated = next(row for row in catalog.describe()["runs"] if row["id"] == one)
        self.assertEqual(updated["tasks"][0]["model"], "Model X")
        self.assertEqual(updated["tasks"][0]["reasoning_effort"], "medium")
        self.assertEqual(updated["tasks"][0]["worker"], "worker-First")
        self.assertEqual(updated["tasks"][0]["contributors"], {})
        first.append({"type": "annotate_worker_model", "task_id": "task", "attempt_id": "attempt",
                      "contributor": "/root/teammate", "model": "Model Y",
                      "reasoning_effort": "high", "actor": "supervisor", "reason": "Verified model"})
        updated = next(row for row in catalog.describe()["runs"] if row["id"] == one)
        self.assertEqual(updated["tasks"][0]["model"], "Model X")
        self.assertEqual(updated["tasks"][0]["contributors"],
                         {"/root/teammate": {"model": "Model Y", "reasoning_effort": "high"}})
        self.assertEqual(rows["Second"]["state"], "active")
        second.journal.unlink()
        unavailable = next(row for row in catalog.describe()["runs"] if row["id"] == run_identity(second.root))
        self.assertEqual(unavailable["state"], "unavailable")
        self.assertEqual(catalog.resolve(one), first.root)
        self.assertIsNone(catalog.resolve("../first"))

    def test_controlled_backfill_ignores_symlink_and_outside_ancestry(self):
        review_root = self.root / "superpowers-docs"
        expected = make_run(review_root / "project" / "reviews" / "today" / "run-revision2", "Backfilled")
        outside = make_run(self.root / "outside", "Outside")
        link = review_root / "project" / "reviews" / "today" / "run-link"
        link.symlink_to(outside.root, target_is_directory=True)
        make_run(review_root / "project" / "plans" / "run-not-review", "Plan")
        registry = self.registry()
        registry.backfill(review_root)
        paths = {record["path"] for record in registry.records()}
        self.assertEqual(paths, {str(expected.root)})

    def test_selected_run_isolated_and_new_registration_visible(self):
        first = make_run(self.root / "first", "First", "a")
        second = make_run(self.root / "second", "Second", "b")
        registry = self.registry()
        first_id = registry.register(first.root)
        second_id = registry.register(second.root)
        keyfile = self.root / "qa-key"
        keyfile.write_text("A" * 40)
        keyfile.chmod(0o600)
        process = subprocess.Popen(
            [sys.executable, "-m", "dark_factory", "--run-dir", str(first.root),
             "monitor", "--port", "0", "--human-qa", "--qa-key-file", str(keyfile)],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (process.terminate(), process.communicate(timeout=5)))
        base = process.stdout.readline().strip()
        self.assertRegex(base, r"^http://127\.0\.0\.1:\d+/$")

        def get(path, **kwargs):
            with urlopen(Request(base + path, **kwargs), timeout=5) as response:
                return json.loads(response.read())

        catalog = get("api/runs")
        self.assertEqual({row["id"] for row in catalog["runs"]}, {first_id, second_id})
        self.assertEqual(get(f"runs/{second_id}/api/status")["project"]["name"], "Second")
        self.assertEqual(get("api/status")["project"]["name"], "First")
        key = {"X-Dark-Factory-QA": "A" * 40}
        self.assertTrue(get(f"runs/{first_id}/api/qa-access", headers=key)["authorized"])
        self.assertFalse(get(f"runs/{second_id}/api/qa-access", headers=key)["enabled"])
        before = second.journal.read_bytes()
        with self.assertRaises(HTTPError) as error:
            get(f"runs/{second_id}/api/qa", headers=key | {"Origin": base.rstrip("/"),
                "Content-Type": "application/json"}, method="POST", data=b"{}")
        with error.exception as response:
            self.assertEqual(response.code, 405)
        self.assertEqual(second.journal.read_bytes(), before)
        late = make_run(self.root / "late", "Late", "c")
        late_id = registry.register(late.root)
        self.assertIn(late_id, {row["id"] for row in get("api/runs")["runs"]})
        self.assertEqual(get(f"runs/{late_id}/api/status")["project"]["name"], "Late")
        # A replaced journal link must not let another registered route
        # inspect a different run's state.
        late.journal.unlink()
        late.journal.symlink_to(first.journal)
        with self.assertRaises(HTTPError) as error:
            get(f"runs/{late_id}/api/status")
        error.exception.close()
        self.assertEqual(error.exception.code, 503)
        with self.assertRaises(HTTPError) as error:
            get("runs/" + "0" * 64 + "/api/status")
        error.exception.close()
        self.assertEqual(error.exception.code, 404)

    def test_explicit_registration_from_cli(self):
        run = make_run(self.root / "explicit", "Explicit")
        result = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir",
                                 str(run.root), "register", "--allow-temp"], env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.registry().records()[0]["id"], json.loads(result.stdout)["run_id"])

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "dark_factory", *args], env=self.env,
                              capture_output=True, text=True)

    def test_register_skips_a_temporary_folder_unless_allowed(self):
        run = make_run(self.root / "scratch", "Scratch")
        result = self.cli("--run-dir", str(run.root), "register")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(json.loads(result.stdout)["run_id"])
        self.assertEqual(self.registry().records(), [])

    def test_unregister_drops_only_that_entry(self):
        first = make_run(self.root / "one", "One")
        second = make_run(self.root / "two", "Two")
        registry = self.registry()
        first_id = registry.register(first.root)
        second_id = registry.register(second.root)
        survivor = registry.records()[1]
        journal = (first.root / "events.json").read_bytes()
        expected = json.dumps([survivor], indent=2) + "\n"
        result = self.cli("unregister", first_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"unregistered": first_id})
        self.assertEqual(registry.path.read_text(encoding="utf-8"), expected)
        self.assertEqual(survivor["id"], second_id)
        self.assertEqual((first.root / "events.json").read_bytes(), journal)

    def test_unregister_by_path_and_refuses_an_unknown_run(self):
        run = make_run(self.root / "one", "One")
        registry = self.registry()
        registry.register(run.root)
        other = make_run(self.root / "other", "Other")
        for unknown in (str(other.root), "0" * 64):
            result = self.cli("unregister", unknown)
            self.assertEqual(result.returncode, 1)
            self.assertIn("not in the catalog", result.stderr)
        self.assertEqual(self.cli("unregister", str(run.root)).returncode, 0)
        self.assertEqual(registry.records(), [])

    def review_run(self, name="Smoke"):
        review_root = self.root / "superpowers-docs"
        return review_root, make_run(review_root / "project" / "reviews" / "smoke" / "run", name)

    def test_backfill_keeps_an_unregistered_run_out(self):
        review_root, run = self.review_run()
        registry = self.registry()
        registry.backfill(review_root)
        self.assertEqual(len(registry.records()), 1)
        registry.unregister(run.root)
        registry.backfill(review_root)
        self.assertEqual(registry.records(), [])

    def test_explicit_register_brings_an_unregistered_run_back(self):
        review_root, run = self.review_run()
        registry = self.registry()
        ident = registry.register(run.root)
        registry.unregister(ident)
        registry.backfill(review_root)
        self.assertEqual(registry.records(), [])
        self.assertEqual(registry.register(run.root), ident)
        self.assertEqual([record["id"] for record in registry.records()], [ident])
        self.assertEqual(registry.forgotten(), [])
        registry.unregister(ident)
        registry.register(run.root)
        registry.backfill(review_root)
        self.assertEqual([record["id"] for record in registry.records()], [ident])

    def test_cli_register_clears_the_unregistered_record(self):
        # A plain CLI register skips temp folders, so the run lives beside the tests.
        from dark_factory.registry import ephemeral
        here = Path(__file__).resolve().parent
        if ephemeral(here):
            self.skipTest("the checkout itself is under a temporary directory")
        area = tempfile.TemporaryDirectory(dir=here)
        self.addCleanup(area.cleanup)
        run = make_run(Path(area.name) / "run", "Smoke")
        registry = self.registry()
        ident = registry.register(run.root)
        registry.unregister(ident)
        self.assertEqual(registry.forgotten(), [ident])
        result = self.cli("--run-dir", str(run.root), "register")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["run_id"], ident)
        self.assertEqual(registry.forgotten(), [])
        self.assertEqual([record["id"] for record in registry.records()], [ident])

    def test_backfill_leaves_a_concurrent_unregister_in_place(self):
        review_root, run = self.review_run()
        registry = self.registry()
        ident = registry.register(run.root)
        from dark_factory import registry as module
        real_read_run = module.read_run

        def read_then_unregister(path):
            state = real_read_run(path)
            registry.unregister(ident)  # an operator's unregister lands mid-backfill
            return state

        with patch.object(module, "read_run", read_then_unregister):
            registry.backfill(review_root)
        self.assertEqual(registry.records(), [])
        self.assertEqual(registry.forgotten(), [ident])

    def test_corrupt_unregistered_record_does_not_break_register(self):
        run = make_run(self.root / "one", "One")
        registry = self.registry()
        registry.root.mkdir(parents=True)
        import io
        warnings = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        for text in ("{not json", '{"a": 1}', "[[1]]", '[1, "x"]'):
            registry.forgotten_path.write_text(text, encoding="utf-8")
            self.assertEqual(registry.forgotten(), [])
            self.assertTrue(registry.register(run.root))
            registry.path.unlink()
        self.assertEqual(warnings.getvalue().count("warning: ignoring invalid"), 1)

class WaitingRuns(unittest.TestCase):
    def test_waiting_is_live_and_never_completes_a_run(self):
        from dark_factory.registry import RunCatalog
        catalog = RunCatalog(None, Path.cwd())
        stopped = dict(id="one", status="running", awaiting_supervisor=True)
        row = dict(state="active", tasks=[stopped, dict(id="two", status="blocked")])
        with patch("dark_factory.registry.live_jobs", return_value={}) as jobs:
            def view():
                return catalog.with_live_state(Path.cwd(), row, None, [], None)["state"]
            self.assertEqual(view(), "waiting")
            stopped.pop("awaiting_supervisor")
            stopped["heartbeat"] = "stopped"
            self.assertEqual(view(), "waiting")
            self.assertEqual(row["state"], "active")
            jobs.return_value = {"one": ["check"]}
            self.assertEqual(view(), "active")
            jobs.return_value = {}
            row["tasks"].append(dict(status="running", heartbeat="healthy"))
            self.assertEqual(view(), "active")

    def test_flow_history_requires_matching_attempt_and_destination(self):
        from dark_factory.registry import flow_context
        job = dict(attempt=2, run_name="alpha-retry-2", phase="blocked", reason="retry limit reached")
        flow = dict(integration="/integration", jobs={"alpha": job}, controller_live=True)
        task = dict(id="alpha", git={"destination": "/integration"})
        row = dict(state="waiting", tasks=[task])
        self.assertEqual(flow_context(row, flow)["state"], "history")
        self.assertEqual(flow_context(row | dict(state="active"), flow)["state"], "active")
        task["id"] = job["run_name"]
        self.assertIn("Blocked", flow_context(row, flow)["note"])
        for reason, label in [
            ("worktree is not clean: /private/path", "Uncommitted draft"),
            ("review completed without a structured PASS or REPAIR verdict in /private/path", "Missing verdict"),
            ("worker exited without a new commit", "No new commit"),
            ("retry limit reached", "Retry limit reached"),
        ]:
            job["reason"] = reason
            note = flow_context(row, flow)["note"]
            self.assertIn(label, note)
            self.assertNotIn("/private/path", note)
        job["phase"] = "verified"
        self.assertEqual(flow_context(row, flow)["state"], "history")
        task["git"]["destination"] = "/other"
        self.assertEqual(flow_context(row, flow)["state"], "waiting")
        task["id"] = "other-project"
        self.assertEqual(flow_context(row, flow)["state"], "waiting")

    def test_flow_manages_stopped_workers_and_reserved_capacity_retries(self):
        from dark_factory.registry import flow_context
        job = dict(attempt=1, run_name="alpha", phase="working")
        flow = dict(integration="/integration", jobs={"alpha": job}, controller_live=True)
        row = dict(state="waiting", tasks=[dict(id="alpha", git={"destination": "/integration"})])
        self.assertEqual(flow_context(row, flow)["state"], "managed")
        job.update(phase="ready", attempt=2, retry_reserved=True)
        self.assertEqual(flow_context(row, flow)["state"], "managed")
        job.update(phase="blocked", reason="launch needs reconciliation")
        self.assertEqual(flow_context(row, flow)["state"], "waiting")
        job.update(phase="working", run_name="alpha-retry-2")
        job.pop("retry_reserved")
        self.assertEqual(flow_context(row, flow)["state"], "history")
