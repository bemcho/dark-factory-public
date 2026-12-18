"""Focused tests for df-flow's worker and review state transitions."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import df_actions


class FlowActionsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        self.git(self.repo, "config", "user.name", "Flow test")
        self.git(self.repo, "config", "user.email", "flow-test@example.invalid")
        (self.repo / "tracked.txt").write_text("base\n")
        self.git(self.repo, "add", "tracked.txt")
        self.git(self.repo, "commit", "-qm", "base")
        self.integration = self.root / "integration"
        self.git(self.repo, "worktree", "add", "-b", "integration", str(self.integration), "HEAD")
        self.docs = self.root / "docs"
        self.docs.mkdir()
        self.wt = self.root / "worktrees"
        self.wt.mkdir()
        self.old_env = {key: os.environ.get(key) for key in ("DF_DOCS", "DF_WT")}
        os.environ.update(DF_DOCS=str(self.docs), DF_WT=str(self.wt))
        self.manifest = {"group": "flow-tests", "integration": str(self.integration)}
        self.job = {"name": "job-one", "cwd": str(self.repo), "brief": str(self.root / "brief.md"),
                    "destination": str(self.integration), "target": "integration", "outcome": "test outcome",
                    "approved": True}
        Path(self.job["brief"]).write_text("Implement a test change.\n")

    def tearDown(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    @staticmethod
    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

    @staticmethod
    def head(cwd):
        return subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_folder(self, name="job-one", today=None):
        today = today or df_actions.date_today()
        folder = self.docs / f"{today}-{name}-factory"
        journal = folder / "run" / "events.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("[]")
        return folder

    @staticmethod
    def event(name, launch, *, message=""):
        return {"task_id": name, "attempt_id": f"{name}-attempt-1", "message": message,
                "launch": launch}

    def add_launches(self, folder, name, starts_ends):
        events = []
        for ident, role, start, end in starts_ends:
            if start:
                events.append(self.event(name, {"id": ident, "role": role, "phase": "start", "log": start}))
            if end:
                events.append(self.event(name, {"id": ident, "role": role, "phase": "end", **end}))
        (folder / "run" / "events.json").write_text(json.dumps(events))

    def candidate(self, folder, phase="review"):
        revision = self.head(self.repo)
        ident = "a" * 32
        directory = self.root / ident
        state = dict(phase=phase, attempt=1, revision=revision, job_id=ident, queue_cwd=str(self.repo))
        receipt = dict(id=ident, kind="check", state="passed", revision=revision, exit_code=0,
                       checkout=str(self.repo), job=str(directory), log=str(directory / "run.log"),
                       task_link={"run_dir": str(folder / "run"), "task_id": "job-one",
                                  "attempt_id": "job-one-attempt-1"},
                       driver="commands", phases={"check": {"needs": "build", "run": ["lint --all-targets"]},
                                                  "build": {"run": ["compile"]}})
        return state, receipt

    def test_scoped_plan_alternative_pins_branch_brief_and_candidate(self):
        task = self.wt / "linked"
        self.git(self.repo, "worktree", "add", "-b", "task/fix", str(task))
        brief = Path(self.job["brief"])
        policy = dict(plan="Example plan", strategy="Use existing helper",
                      brief_sha256=hashlib.sha256(brief.read_bytes()).hexdigest())
        job = self.job | dict(cwd=str(task), write_scope=["tracked.txt"], plan_recovery=policy)
        manifest = self.manifest | dict(openai_capacity_fallback=True)
        with patch.object(df_actions, "launch_process") as launch:
            entry = df_actions.advance(manifest, job, dict(phase="ready", attempt=0))
            entry.update(attempt=3, run_name="job-one-retry-3")
            df_actions.df_plan.reserve(entry, "review", feedback="fix it")
            result = df_actions.advance(manifest, job, entry)
            self.assertEqual(result["run_name"], "job-one-retry-4")
            command = launch.call_args.args[0]
            self.assertIn("--expected-branch=task/fix", command)
            self.assertIn("--expected-head=" + self.head(task), command)
            self.assertNotIn("--openai-capacity-fallback", command)
            repair = next(Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--brief="))
            self.assertIn(policy["strategy"], repair.read_text())
            self.assertEqual(df_actions.advance(manifest, job, entry | result | dict(phase="repair"))["phase"],
                             "blocked")
            brief.write_text("changed")
            with self.assertRaisesRegex(ValueError, "brief changed"):
                df_actions.advance(manifest, job, entry)
            self.assertEqual(launch.call_count, 2)
        brief.write_text("Implement a test change.\n")
        (task / "other").write_text("outside")
        self.git(task, "add", "other")
        self.git(task, "commit", "-m", "out of scope")
        with self.assertRaisesRegex(ValueError, "outside approved"):
            df_actions.df_plan.checkout(manifest, job, entry, self.head(task))

    def test_ready_starts_detached_codex_worker_with_sol_high(self):
        with patch.object(df_actions, "launch_process") as popen:
            update = df_actions.advance(self.manifest, self.job, {"phase": "ready", "attempt": 0})
        command = popen.call_args.args[0]
        self.assertEqual(command[:2], [df_actions.PYTHON, str(df_actions.HERE / "df-task")])
        self.assertIn("--detach", command)
        self.assertIn("--runtime=codex", command)
        self.assertIn("--model=gpt-6.2-sol", command)
        self.assertIn("--effort=high", command)
        self.assertEqual(update["phase"], "working")
        self.assertEqual(update["attempt"], 1)
        self.assertIs(type(update["updated"]), int)

    def test_existing_run_is_adopted_without_double_start(self):
        self.run_folder()
        with patch.object(df_actions, "launch_process") as popen:
            update = df_actions.advance(self.manifest, self.job, {"phase": "ready", "attempt": 0})
        popen.assert_not_called()
        self.assertEqual(update["phase"], "working")

    def test_pre_reservation_rejection_from_real_df_task_is_visible_on_next_poll(self):
        Path(self.job["brief"]).write_text("")
        manifest = self.manifest | {"_handoff_state_dir": self.root}
        with patch.object(df_actions, "launch_process", new=subprocess.run):
            state = df_actions.advance(manifest, self.job, {"phase": "ready", "attempt": 0})
        self.assertRegex(state["handoff_result_id"], r"^[0-9a-f]{32}$")
        result = df_actions.advance(manifest, self.job, state)
        self.assertEqual(result["phase"], "blocked")
        self.assertIn("worker handoff rejected before reservation: --brief is empty", result["reason"])
        self.assertFalse(any(self.docs.iterdir()))

        self.assertEqual(df_actions.advance(manifest, self.job, state | {"handoff_result_id": "0" * 32}), {})
        (self.docs / f"{df_actions.date_today()}-job-one-factory").mkdir()
        self.assertEqual(df_actions.advance(manifest, self.job, state), {})

    def test_incomplete_run_reservation_is_not_started_again(self):
        (self.docs / f"{df_actions.date_today()}-job-one-factory").mkdir()
        with patch.object(df_actions, "launch_process") as popen:
            with self.assertRaisesRegex(RuntimeError, "incomplete run reservation"):
                df_actions.advance(self.manifest, self.job, {"phase": "ready", "attempt": 0})
        popen.assert_not_called()

    def test_initial_checkout_contention_gets_one_same_attempt_handoff_retry(self):
        manifest = self.manifest | {"_handoff_state_dir": self.root}
        checkout = self.wt / "job-one"
        self.git(self.repo, "worktree", "add", "-b", "task/job-one", str(checkout), "HEAD")
        job = self.job | {"cwd": str(checkout)}
        fd = os.open(self.repo / ".git" / "worktrees" / checkout.name, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with patch.object(df_actions, "launch_process", new=subprocess.run):
            initial = df_actions.advance(manifest, job, {"phase": "ready", "attempt": 0})
            waiting = initial | df_actions.advance(manifest, job, initial)
            self.assertEqual(waiting["phase"], "ready", waiting["reason"])
            self.assertGreater(waiting["checkout_retry_at"], df_actions._now())
            self.assertEqual(waiting["attempt"], 1)
            retrying = waiting | df_actions.advance(manifest, job, waiting)
            self.assertEqual(retrying["phase"], "working")
            self.assertEqual(retrying["attempt"], 1)
            self.assertNotEqual(initial["handoff_result_id"], retrying["handoff_result_id"])
            self.assertEqual(retrying["run_name"], initial["run_name"])
            self.assertEqual(retrying["revision"], initial["revision"])
            blocked = retrying | df_actions.advance(manifest, job, retrying)
            self.assertEqual(blocked["phase"], "blocked")
            self.assertIn("source checkout busy", blocked["reason"])
            self.assertEqual(df_actions.advance(manifest, job, blocked), {})
        self.assertFalse(any(self.docs.iterdir()))

    def test_unapproved_job_is_never_dispatched(self):
        self.job["approved"] = False
        with patch.object(df_actions, "launch_process") as popen:
            with self.assertRaisesRegex(ValueError, "not explicitly approved"):
                df_actions.advance(self.manifest, self.job, {"phase": "ready", "attempt": 0})
        popen.assert_not_called()

    def test_sol_capacity_failure_from_real_launch_log_schedules_luna_high_retry(self):
        folder = self.run_folder()
        output = self.root / "reports" / "events.jsonl"
        output.parent.mkdir()
        output.write_text(json.dumps({"type": "error", "error": {"message": "HTTP 429: model overloaded"}}) + "\n")
        self.add_launches(folder, "job-one", [("sol", "worker", str(output),
            {"role": "worker", "model": "gpt-6.2-sol", "phase": "end", "outcome": "did-not-start",
             "exit_code": 2, "returncode": 429})])
        update = df_actions.advance(self.manifest, self.job,
                                    {"phase": "working", "attempt": 1, "revision": self.head(self.repo)})
        self.assertEqual((update["phase"], update["reason"], update["attempt"]),
                         ("ready", "capacity-failover", 2))
        (folder / "run" / "events.json").unlink()
        with patch.object(df_actions, "launch_process") as popen:
            df_actions.advance(self.manifest, self.job, update)
        self.assertIn("--model=gpt-6-luna", popen.call_args.args[0])
        self.assertIn("--effort=high", popen.call_args.args[0])

    def test_review_launch_is_read_only_and_pins_clean_revision(self):
        folder = self.run_folder()
        state, receipt = self.candidate(folder)
        handoff = self.root / "worker-result.md"
        handoff.write_text("Check pending. Proof: /absolute/worker-proof.txt")
        self.add_launches(folder, "job-one", [("worker", "worker", "worker.log",
                           {"outcome": "exited", "exit_code": 0, "report": str(handoff)})])
        with (patch.object(df_actions, "launch_process") as popen,
              patch.object(df_actions.df_stage, "_queue", return_value=receipt) as queue):
            update = df_actions.advance(self.manifest, self.job, state)
        command = popen.call_args.args[0]
        self.assertIn("--role=reviewer", command)
        self.assertIn("--sandbox=read-only", command)
        self.assertIn("--model=gpt-6-luna", command)
        self.assertIn("--effort=high", command)
        self.assertNotIn(f"--add-dir={self.integration}", command)
        brief = next(Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--brief="))
        content = brief.read_text()
        self.assertEqual(content.splitlines()[-2:], ["VERDICT: PASS", "VERDICT: REPAIR"])
        evidence = json.loads(content.split("```json\n", 1)[1].split("\n```", 1)[0])
        queue.assert_called_once_with(self.manifest, self.repo, "status", state["job_id"])
        for key in ("id", "revision", "checkout", "kind", "state", "exit_code", "task_link", "log"):
            self.assertEqual(evidence[key], receipt[key])
        self.assertEqual(evidence["receipt"], str(Path(receipt["job"]) / "job.json"))
        self.assertTrue(evidence["queue_command"].endswith(f"-C {self.repo} --task job-one check"))
        self.assertTrue(evidence["receipt_command"].endswith(f"status {state['job_id']}"))
        self.assertEqual(evidence["commands_in_execution_order"], [
            {"phase": "build", "run": ["compile"]}, {"phase": "check", "run": ["lint --all-targets"]},
        ])
        for line in (str(handoff), "still describes the same check as pending", "Test-target compilation",
                     "After review PASS", "Run branch tests only if explicitly allowed"):
            self.assertIn(line, content)
        self.assertEqual(update["phase"], "reviewing")
        self.assertTrue(folder.is_dir())

    def test_review_requires_exact_structured_verdict_and_pass_advances_stage(self):
        folder = self.run_folder()
        revision = self.head(self.repo)
        state, receipt = self.candidate(folder, "reviewing")
        out = self.root / "review" / "result.md"
        out.parent.mkdir()
        out.write_text("VERDICT: PASS\n")
        starts_ends = [("review", "reviewer", str(out.parent / "events.jsonl"),
                        {"role": "reviewer", "phase": "end", "outcome": "exited", "returncode": 0,
                         "report": str(out)})]
        self.add_launches(folder, "job-one", starts_ends)
        with patch.object(df_actions.df_stage, "_queue", return_value=receipt):
            update = df_actions.advance(self.manifest, self.job, state)
        self.assertEqual(update["phase"], "stage")
        self.assertEqual(update["reason"], "review PASS")
        with patch.object(df_actions.df_stage, "_queue", return_value=receipt | {"state": "interrupted"}):
            with self.assertRaisesRegex(RuntimeError, "does not prove a successful check"):
                df_actions.advance(self.manifest, self.job, state)
        out.write_text("Evidence. **VERDICT: REPAIR**\n")
        update = df_actions.advance(self.manifest, self.job,
                                    {"phase": "reviewing", "attempt": 1, "revision": revision})
        self.assertEqual(update["phase"], "repair")
        out.write_text("Evidence. **VERDICT: PASS**\n")
        with self.assertRaisesRegex(ValueError, "structured PASS or REPAIR"):
            df_actions.advance(self.manifest, self.job,
                               {"phase": "reviewing", "attempt": 1, "revision": revision})

    def test_bad_check_evidence_cannot_launch_review(self):
        state, receipt = self.candidate(self.run_folder())
        cases = [
            {}, {"id": "b" * 32}, {"revision": "b" * 40}, {"checkout": str(self.integration)},
            {"kind": "test"}, {"state": "running"}, {"state": "failed"}, {"exit_code": 1}, {"exit_code": False},
            {"task_link": {}}, {"task_link": receipt["task_link"] | {"attempt_id": "job-one-attempt-2"}},
            {"log": "/elsewhere/run.log"}, {"job": "relative"}, {"driver": "unknown"}, {"phases": {}},
            {"phases": {"check": {"needs": "check", "run": ["lint"]}}},
        ]
        with patch.object(df_actions, "launch_process") as popen:
            for changes in cases:
                with (self.subTest(changes=changes),
                      patch.object(df_actions.df_stage, "_queue", return_value=receipt | changes if changes else {})):
                    with self.assertRaisesRegex(RuntimeError, "candidate check"):
                        df_actions.advance(self.manifest, self.job, state)
            for changes in ({"job_id": ""}, {"queue_cwd": str(self.integration)}, {"revision": None}):
                with self.subTest(changes=changes):
                    with self.assertRaisesRegex(RuntimeError, "pinned"):
                        df_actions.advance(self.manifest, self.job, state | changes)
        popen.assert_not_called()

    def test_feedback_review_requires_one_original_launch_and_supports_log_result(self):
        run = self.run_folder()
        feedback = str(run / "result.md")
        log = str(run / "events.jsonl")
        review = ("first", "reviewer", log, {"log": log})
        fresh = ("fresh", "reviewer", log, {"report": feedback, "label": "flow-evidence-review-2"})
        self.add_launches(run, "job-one", [review, fresh])
        _, record = df_actions._feedback_review(run, "job-one", feedback)
        self.assertEqual(record["id"], "first")
        for launches in ([fresh], [review, ("second", "reviewer", log, {"report": feedback})]):
            self.add_launches(run, "job-one", launches)
            with self.assertRaisesRegex(RuntimeError, "one prior review"):
                df_actions._feedback_review(run, "job-one", feedback)

    def test_rereview_rejects_unsuccessful_or_writable_review_before_promotion(self):
        run = self.run_folder()
        state, _ = self.candidate(run, "reviewing")
        state["rereviewed_attempt"] = 1
        report = self.root / "rereview.md"
        report.write_text("VERDICT: PASS\n")
        fresh = {"id": "review", "role": "reviewer", "label": "flow-evidence-review-1", "sandbox": "read-only"}
        cases = [
            ({}, {"exit_code": 1}),
            ({"sandbox": "workspace-write"}, {}),
            ({}, {"sandbox": "workspace-write"}),
            ({"label": ""}, {}),
        ]
        with patch.object(df_actions.df_stage, "_queue") as queue:
            for start_changes, end_changes in cases:
                with self.subTest(start=start_changes, end=end_changes):
                    start = fresh | {"phase": "start"} | start_changes
                    end = fresh | {"phase": "end", "outcome": "exited", "exit_code": 0, "report": str(report)}
                    (run / "run" / "events.json").write_text(json.dumps([
                        self.event("job-one", start), self.event("job-one", end | end_changes),
                    ]))
                    update = df_actions.advance(self.manifest, self.job, state)
                    self.assertEqual((update["phase"], update["reason"]), ("blocked", "read-only review launch failed"))
        queue.assert_not_called()

    def test_actual_scheduler_state_shape_preserves_run_name_and_revision(self):
        record = {"phase": "ready", "attempt": 0, "updated": 1, "revision": "", "run_name": "named-run"}
        scheduler_state = {"group": "flow-tests", "jobs": {"job-one": record}, "leases": {}}
        with patch.object(df_actions, "launch_process") as popen:
            update = df_actions.advance(self.manifest, self.job, scheduler_state)
        command = popen.call_args.args[0]
        self.assertEqual(command[2], "named-run")
        self.assertEqual(update["run_name"], "named-run")
        self.assertEqual(update["revision"], self.head(self.repo))

    def test_draft_requires_exact_files_and_original_revision(self):
        job = dict(self.job, cwd=str(self.integration), paths=["draft.txt"])
        state = dict(revision=self.head(self.integration))
        (self.integration / "draft.txt").write_text("draft")
        self.assertEqual(df_actions.draft_revision(job, state), state["revision"])
        with self.assertRaises(RuntimeError):
            df_actions.draft_revision(job, dict(revision="0" * 40))
        (self.integration / "outside").write_text("unrelated")
        with self.assertRaises(RuntimeError):
            df_actions.draft_revision(job, state)

    def test_worker_success_advances_to_check_with_full_scheduler_state(self):
        folder = self.run_folder()
        events = [
            {"type": "progress", "task_id": "job-one", "attempt_id": "job-one-attempt-1",
             "timestamp": "2026-12-12T10:00:00+00:00", "launch": {"id": "worker-1", "role": "worker",
              "phase": "start", "log": str(self.root / "worker" / "events.jsonl"), "model": "gpt-6.2-sol"}},
            {"type": "progress", "task_id": "job-one", "attempt_id": "job-one-attempt-1",
             "timestamp": "2026-12-12T10:01:00+00:00", "launch": {"id": "worker-1", "role": "worker",
              "phase": "end", "outcome": "exited", "exit_code": 0, "returncode": 0}},
        ]
        (folder / "run" / "events.json").write_text(json.dumps(events))
        scheduler_state = {"jobs": {"job-one": {"phase": "working", "attempt": 1, "updated": 1,
                            "revision": self.head(self.repo), "run_name": "job-one"}}}
        update = df_actions.advance(self.manifest, self.job, scheduler_state)
        self.assertEqual(update["phase"], "blocked")
        with patch.object(df_actions, "_clean_revision", side_effect=RuntimeError("checkout missing")):
            exited = df_actions.advance(self.manifest, self.job, scheduler_state)
            self.assertEqual((exited["phase"], exited["reason"]), ("blocked", "checkout missing"))
        self.git(self.repo, "commit", "--allow-empty", "-qm", "worker")
        update = df_actions.advance(self.manifest, self.job, scheduler_state)
        self.assertEqual(update["phase"], "check")
        self.assertIs(type(update["updated"]), int)

    def test_repair_brief_includes_repair_verdict_and_check_evidence(self):
        folder = self.run_folder()
        report = self.root / "review" / "result.md"
        report.parent.mkdir()
        report.write_text("VERDICT: REPAIR\nFix the missing boundary check.\n")
        self.add_launches(folder, "job-one", [("review", "reviewer", str(report.parent / "events.jsonl"),
            {"role": "reviewer", "phase": "end", "outcome": "exited", "returncode": 0,
             "report": str(report)})])
        record = {"phase": "repair", "attempt": 1, "updated": 1, "revision": self.head(self.repo),
                  "run_name": "job-one", "check_evidence": {"gate": "failed: boundary"}}
        with patch.object(df_actions, "launch_process") as popen:
            update = df_actions.advance(self.manifest, self.job, {"jobs": {"job-one": record}})
        command = popen.call_args.args[0]
        brief = next(Path(arg.split("=", 1)[1]) for arg in command if arg.startswith("--brief="))
        content = brief.read_text()
        self.assertIn("missing boundary check", content)
        self.assertIn("failed: boundary", content)
        self.assertEqual(command[2], "job-one-retry-2")
        self.assertEqual(update["run_name"], "job-one-retry-2")

    def test_live_launch_survives_handoff_deadline(self):
        folder = self.run_folder()
        for phase, role in (("working", "worker"), ("reviewing", "reviewer")):
            self.add_launches(folder, "job-one", [("ident", role, "log", None)])
            record = {"phase": phase, "attempt": 1, "updated": 1, "revision": self.head(self.repo)}
            self.assertEqual(df_actions.advance(self.manifest, self.job, record), {})

    def test_reviewer_handoff_without_start_times_out(self):
        folder = self.run_folder()
        record = {"phase": "reviewing", "attempt": 1, "updated": 1, "revision": self.head(self.repo),
                  "run_name": "job-one"}
        self.add_launches(folder, "job-one", [])
        update = df_actions.advance(self.manifest, self.job, {"jobs": {"job-one": record}})
        self.assertEqual(update["phase"], "blocked")
        self.assertIn("timed out", update["reason"])

    def test_dirty_worktree_is_rejected_before_launch(self):
        (self.repo / "untracked.txt").write_text("dirty")
        with patch.object(df_actions, "launch_process") as popen:
            with self.assertRaisesRegex(RuntimeError, "not clean"):
                df_actions.advance(self.manifest, self.job, {"phase": "ready", "attempt": 0})
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
