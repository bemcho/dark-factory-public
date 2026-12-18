"""Withdrawal proofs in a disposable flow with real Git and journal state."""
from copy import deepcopy
import json
import runpy
import subprocess

from test_df_stage_repair import KIT, StageRepairFixture, flow


class WithdrawalTests(StageRepairFixture):
    def setUp(self):
        super().setUp()
        self.configure((self.owner, self.repair), size=2)
        self.head = self.git_merge(self.owner_revision)
        self.candidate = flow.new_job() | dict(attempt=1, phase="stage", reason="review PASS",
                                               revision=self.fix, job_id="b" * 32)
        owner = flow.new_job() | dict(attempt=1, phase="blocked", reason="test failed",
                                     revision=self.head, spec=flow.identity(self.manifest["jobs"][0]))
        batch = dict(members=[self.owner], base=self.base, head=self.head, merged=1, checks=[])
        self.state = dict(group="fixture", integration=str(self.integration), target="integration",
                          jobs={self.owner: owner, self.repair: self.candidate}, stage_owner=self.owner,
                          stage_phases=list(self.phases), stage_batch=batch,
                          leases={self.owner: {"line": "unrelated-fixture"}})
        self.store, self.check_path, self.check = self.held_stage()
        self.review_path = self.root / "review.md"
        self.review_path.write_text("Candidate proof passed.\n\nVERDICT: PASS\n")
        launch = dict(id="completed-reviewer", role="reviewer", cwd=str(self.source), sandbox="read-only")
        self.launch(launch, phase="start")
        self.launch(launch, phase="end", outcome="exited", exit_code=0, seconds=1,
                    report=str(self.review_path))

    def launch(self, launch, **record):
        self.store.append(dict(task_id=self.repair, attempt_id=f"{self.repair}-attempt-1",
                               type="progress", message="review fixture", launch=launch | record))

    def cli(self, *, apply=True, attempt=1, revision=None, check=None):
        return subprocess.run(
            [str(KIT / "df-withdraw-reviewed"), str(self.manifest_path),
             "--job", self.repair, "--attempt", str(attempt), "--revision", revision or self.fix,
             "--check", check or self.check["id"], "--reason", "Owner chose the successor",
             *(["--apply"] if apply else [])],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=15)

    def test_preview_active_controller_and_exact_apply_with_other_stage_parked(self):
        pins = (self.manifest_path, self.state_path.with_name("heartbeat.json"), self.check_path,
                self.store.root / "events.json", self.review_path)
        before = {path: path.read_bytes() for path in pins}
        with flow.controller_lock(self.registry, "fixture"):
            entries = set(self.root.rglob("*"))
            state_before = self.state_path.read_bytes()
            result = self.cli(apply=False)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(json.loads(result.stdout)["status"], "ready")
            self.assertEqual(self.state_path.read_bytes(), state_before)
            self.assertEqual(set(self.root.rglob("*")), entries)
            self.assert_rejected("another controller is running")

        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "withdrawn")
        self.assertEqual(report["lease"], self.state["leases"][self.repair])
        state = flow.load_state(self.state_path, "fixture")
        row = state["jobs"][self.repair]
        evidence = row["withdrawal"]
        self.assertEqual(evidence["reason"], "Owner chose the successor")
        self.assertEqual(evidence["review_launch"], "completed-reviewer")
        self.assertEqual(evidence["journal"], str(self.store.root / "events.json"))
        self.assertEqual(evidence["previous_updated"], self.candidate["updated"])
        self.assertEqual(row["phase"], "blocked")

        expected = deepcopy(self.state)
        del expected["leases"][self.repair]
        expected["jobs"][self.repair].update(phase="blocked", reason="owner withdrew reviewed candidate",
                                             updated=evidence["time"], withdrawal=evidence)
        self.assertEqual(state, expected)
        self.assertEqual({path: path.read_bytes() for path in pins}, before)
        self.assertEqual(self.git(self.integration, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.fix)
        self.assert_rejected("not waiting at reviewed stage")

    def test_rejects_stale_identity_dirty_candidate_and_missing_pass(self):
        self.assert_rejected("saved attempt, revision or check does not match", attempt=2)
        self.assert_rejected("saved attempt, revision or check does not match", revision=self.base)
        self.assert_rejected("saved attempt, revision or check does not match", check="0" * 32)
        self.write(self.check_path, self.check | {"state": "failed"})
        self.assert_rejected("check")
        self.write(self.check_path, self.check)
        (self.source / "dirty").write_text("dirty")
        self.assert_rejected("clean")
        (self.source / "dirty").unlink()
        self.review_path.write_text("VERDICT: REPAIR\n")
        self.assert_rejected("candidate review did not pass")

    def test_rejects_pending_queue_in_candidate_checkout(self):
        queued = "c" * 32
        self.write(self.lane / queued / "job.json",
                   dict(id=queued, state="queued", resource_group="another", checkout=str(self.source)))
        self.assert_rejected(f"queue job {queued} pending")

    def test_rejects_ambiguous_journal_and_integration_history(self):
        self.launch(dict(id="new-worker", role="worker", cwd=str(self.source)), phase="start")
        self.assert_rejected("active journal launch or pending writer")
        self.git_merge(self.fix)
        self.assert_rejected("candidate is already integrated")

    def test_still_blocked_after_removing_and_readmitting_same_name(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        record = flow.load_state(self.state_path, "fixture")["jobs"][self.repair]
        raw = flow.read_json(self.manifest_path)
        candidate = raw["jobs"].pop()
        self.write(self.manifest_path, raw)
        self.manifest = flow.read_manifest(self.manifest_path)
        self.assertEqual(self.tick()["jobs"][self.repair], record)
        candidate.pop("blocked")
        raw["jobs"].append(candidate)
        self.write(self.manifest_path, raw)
        self.manifest = flow.read_manifest(self.manifest_path)
        actual = flow.load_state(self.state_path, "fixture")
        actual["jobs"][self.repair]["reason"] = "worktree is not clean: stale reason"
        flow.save_state(self.state_path, actual)
        self.manifest["finish_drafts"] = {self.repair: 1}
        after = self.tick()
        self.assertEqual(after["jobs"][self.repair]["phase"], "blocked")
        self.assertEqual(after["jobs"][self.repair]["withdrawal"], record["withdrawal"])
        self.assertNotIn(self.repair, after["leases"])

    def test_scheduler_omits_only_proven_withdrawal_from_live_blockers(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)
        state = self.tick()
        self.assertEqual(set(flow.current_blockers(state, self.manifest)), {self.owner})
        self.assertNotIn(self.repair, state["scheduler"]["waiting_jobs"])
        self.assertIn(f"Integration held by blocked job {self.owner}", state["scheduler"]["lane_wait"])

        manifest = self.manifest | {"jobs": [self.manifest["jobs"][1]]}
        state.pop("stage_batch")
        state.pop("stage_owner")
        scheduler = flow.Flow(self.state_path, state, self.registry, self.docs, dry_run=True)
        scheduler.update_waits(manifest, {}, "", "")
        self.assertEqual(state["scheduler"]["lane_wait"], "no jobs in the current manifest")

        state["jobs"][self.repair]["withdrawal"]["revision"] = self.base
        self.assertEqual(set(flow.current_blockers(state, manifest)), {self.repair})
        scheduler.update_waits(manifest, {}, "", "")
        self.assertEqual(state["scheduler"]["lane_wait"], "only blocked jobs remain in the current manifest")

    def test_sibling_proof_uses_project_and_lane_names(self):
        proof = runpy.run_path(str(KIT / "df-withdraw-reviewed"))["require_no_peer_dependencies"]
        manifest = {"group": "other-game-agent2", "lane": "agent2"}
        named = {"group": "other-game-agent3", "lane": "agent3"}
        reference = f"agent2/{self.repair}"
        peer = {"jobs": {"x": {"spec": {"requires_verified": {reference: self.fix}}}}}
        with self.assertRaisesRegex(ValueError, "saved downstream reference"):
            proof(self.manifest_path, manifest, [(named["group"], peer)], self.repair)

        sibling = self.root / "other-game-agent3-flow.json"
        raw = flow.read_json(self.manifest_path)
        raw.update(named)
        raw["integration"] = str(self.root / "integration-agent3")
        raw["line_limits"] = {"agent3": 1}
        for job in raw["jobs"]:
            job.update(target="integration-agent3", line="agent3")
        raw["jobs"][0]["requires_verified"] = {reference: self.fix}
        self.write(sibling, raw)
        with self.assertRaisesRegex(ValueError, "has a downstream reference"):
            proof(self.manifest_path, manifest, [], self.repair)
