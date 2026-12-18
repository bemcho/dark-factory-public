"""Inclusion proofs in a disposable flow with real Git, journal and queue records."""
from copy import deepcopy
import json
import os
import subprocess
from unittest.mock import patch

from test_df_stage_repair import KIT, StageRepairFixture, flow
import df_flow_reconcile
import df_retire
from dark_factory import merge_queue


class ReleaseIncludedTests(StageRepairFixture):
    candidate_name = StageRepairFixture.repair
    dependent = "c200-follow-up"
    parked = "d300-parked"
    verify_id = "c" * 32

    def setUp(self):
        super().setUp()
        self.configure((self.owner, self.candidate_name, self.dependent), size=2)
        self.edit_job(self.dependent, depends_on=[self.candidate_name], blocked=True)
        self.candidate = flow.new_job() | dict(attempt=1, phase="stage", reason="review PASS",
                                               revision=self.fix, job_id="b" * 32)
        self.head = self.deliver_inside_a_later_job()
        owner = flow.new_job() | dict(attempt=1, phase="verified", revision=self.head,
                                      spec=flow.identity(self.manifest["jobs"][0]))
        parked = flow.new_job() | dict(attempt=1, phase="blocked", reason="test failed",
                                       spec=dict(cwd=str(self.root / self.parked)))
        self.state = dict(group="fixture", integration=str(self.integration), target="integration",
                          jobs={self.owner: owner, self.candidate_name: self.candidate,
                                self.dependent: flow.new_job(), self.parked: parked},
                          leases={self.parked: {"line": "unrelated-fixture"}})
        self.store, self.check_path, self.check = self.held_stage()
        self.review_path = self.root / "review.md"
        self.review_path.write_text("Candidate proof passed.\n\nVERDICT: PASS\n")
        self.reviewer = dict(id="completed-reviewer", role="reviewer", cwd=str(self.source), sandbox="read-only")
        self.review_brief = self.root / "review-brief.md"
        self.order_review(self.fix)
        self.launch(self.reviewer, phase="start", brief=str(self.review_brief))
        self.launch(self.reviewer, phase="end", outcome="exited", exit_code=0, seconds=1,
                    report=str(self.review_path))
        self.verify_path = self.lane / self.verify_id / "job.json"
        self.verify = self.verify_receipt(self.head, self.integration)
        self.write(self.verify_path, self.verify)
        self.verify_log = self.verify_path.with_name("run.log")
        self.verify_log.write_text("verify passed\n")

    def order_review(self, revision):
        self.review_brief.write_text(
            f"Review the committed worker result for {self.candidate_name} at exact revision {revision}.\n")

    def edit_job(self, name, **fields):
        manifest = flow.read_json(self.manifest_path)
        next(job for job in manifest["jobs"] if job["name"] == name).update(fields)
        self.edit_manifest(**manifest)

    def edit_manifest(self, **fields):
        self.write(self.manifest_path, flow.read_json(self.manifest_path) | fields)
        self.manifest = flow.read_manifest(self.manifest_path)

    def edit_row(self, **fields):
        state = deepcopy(self.state)
        state["jobs"][self.candidate_name].update(fields)
        self.write(self.state_path, state)

    def launch(self, launch, **record):
        self.store.append(dict(task_id=self.candidate_name, attempt_id=f"{self.candidate_name}-attempt-1",
                               type="progress", message="review fixture", launch=launch | record))

    def merge(self, checkout, revision):
        self.git(checkout, "merge", "--no-ff", "--no-edit", revision)
        return self.git(checkout, "rev-parse", "HEAD")

    def deliver_inside_a_later_job(self):
        """Stage a job built on the candidate in this lane, then take the verified batch into main."""
        later = self.root / "later-job"
        self.git(self.repo, "worktree", "add", "-b", "later-job", str(later), self.fix)
        head = self.git_merge(self.commit(later, "later", "built on the candidate"))
        self.merge(self.repo, head)
        return head

    def verify_receipt(self, head, checkout, **fields):
        return dict(id=self.verify_id, kind="verify", state="passed", exit_code=0, revision=head, args=[],
                    common=str(self.repo / ".git"), checkout=str(checkout), resource_group="fixture",
                    driver="commands", job=str(self.verify_path.parent), log=str(self.verify_path.with_name("run.log")),
                    checkout_branch=self.git(checkout, "branch", "--show-current")) | fields

    def cli(self, *, apply=True, attempt=1, revision=None, check=None, head=None, verify=None):
        return subprocess.run(
            [str(KIT / "df-release-included"), str(self.manifest_path), "--job", self.candidate_name,
             "--attempt", str(attempt), "--revision", revision or self.fix, "--check", check or self.check["id"],
             "--verified-head", head or self.head, "--verify", verify or self.verify_id,
             *(["--apply"] if apply else [])],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=15)

    def release(self, **options):
        result = self.cli(**options)
        self.assertEqual(result.returncode, 0, result)
        return json.loads(result.stdout)

    def released_state(self):
        self.release()
        return flow.load_state(self.state_path, "fixture")

    def assert_refused(self, message, **options):
        """Both modes refuse in one sentence and leave the flow state byte-identical."""
        before = self.state_path.read_bytes()
        for apply in (False, True):
            result = self.cli(apply=apply, **options)
            self.assertEqual(result.returncode, 1, result)
            self.assertIn(message, result.stderr)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    # Both cases, preview and apply

    def test_preview_writes_nothing_while_the_controller_runs(self):
        with flow.controller_lock(self.registry, "fixture"):
            entries = {path: path.read_bytes() if path.is_file() else None for path in self.root.rglob("*")}
            self.assertEqual(self.release(apply=False)["status"], "ready")
            self.assertEqual({path: path.read_bytes() if path.is_file() else None
                              for path in self.root.rglob("*")}, entries)
            refused = self.cli()
            self.assertEqual(refused.returncode, 1, refused)
            self.assertIn("another controller is running", refused.stderr)

    def test_apply_ends_the_job_and_releases_only_its_lease(self):
        lease = self.state["leases"][self.candidate_name]
        report = self.release()
        self.assertEqual(report["status"], "released")
        self.assertEqual(report["lease"], lease)

        state = flow.load_state(self.state_path, "fixture")
        row = state["jobs"][self.candidate_name]
        evidence = row["inclusion"]
        self.assertEqual(evidence, {key: value for key, value in report.items() if key != "status"} | {
            "time": row["updated"], "previous_updated": self.candidate["updated"]})
        self.assertEqual(evidence["verified_head"], self.head)
        self.assertEqual(evidence["verify"], dict(id=self.verify_id, receipt=str(self.verify_path),
                                                  group="fixture", branch="integration"))
        self.assertEqual(evidence["main"], self.git(self.repo, "rev-parse", "main"))
        self.assertEqual(evidence["review_launch"], "completed-reviewer")

        expected = deepcopy(self.state)
        del expected["leases"][self.candidate_name]
        expected["jobs"][self.candidate_name].update(
            phase="verified", reason="", updated=row["updated"], revision=self.head, reviewed_revision=self.fix,
            inclusion_revision=self.head, candidate_check_id=self.check["id"], job_id="", inclusion=evidence)
        self.assertEqual(state, expected)
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.fix)

    def test_second_run_is_refused(self):
        self.release()
        self.assert_refused("job is not waiting at reviewed stage")

    def test_accepts_a_head_verified_by_another_branch(self):
        shared = self.root / "shared"
        self.git(self.repo, "worktree", "add", "-b", "shared", str(shared), self.base)
        head = self.merge(shared, self.fix)
        self.merge(self.repo, head)
        self.merge(self.integration, "main")
        self.write(self.verify_path, self.verify_receipt(head, shared, resource_group="another"))
        report = self.release(head=head)
        self.assertEqual(report["verified_head"], head)
        self.assertEqual(report["verify"]["group"], "another")
        self.assertEqual(report["verify"]["branch"], "shared")
        self.assertEqual(flow.load_state(self.state_path, "fixture")["jobs"][self.candidate_name]["revision"], head)

    # One refusal per proof

    def test_refuses_a_job_that_is_not_approved_under_a_literal_hold(self):
        hold = dict(by="fixture", since="2000-01-01T00:00:00+00:00", reason="held", until="release")
        for fields in (dict(blocked=hold), dict(blocked=False), dict(blocked=True, approved=False)):
            with self.subTest(fields=fields):
                self.edit_job(self.candidate_name, **fields)
                self.assert_refused("approved and independent with a literal manifest hold")

    def test_refuses_a_job_outside_reviewed_stage(self):
        self.edit_row(reason="merge conflict in integration preflight")
        self.assert_refused("job is not waiting at reviewed stage")

    def test_refuses_stale_pins(self):
        for pins in (dict(attempt=2), dict(revision=self.base), dict(check="0" * 32)):
            with self.subTest(pins=pins):
                self.assert_refused("saved attempt, revision or check does not match", **pins)

    def test_refuses_a_stage_owner_and_integration_history(self):
        self.edit_row(reviewed_revision=self.fix)
        self.assert_refused("existing integration or recovery history")
        self.write(self.state_path, self.state | dict(stage_owner=self.candidate_name))
        self.assert_refused("existing integration or recovery history")

    def test_refuses_a_member_of_a_stage_batch(self):
        batch = dict(members=[self.owner, self.candidate_name], base=self.base, head=self.head, merged=1, checks=[])
        state = deepcopy(self.state) | dict(stage_owner=self.owner, stage_batch=batch, stage_phases=list(self.phases))
        state["jobs"][self.owner].update(phase="verify")
        self.write(self.state_path, state)
        self.assert_refused("existing integration or recovery history")

    def test_refuses_a_branch_check_that_does_not_prove_the_candidate(self):
        for fields in (dict(state="failed"), dict(revision=self.base)):
            with self.subTest(fields=fields):
                self.write(self.check_path, self.check | fields)
                self.assert_refused("held stage check does not match")

    def test_refuses_a_candidate_without_a_passed_review(self):
        self.review_path.write_text("VERDICT: REPAIR\n")
        self.assert_refused("candidate review did not pass")

    def test_refuses_a_review_that_could_write(self):
        writable = self.reviewer | dict(id="writable-reviewer", sandbox="workspace-write")
        self.launch(writable, phase="start")
        self.launch(writable, phase="end", outcome="exited", exit_code=0, seconds=1, report=str(self.review_path))
        self.assert_refused("no completed read-only review for this candidate")

    def test_refuses_a_passed_review_of_an_earlier_commit(self):
        self.order_review(self.base)
        self.assert_refused("reviewer brief does not pin the verified candidate")

    def test_refuses_a_verify_receipt_that_does_not_prove_the_head(self):
        for field, value in (("state", "failed"), ("state", "interrupted"), ("kind", "gate"),
                             ("exit_code", 1), ("exit_code", False), ("revision", self.fix),
                             ("common", str(self.root / "foreign" / ".git")), ("args", ["one-walk"])):
            with self.subTest(field=field, value=value):
                self.write(self.verify_path, self.verify | {field: value})
                self.assert_refused(f"does not prove the verified head: {field} is ")

    def test_refuses_a_verify_that_still_runs(self):
        self.write(self.verify_path, self.verify | dict(state="running"))
        self.assert_refused(f"queue job {self.verify_id} pending")

    def test_refuses_a_verify_by_a_custom_driver(self):
        self.write(self.verify_path, self.verify | dict(driver=str(self.root / "custom.py")))
        self.assert_refused("does not prove the verified head: driver is ")

    def test_refuses_a_verify_receipt_outside_its_own_directory(self):
        elsewhere = self.root / "elsewhere" / self.verify_id
        for fields in (dict(job=str(elsewhere)), dict(log=str(elsewhere / "run.log"))):
            with self.subTest(fields=fields):
                self.write(self.verify_path, self.verify | fields)
                self.assert_refused(f"does not prove the verified head: {next(iter(fields))} is ")

    def test_refuses_a_verify_receipt_without_its_run_log(self):
        self.verify_log.unlink()
        self.assert_refused("does not prove the verified head: run.log is missing")

    def test_refuses_a_pruned_verify_receipt(self):
        self.verify_path.unlink()
        self.assert_refused(f"missing or ambiguous verify receipt {self.verify_id}")

    def test_refuses_a_verified_head_with_equal_content_but_no_ancestry(self):
        copy = self.root / "copy"
        self.git(self.repo, "worktree", "add", "-b", "copy", str(copy), self.base)
        self.commit(copy, "unrelated", "another parent")
        self.git(copy, "cherry-pick", self.fix)
        head = self.git(copy, "rev-parse", "HEAD")
        self.merge(self.repo, head)
        self.merge(self.integration, "main")
        self.assertEqual(self.git(copy, "show", "HEAD:proof"), self.git(self.source, "show", "HEAD:proof"))
        self.write(self.verify_path, self.verify_receipt(head, copy))
        self.assert_refused("candidate commit is not an ancestor of the verified head", head=head)

    def test_refuses_a_verified_head_outside_local_main(self):
        self.git(self.repo, "reset", "--hard", self.base)
        self.assert_refused("verified head is not an ancestor of local main")

    def test_refuses_a_verified_head_the_lane_has_not_taken_in(self):
        self.git(self.integration, "reset", "--hard", self.owner_revision)
        self.assert_refused("verified head is not an ancestor of the integration branch")

    def test_refuses_a_moved_or_dirty_candidate_checkout(self):
        (self.source / "dirty").write_text("dirty")
        self.assert_refused("clean")
        (self.source / "dirty").unlink()
        self.commit(self.source, "more", "unreviewed")
        self.assert_refused("held stage checkout moved")

    def test_refuses_an_unquiet_integration_checkout(self):
        (self.integration / "dirty").write_text("dirty")
        self.assert_refused("inspect and clean the integration checkout")

    def test_refuses_an_active_launch(self):
        self.launch(dict(id="new-worker", role="worker", cwd=str(self.source)), phase="start")
        self.assert_refused("active journal launch or pending writer")

    def test_refuses_a_pending_queue_job(self):
        queued = "d" * 32
        self.write(self.lane / queued / "job.json",
                   dict(id=queued, state="queued", resource_group="another", checkout=str(self.source)))
        self.assert_refused(f"queue job {queued} pending")

    def test_refuses_active_peer_work_on_the_checkout(self):
        worker = flow.new_job() | dict(phase="working", attempt=1, spec=dict(cwd=str(self.source)))
        self.write(self.state_path.parent.with_name("peer") / "state.json",
                   dict(group="peer", jobs={"intruder": worker}, leases={}))
        self.assert_refused("checkout held by active peer work")

    def test_refuses_pending_recovery_authorizations(self):
        self.edit_manifest(rereview_candidates={self.candidate_name: 1})
        self.assert_refused("job has a pending recovery authorization")

    def test_refuses_an_integration_repair(self):
        self.edit_job(self.candidate_name, repair_for=self.owner)
        self.assert_refused("integration repairs end through included_repairs")

    def test_refuses_the_owner_of_an_integration_repair(self):
        self.edit_job(self.dependent, repair_for=self.candidate_name)
        self.assert_refused(f"{self.dependent} is an integration repair for {self.candidate_name}")

    # What the readers of verified records do with the ended job

    def test_flow_counts_the_job_as_done_and_meets_dependencies_in_the_lane(self):
        self.release()
        state = self.tick()
        self.assertEqual(flow.current_blockers(state, self.manifest), {})
        waiting = state["scheduler"]["waiting_jobs"]
        self.assertNotIn(self.candidate_name, waiting)
        self.assertTrue(waiting[self.dependent]["dependencies_met"])
        self.assertNotIn(self.candidate_name, state["leases"])

    def test_ended_job_can_leave_the_manifest(self):
        self.release()
        manifest = flow.read_json(self.manifest_path)
        self.edit_manifest(jobs=manifest["jobs"][:1])
        state = self.tick()
        self.assertEqual(state["scheduler"]["lane_wait"], "no eligible work remains in the current manifest")
        self.assertEqual(state["jobs"][self.candidate_name]["phase"], "verified")

    def test_other_lanes_can_only_pin_the_verified_head(self):
        self.released_state()
        lane = self.state_path.parent.with_name("game-agent1")
        self.state_path.parent.rename(lane)
        self.write(lane / "state.json", flow.read_json(lane / "state.json") | dict(group="game-agent1"))
        status = {}
        for pin in (self.head, self.fix):
            job = dict(name="peer-job", requires_verified={f"agent1/{self.candidate_name}": pin})
            edges = flow.upstream_snapshot(dict(group="game-agent2", jobs=[job]),
                                           dict(jobs={"peer-job": flow.new_job()}), lane.parent)
            status[pin] = edges["peer-job"][0]["status"]
        self.assertEqual(status, {self.head: "verified", self.fix: "revision mismatch"})

    def test_delivery_readers_do_not_take_the_job_for_a_fully_checked_merge(self):
        state = self.released_state()
        with self.assertRaisesRegex(ValueError, "no full verified integration merge pin"):
            df_flow_reconcile.verified_pins(state, self.candidate_name, state["jobs"][self.candidate_name])
        batch = dict(group="fixture", job=self.candidate_name, revision=self.head)
        with patch.dict(os.environ, self.env, clear=True), self.assertRaisesRegex(KeyError, "integration_checks"):
            merge_queue.check_batch(self.repo, self.head, batch)

    def test_retirement_matches_the_reviewed_commit_and_no_longer_sees_a_claim(self):
        self.release()
        self.git(self.source, "branch", "-m", f"task/{self.candidate_name}")
        inventory = df_retire.worktrees(self.repo)
        entry = next(tree for tree in inventory if tree.path == self.source)
        evidence = df_retire.Evidence(self.registry)
        self.assertTrue(evidence.protect_flows(entry, self.candidate_name, inventory))
        self.write(self.state_path, self.state)
        claim = f"active or unresolved flow reference: fixture/{self.candidate_name}"
        with self.assertRaisesRegex(df_retire.Skip, claim):
            evidence.protect_flows(entry, self.candidate_name, inventory)
