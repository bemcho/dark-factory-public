"""Exercise retirement only against private repositories and a private registry."""
from contextlib import ExitStack, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import df_retire as retire
from dark_factory.promotion import verify_delivery
from dark_factory.registry import RunRegistry
from dark_factory.state import RunStore


KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]


class RetirementTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / "project"
        self.work = self.root / "task checkout"
        self.run = self.root / "docs" / "task-factory" / "run"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "PYTHON", "XDG_"))}
        self.env.update(HOME=str(self.home), XDG_STATE_HOME=str(self.root / "state"))
        self.registry = RunRegistry(self.root / "state" / "dark-factory")
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Fixture")
        self.git(self.repo, "config", "user.email", "fixture@example.invalid")
        self.base = self.commit(self.repo, ".gitignore", "*.cache")
        self.git(self.repo, "worktree", "add", "-b", "task/example", str(self.work))
        self.tip = self.commit(self.work, "candidate.txt", "delivered")

    def command(self, *args, cwd=FACTORY, code=0):
        result = subprocess.run(args, cwd=cwd, env=self.env, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout.strip()

    def git(self, repo, *args):
        return self.command("git", *args, cwd=repo)

    def commit(self, repo, filename, content):
        (repo / filename).write_text(content + "\n")
        self.git(repo, "add", "--", filename)
        self.git(repo, "commit", "-m", filename)
        return self.git(repo, "rev-parse", "HEAD")

    def init_run(self, *, run=None, target=None, branch="main", source=None, workspace=None, task_branch="task/example"):
        store = RunStore(run or self.run)
        source = source or self.work
        delivery = {"adapter": "git", "source": str(source), "destination": str(target or self.repo),
                    "branch": task_branch, "target_branch": branch, "expected_base": self.base}
        store.append({"type": "init", "project": {
            "id": store.root.parent.name, "name": "Fixture", "outcome": "Deliver a file",
            "revision": "1", "inputs": {}, "scope": "One file", "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "example", "workspace": str(workspace or source), "depends_on": [],
                       "checks": ["review"], "artifacts": [], "delivery": delivery}],
        }})
        self.registry.register(store.root)
        store.append({"type": "claim", "task_id": "example", "attempt_id": "example-attempt-1", "worker": "worker"})
        return store, delivery

    def deliver(self, *, target=None, branch="main", historical=False, launch=False):
        store, delivery = self.init_run(target=target, branch=branch)
        common = {"task_id": "example", "attempt_id": "example-attempt-1"}
        if launch:
            store.append(common | {"type": "progress", "message": "started",
                                   "launch": {"id": "worker", "role": "worker", "phase": "start"}})
        store.append(common | {"type": "candidate", "identity": self.tip, "evidence": [{
            "check_id": "review", "candidate_identity": self.tip, "method": "test", "result": "pass",
            "reference": "fixture", "source": "fixture", "timestamp": "fixture",
        }]})
        store.append(common | {"type": "review", "identity": self.tip, "delivery": delivery,
                               "reviewer": "reviewer", "decision": "accept", "checks": {"review": "pass"}})
        store.append(common | {"type": "approve", "identity": self.tip, "delivery": delivery, "approver": "operator"})
        args = ()
        if historical or branch == "main":
            self.git(target or self.repo, "merge", "--no-ff", "-m", "Land task outside DF", self.tip)
        if historical:
            args = "--integration-merge", self.git(target or self.repo, "rev-parse", "HEAD")
        output = self.command(sys.executable, "-B", "-m", "dark_factory",
                              "--run-dir", str(store.root), "deliver", "example", *args)
        return delivery | json.loads(output)

    def cli(self, *args, repo=None, code=0):
        return self.command(sys.executable, "-B", str(KIT / "df-retire"), "--repo",
                            str(repo or self.repo), "--verbose", *args, code=code)

    def archive(self):
        inventory = self.root / "pins.json"
        inventory.write_text(json.dumps([{"repo": str(self.repo), "path": str(self.work),
                                          "ref": "refs/heads/task/example", "sha": self.tip}]))
        inventory.chmod(0o600)
        return "--archive-inventory", str(inventory)

    def test_pinned_history_preserves_retry_journals_and_the_branch(self):
        self.git(self.repo, "merge", "--no-ff", "-m", "Land example", self.tip)
        journals = {}
        for folder in ("first", "retry"):
            store, _ = self.init_run(run=self.root / folder / "run")
            for phase in ("start", "end"):
                outcome = {"outcome": "exited", "exit_code": 0, "seconds": 1} if phase == "end" else {}
                store.append({"type": "progress", "message": phase, "task_id": "example",
                              "attempt_id": "example-attempt-1",
                              "launch": {"id": "worker", "role": "worker", "phase": phase, **outcome}})
            journals[store.journal] = store.journal.read_bytes()
            heartbeat = store.root / "heartbeats" / "example-attempt-1.json"
            heartbeat.parent.mkdir(exist_ok=True)
            heartbeat.write_text(json.dumps({"task_id": "example", "exit_code": 0, "completion": "reported"}))
        self.assertIn("pending writer", self.cli(*self.archive(), "--apply"))
        flow = self.flow("verified")
        state = json.loads(flow.read_text())
        job = state["jobs"].pop("other-name")
        state["jobs"]["example"] = job
        job["reviewed_revision"] = "0" * 40
        flow.write_text(json.dumps(state))
        self.assertIn("pending writer", self.cli(*self.archive(), "--apply"))
        job["reviewed_revision"] = self.tip
        flow.write_text(json.dumps(state))
        journals[flow] = flow.read_bytes()
        flags = self.archive()
        self.assertIn("active registered", self.cli("--apply"))
        self.assertIn("1 eligible", self.cli(*flags))
        self.assertFalse((self.registry.root / "retired-worktrees").exists())
        self.assertIn("1 removed", self.cli(*flags, "--apply"))
        self.assertFalse(self.work.exists())
        self.assertIn("0 removed", self.cli(*flags, "--apply"))
        self.assertEqual(self.git(self.repo, "rev-parse", "task/example"), self.tip)
        for journal, original in journals.items():
            self.assertEqual(journal.read_bytes(), original)
        receipt, = (self.registry.root / "retired-worktrees").glob("*/retirement.json")
        self.assertEqual(len(json.loads(receipt.read_text())["assignments"]), 2)

    def test_history_does_not_override_open_claim_or_stale_pin(self):
        self.git(self.repo, "merge", "--no-ff", "-m", "Land example", self.tip)
        self.init_run()
        self.assertIn("no closed worker", self.cli(*self.archive(), "--apply"))
        flags = self.archive()
        self.commit(self.work, "new", "more work")
        self.assertIn("pin changed", self.cli(*flags, "--apply"))
        self.assertTrue(self.work.exists())

    def test_only_explicitly_pinned_empty_directories_are_allowed(self):
        self.deliver()
        empty = self.work / "former-assets"
        empty.mkdir()
        flags = self.archive()
        self.assertIn("unexpected filesystem", self.cli(*flags, "--apply"))
        path = Path(flags[1])
        row, = json.loads(path.read_text())
        path.write_text(json.dumps([row | {"empty_dirs": ["../outside"]}]))
        self.cli(*flags, "--apply", code=2)
        path.write_text(json.dumps([row | {"empty_dirs": [empty.name]}]))
        self.assertIn("1 eligible", self.cli(*flags))
        (empty / "note").write_text("preserve")
        self.assertIn("1 skipped", self.cli(*flags, "--apply"))
        (empty / "note").unlink()
        self.assertIn("1 removed", self.cli(*flags, "--apply"))
        receipt, = (self.registry.root / "retired-worktrees").glob("*/retirement.json")
        self.assertEqual(json.loads(receipt.read_text())["empty_dirs"], [empty.name])

    def test_archive_preserves_failed_launch_and_newer_claim(self):
        self.git(self.repo, "merge", "--no-ff", "-m", "Land example", self.tip)
        store, _ = self.init_run()
        flags = self.archive()
        event = {"type": "progress", "message": "worker", "task_id": "example",
                 "attempt_id": "example-attempt-1"}
        launch = {"id": "test", "role": "worker", "phase": "start"}
        store.append(event | {"launch": launch})
        store.append(event | {"launch": launch | {"phase": "end", "outcome": "exited",
                                                  "exit_code": 1, "seconds": 1}})
        self.assertIn("journal newer", self.cli(*flags, "--apply"))
        self.assertIn("unsuccessful final worker", self.cli(*self.archive(), "--apply"))
        self.assertTrue(self.work.exists())

    def test_archive_respects_holds_processes_and_queue(self):
        self.deliver()
        flags = self.archive()
        flow = self.flow("blocked")
        self.assertIn("active or unresolved flow", self.cli(*flags, "--apply"))
        flow.unlink()
        with subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], cwd=self.work) as child:
            try:
                self.assertIn("live process", self.cli(*flags, "--apply"))
            finally:
                child.terminate()
        home = self.home / ".local/state/roadside-queue-b"
        job = home / "pending/job.json"
        job.parent.mkdir(parents=True)
        (home / "submit.lock").touch()
        job.write_text(json.dumps({"checkout": str(self.work), "state": "queued"}))
        self.assertIn("active queue", self.cli(*flags, "--apply"))
        job.write_text(json.dumps({"state": "passed"}))
        with ExitStack() as stack:
            retire.lock(stack, home / "submit.lock")
            self.assertIn("busy lock", self.cli(*flags, "--apply"))
        self.assertTrue(self.work.exists())

    def test_private_settings_backed_up_before_automatic_removal(self):
        self.deliver()
        (self.repo / ".git/info/exclude").write_text(".codex/config.toml\n")
        config = self.work / ".codex/config.toml"
        config.parent.mkdir()
        config.write_bytes(b"fixture")
        self.assertIn("1 local configuration", self.cli())
        parent = self.registry.root / "retired-worktrees"
        self.assertFalse(parent.exists())
        self.assertIn("1 removed", self.cli("--apply"))
        receipt, = parent.glob("*/retirement.json")
        self.assertEqual(json.loads(receipt.read_text())["status"], "removed")
        saved = receipt.parent / "settings/.codex/config.toml"
        self.assertEqual(saved.read_bytes(), b"fixture")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    def test_unmerged_equivalent_content_cannot_authorize_retirement(self):
        self.commit(self.repo, "other", "unrelated")
        self.commit(self.repo, "candidate.txt", "delivered")
        for flags in (("--compare-unmerged",), self.archive()):
            self.assertIn("unmerged:", self.cli(*flags, "--apply"))
            self.assertTrue(self.work.exists())

    def integration(self):
        target = self.root / "integration"
        self.git(self.repo, "worktree", "add", "-b", "integration", str(target))
        return target

    def flow(self, phase, *, cwd=None, held=False):
        path = self.registry.root / "flows" / "fixture" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        job = {"phase": phase, "reason": "", "updated": 1, "attempt": 1,
               "revision": self.tip, "spec": {"cwd": str(cwd or self.work)}}
        flow = {"group": "fixture", "integration": str(self.repo), "jobs": {"other-name": job}}
        if held:
            flow["leases"] = {"other-name": {}}
        path.write_text(json.dumps(flow))
        return path

    def handoff_fixture(self, *, landed=True, leased=False):
        target = self.integration()
        store, _ = self.init_run(target=target, branch="integration")
        self.git(target, "merge", "--no-ff", "-m", "Land task in integration", self.tip)
        if landed:
            self.git(self.repo, "merge", "--no-ff", "-m", "Promote integration", "integration")
        manifest = self.root / "flow.json"
        job = {"name": "example", "cwd": str(self.work), "brief": str(self.root / "brief.md"),
               "destination": str(target), "target": "integration", "outcome": "Deliver a file",
               "independent": True, "approved": True}
        manifest.write_text(json.dumps({"group": "fixture", "integration": str(target), "jobs": [job]}))
        state_path = self.flow("verified")
        state = json.loads(state_path.read_text())
        record = state["jobs"].pop("other-name")
        state["jobs"] = {"example": record | {"reviewed_revision": self.tip, "run_name": "example"}}
        state.update(integration=str(target), target="integration")
        if leased:
            state["leases"] = {"example": {"paths": []}}
        state_path.write_text(json.dumps(state))
        path = self.root / "authority.json"
        config = {"repo": str(self.repo), "docs": str(self.run.parent.parent), "worktrees": str(self.root),
                  "approver": "Operator", "authority": "Standing grant A1",
                  "flows": [{"manifest": str(manifest), "group": "fixture", "target": "integration"}]}
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        return path, store, state_path

    def completed_assignment_fixture(self, *, landed=True, leased=False):
        self.run = self.root / "docs" / "2026-01-01-example-factory" / "run"
        _, store, state_path = self.handoff_fixture(landed=landed, leased=leased)
        state = json.loads(state_path.read_text())
        target = Path(state["integration"])
        verified = self.git(target, "rev-parse", "HEAD")
        candidate_id, build_id = "b" * 32, "c" * 32
        submission = {"id": build_id, "revision": verified, "state": "queued"}
        record = state["jobs"]["example"]
        record.update(revision=verified, merge_revision=verified, candidate_check_id=candidate_id, phase_index=1,
                      integration_checks=[{"phase": "build", "submission": submission,
                                           "result": submission | {"state": "passed"}}])
        record["spec"].update(destination=str(target), target="integration", checks=["review"])
        state_path.write_text(json.dumps(state))
        brief, report = self.root / "review-brief.md", self.root / "review-report.md"
        brief.write_text(f"Review the committed worker result for example at exact revision {self.tip}.\n")
        report.write_text("VERDICT: PASS\n")
        task_link = {"run_dir": str(self.run), "task_id": "example", "attempt_id": "example-attempt-1"}
        for role in ("worker", "reviewer"):
            launch = {"id": role, "role": role, "phase": "start"}
            if role == "reviewer":
                launch.update(sandbox="read-only", brief=str(brief), report=str(report))
            event = {"type": "progress", "task_id": "example", "attempt_id": "example-attempt-1"}
            store.append(event | {"message": "started", "launch": launch})
            store.append(event | {"message": "finished", "launch": launch | {
                "phase": "end", "exit_code": 0, "outcome": "exited", "seconds": 1,
            }})
        receipts = {}
        for ident, kind, checkout, revision in ((candidate_id, "check", self.work, self.tip),
                                                (build_id, "build", target, verified)):
            directory = self.root / "queue" / ident
            receipts[ident] = {"id": ident, "revision": revision, "checkout": str(checkout), "kind": kind,
                               "state": "passed", "exit_code": 0, "driver": "commands",
                               "job": str(directory), "log": str(directory / "run.log"), "task_link": task_link}
        return store, state_path, verified, receipts

    def assignment_queue(self, receipts):
        def read_status(manifest, checkout, operation, ident):
            self.assertEqual(operation, "status")
            self.assertEqual(str(checkout), receipts[ident]["checkout"])
            return receipts[ident]
        return patch("df_flow_reconcile.df_stage._queue", side_effect=read_status)

    def test_verified_assignment_is_closed_and_retired_without_delivery_approval(self):
        store, state_path, verified, receipts = self.completed_assignment_fixture()
        original = store.journal.read_bytes(), state_path.read_bytes()
        main = self.git(self.repo, "rev-parse", "main")
        with self.assignment_queue(receipts):
            preview = retire.sweep(self.repo, registry=self.registry)
            self.assertEqual(preview[0].action, "skipped", preview)
            self.assertEqual((store.journal.read_bytes(), state_path.read_bytes()), original)
            self.assertTrue(self.work.exists())
            applied = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(applied[0].action, "removed", applied)
        task = store.snapshot()["tasks"]["example"]
        self.assertEqual(task["status"], "completed")
        self.assertFalse(task["writer_pending"])
        self.assertEqual(task["assignment_completion"]["attempt_id"], "example-attempt-1")
        self.assertEqual(task["assignment_completion"]["proof"]["verified_head"], verified)
        self.assertNotIn("approval", task["attempts"][-1])
        self.assertNotIn("receipt", task)
        self.assertEqual(state_path.read_bytes(), original[1])
        self.assertEqual(self.git(self.repo, "rev-parse", "main", "integration", "task/example"),
                         "\n".join((main, verified, self.tip)))
        self.assertFalse(self.work.exists())
        self.assertEqual(retire.sweep(self.repo, apply=True, registry=self.registry), [])

    def test_flow_can_name_primary_while_journal_names_linked_integration(self):
        store, state_path, _, receipts = self.completed_assignment_fixture()
        state = json.loads(state_path.read_text())
        spec = state["jobs"]["example"]["spec"]
        other = self.root / "other"
        self.git(self.root, "init", "-q", str(other))
        spec["destination"] = str(other)
        state_path.write_text(json.dumps(state))
        with self.assignment_queue(receipts) as queue:
            retained = retire.sweep(self.repo, apply=True, registry=self.registry)
            queue.assert_not_called()
            self.assertEqual(retained[0].action, "skipped")
            self.assertEqual(store.snapshot()["tasks"]["example"]["status"], "running")
            spec["destination"] = str(self.repo)
            state_path.write_text(json.dumps(state))
            applied = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(applied[0].action, "removed", applied)
        self.assertEqual(store.snapshot()["tasks"]["example"]["status"], "completed")

    def test_retirement_preserves_paths_named_by_assignment_proof(self):
        store, _, _, receipts = self.completed_assignment_fixture()
        check_dir = self.work / "evidence" / ("b" * 32)
        receipts[check_dir.name].update(job=str(check_dir), log=str(check_dir / "run.log"))
        with self.assignment_queue(receipts):
            result = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(store.snapshot()["tasks"]["example"]["status"], "completed")
        self.assertEqual(result[0].action, "skipped")
        self.assertIn("recorded log, report or reference", result[0].reason)
        self.assertTrue(self.work.exists())

    def test_assignment_is_retained_until_verified_head_lands_on_main(self):
        store, _, _, receipts = self.completed_assignment_fixture(landed=False)
        before = store.journal.read_bytes()
        with self.assignment_queue(receipts) as queue:
            result = retire.sweep(self.repo, apply=True, registry=self.registry)
        queue.assert_not_called()
        self.assertEqual(result[0].action, "skipped", result)
        self.assertEqual(store.journal.read_bytes(), before)
        self.assertTrue(self.work.exists())

    def test_assignment_reconciliation_requires_original_receipts_and_no_lease(self):
        store, state_path, _, receipts = self.completed_assignment_fixture(leased=True)
        before = store.journal.read_bytes()
        with self.assignment_queue(receipts) as queue:
            leased = retire.sweep(self.repo, apply=True, registry=self.registry)
        queue.assert_not_called()
        self.assertEqual(leased[0].action, "skipped", leased)
        state = json.loads(state_path.read_text())
        del state["leases"]
        state_path.write_text(json.dumps(state))
        receipts["c" * 32]["state"] = "failed"
        with self.assignment_queue(receipts) as queue:
            unverified = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(queue.call_count, 2)
        self.assertEqual(unverified[0].action, "skipped", unverified)
        self.assertEqual(store.journal.read_bytes(), before)
        self.assertTrue(self.work.exists())

    def test_new_registry_assignment_during_proof_prevents_completion(self):
        store, _, _, receipts = self.completed_assignment_fixture()
        before = store.journal.read_bytes()
        verify = retire.verified_evidence

        def add_colliding_assignment(*args):
            result = verify(*args)
            self.init_run(run=self.root / "docs" / "other-factory" / "run")
            return result

        with (self.assignment_queue(receipts),
              patch.object(retire, "verified_evidence", side_effect=add_colliding_assignment)):
            result = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result[0].action, "skipped", result)
        self.assertEqual(store.journal.read_bytes(), before)
        self.assertTrue(self.work.exists())

    def test_recreated_worktree_is_preserved_even_if_flows_passed(self):
        store, _, _, receipts = self.completed_assignment_fixture()
        before = store.journal.read_bytes()
        self.git(self.repo, "worktree", "remove", str(self.work))
        self.git(self.repo, "worktree", "add", str(self.work), "task/example")
        with self.assignment_queue(receipts):
            result = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result[0].action, "skipped", result)
        self.assertEqual(store.journal.read_bytes(), before)
        self.assertTrue(self.work.exists())

    def test_handoff_preview_never_records_or_moves_the_cursor(self):
        config, store, flow = self.handoff_fixture()
        before = store.journal.read_bytes(), flow.read_bytes()
        self.assertIn("would check original evidence and reconcile", self.cli("--reconcile-config", str(config)))
        self.assertEqual((store.journal.read_bytes(), flow.read_bytes()), before)
        self.assertFalse((self.repo / ".git" / "df-retirement-handoff.json").exists())
        self.assertTrue(self.work.exists())

    def test_scope_and_current_leases_protect_handoff(self):
        config, store, flow = self.handoff_fixture(leased=True)
        before = store.journal.read_bytes(), flow.read_bytes()
        with patch.object(retire, "close_verified") as close:
            decisions = retire.sweep(self.repo, apply=True, registry=self.registry, reconcile_config=config)
        close.assert_not_called()
        self.assertEqual(decisions[0].action, "skipped")
        self.assertEqual((store.journal.read_bytes(), flow.read_bytes()), before)
        payload = json.loads(config.read_text())
        payload["flows"][0]["target"] = "main"
        config.write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "outside the approved target"):
            retire.sweep(self.repo, apply=True, registry=self.registry, reconcile_config=config)
        self.assertTrue(self.work.exists())

    def test_final_handoff_guard_rechecks_leases_after_evidence_reads(self):
        config, store, flow = self.handoff_fixture()
        scope = json.loads(config.read_text())["flows"][0]
        manifest = retire.read_manifest(Path(scope["manifest"]))
        state = json.loads(flow.read_text())
        proof = {"group": scope["group"], "integration": manifest["integration"],
                 "job": manifest["jobs"][0], "record": state["jobs"]["example"]}
        assignment = store.root, "example", 2
        with patch.object(retire, "RunRegistry", return_value=self.registry), ExitStack() as locks:
            retire.guard_verified_close(self.repo, proof, assignment, self.tip, locks)
        state["leases"] = {"example": {"paths": []}}
        flow.write_text(json.dumps(state))
        with patch.object(retire, "RunRegistry", return_value=self.registry), ExitStack() as locks:
            with self.assertRaisesRegex(ValueError, "active or unresolved flow reference"):
                retire.guard_verified_close(self.repo, proof, assignment, self.tip, locks)
        self.assertEqual(store.snapshot()["tasks"]["example"]["status"], "running")

    def test_handoff_waits_for_local_main(self):
        config, _, _ = self.handoff_fixture(landed=False)
        with patch.object(retire, "close_verified") as close:
            retire.sweep(self.repo, apply=True, registry=self.registry, reconcile_config=config)
        close.assert_not_called()
        self.assertTrue(self.work.exists())

    def test_reconciled_receipt_is_seen_in_the_same_sweep(self):
        config, store, flow = self.handoff_fixture()
        before = flow.read_bytes()
        target = self.root / "integration"
        identity = {"task_id": "example", "attempt_id": "example-attempt-1", "identity": self.tip}
        delivery = store.snapshot()["tasks"]["example"]["spec"]["delivery"]

        def close(configured, manifest, name, registry, run, task_id, sequence):
            self.assertEqual((configured["authority"], manifest["group"], name, registry.root,
                              run, task_id, sequence),
                             ("Standing grant A1", "fixture", "example", self.registry.root,
                              self.run, "example", 2))
            candidate = identity | {"type": "candidate", "evidence": [{
                "check_id": "review", "candidate_identity": self.tip, "method": "test", "result": "pass",
                "reference": "fixture", "source": "fixture", "timestamp": "fixture",
            }]}
            review = identity | {"type": "review", "delivery": delivery, "reviewer": "reviewer",
                                 "decision": "accept", "checks": {"review": "pass"}}
            approval = identity | {"type": "approve", "delivery": delivery, "approver": "Operator",
                                   "authority": "Standing grant A1"}
            original = store.journal.read_bytes()
            with self.assertRaisesRegex(ValueError, "Journal changed"):
                store.record_verified_close([candidate, review, approval], sequence - 1)
            with self.assertRaises(ValueError):
                store.record_verified_close([candidate, review, approval | {"identity": self.base}], sequence)
            self.assertEqual(store.journal.read_bytes(), original)
            store.record_verified_close([candidate, review, approval], sequence)
            self.command(sys.executable, "-B", "-m", "dark_factory", "--run-dir", str(run), "deliver",
                         task_id, "--integration-merge", self.git(target, "rev-parse", "HEAD"))

        with patch.object(retire, "close_verified", side_effect=close) as close:
            result = retire.sweep(self.repo, apply=True, registry=self.registry, reconcile_config=config)
        close.assert_called_once()
        self.assertEqual(result[0].action, "removed", result)
        self.assertEqual(flow.read_bytes(), before)
        task = store.snapshot()["tasks"]["example"]
        self.assertEqual(task["status"], "delivered")
        self.assertEqual(task["attempts"][-1]["approval"]["authority"], "Standing grant A1")
        self.assertFalse(self.work.exists())

    def test_handoff_attempt_limit_rotates_past_failures(self):
        config, _, _ = self.handoff_fixture()
        _, common = retire.layout(self.repo)
        inventory = retire.worktrees(self.repo)
        entry = next(item for item in inventory if item.path == self.work)
        candidates = [("fixture", f"job-{number}", {}, entry) for number in range(6)]
        evidence = retire.Evidence(self.registry)
        with (patch.object(retire, "handoff_candidates", return_value=candidates),
              patch.object(retire, "handoff_candidate", side_effect=ValueError("No evidence")) as check):
            for _ in range(2):
                retire.reconcile_before_retirement(self.repo, common, config, {}, inventory, evidence, True)
        self.assertEqual([call.args[-2][1] for call in check.call_args_list],
                         ["job-0", "job-1", "job-2", "job-3", "job-4", "job-5", "job-0", "job-1"])

    def test_direct_delivery_preview_and_repeated_apply_preserve_records(self):
        receipt = self.deliver()
        journal = self.run / "events.json"
        report = self.run.parent / "review.log"
        report.write_text("unchanged")
        before = {path: path.read_bytes() for path in (journal, report, self.registry.path)}
        branch = self.git(self.repo, "show-ref", "--hash", "refs/heads/task/example")
        self.assertIn("1 eligible", self.cli())
        self.assertTrue(self.work.is_dir())
        self.assertIn("1 removed", self.cli("--apply"))
        self.assertFalse(self.work.exists())
        self.assertEqual(self.git(self.repo, "show-ref", "--hash", "refs/heads/task/example"), branch)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertTrue(verify_delivery(receipt))
        journal.unlink()  # An empty sweep need not read old registry evidence.
        self.assertIn("0 task worktrees", self.cli("--apply"))

    def test_integration_delivery_waits_for_external_main_merge(self):
        target = self.integration()
        receipt = self.deliver(target=target, branch="integration", historical=True)
        self.assertIn("absent from local main", self.cli("--apply"))
        self.assertTrue(self.work.is_dir())
        self.git(self.repo, "merge", "--no-ff", "-m", "External promotion", "integration")
        self.git(self.repo, "switch", "-c", "operator")
        self.commit(self.repo, "operator.txt", "unrelated checkout")
        self.assertIn("1 removed", self.cli("--apply", repo=target))
        self.assertTrue(verify_delivery(receipt))
        self.assertTrue(target.is_dir())
        self.assertTrue(self.repo.is_dir())

    def test_main_squash_has_same_tree_but_does_not_contain_candidate(self):
        target = self.integration()
        self.deliver(target=target, branch="integration")
        self.git(self.repo, "merge", "--squash", "integration")
        self.git(self.repo, "commit", "-m", "squashed")
        self.assertIn("absent from local main", self.cli("--apply"))

    def test_skips_each_kind_of_dirt_and_hidden_index_change(self):
        self.deliver()
        tracked = self.work / "candidate.txt"
        for path in (tracked, self.work / "ignored.cache", self.work / "untracked"):
            with self.subTest(path=path):
                path.write_text("private draft")
                self.assertIn("tracked, untracked or ignored", self.cli("--apply"))
                self.assertEqual(path.read_text(), "private draft")
                if path == tracked:
                    self.git(self.work, "restore", "--", path.name)
                else:
                    path.unlink()
        empty = self.work / "empty"
        empty.mkdir()
        self.assertIn("unexpected filesystem entry", self.cli("--apply"))
        empty.rmdir()
        tracked.write_text("staged change")
        self.git(self.work, "add", "--", tracked.name)
        self.assertIn("tracked, untracked or ignored", self.cli("--apply"))
        self.git(self.work, "restore", "--source=HEAD", "--staged", "--worktree", "--", tracked.name)
        self.git(self.work, "update-index", "--assume-unchanged", "--", tracked.name)
        tracked.write_text("hidden draft")
        self.assertIn("unverified index", self.cli("--apply"))
        self.assertTrue(tracked.exists())

    def test_unowned_primary_detached_integration_named_locked_and_overlapping(self):
        self.assertIn("no registered task delivery", self.cli("--apply"))
        self.deliver()
        self.assertIn("named checkout", self.cli("--apply", repo=self.work))
        self.git(self.repo, "worktree", "lock", str(self.work))
        self.assertIn("worktree is locked", self.cli("--apply"))
        self.git(self.repo, "worktree", "unlock", str(self.work))
        nested = self.work / "nested"
        self.git(self.repo, "worktree", "add", "--detach", str(nested), self.base)
        self.assertIn("overlapping worktree", self.cli("--apply"))
        self.git(self.repo, "worktree", "remove", str(nested))
        target = self.integration()
        self.git(self.work, "switch", "--detach")
        self.assertIn("0 task worktrees", self.cli("--apply"))
        self.git(self.repo, "switch", "-c", "task/primary")
        self.assertIn("primary or named checkout", self.cli("--apply"))
        self.assertTrue(self.repo.exists())
        self.assertTrue(self.work.exists())
        self.assertTrue(target.exists())

    def test_advanced_tip_and_recreated_exact_tip_are_preserved(self):
        self.deliver()
        self.commit(self.work, "new.txt", "subsequent work")
        self.git(self.repo, "merge", "--no-ff", "-m", "Later merge", "task/example")
        self.assertIn("delivered tip differs", self.cli("--apply"))
        self.git(self.work, "reset", "--hard", self.tip)
        self.assertIn("identity changed after delivery", self.cli("--apply"))
        self.git(self.repo, "worktree", "remove", str(self.work))
        self.git(self.repo, "worktree", "add", str(self.work), "task/example")
        self.assertIn("identity changed after delivery", self.cli("--apply"))

    def test_active_registered_assignment_overlaps_even_with_different_git_source(self):
        self.deliver()
        self.init_run(run=self.run.parent / "another" / "run", source=self.repo,
                      workspace=self.work / "child")
        self.assertIn("active registered task reference", self.cli("--apply"))
        self.assertTrue(self.work.is_dir())

    def test_active_flow_and_lease_protect_worktree_then_verified_history_releases_it(self):
        self.deliver()
        flow = self.flow("working")
        before = flow.read_bytes()
        self.assertIn("active or unresolved flow reference", self.cli("--apply"))
        self.assertEqual(flow.read_bytes(), before)
        self.flow("verified", held=True)
        self.assertIn("active or unresolved flow reference", self.cli("--apply"))
        self.flow("verified")
        self.assertIn("1 removed", self.cli("--apply"))

    def test_lease_paths_protect_another_jobs_workspace(self):
        self.deliver()
        path = self.flow("working", cwd=self.repo, held=True)
        flow = json.loads(path.read_text())
        for value in (str(self.work / "input.txt"), os.path.relpath(self.work, self.repo)):
            for lease in ({"paths": [value]}, {"resources": {"paths": [value]}}):
                flow["leases"]["other-name"] = lease
                path.write_text(json.dumps(flow))
                self.assertIn("active or unresolved flow reference", self.cli("--apply"))
                self.assertTrue(self.work.exists())

    def test_relative_lease_resolves_from_scheduler_directory(self):
        self.deliver()
        path = self.flow("working", cwd=self.repo, held=True)
        flow = json.loads(path.read_text())
        lease = {"path_base": str(self.work.parent), "paths": [self.work.name + "/candidate.txt"]}
        flow["leases"]["other-name"] = lease
        path.write_text(json.dumps(flow))
        self.assertIn("active or unresolved flow reference", self.cli("--apply"))
        lease["paths"] = ["unrelated/src"]
        path.write_text(json.dumps(flow))
        self.assertIn("1 removed", self.cli("--apply"))

    def test_journal_lock_budget_temporarily_raises_only_the_soft_limit(self):
        self.deliver()
        evidence = retire.Evidence(self.registry)
        evidence.snapshot = list(evidence.load_runs())
        with patch("resource.getrlimit", return_value=(8, 512)), patch("resource.setrlimit") as limits:
            with ExitStack() as stack:
                evidence.lock_journals(stack)
                limits.assert_called_once()
                soft, hard = limits.call_args.args[1]
                self.assertGreater(soft, 8)
                self.assertEqual(hard, 512)
            self.assertEqual(limits.call_args.args[1], (8, 512))

    def test_changed_journal_prevents_removal(self):
        self.deliver()
        evidence = retire.Evidence(self.registry)
        evidence.snapshot = list(evidence.load_runs())
        with (self.run / "events.json").open("a") as stream:
            stream.write("\n")
        with ExitStack() as stack, self.assertRaisesRegex(retire.Skip, "journal changed"):
            evidence.lock_journals(stack)

    def test_multiline_review_evidence(self):
        files = [self.root / "report", self.work / "candidate.txt"]
        event = {"evidence": [{"reference": "\n".join(map(str, files))}]}
        self.assertEqual(list(retire.evidence_paths(event)), files)

    def test_another_runs_launch_log_protects_tracked_file(self):
        self.deliver()
        other = self.foreign_run("another")
        other.append({"task_id": "example", "attempt_id": "example-attempt-1",
                      "type": "progress", "message": "started",
                      "launch": {"id": "worker", "role": "worker", "phase": "start",
                                 "log": str(self.work / "candidate.txt")}})
        self.assertIn("active registered task reference", self.cli("--apply"))
        self.assertTrue(self.work.exists())

    def test_unresolved_launch_protects_delivered_attempt(self):
        self.deliver(launch=True)
        self.assertIn("unresolved launch", self.cli("--apply"))
        self.assertTrue(self.work.exists())

    def test_post_delivery_qa_assignment_protects_checkout(self):
        receipt = self.deliver()
        store = RunStore(self.run)
        store.append({"type": "qa_offer", "task_id": "example", "check": {
            "id": "playtest", "title": "Playtest", "instructions": "Play the fixture", "required": False,
        }})
        qa = {"task_id": "example", "attempt_id": "example-attempt-1", "check_id": "playtest",
              "claim_id": "fixture-qa", "actor": "tester", "identity": self.tip,
              "promoted_identity": receipt["promoted_identity"]}
        store.append(qa | {"type": "qa_claim"})
        self.assertIn("active QA assignment", self.cli("--apply"))
        store.append(qa | {"type": "qa_release"})
        self.assertIn("1 removed", self.cli("--apply"))

    def test_concurrent_sweep_and_launcher_locks_protect_worktree(self):
        self.deliver()
        launch_lock = self.run.parent / "handoffs" / ".launch-example-attempt-1.lock"
        launch_lock.parent.mkdir()
        launch_lock.touch()
        with ExitStack() as locks:
            retire.lock(locks, self.repo / ".git", directory=True)
            result = subprocess.run(
                [sys.executable, "-B", str(KIT / "df-retire"), "--repo", str(self.repo), "--apply"],
                env=self.env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("busy lock", result.stderr)
        with ExitStack() as locks:
            retire.lock(locks, launch_lock)
            self.assertIn("busy lock", self.cli("--apply"))
        self.assertIn("1 removed", self.cli("--apply"))

    def test_apply_rechecks_evidence_and_never_uses_force(self):
        self.deliver()
        check = retire.check

        def dirty_after_preview(*args):
            result = check(*args)
            (self.work / "late.cache").write_text("late write")
            return result

        with patch.object(retire, "check", side_effect=dirty_after_preview):
            result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "skipped")
        self.assertIn("ignored", result.reason)
        self.assertTrue(self.work.exists())
        (self.work / "late.cache").unlink()
        with patch.object(retire, "git", wraps=retire.git) as git:
            result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "removed")
        self.assertEqual([call.args for call in git.call_args_list if call.args[1:3] == ("worktree", "remove")],
                         [(self.repo, "worktree", "remove", "--", str(self.work))])

    def test_corrupt_evidence_and_symlink_paths_fail_closed(self):
        self.deliver()
        alias = self.root / "alias"
        alias.symlink_to(self.repo)
        result = subprocess.run(
            [sys.executable, "-B", str(KIT / "df-retire"), "--repo", str(alias), "--apply"],
            env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("noncanonical", result.stderr)
        self.flow("working").write_text("{")
        self.assertIn("error", self.cli("--apply", code=2))
        self.assertTrue(self.work.exists())

    def test_symlink_candidate_and_corrupt_registry_are_preserved(self):
        self.deliver()
        original = self.root / "original"
        self.work.rename(original)
        self.work.symlink_to(original)
        self.cli("--apply", code=2)
        self.assertTrue(self.work.is_symlink())
        self.assertTrue((original / "candidate.txt").is_file())
        self.work.unlink()
        original.rename(self.work)
        self.registry.path.write_text("null")
        self.assertIn("invalid run registry", self.cli("--apply", code=2))
        self.assertTrue(self.work.exists())

    def test_history_rewrite_invalidates_receipt_even_if_main_contains_tip(self):
        self.deliver()
        self.git(self.repo, "reset", "--hard", self.tip)
        self.assertIn("receipt did not verify", self.cli("--apply"))
        self.assertTrue(self.work.exists())

    def test_empty_catalog_remnant_and_duplicate_parent_are_not_delivery_evidence(self):
        self.deliver()
        empty = self.root / "stale"
        empty.mkdir()
        (empty / "events.lock").touch()
        records = self.registry.records()
        legacy = {key: value for key, value in records[0].items() if key != "task_scope"}
        for path in (empty, self.run.parent):
            records.append(dict(legacy, id=retire.run_identity(path), path=str(path)))
        self.registry.path.write_text(json.dumps(records))
        self.assertIn("1 eligible", self.cli())
        (empty / "report").touch()
        self.assertIn("missing run journal", self.cli("--apply", code=2))
        self.assertTrue(self.work.exists())
        (empty / "report").unlink()
        self.assertIn("events.lock", self.cli("--apply", code=2))
        self.assertTrue(self.work.exists())
        (self.run.parent / "events.lock").touch()
        self.assertIn("1 removed", self.cli("--apply"))

    def foreign_run(self, name, *, workspace=None):
        repo = self.root / "foreign"
        if not repo.exists():
            repo.mkdir()
            self.git(repo, "init", "-b", "main")
        store, _ = self.init_run(run=self.root / name / self.run.parent.name / "run", target=repo,
                                 source=repo / name, workspace=workspace)
        return store

    def test_missing_and_damaged_foreign_catalog_records_do_not_block_removal(self):
        self.deliver()
        missing = self.foreign_run("missing")
        missing.journal.unlink()
        (missing.root / "events.lock").unlink()
        missing.root.rmdir()
        corrupt = self.foreign_run("corrupt")
        corrupt.journal.write_text("{")
        healthy = self.foreign_run("healthy")
        warnings = StringIO()
        with redirect_stderr(warnings):
            result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "removed", result.reason)
        self.assertEqual(warnings.getvalue().count(str(missing.journal)), 1)
        self.assertEqual(warnings.getvalue().count(str(corrupt.journal)), 1)
        self.assertEqual(corrupt.journal.read_text(), "{")
        self.assertEqual(healthy.snapshot()["tasks"]["example"]["status"], "running")

    def test_missing_legacy_catalog_record_is_reported_once_and_blocks_removal(self):
        self.deliver()
        store = self.foreign_run("legacy")
        self.git(self.repo, "worktree", "add", "-b", "task/another", str(self.root / "another"))
        records = self.registry.records()
        del records[-1]["task_scope"]
        del records[-1]["project_group"]
        self.registry.write(records)
        store.journal.unlink()
        (store.root / "events.lock").unlink()
        store.root.rmdir()
        results = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertCountEqual([item.action for item in results], ["error", "skipped"])
        self.assertEqual(sum(str(store.journal) in item.reason for item in results), 1)
        self.assertTrue(self.work.exists())

    def test_missing_related_journal_keeps_worktree_even_if_lock_exists(self):
        self.deliver()
        related, _ = self.init_run(run=self.root / "related" / "run", source=self.repo)
        related.journal.unlink()
        result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "error")
        self.assertIn(str(related.journal), result.reason)
        self.assertTrue(self.work.exists())

    def test_foreign_catalog_scope_can_still_protect_declared_paths(self):
        self.deliver()
        store = self.foreign_run("overlap", workspace=self.work)
        store.journal.unlink()
        result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "error")
        self.assertIn(str(store.journal), result.reason)
        self.assertTrue(self.work.exists())

    def test_unavailable_foreign_journal_restored_after_snapshot_keeps_worktree(self):
        self.deliver()
        store = self.foreign_run("restored")
        contents = store.journal.read_text()
        store.journal.unlink()
        original = retire.Evidence.lock_journals

        def restore(evidence, stack):
            store.journal.write_text(contents)
            original(evidence, stack)

        with patch.object(retire.Evidence, "lock_journals", restore), redirect_stderr(StringIO()):
            result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "skipped", result.reason)
        self.assertIn("journal changed", result.reason)
        self.assertTrue(self.work.exists())

    def test_new_assignment_between_preview_and_apply_is_protected(self):
        self.deliver()
        original = retire.check

        def assign_after_preview(*args):
            result = original(*args)
            self.init_run(run=self.root / "later" / "run")
            return result

        with patch.object(retire, "check", side_effect=assign_after_preview):
            result, = retire.sweep(self.repo, apply=True, registry=self.registry)
        self.assertEqual(result.action, "skipped")
        self.assertTrue(self.work.exists())

    def test_missing_worktree_does_not_consult_journal(self):
        self.deliver()
        self.work.rename(self.root / "moved")
        (self.run / "events.json").unlink()
        self.assertIn("1 skipped, 0 errors", self.cli("--apply"))


if __name__ == "__main__":
    unittest.main()
