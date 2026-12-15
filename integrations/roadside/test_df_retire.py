"""Exercise retirement only against private repositories and a private registry."""
from contextlib import ExitStack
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
        other, _ = self.init_run(run=self.run.parent / "another" / "run", source=self.repo,
                                 task_branch="task/another")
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
        for path in (empty, self.run.parent):
            records.append(dict(records[0], id=retire.run_identity(path), path=str(path)))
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
