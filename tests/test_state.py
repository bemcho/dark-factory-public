import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path
from unittest.mock import patch

from dark_factory.state import RunStore


class StateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = RunStore(self.root)
        self.delivery = {"adapter": "files", "source": "/draft",
                         "destination": "/final", "expected_base": None}

    def task(self, task_id="a", dependencies=()):
        return {"id": task_id, "depends_on": list(dependencies),
                "checks": ["total"], "workspace": f"/work/{task_id}",
                "artifacts": ["totals.json"], "delivery": self.delivery}

    def init(self, tasks=None):
        self.store.append({"type": "init", "project": {
            "id": "p", "name": "Pilot", "outcome": "Totals",
            "revision": "1", "inputs": {}, "scope": "local",
            "approval_policy": "explicit", "budget": {},
            "tasks": tasks if tasks is not None else [self.task()],
        }})

    def event(self, kind, **fields):
        return self.store.append({"type": kind, "task_id": "a",
                                  "attempt_id": "first", **fields})

    def claim(self):
        self.event("claim", worker="worker")

    def candidate(self):
        self.event("candidate", identity="hash", evidence=[{
            "check_id": "total", "candidate_identity": "hash", "method": "sum",
            "result": "pass", "reference": "/checks/sum.txt",
            "source": "worker", "timestamp": "2026-12-04T00:00:00Z"}])

    def review(self, **extra):
        self.event("review", **({"identity": "hash", "reviewer": "reviewer",
                    "decision": "accept", "checks": {"total": "pass"},
                    "delivery": self.delivery} | extra))

    def approve(self):
        self.event("approve", identity="hash", approver="operator",
                   delivery=self.delivery)

    def receipt(self):
        return {"status": "delivered", "identity": "hash",
                "destination": "/final", "promoted_identity": "hash"}

    def status(self, task="a"):
        return self.store.snapshot()["tasks"][task]["status"]

    def test_git_dependency_binds_verified_merge_before_claim_and_survives_replay(self):
        self.delivery = dict(adapter="git", branch="first", target_branch="integration",
                             expected_base="1" * 40, source="/draft", destination="/final")
        reference = {"delivered_by": "a"}
        second = self.task("b", ["a"]) | {"delivery": self.delivery | {
            "branch": "second", "source": "/other", "expected_base": reference}}
        for invalid in (second | {"depends_on": []},
                        second | {"delivery": second["delivery"] | {"target_branch": "other"}}):
            with self.assertRaisesRegex(ValueError, "dependency"):
                self.init([self.task(), invalid])
        self.init([self.task(), second])
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        self.assertEqual(self.status("b"), "pending")
        merge = "2" * 40
        self.store.finish_delivery("a", self.receipt() | {"promoted_identity": merge}, verify=lambda _: True)
        task = RunStore(self.root).task_packet("b")["task"]
        self.assertEqual(task["status"], "ready")
        self.assertEqual(task["spec"]["delivery"]["expected_base"], merge)
        self.assertEqual(self.store.snapshot()["project"]["tasks"][1]["delivery"]["expected_base"], reference)
        self.event("claim", task_id="b", attempt_id="second", worker="next")
        self.event("rebase", task_id="b", attempt_id="second", expected_base="3" * 40, reason="target advanced")
        self.assertEqual(self.store.task_packet("b")["task"]["spec"]["delivery"]["expected_base"], "3" * 40)

    def test_optional_performance_records_preserve_replayed_task_state(self):
        self.init()
        self.claim()
        self.event("progress", message="Legacy progress")
        before = self.store.snapshot()
        self.assertEqual(before["tasks"]["a"]["status"], "running")
        self.assertEqual(before["tasks"]["a"]["current_attempt"], "first")
        self.event("progress", message="New launch", launch={"id": "launch", "role": "worker", "phase": "start"})
        self.event("progress", message="Rejected", review_round={"verdict": "reject", "blocking": 2})
        after = RunStore(self.root).snapshot()
        self.assertEqual(before["tasks"], after["tasks"])
        self.assertEqual(before["events"], after["events"][:-2])
        with self.assertRaises(ValueError):
            self.event("progress", message="Malformed", review_round={"verdict": "reject", "blocking": -1})

    def test_launch_log_must_be_an_absolute_path(self):
        self.init()
        self.claim()
        launch = {"id": "launch", "role": "worker", "phase": "start"}
        with self.assertRaises(ValueError):
            self.event("progress", message="Relative log", launch=launch | {"log": "events.jsonl"})
        self.event("progress", message="Absolute log", launch=launch | {"log": "/run/events.jsonl"})

    def test_legacy_progress_with_extra_metadata_replays(self):
        self.init()
        self.claim()
        self.event("progress", message="Old note with extra metadata",
                   launch="external launch reference", review_round={"other": 3})
        self.assertEqual(self.status(), "running")
        self.assertEqual(self.store.snapshot()["events"][-1]["launch"], "external launch reference")
        self.event("progress", message="Old object metadata", launch={"id": "ref", "phase": "external"},
                   review_round="external reference")
        self.assertEqual(self.status(), "running")

    def test_worker_model_is_attempt_specific_and_legacy_backfill_preserves_journal(self):
        self.init()
        self.claim()
        self.candidate()
        self.review(decision="reject", checks={"total": "fail"})
        self.event("claim", attempt_id="second", worker="/root/worker", model="gpt-6.2-sol")
        before = self.store.snapshot()
        self.assertNotIn("model", before["tasks"]["a"]["attempts"][0])
        self.assertEqual(before["tasks"]["a"]["attempts"][1]["model"], "gpt-6.2-sol")
        self.event("annotate_worker_model", model="Claude Sonnet", actor="supervisor",
                   reason="Confirmed old attempt model")
        after = RunStore(self.root).snapshot()
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["tasks"]["a"]["attempts"][0],
                         before["tasks"]["a"]["attempts"][0] | {"model": "Claude Sonnet"})
        self.assertEqual(after["tasks"]["a"]["attempts"][1], before["tasks"]["a"]["attempts"][1])
        self.assertEqual(after["tasks"]["a"]["status"], "running")
        self.assertEqual(after["tasks"]["a"]["current_attempt"], "second")
        self.assertEqual(self.store.task_packet("a")["task"], after["tasks"]["a"])
        with self.assertRaises(ValueError):
            self.event("annotate_worker_model", model="Contradictory model",
                       actor="supervisor", reason="Incorrect model")

    def test_worker_model_backfill_on_delivered_attempt(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        self.store.finish_delivery("a", self.receipt(), verify=lambda record: True)
        before = self.store.snapshot()
        self.event("annotate_worker_model", model="Model X", actor="supervisor",
                   reason="Confirmed completed attempt model")
        after = self.store.snapshot()
        self.assertEqual(after["tasks"]["a"]["receipt"], before["tasks"]["a"]["receipt"])
        self.assertEqual(after["tasks"]["a"]["status"], "delivered")
        self.assertEqual(after["tasks"]["a"]["attempts"][0]["model"], "Model X")

    def test_named_contributors_preserve_assignment_receipt_and_distinct_metadata(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        self.store.finish_delivery("a", self.receipt(), verify=lambda record: True)
        before = self.store.snapshot()
        annotation = {"actor": "supervisor", "reason": "Verified runtime trace"}
        self.event("annotate_worker_model", contributor="/root", model="model-a",
                   reasoning_effort="high", **annotation)
        self.event("annotate_worker_model", contributor="/root/runner", model="model-b",
                   **annotation)
        self.event("annotate_worker_model", contributor="/root/runner", reasoning_effort="medium",
                   **annotation)
        after = RunStore(self.root).snapshot()
        self.assertEqual(after["events"][:-3], before["events"])
        expected = before["tasks"]["a"]["attempts"][0] | {"contributors": {
            "/root": {"model": "model-a", "reasoning_effort": "high"},
            "/root/runner": {"model": "model-b", "reasoning_effort": "medium"},
        }}
        self.assertEqual(after["tasks"]["a"]["attempts"][0], expected)
        self.assertEqual(after["tasks"]["a"]["receipt"], before["tasks"]["a"]["receipt"])
        self.assertEqual(after["tasks"]["a"]["status"], "delivered")
        with self.assertRaisesRegex(ValueError, "Conflicting contributor model"):
            self.event("annotate_worker_model", contributor="/root/runner", model="model-a",
                       **annotation)
        with self.assertRaisesRegex(ValueError, "Contributor"):
            self.event("annotate_worker_model", contributor=" ", model="model-b", **annotation)
        self.assertEqual(self.store.snapshot(), after)

    def test_effort_can_be_recorded_independently_for_each_attempt(self):
        self.init()
        self.event("claim", worker="Codex", reasoning_effort="xhigh")
        self.candidate()
        self.review(decision="reject", checks={"total": "fail"})
        self.event("claim", attempt_id="second", worker="Claude", model="claude-sonnet-5-5")
        self.event("annotate_worker_model", attempt_id="second", reasoning_effort="high",
                   actor="operator", reason="Worker session")
        first, second = self.store.snapshot()["tasks"]["a"]["attempts"]
        self.assertNotIn("model", first)
        self.assertEqual(first["reasoning_effort"], "xhigh")
        self.assertEqual(second["reasoning_effort"], "high")
        self.assertEqual(second["model"], "claude-sonnet-5-5")
        before = self.store.snapshot()
        for bad in (None, False, "", " xhigh", "x" * 65, "a\nb", "low"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.event("annotate_worker_model", model="some-model", reasoning_effort=bad,
                           actor="operator", reason="Check")
        self.assertEqual(before, self.store.snapshot())

    def test_worker_model_validation(self):
        self.init()
        invalid_models = (None, 42, "", " ", " trailing ", "multi\nline", "m" * 129)
        for model in invalid_models:
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.event("claim", worker="worker", model=model)
        self.claim()
        before = self.store.snapshot()
        annotation = {"model": "gpt-6.2-sol", "actor": "supervisor", "reason": "Known"}
        for invalid in ([{"model": model} for model in invalid_models] +
                        [{"attempt_id": "missing"}, {"actor": ""}, {"reason": ""}]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.event("annotate_worker_model", **(annotation | invalid))
        self.assertEqual(self.store.snapshot(), before)

    def test_agent_assignment_manifest_and_journal_survive_replay(self):
        self.init([self.task() | {"agent_id": 2}, self.task("b", ["a"])])
        initial = self.store.snapshot()
        self.assertEqual(initial["tasks"]["a"]["agent_id"], 2)
        self.assertIsNone(initial["tasks"]["b"]["agent_id"])
        self.claim()
        self.candidate()
        self.review(decision="reject", checks={"total": "fail"})
        self.event("claim", attempt_id="second", worker="different worker")
        self.assertEqual(self.store.snapshot()["tasks"]["a"]["agent_id"], 2)
        before = self.store.snapshot()
        self.event("assign_agent", agent_id=12, actor="supervisor", reason="Lane transfer")
        after = RunStore(self.root).snapshot()
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["project"], initial["project"])
        self.assertEqual(after["tasks"]["a"]["attempts"], before["tasks"]["a"]["attempts"])
        self.assertEqual(after["tasks"]["a"]["status"], "running")
        self.assertEqual(after["tasks"]["a"]["agent_id"], 12)
        self.assertEqual(self.store.task_packet("a")["task"]["agent_id"], 12)
        self.assertEqual(after["tasks"]["a"]["spec"]["agent_id"], 2)
        self.assertEqual(after["events"][-1]["type"], "assign_agent")

    def test_legacy_delivered_agent_assignment_preserves_receipt(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        self.store.finish_delivery("a", self.receipt(), verify=lambda record: True)
        before = self.store.snapshot()
        self.assertIsNone(before["tasks"]["a"]["agent_id"])
        self.store.append({"type": "assign_agent", "task_id": "a", "agent_id": 1,
                           "actor": "supervisor", "reason": "Known historical assignment"})
        after = self.store.snapshot()
        self.assertEqual(after["events"][:-1], before["events"])
        self.assertEqual(after["tasks"]["a"], before["tasks"]["a"] | {"agent_id": 1})

    def test_agent_numbers_are_explicit_positive_integers(self):
        for value in (0, -1, True, False, "2", 2.5, None):
            with self.subTest(agent_id=value), self.assertRaises(ValueError):
                self.init([self.task() | {"agent_id": value}])
        self.init()
        event = {"type": "assign_agent", "task_id": "a", "agent_id": 2,
                 "actor": "supervisor", "reason": "Known assignment"}
        before = self.store.snapshot()
        for invalid in ({"agent_id": 0}, {"agent_id": True}, {"agent_id": "2"},
                        {"agent_id": None}, {"reason": ""}, {"actor": ""}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.append(event | invalid)
        self.assertEqual(self.store.snapshot(), before)

    def test_intake_missing_dependency(self):
        with self.assertRaises(ValueError):
            self.init([self.task(dependencies=["missing"])])

    def test_intake_cycle(self):
        with self.assertRaises(ValueError):
            self.init([self.task(dependencies=["b"]), self.task("b", ["a"])])

    def test_dependency_waits_for_delivery(self):
        self.init([self.task(), self.task("b", ["a"])])
        self.assertEqual(self.status("b"), "pending")
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.assertEqual(self.status("b"), "pending")
        self.store.begin_delivery("a")
        self.store.finish_delivery("a", self.receipt(),
                                   verify=lambda record: True)
        self.assertEqual(self.status("b"), "ready")

    def test_second_claim_rejected(self):
        self.init()
        self.claim()
        with self.assertRaises(ValueError):
            self.event("claim", attempt_id="second", worker="other")

    def test_progress_replays_without_changing_task_state(self):
        self.init([self.task(), self.task("b", ["a"])])
        self.claim()
        before = self.store.snapshot()["tasks"]
        self.event("progress", message="Regression tests passed; rendering next")
        restarted = RunStore(self.root).snapshot()
        self.assertEqual(restarted["tasks"], before)
        self.assertEqual(restarted["events"][-1]["message"],
                         "Regression tests passed; rendering next")
        self.assertEqual(restarted["events"][-1]["attempt_id"], "first")
        self.assertEqual(restarted["events"][-1]["seq"], 3)

    def test_routed_rework_replays_until_resolved(self):
        self.init()
        self.claim()
        self.event("progress", rework="open", message="Integration gate failed its rescue check")
        def request():
            return RunStore(self.root).snapshot()["tasks"]["a"].get("rework_request")
        self.assertEqual(request()["reason"], "Integration gate failed its rescue check")
        self.assertEqual(request()["actor"], "worker")
        self.event("progress", message="Fix in progress")
        self.assertTrue(request())
        self.event("progress", rework="resolved", message="Rescue check passed")
        self.assertIsNone(request())
        self.event("progress", rework="open", message="Second failure")
        self.candidate()
        self.review()
        self.assertIsNone(request())

    def test_progress_requires_current_running_attempt(self):
        self.init()
        with self.assertRaises(ValueError):
            self.event("progress", message="No claim")
        self.claim()
        with self.assertRaises(ValueError):
            self.event("progress", message=" ")
        with self.assertRaises(ValueError):
            self.store.append({"type": "progress", "task_id": "a",
                               "attempt_id": "unknown", "message": "Wrong attempt"})
        self.candidate()
        with self.assertRaises(ValueError):
            self.event("progress", message="Candidate now in review")
        self.review(decision="reject")
        self.store.append({"type": "claim", "task_id": "a",
                           "attempt_id": "second", "worker": "worker"})
        with self.assertRaises(ValueError):
            self.event("progress", message="Stale first attempt")
        self.store.append({"type": "progress", "task_id": "a",
                           "attempt_id": "second", "message": "Current attempt"})
        self.assertEqual(self.status(), "running")

    def test_simultaneous_claims_only_admit_one_owner(self):
        self.init()

        def claim(attempt):
            try:
                RunStore(self.root).append({"type": "claim", "task_id": "a",
                                            "attempt_id": attempt, "worker": attempt})
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(claim, ("one", "two"))), 1)
        self.assertEqual(len(self.store.snapshot()["tasks"]["a"]["attempts"]), 1)

    def test_shared_workspace_cannot_have_two_unreconciled_writers(self):
        self.init([self.task(), self.task("b") | {"workspace": "/work/a"}])
        self.claim()
        self.event("interrupt", reason="worker disconnected")
        claim_b = {"type": "claim", "task_id": "b",
                   "attempt_id": "second", "worker": "other"}
        with self.assertRaises(ValueError):
            self.store.append(claim_b)
        self.event("resume", confirmed_stopped=True)
        self.store.append(claim_b)
        self.assertEqual(self.status("b"), "running")

    def test_workspace_overlap_and_symlink_alias_are_not_claimable(self):
        real = self.root / "work"
        real.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(real, target_is_directory=True)
        tasks = [self.task(key) | {"workspace": str(path)}
                 for key, path in (("a", real / "child"), ("parent", real),
                                   ("alias", alias / "child"), ("sibling", real / "other"))]
        self.init(tasks)
        self.claim()
        for key in ("parent", "alias"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.append({"type": "claim", "task_id": key,
                                   "attempt_id": key, "worker": key})
        self.store.append({"type": "claim", "task_id": "sibling",
                           "attempt_id": "sibling", "worker": "sibling"})
        self.assertEqual(self.status("sibling"), "running")

    def test_claim_paths_remain_stable_when_symlink_changes(self):
        original, target = self.root / "original", self.root / "target"
        original.mkdir()
        target.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(original, target_is_directory=True)
        self.init([self.task() | {"workspace": str(alias)},
                   self.task("b") | {"workspace": str(original)}])
        self.claim()
        alias.unlink()
        alias.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.store.snapshot()["tasks"]["a"]["attempts"][0]["workspace"],
                         str(original))
        with self.assertRaises(ValueError):
            self.store.append({"type": "claim", "task_id": "b",
                               "attempt_id": "second", "worker": "other"})

    def test_pending_task_can_be_cancelled_without_attempt(self):
        self.init([self.task(), self.task("b", ["a"])])
        self.store.append({"type": "cancel", "task_id": "b"})
        self.assertEqual(self.status("b"), "cancelled")

    def test_resume_pending_does_not_bypass_dependencies(self):
        self.init([self.task(), self.task("b", ["a"])])
        self.store.append({"type": "block", "task_id": "b", "reason": "no inputs"})
        self.store.append({"type": "resume", "task_id": "b", "confirmed_stopped": True})
        self.assertEqual(self.status("b"), "pending")

    def test_forged_or_mismatched_receipt_rejected(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        with self.assertRaises(ValueError):
            self.store.finish_delivery("a", self.receipt() | {"destination": "/elsewhere"},
                                       verify=lambda record: True)
        self.assertEqual(self.status(), "delivering")

    def test_interrupted_claim_requires_explicit_reconciliation(self):
        self.init()
        self.claim()
        self.event("interrupt", reason="lost worker")
        self.assertEqual(self.status(), "interrupted")
        with self.assertRaises(ValueError):
            self.event("resume")
        self.event("resume", confirmed_stopped=True)
        self.event("claim", attempt_id="second", worker="other")
        with self.assertRaises(ValueError):
            self.candidate()

    def test_review_worker_cannot_accept_own_candidate(self):
        self.init()
        self.claim()
        self.candidate()
        with self.assertRaises(ValueError):
            self.review(reviewer="worker")

    def test_review_cannot_use_other_identity(self):
        self.init()
        self.claim()
        self.candidate()
        with self.assertRaises(ValueError):
            self.review(identity="older")

    def test_review_requires_all_evidence(self):
        self.init()
        self.claim()
        self.event("candidate", identity="hash", evidence=[])
        with self.assertRaises(ValueError):
            self.review()

    def test_review_and_approval_bind_exact_delivery(self):
        self.init()
        self.claim()
        self.candidate()
        with self.assertRaises(ValueError):
            self.review(delivery=self.delivery | {"destination": "/elsewhere"})
        self.review()
        with self.assertRaises(ValueError):
            self.event("approve", identity="hash", approver="operator",
                       delivery=self.delivery | {"source": "/elsewhere"})

    def test_unverified_delivery_stays_blocked(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        first = self.store.begin_delivery("a")
        with self.assertRaises(ValueError):
            self.event("finish_delivery", receipt={"verified": True})
        with self.assertRaises(ValueError):
            self.store.finish_delivery("a", self.receipt(),
                                       verify=lambda record: False)
        self.assertEqual(self.status(), "delivering")
        self.store.block_delivery("a", "unknown receipt")
        self.assertEqual(self.status(), "blocked")
        self.assertEqual(RunStore(self.root).begin_delivery("a"), first)

    def test_budget_block_and_cancel_preserve_history(self):
        self.init()
        self.claim()
        self.event("block", reason="budget exhausted", confirmed_stopped=True)
        self.assertEqual(self.status(), "blocked")
        self.event("resume", confirmed_stopped=True)
        self.event("claim", attempt_id="second", worker="new")
        self.event("cancel", attempt_id="second", confirmed_stopped=True)
        self.assertEqual(self.status(), "cancelled")
        self.assertEqual(len(self.store.snapshot()["tasks"]["a"]["attempts"]), 2)

    OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40

    def git_task(self):
        self.delivery = {"adapter": "git", "source": "/work/a", "destination": "/repo",
                         "branch": "task", "target_branch": "main", "expected_base": self.OLD}
        self.init([self.task()])

    def rebase(self, base=None, **extra):
        return self.event("rebase", **({"expected_base": base or self.NEW,
                                        "reason": "main moved, unrelated"} | extra))

    def delivery_of(self, base):
        return self.delivery | {"expected_base": base}

    def pinned(self):
        return self.store.snapshot()["tasks"]["a"]["spec"]["delivery"]["expected_base"]

    def test_rebase_repins_a_running_claim_without_cancelling_it(self):
        self.git_task()
        self.claim()
        before = self.store.snapshot()
        self.rebase()
        after = RunStore(self.root).snapshot()
        task = after["tasks"]["a"]
        self.assertEqual((task["status"], task["writer_pending"], task["current_attempt"]),
                         ("running", True, "first"))
        self.assertEqual(self.pinned(), self.NEW)
        self.assertEqual(task["rebases"], [{"attempt_id": "first", "from": self.OLD, "to": self.NEW,
                                            "reason": "main moved, unrelated",
                                            "superseded_candidate": None}])
        # The journal keeps the manifest as approved; only a replay applies the new pin.
        self.assertEqual(after["project"]["tasks"][0]["delivery"]["expected_base"], self.OLD)
        self.assertEqual(after["events"][:-1], before["events"])

    def test_rebase_after_review_invalidates_the_candidate_review_and_approval(self):
        self.git_task()
        self.claim()
        self.candidate()
        self.review(delivery=self.delivery)
        self.approve()
        self.assertEqual(self.status(), "accepted")
        self.rebase()
        task = self.store.snapshot()["tasks"]["a"]
        self.assertEqual((task["status"], task["writer_pending"]), ("running", True))
        attempt = task["attempts"][-1]
        self.assertNotIn("candidate", attempt)
        self.assertNotIn("review", attempt)
        self.assertNotIn("approval", attempt)
        self.assertEqual(attempt["superseded"][0]["base"], self.OLD)
        self.assertEqual(attempt["superseded"][0]["candidate"]["identity"], "hash")
        self.assertEqual(task["rebases"][0]["superseded_candidate"], "hash")
        with self.assertRaisesRegex(ValueError, "not ready for review"):
            self.review(delivery=self.delivery_of(self.NEW))
        with self.assertRaisesRegex(ValueError, "Independent acceptance required"):
            self.approve()
        with self.assertRaisesRegex(ValueError, "must be accepted and approved"):
            self.store.begin_delivery("a")

    def test_rebased_task_needs_fresh_evidence_review_and_the_new_delivery(self):
        self.git_task()
        self.claim()
        self.candidate()
        self.rebase()
        self.event("candidate", identity="merged", evidence=[{
            "check_id": "total", "candidate_identity": "merged", "method": "gate on merged",
            "result": "pass", "reference": "/checks/gate.txt", "source": "worker",
            "timestamp": "2026-12-04T01:00:00Z"}])
        with self.assertRaisesRegex(ValueError, "Delivery mismatch"):
            self.review(identity="merged", delivery=self.delivery)
        self.review(identity="merged", delivery=self.delivery_of(self.NEW))
        self.event("approve", identity="merged", approver="operator",
                   delivery=self.delivery_of(self.NEW))
        record = self.store.begin_delivery("a")
        self.assertEqual((record["expected_base"], record["identity"]), (self.NEW, "merged"))

    def test_rebase_after_a_rejection_only_moves_the_pin(self):
        self.git_task()
        self.claim()
        self.candidate()
        self.review(decision="reject", checks={"total": "fail"}, delivery=self.delivery)
        self.rebase()
        self.assertEqual((self.status(), self.pinned()), ("revision-required", self.NEW))
        self.event("claim", attempt_id="second", worker="fresh")
        self.assertEqual(self.status(), "running")

    def test_rebase_can_repeat_and_keeps_every_step(self):
        self.git_task()
        self.claim()
        self.rebase()
        self.rebase(self.NEWER, reason="main moved again")
        task = self.store.snapshot()["tasks"]["a"]
        self.assertEqual([(r["from"], r["to"]) for r in task["rebases"]],
                         [(self.OLD, self.NEW), (self.NEW, self.NEWER)])
        self.assertEqual(self.pinned(), self.NEWER)

    def test_rebase_is_refused_when_it_would_not_be_a_plain_repin(self):
        self.git_task()
        self.claim()
        for fields, message in [
                ({"expected_base": self.OLD}, "already the pinned base"),
                ({"expected_base": "main"}, "full commit hash"),
                ({"expected_base": "B" * 40}, "full commit hash"),
                ({"expected_base": None}, "full commit hash"),
                ({"reason": " "}, "Missing reason"),
                ({"attempt_id": "other"}, "Obsolete or unknown attempt")]:
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, message):
                self.rebase(**fields)
        self.assertEqual(self.pinned(), self.OLD)

    def test_rebase_is_refused_for_files_and_for_settled_tasks(self):
        self.init()
        self.claim()
        with self.assertRaisesRegex(ValueError, "Git delivery"):
            self.rebase()
        self.git_task_in_new_store()
        self.claim()
        self.candidate()
        self.review(delivery=self.delivery)
        self.approve()
        self.store.begin_delivery("a")
        with self.assertRaisesRegex(ValueError, "Cannot rebase this state"):
            self.rebase()
        self.store.finish_delivery("a", self.receipt() | {"destination": "/repo"},
                                   verify=lambda record: True)
        with self.assertRaisesRegex(ValueError, "Cannot rebase this state"):
            self.rebase()

    def git_task_in_new_store(self):
        self.directory2 = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory2.cleanup)
        self.store = RunStore(Path(self.directory2.name))
        self.git_task()

    def test_partial_journal_write_does_not_commit_event(self):
        self.init()
        self.claim()
        self.candidate()
        self.review()
        self.approve()
        self.store.begin_delivery("a")
        with patch("dark_factory.state.os.replace", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.store.finish_delivery("a", self.receipt(),
                                           verify=lambda record: True)
        restarted = RunStore(self.root)
        self.assertEqual(restarted.snapshot()["tasks"]["a"]["status"], "delivering")
        restarted.finish_delivery("a", self.receipt(),
                                  verify=lambda record: True)
        self.assertEqual(restarted.snapshot()["tasks"]["a"]["status"], "delivered")


if __name__ == "__main__":
    unittest.main()
