"""Offline ready-pool tests with linked Git fixtures and a stub managed runtime."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]
sys.path.insert(0, str(KIT))
OCCUPIED_SLOTS = runpy.run_path(str(KIT / "df-pool"))["occupied_slots"]
GROUP_RUNS = runpy.run_path(str(KIT / "df-pool"))["group_runs"]


class DfPoolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.docs = self.root / "runs"
        self.repo = self.root / "repo"
        self.trees = self.root / "trees"
        self.manifest = self.root / "pool.json"
        self.brief = self.root / "brief.md"
        self.brief.write_text("Fixture instructions.\n")
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(
            HOME=str(self.root), DF_DOCS=str(self.docs), DF_WT=str(self.trees),
            DF_FACTORY=str(FACTORY), DF_PYTHON=sys.executable, DF_LAUNCH_BEAT="0.05",
            DF_LAUNCH_CODEX=str(bin_dir / "stub-codex"),
            XDG_STATE_HOME=str(self.root / "state"), XDG_RUNTIME_DIR=str(runtime),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
            PATH=f"{bin_dir}:{self.env['PATH']}", FIXTURE_ROOT=str(self.root),
        )
        self.executable(bin_dir / "systemd-run", """
            import os, subprocess, sys, time
            from pathlib import Path

            argv = sys.argv[1:]
            out = Path(argv[-1])
            request = out / "request.json"
            root = Path(os.environ["FIXTURE_ROOT"])
            deadline = time.monotonic() + 10
            while (root / "hold-manager").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert request.is_file()
            status = subprocess.run(argv[argv.index("-IB") - 1:], cwd="/", check=False)
            (out / "manager-exit").touch()
            sys.exit(status.returncode)
        """)
        self.executable(bin_dir / "stub-codex", r"""
            import os, sys, time
            from pathlib import Path

            root = Path(os.environ["FIXTURE_ROOT"])
            report = Path(sys.argv[sys.argv.index("-o") + 1])
            attempt = report.parent.name
            print("Fixture output", flush=True)
            deadline = time.monotonic() + 15
            while not (root / ("release-" + attempt)).exists() and not (root / "release-all").exists():
                if time.monotonic() >= deadline:
                    sys.exit("fixture release timed out")
                time.sleep(0.02)
            report.write_text("Fixture result.\n")
        """)
        self.addCleanup(self.release_workers)
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "commit", "--allow-empty", "-m", "base")

    def executable(self, path, source):
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(source).lstrip())
        path.chmod(0o755)

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], env=self.env, check=True, capture_output=True)

    def job(self, name, **overrides):
        checkout = self.trees / name
        self.git(self.repo, "worktree", "add", "-b", name, str(checkout))
        return dict(name=name, cwd=str(checkout), destination=str(self.repo), target="main",
                    brief=str(self.brief), outcome=f"Implement {name}", approved=True, independent=True) | overrides

    def configure(self, *jobs, cap=1):
        self.manifest.write_text(json.dumps({"group": "fixture", "cap": cap, "jobs": jobs}))

    def command(self, *options):
        return [str(KIT / "df-pool"), str(self.manifest), *options]

    def pool(self, *options, ok=True):
        result = subprocess.run(self.command(*options), env=self.env, cwd=self.root, timeout=10,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if result := condition():
                return result
            time.sleep(0.02)
        self.fail("fixture did not reach the expected state")

    def journal(self, name, docs=None):
        for path in (docs or self.docs).glob(f"*-{name}-factory/run/events.json"):
            return json.loads(path.read_text())
        return []

    def launch(self, name, phase, role="worker", docs=None):
        for event in reversed(self.journal(name, docs)):
            launch = event.get("launch", {})
            if launch.get("phase") == phase and launch.get("role") == role:
                return launch

    def release(self, name, role="worker", docs=None):
        launch = self.wait_for(lambda: self.launch(name, "start", role, docs))
        (self.root / ("release-" + Path(launch["log"]).parent.name)).touch()
        return self.wait_for(lambda: self.launch(name, "end", role, docs))

    def release_workers(self):
        (self.root / "release-all").touch()
        (self.root / "hold-manager").unlink(missing_ok=True)
        reports = list((self.trees / "reports").glob("launch-*"))
        for out in reports:
            self.wait_for(lambda: (out / "manager-exit").exists())

    def test_reopened_rebase_reserves_slot_until_worker_relaunches(self):
        state = {
            "events": [
                {"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "old-launch", "role": "worker", "phase": "start"}},
                {"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "old-launch", "role": "worker", "phase": "end"}},
                {"type": "rebase", "attempt_id": "attempt-1", "expected_base": "new-base",
                 "reason": "main moved"},
            ],
            "tasks": {"task": {
                "writer_pending": True,
                "current_attempt": "attempt-1",
                "rebases": [{"attempt_id": "attempt-1", "to": "new-base", "reason": "main moved",
                             "superseded_candidate": "old-candidate"}],
            }},
        }

        for kind in ("rebase", "rebase_blocked_delivery"):
            with self.subTest(kind=kind):
                previous_start, previous_end, rebase = state["events"]
                events = [previous_start, previous_end, rebase | {"type": kind}]
                replayed = state | {"events": events}
                self.assertEqual(OCCUPIED_SLOTS(replayed), (0, 1))

                events.append({"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "new-launch", "role": "worker", "phase": "start"}})
                self.assertEqual(OCCUPIED_SLOTS(replayed), (1, 0))

                events.append({"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "new-launch", "role": "worker", "phase": "end"}})
                self.assertEqual(OCCUPIED_SLOTS(replayed), (0, 0))

    def test_finished_launch_without_reopened_rebase_is_not_pending(self):
        state = {
            "events": [
                {"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "launch", "role": "worker", "phase": "start"}},
                {"type": "progress", "attempt_id": "attempt-1", "launch": {
                    "id": "launch", "role": "worker", "phase": "end"}},
            ],
            "tasks": {"task": {"writer_pending": True, "current_attempt": "attempt-1"}},
        }

        self.assertEqual(OCCUPIED_SLOTS(state), (0, 0))

    def test_confirmed_writer_stop_releases_only_that_attempts_earlier_workers(self):
        def start(attempt, role, launch_id):
            return {"type": "progress", "task_id": "task", "attempt_id": attempt,
                    "launch": {"id": launch_id, "role": role, "phase": "start"}}

        starts = [start("old", "worker", "writer"), start("old", "reviewer", "review")]
        stopped = {"type": "interrupt", "task_id": "task", "attempt_id": "old"}
        state = {"events": [*starts, stopped, start("new", "worker", "writer")],
                 "tasks": {"task": {"writer_pending": True, "current_attempt": "new"}}}
        self.assertEqual(OCCUPIED_SLOTS(state), (3, 0))
        stopped["confirmed_stopped"] = True
        self.assertEqual(OCCUPIED_SLOTS(state), (2, 0))

        state["events"].pop()
        self.assertEqual(OCCUPIED_SLOTS(state), (1, 1))

    def test_terminal_delivery_does_not_hide_ambiguous_launch_sequence(self):
        start = {"type": "progress", "task_id": "task", "attempt_id": "attempt-1",
                 "launch": {"id": "worker", "role": "worker", "phase": "start"}}
        state = {"events": [start, start, {"type": "finish_delivery", "task_id": "task",
                                          "attempt_id": "attempt-1"}],
                 "tasks": {"task": {"writer_pending": False, "current_attempt": "attempt-1"}}}
        with self.assertRaisesRegex(ValueError, "ambiguous launch sequence"):
            OCCUPIED_SLOTS(state)

    def test_preview_skips_ineligible_jobs_without_state_changes(self):
        self.configure(self.job("blocked", blocked=True), self.job("dependent", depends_on=["old"]),
                       self.job("unsigned", approved=False), self.job("coupled", independent=False),
                       self.job("first"), self.job("later"))
        output = self.pool("--dry-run")
        for name in ("blocked", "dependent", "unsigned", "coupled"):
            self.assertIn(f"Skip {name}", output)
        self.assertIn("Would start first", output)
        self.assertNotIn("Would start later", output)
        self.assertFalse(self.docs.exists())
        self.assertFalse((self.root / "state").exists())
        self.assertFalse((self.trees / "reports").exists())

    def test_restarts_reserve_the_startup_gap_and_refill_after_report(self):
        self.configure(self.job("first"), self.job("second"))
        (self.root / "hold-manager").touch()
        self.pool("--once")
        self.assertEqual([event["type"] for event in self.journal("first")], ["init", "claim"])
        self.assertIn("1 pending writers", self.pool("--once"))
        self.assertFalse(self.journal("second"))
        (self.root / "hold-manager").unlink()
        self.wait_for(lambda: self.launch("first", "start"))
        self.assertIn("1 active", self.pool("--once"))
        self.assertEqual(self.release("first")["completion"], "reported")
        self.assertIn("Claimed second", self.pool("--once"))
        self.release("second")
        self.assertIn("0 eligible", self.pool("--once"))
        for name in ("first", "second"):
            self.assertEqual(sum(event["type"] == "claim" for event in self.journal(name)), 1)

    def test_registered_reviewer_in_another_root_consumes_a_slot(self):
        outside = self.root / "another-root"
        env = self.env | {"DF_DOCS": str(outside)}
        job = self.job("manual")
        command = [str(KIT / "df-task"), "manual", "--group=fixture", "--allow-temp", "--detach",
                   *(f"--{key}={job[key]}" for key in ("cwd", "destination", "target", "brief", "outcome"))]
        subprocess.run(command, env=env, cwd=self.root, check=True, capture_output=True, timeout=10)
        self.release("manual", docs=outside)
        review = [str(KIT / "df-launch"), "manual", "--runtime=codex", "--sandbox=read-only",
                  "--role=reviewer", f"--cwd={job['cwd']}", f"--brief={job['brief']}"]
        with subprocess.Popen(review, env=env, cwd=self.root, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True) as reviewer:
            self.wait_for(lambda: self.launch("manual", "start", "reviewer", outside))
            self.configure(self.job("first"), self.job("second"), cap=2)
            self.assertIn("1 active", self.pool("--once"))
            self.wait_for(lambda: self.launch("first", "start"))
            self.assertFalse(self.journal("second"))
            self.release("manual", "reviewer", outside)
            _, stderr = reviewer.communicate(timeout=10)
        self.assertEqual(reviewer.returncode, 0, stderr)
        self.assertIn("Claimed second", self.pool("--once"))
        self.release("first")
        self.release("second")

    def test_controller_lock_and_operator_stop_leave_worker_supervised(self):
        self.configure(self.job("first"), self.job("second"), self.job("third"))
        with subprocess.Popen(self.command(), env=self.env, cwd=self.root,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as controller:
            try:
                self.wait_for(lambda: self.launch("first", "start"))
                self.assertIn("another controller", self.pool("--once", ok=False))
                self.release("first")
                self.wait_for(lambda: self.launch("second", "start"))
            finally:
                controller.terminate()
                stdout, stderr = controller.communicate(timeout=10)
        self.assertEqual(controller.returncode, 0, stdout + stderr)
        self.assertFalse(self.journal("third"))
        self.assertIsNone(self.launch("second", "end"))
        self.release("second")

    def test_local_run_initializing_during_scan_is_counted(self):
        from dark_factory.registry import RunRegistry

        path = self.docs / "2000-01-01-starting-factory" / "run"
        path.mkdir(parents=True)
        state = {"project": {"id": "test", "name": "test", "project_group": {
            "id": "test", "name": "Test"}}}

        def publish(_):
            (path / "events.json").touch()

        def read(folder):
            self.assertTrue((folder / "events.json").exists())
            return state

        with patch("time.sleep", side_effect=publish) as wait, patch.dict(
                GROUP_RUNS.__globals__, read_run=read):
            runs = list(GROUP_RUNS(RunRegistry(self.root / "registry"), self.docs, "test"))
        wait.assert_called_once()
        self.assertEqual(runs, [dict(state, path=path, handoffs=path.parent / "handoffs")])

    def test_invalid_batch_and_unreadable_run_fail_closed(self):
        first = self.job("first")
        second = self.job("second", brief=str(self.root / "missing"))
        self.configure(first, second, cap=2)
        self.assertIn("missing", self.pool("--once", ok=False))
        self.assertFalse(self.docs.exists())
        self.configure(first)
        (self.docs / "2000-01-01-other-factory").mkdir(parents=True)
        self.assertIn("cannot determine pool occupancy", self.pool("--once", ok=False))
        self.assertFalse(self.journal("first"))

    def test_legacy_registry_and_journals_use_path_group_and_ignore_other_projects(self):
        from dark_factory.registry import RunRegistry
        from dark_factory.state import RunStore

        reviews = self.root / "superpowers-docs"
        target = reviews / "demogame" / "reviews" / "2026-12-12-legacy-factory" / "run"
        unrelated = reviews / "other-project" / "reviews" / "2026-12-12-unrelated-factory" / "run"
        # Native journals with no project_group model runs created before grouping
        # was written into the journal and registry schema.
        for path, ident in ((target, "roadside-legacy"), (unrelated, "unrelated-legacy")):
            store = RunStore(path)
            store.append({"type": "init", "project": {
                "id": ident, "name": ident, "outcome": "Fixture", "revision": "1",
                "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
                "tasks": [{"id": ident, "depends_on": [], "checks": ["test"],
                           "workspace": str(self.trees / ident), "artifacts": ["file"],
                           "delivery": {"adapter": "files", "source": str(self.root / "source"),
                                        "destination": str(self.root / "destination"),
                                        "expected_base": None}}],
            }})

        registry = RunRegistry(self.root / "registry")
        with patch("dark_factory.registry.review_root", return_value=reviews):
            registry.register(target)
            registry.register(unrelated)
            records = registry.records()
            for record in records:
                record.pop("project_group")
            registry.write(records)
            self.docs = reviews / "demogame" / "reviews"
            runs = list(GROUP_RUNS(registry, self.docs, "demogame"))

        self.assertEqual(len(runs), 1)
        self.assertEqual(set(runs[0]["tasks"]), {"roadside-legacy"})

    def test_registered_self_link_counts_once_and_preserves_checkout_guard(self):
        import df_flow as flow
        from dark_factory.registry import RunRegistry
        from dark_factory.state import RunStore

        registry = RunRegistry(self.root / "registry")
        folder = self.docs / "legacy-factory"
        checkout = self.trees / "busy"
        store = RunStore(folder)
        store.append({"type": "init", "project": {
            "id": "legacy", "name": "Legacy", "outcome": "Fixture", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "peer", "depends_on": [], "checks": ["test"],
                       "workspace": str(checkout), "artifacts": ["file"],
                       "delivery": {"adapter": "files", "source": str(self.root / "source"),
                                    "destination": str(self.root / "destination"), "expected_base": None}}],
        }})
        store.append({"type": "claim", "worker": "writer", "task_id": "peer", "attempt_id": "peer-1"})
        alias = folder / "run"
        alias.symlink_to(".")
        with self.assertRaisesRegex(ValueError, "cannot determine pool occupancy"):
            list(GROUP_RUNS(registry, self.docs, None))
        registry.register(folder)
        for group in (None, "legacy"):
            runs = list(GROUP_RUNS(registry, self.docs, group))
            self.assertEqual([OCCUPIED_SLOTS(run) for run in runs], [(0, 1)])
            self.assertEqual(runs[0]["handoffs"], folder / "handoffs")
        self.assertEqual(list(GROUP_RUNS(registry, self.docs, "other")), [])
        self.assertEqual(flow.active_checkout_run(registry, self.docs, checkout), "peer")
        self.assertIsNone(flow.active_checkout_run(registry, self.docs, self.trees / "free"))

        alias.unlink()
        alias.symlink_to(folder)
        with self.assertRaisesRegex(ValueError, "cannot determine pool occupancy"):
            list(GROUP_RUNS(registry, self.docs, None))
        alias.unlink()
        alias.symlink_to(".")
        (folder / "events.json").unlink()
        with self.assertRaisesRegex(ValueError, "cannot determine pool occupancy"):
            list(GROUP_RUNS(registry, self.docs, None))

    def test_malformed_registry_record_fails_closed(self):
        from dark_factory.registry import RunRegistry

        registry = RunRegistry(self.root / "registry")
        registry.root.mkdir()
        registry.write([{"project_group": {"id": "fixture", "name": "fixture"}}])
        with self.assertRaisesRegex(ValueError, "invalid run path in registry"):
            list(GROUP_RUNS(registry, self.docs, "fixture"))

    def test_manifest_rejects_duplicate_workspace_and_invalid_cap(self):
        first = self.job("first")
        self.configure(first, first | {"name": "other"})
        self.assertIn("overlapping worktree", self.pool("--dry-run", ok=False))
        self.configure(first, cap=15)
        self.assertIn("cap 15", self.pool("--dry-run"))
        self.manifest.write_text(json.dumps({"group": "fixture", "jobs": [first]}))
        self.assertIn("cap 12", self.pool("--dry-run"))
        self.configure(first, cap=23)
        self.assertIn("cap 23", self.pool("--dry-run"))
        self.configure(first, cap=0)
        self.assertIn("positive integer", self.pool("--dry-run", ok=False))
        self.assertFalse(self.docs.exists())

    def test_preflight_rejects_a_task_branch_checked_out_twice(self):
        self.configure(self.job("first"))
        self.git(self.repo, "worktree", "add", "--force", str(self.trees / "alias"), "first")
        self.assertIn("must have exactly one checkout", self.pool("--dry-run", ok=False))
        self.assertFalse(self.docs.exists())


if __name__ == "__main__":
    unittest.main()
