"""Performance is a projection of journal events, not a second ledger."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dark_factory.performance import board_performance, costed_runs, derive, format_table


def event(kind, **fields):
    return {"type": kind, "task_id": "t", "attempt_id": "a", "timestamp": "2026-12-06T00:00:00+00:00", **fields}


def launch(ident, role="worker", **fields):
    return {"id": ident, "role": role, "runtime": "codex", "model": role,
            "reasoning_effort": "high", **fields}


def round_event(ident, verdict, **fields):
    return event("progress", review_round={"launch_id": ident, "verdict": verdict,
                                          "blocking": int(verdict == "reject"), **fields})


def journal(*events):
    return [event("init", project={"tasks": [{"id": "t", "kinds": ["rust", "ui"],
                                             "qa_checks": [{"id": "required", "required": True}]}]}),
            event("claim", model="worker", reasoning_effort="high"), *events]


def rows(events, by="entity"):
    return derive([events], by=by)["rows"]


class PerformanceTests(unittest.TestCase):
    def test_round_notes_are_idempotent_even_when_close_defaults_to_accept(self):
        events = journal(
            event("progress", launch=launch("w", phase="end", outcome="exited", exit_code=0, seconds=1)),
            event("progress", launch=launch("r", "reviewer", phase="start")),
            event("candidate", identity="old"),
            round_event("r", "reject", candidate_identity="old"),
            round_event("r", "reject", candidate_identity="old", blocking=99),
            event("progress", launch=launch("r2", "reviewer", phase="start")),
            event("candidate", identity="C"),
            round_event("r2", "accept-with-nits", candidate_identity="C"),
            event("review", decision="accept", identity="C",
                  review_round={"launch_id": "r2", "verdict": "accept"}),
            event("finish_delivery"))
        worker, reviewer = (
            next(r for r in rows(events) if r["role"] == role) for role in ("worker", "reviewer"))
        self.assertEqual(reviewer["review_rounds"], 2)
        self.assertEqual(reviewer["accepts"], 0)
        self.assertEqual(reviewer["accepts_with_nits"], 1)
        self.assertEqual(reviewer["blocking_findings"], 1)
        self.assertEqual(worker["fix_rounds"], {"total": 1, "deliveries": 1, "not_recorded": 0})

    def test_round_without_launch_is_idempotent(self):
        note = event("progress", review_round={"verdict": "reject", "candidate_identity": "C",
                                               "model": "R", "blocking": 2})
        reviewer = next(r for r in rows(journal(note, note)) if r["role"] == "reviewer")
        self.assertEqual(reviewer["review_rounds"], 1)
        self.assertEqual(reviewer["blocking_findings"], 2)

    def test_failed_or_abandoned_worker_gets_no_work_credit(self):
        for end in ([], [event("progress", launch=launch("w", phase="end", model="A",
                     outcome="did-not-start", exit_code=2, seconds=1))]):
            with self.subTest(end=end):
                events = journal(
                    event("progress", launch=launch("w", phase="start", model="A")),
                    *end, event("interrupt"),
                    event("claim", attempt_id="b", model="B"),
                    event("progress", attempt_id="b", launch=launch("w2", phase="start", model="B")),
                    event("progress", attempt_id="b", launch=launch("w2", phase="end", model="B",
                          outcome="exited", exit_code=0, seconds=1)),
                    event("candidate", attempt_id="b", identity="C"),
                    event("review", attempt_id="b", identity="C", decision="accept",
                          review_round={"verdict": "accept", "candidate_identity": "C"}),
                    event("finish_delivery", attempt_id="b"))
                a, b = sorted((r for r in rows(events) if r["role"] == "worker"), key=lambda r: r["entity"]["model"])
                self.assertEqual((a["launches"], a["failed_launches"], a["tasks"], a["deliveries"]), (1, 1, 0, 0))
                self.assertEqual(a["first_pass"], {"accepted": 0, "known": 0, "not_recorded": 0})
                self.assertEqual((b["tasks"], b["deliveries"], b["first_pass"]["accepted"]), (1, 1, 1))

    def test_plain_rejection_before_final_structured_review_is_unknown(self):
        events = journal(
            event("progress", launch=launch("w", phase="start")),
            event("progress", launch=launch("w", phase="end", outcome="exited", exit_code=0, seconds=1)),
            event("progress", message="Review rejected"),
            event("candidate", identity="C"),
            event("review", decision="accept", identity="C",
                  review_round={"verdict": "accept", "candidate_identity": "C"}),
            event("finish_delivery"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        self.assertEqual(worker["first_pass"], {"accepted": 0, "known": 0, "not_recorded": 1})
        self.assertEqual(worker["fix_rounds"], {"total": 0, "deliveries": 0, "not_recorded": 1})

    def test_unstructured_process_note_does_not_prove_review_coverage(self):
        events = journal(
            event("progress", launch=launch("w", phase="start"), process={"pid": 123}),
            event("progress", message="Review rejected", process={"pid": 123}),
            event("candidate", identity="C"),
            event("review", decision="accept", identity="C",
                  review_round={"verdict": "accept", "candidate_identity": "C"}),
            event("finish_delivery"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        self.assertEqual(worker["first_pass"]["not_recorded"], 1)

    def test_candidate_without_round_makes_history_unknown(self):
        events = journal(
            event("progress", launch=launch("w", phase="start")),
            event("candidate", identity="old"),
            event("candidate", identity="C"),
            event("review", decision="accept", identity="C",
                  review_round={"verdict": "accept", "candidate_identity": "C"}),
            event("finish_delivery"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        self.assertEqual(worker["first_pass"]["not_recorded"], 1)
        self.assertEqual(worker["fix_rounds"]["not_recorded"], 1)

    def test_verified_contributor_has_task_credit_but_no_launch(self):
        events = journal(event("annotate_worker_model", contributor="/root/B", model="B",
                               reasoning_effort="high"), event("candidate", identity="C"),
                         event("review", identity="C", decision="accept"), event("finish_delivery"))
        workers = {r["entity"]["model"]: r for r in rows(events) if r["role"] == "worker"}
        self.assertIn("B", workers)
        b = workers["B"]
        self.assertEqual((b["tasks"], b["deliveries"], b["launches"]), (1, 1, 0))
        self.assertEqual(b["not_recorded"]["launch_attempts"], 1)

    def test_legacy_extra_metadata_ignored(self):
        events = journal(event("progress", launch="external launch reference", review_round={"other": 3}))
        self.assertEqual(rows(events), rows(journal()))

    def test_structured_fix_round_and_failure(self):
        events = journal(
            event("progress", launch=launch("w", phase="start")),
            event("progress", launch=launch("w", phase="end", outcome="exited", exit_code=0, seconds=20)),
            event("progress", launch=launch("r", "reviewer", phase="start")),
            event("candidate", identity="old"),
            round_event("r", "reject", candidate_identity="old"),
            event("progress", launch=launch("w2", phase="start")),
            event("progress", launch=launch("w2", phase="end", outcome="did-not-start", exit_code=2, seconds=10)),
            event("progress", launch=launch("r2", "reviewer", phase="start")),
            event("candidate", identity="sha"),
            round_event("r2", "accept-with-nits", candidate_identity="sha"),
            event("finish_delivery"))
        worker, reviewer = sorted(rows(events), key=lambda r: r["role"], reverse=True)
        self.assertEqual(worker["launches"], 2)
        self.assertEqual(worker["failed_launches"], 1)
        self.assertEqual(worker["median_seconds"], 15)
        self.assertEqual(worker["tasks"], 1)
        self.assertEqual(worker["first_pass"], {"accepted": 0, "known": 1, "not_recorded": 0})
        self.assertEqual(worker["fix_rounds"], {"total": 1, "deliveries": 1, "not_recorded": 0})
        self.assertEqual(worker["deliveries"], 1)
        self.assertEqual(reviewer["review_rounds"], 2)
        self.assertEqual(reviewer["rejects"], 1)
        self.assertEqual(reviewer["accepts_with_nits"], 1)
        self.assertEqual(reviewer["blocking_findings"], 1)
        self.assertEqual(len(rows(events, "kind")), 4)

    def test_first_pass_and_false_accept_exact_candidate(self):
        events = journal(event("progress", launch=launch("w", phase="start")),
                         event("progress", launch=launch("r", "reviewer", phase="start")),
                         event("candidate", identity="sha"),
                         round_event("r", "accept", candidate_identity="sha"),
                         event("operator_verdict", identity="other", verdict="needs-rework"))
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(reviewer["false_accepts"], 0)
        events.append(event("qa_result", identity="sha", check_id="required", result="fail"))
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(reviewer["false_accepts"], 1)
        events.pop()
        events.append(event("operator_verdict", identity="sha", verdict="needs-rework"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(worker["first_pass"]["accepted"], 1)
        self.assertEqual(reviewer["false_accepts"], 1)

    def test_old_journal_does_not_invent_first_pass_or_launches(self):
        events = journal(event("candidate", identity="sha"),
                         event("review", decision="accept", identity="sha", reviewer="human"),
                         event("finish_delivery"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(worker["entity"], {"runtime": None, "model": "worker", "reasoning_effort": "high"})
        self.assertEqual(worker["launches"], 0)
        self.assertEqual(worker["not_recorded"]["launch_attempts"], 1)
        self.assertEqual(worker["first_pass"]["not_recorded"], 1)
        self.assertEqual(worker["fix_rounds"]["not_recorded"], 1)
        self.assertEqual(reviewer["accepts"], 1)
        self.assertEqual(reviewer["not_recorded"]["blocking_findings"], 1)

    def test_later_reject_and_duplicate_final_review(self):
        events = journal(event("progress", launch=launch("w", phase="start")),
                         event("progress", launch=launch("r", "reviewer", phase="start")),
                         round_event("r", "accept", candidate_identity="sha"),
                         event("review", decision="accept", identity="sha",
                               review_round={"launch_id": "r", "verdict": "accept", "blocking": 0}),
                         event("progress", launch=launch("r2", "reviewer", phase="start")),
                         round_event("r2", "reject", candidate_identity="sha"))
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(reviewer["review_rounds"], 2)
        self.assertEqual(reviewer["false_accepts"], 1)

    def test_unknown_unfinished_launch_and_review(self):
        events = journal(event("progress", launch=launch("w", phase="start")),
                         event("progress", launch=launch("r", "reviewer", phase="start")))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(worker["not_recorded"]["launch_outcomes"], 1)
        self.assertIsNone(worker["median_seconds"])
        self.assertEqual(reviewer["failed_launches"], 1)
        self.assertEqual(reviewer["tasks"], 0)
        self.assertEqual(worker["failed_launches"], 1)
        self.assertEqual(worker["tasks"], 0)
        self.assertEqual(worker["first_pass"]["not_recorded"], 0)

    def test_nonzero_exit_and_table_width(self):
        from dark_factory.performance import format_table
        events = journal(event("progress", launch=launch("w", phase="start")),
                         event("progress", launch=launch("w", phase="end", outcome="exited",
                                                         exit_code=4, seconds=1)))
        result = derive([events])
        worker = result["rows"][0]
        self.assertEqual(worker["failed_launches"], 1)
        self.assertEqual(worker["launch_outcomes"], 1)
        table = format_table(result | {"runs_read": 1, "unavailable": []})
        self.assertTrue(all(len(line) <= 120 for line in table.splitlines()))
        self.assertIn("1/1", table)

    def test_since_selects_whole_task_history(self):
        events = journal(event("candidate", identity="sha"),
                         event("review", decision="accept", timestamp="2026-12-07T00:00:00+00:00"))
        self.assertEqual(derive([events], since="2026-12-08")["rows"], [])
        self.assertEqual(len(derive([events], since="2026-12-07")["rows"]), 2)


class PerformanceCliTests(unittest.TestCase):
    def test_two_registered_runs_and_missing_journal(self):
        import json
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        from dark_factory.registry import RunRegistry
        from dark_factory.state import RunStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry = RunRegistry(root / "state" / "dark-factory")
            for name in ("one", "two", "missing"):
                run = root / name
                store = RunStore(run)
                store.append({"type": "init", "project": {
                    "id": name, "name": name, "outcome": "test", "revision": "1",
                    "inputs": {}, "scope": "fixture", "approval_policy": "explicit", "budget": {},
                    "tasks": [{"id": "t", "workspace": str(root / "work"), "artifacts": ["file"],
                               "checks": ["check"], "depends_on": [], "kinds": ["ui"],
                               "delivery": {"adapter": "files", "source": str(root / "work"),
                                            "destination": str(root / "dest"), "expected_base": None}}]}})
                store.append(event("claim", worker="worker", model="model"))
                registry.register(run)
            (root / "missing" / "events.json").unlink()
            env = dict(os.environ, XDG_STATE_HOME=str(root / "state"))
            args = [sys.executable, "-m", "dark_factory"]
            def cli(*options):
                return json.loads(subprocess.check_output(args + list(options), env=env, text=True))
            result = cli("performance", "--by", "kind", "--json")
            self.assertEqual(result["runs_read"], 2)
            self.assertEqual(len(result["unavailable"]), 1)
            self.assertEqual(result["rows"][0]["tasks"], 2)
            self.assertEqual(result["rows"][0]["kind"], "ui")
            self.assertIsNone(result["rows"][0]["rating"]["value"])
            self.assertEqual(result["rows"][0]["rating"]["reason"], "unidentified")
            from types import SimpleNamespace
            from unittest.mock import Mock
            from dark_factory.monitor import MonitorHandler
            handler = MonitorHandler.__new__(MonitorHandler)
            handler.server = SimpleNamespace(catalog=SimpleNamespace(registry=registry))
            handler.local_host = Mock(return_value=True)
            handler.select_run = Mock(return_value="/api/performance?by=kind")
            handler.run_prefix = ""
            handler.json_response = Mock()
            handler.do_GET()
            handler.json_response.assert_called_once_with(200, result)
            single = cli("--run-dir", str(root / "one"), "performance", "--json")
            self.assertEqual(single["rows"][0]["tasks"], 1)

    def test_api_dispatch_without_socket(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from dark_factory.monitor import MonitorHandler

        handler = MonitorHandler.__new__(MonitorHandler)
        handler.server = SimpleNamespace(catalog=SimpleNamespace(registry=object()))
        handler.local_host = Mock(return_value=True)
        handler.select_run = Mock(return_value="/api/performance?by=role&since=2026-12-06")
        handler.run_prefix = ""
        handler.json_response = Mock()
        with patch("dark_factory.performance.performance", return_value={"rows": []}) as read:
            handler.do_GET()
            read.assert_called_once_with(by="role", since="2026-12-06", run_dir=None,
                                         registry=handler.server.catalog.registry)
        handler.json_response.assert_called_once_with(200, {"rows": []})

class RatingTests(unittest.TestCase):
    def test_unidentified_reviewers_and_role_population_are_history_only(self):
        from dark_factory.performance import format_recommendations, format_table
        histories = [journal(event("review", reviewer=f"R{i}", decision="accept",
                                   identity=f"C{i}")) for i in range(5)]
        result = derive(histories, by="kind") | {"runs_read": 5, "unavailable": []}
        reviewer = next(r for r in result["rows"] if r["role"] == "reviewer" and r["kind"] == "ui")
        self.assertEqual(reviewer["review_rounds"], 5)
        self.assertEqual(reviewer["accepts_with_identity"], 5)
        self.assertIsNone(reviewer["rating"]["value"])
        self.assertIn("unidentified", format_table(result))
        advice = format_recommendations(result, "ui", "reviewer")
        self.assertIn("not enough data to rank entities", advice)
        self.assertIn("unidentified", advice)
        self.assertIn("5/5", advice)
        self.assertIn("5 review rounds", advice)
        self.assertIn("Unranked history:", advice)
        self.assertNotIn("100.0/100", advice)
        # Even a population of fully identified workers/reviewers is not one entity.
        known = [journal(event("progress", launch=launch("w", phase="start")),
                         event("candidate", identity="C"),
                         event("review", decision="accept", identity="C",
                               review_round={"verdict": "accept", "runtime": "codex",
                                             "model": "R", "reasoning_effort": "high"})) for _ in range(5)]
        for row in derive(known, by="role")["rows"]:
            self.assertEqual(row["tasks"], 5)
            self.assertIsNone(row["rating"]["value"])

    def test_partly_identified_reviewer_has_no_rating(self):
        from dark_factory.performance import format_recommendations
        for missing in ("runtime", "model", "reasoning_effort"):
            with self.subTest(missing=missing):
                identity = {"runtime": "codex", "model": "R", "reasoning_effort": "high"}
                del identity[missing]
                histories = [journal(event("review", reviewer=f"R{i}", identity=f"C{i}",
                                           decision="accept", review_round={"verdict": "accept", **identity}))
                             for i in range(5)]
                result = derive(histories, by="kind") | {"unavailable": []}
                reviewer = next(r for r in result["rows"] if r["role"] == "reviewer")
                self.assertEqual(reviewer["review_rounds"], 5)
                self.assertIsNone(reviewer["rating"]["value"])
                self.assertIn("unidentified", format_recommendations(result, "ui", "reviewer"))

    def test_worker_rating_only_uses_own_reviewed_candidate(self):
        def history(rejected):
            return journal(
                event("progress", launch=launch("w", phase="start", model="A")),
                event("progress", launch=launch("w", phase="end", model="A",
                                               outcome="exited", exit_code=0, seconds=1)),
                *([event("candidate", identity="old"),
                   round_event("r1", "reject", candidate_identity="old")] if rejected else []),
                event("interrupt"), event("claim", attempt_id="b", worker="B"),
                event("progress", attempt_id="b", launch=launch("w", phase="start", model="B")),
                event("candidate", attempt_id="b", identity="new"),
                event("review", attempt_id="b", identity="new", decision="accept",
                      review_round={"verdict": "accept", "candidate_identity": "new"}))
        for rejected in (False, True):
            with self.subTest(rejected=rejected):
                workers = {r["entity"]["model"]: r for r in derive([history(rejected) for _ in range(3)])["rows"]
                           if r["role"] == "worker"}
                a, b = workers["A"], workers["B"]
                self.assertEqual((a["tasks"], b["tasks"]), (3, 3))
                self.assertEqual((a["candidates"], b["candidates"]), (3 if rejected else 0, 3))
                self.assertEqual(a["first_pass"]["known"], 3)  # shared participation
                self.assertEqual(a["rating"]["samples"], 3 if rejected else 0)
                self.assertEqual(a["rating"]["value"], 0 if rejected else None)
                self.assertEqual(b["rating"]["samples"], 3)
                self.assertEqual(b["rating"]["value"], 100)

    def replacement_history(self, earlier_b=False, a_end=True, b_start=True,
                            b_outcome="did-not-start", a_start=True):
        """Exercise the actual journal validator, including interruption and acceptance."""
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from dark_factory.state import RunStore

        with TemporaryDirectory() as directory:
            store = RunStore(Path(directory))
            delivery = {"adapter": "files", "source": "/draft", "destination": "/final",
                        "expected_base": None}
            store.append({"type": "init", "project": {
                "id": "p", "name": "Pilot", "outcome": "Test", "revision": "1",
                "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
                "tasks": [{"id": "t", "depends_on": [], "checks": ["check"], "workspace": "/work/t",
                           "artifacts": ["file"], "delivery": delivery}]}})
            if earlier_b:
                store.append(event("claim", attempt_id="earlier", worker="B"))
                for phase in ("start", "end"):
                    end = {"outcome": "exited", "exit_code": 0, "seconds": 1} if phase == "end" else {}
                    store.append(event("progress", attempt_id="earlier", message=phase,
                                       launch=launch("b", phase=phase, model="B", **end)))
                store.append(event("interrupt", attempt_id="earlier", reason="interrupted"))
                store.append(event("resume", attempt_id="earlier", confirmed_stopped=True))
            store.append(event("claim", worker="A"))
            if a_start:
                store.append(event("progress", message="start A", launch=launch("a", phase="start", model="A")))
            if a_end:
                store.append(event("progress", message="end A", launch=launch("a", phase="end", model="A",
                                   outcome="exited", exit_code=0, seconds=1)))
            if b_start:
                store.append(event("progress", message="start B", launch=launch("b", phase="start", model="B")))
            store.append(event("progress", message="end B", launch=launch("b", phase="end", model="B",
                               outcome=b_outcome, exit_code=2 if b_outcome == "did-not-start" else 0, seconds=1)))
            store.append(event("candidate", identity="C", evidence=[{
                "check_id": "check", "candidate_identity": "C", "method": "test", "result": "pass",
                "reference": "test.log", "source": "A", "timestamp": "2026-12-06T00:00:00Z"}]))
            store.append(event("review", identity="C", reviewer="R", decision="accept",
                               checks={"check": "pass"}, delivery=delivery, review_round={"verdict": "accept"}))
            state = store.snapshot()
            self.assertEqual(state["tasks"]["t"]["status"], "awaiting-approval")
            return state["events"]

    def test_failed_replacement_never_receives_candidate_rating(self):
        for earlier_b in (False, True):
            with self.subTest(earlier_b=earlier_b):
                histories = [self.replacement_history(earlier_b=earlier_b) for _ in range(3)]
                workers = {r["entity"]["model"]: r for r in derive(histories)["rows"] if r["role"] == "worker"}
                a, b = workers["A"], workers["B"]
                self.assertEqual((a["tasks"], a["candidates"], a["failed_launches"]), (3, 3, 0))
                self.assertEqual((a["rating"]["value"], a["rating"]["samples"]), (100, 3))
                self.assertEqual((b["tasks"], b["candidates"], b["failed_launches"]),
                                 (3 if earlier_b else 0, 0, 3))
                self.assertEqual((b["rating"]["value"], b["rating"]["samples"]), (None, 0))

    def test_end_only_failed_replacement_preserves_baseline_participation(self):
        histories = [self.replacement_history(a_end=False, b_start=False) for _ in range(3)]
        workers = {r["entity"]["model"]: r for r in derive(histories)["rows"] if r["role"] == "worker"}
        a, b = workers["A"], workers["B"]
        # Same participation counts as 1e0170d.
        self.assertEqual((a["tasks"], a["candidates"], a["failed_launches"]), (3, 3, 0))
        self.assertEqual((b["tasks"], b["candidates"], b["failed_launches"]), (0, 0, 3))
        self.assertEqual((a["rating"]["value"], a["rating"]["samples"]), (100, 3))
        self.assertEqual(b["rating"]["samples"], 0)

    def test_end_only_success_is_not_a_producer(self):
        for a_started in (True, False):
            with self.subTest(a_started=a_started):
                history = self.replacement_history(a_start=a_started, b_start=False, b_outcome="exited")
                workers = {r["entity"]["model"]: r for r in rows(history) if r["role"] == "worker"}
                self.assertEqual(workers["B"]["candidates"], 1)  # shared count, not attribution
                self.assertEqual(workers["B"]["rating"]["samples"], 0)
                self.assertEqual(workers["A"]["rating"]["samples"], int(a_started))

    def test_latest_started_replacement_produces_candidate(self):
        history = self.replacement_history(b_outcome="exited")
        workers = {r["entity"]["model"]: r for r in rows(history) if r["role"] == "worker"}
        self.assertEqual(workers["A"]["rating"]["samples"], 0)
        self.assertEqual(workers["B"]["rating"]["samples"], 1)

    def test_review_note_without_prior_start_is_unattributed(self):
        events = journal(
            round_event("r1", "reject", candidate_identity="old"),
            event("progress", launch=launch("w", phase="start")),
            event("candidate", identity="new"),
            round_event("r2", "accept", candidate_identity="new"))
        worker = next(r for r in rows(events) if r["role"] == "worker")
        self.assertEqual(worker["one_fix_accepts"], 1)  # shared count
        self.assertEqual(worker["rating"]["numerator"], 1)  # later start cannot produce old

    def test_review_launch_ids_are_attempt_local(self):
        from dark_factory.performance import task_rating_detail
        events = journal(
            event("progress", launch=launch("w", phase="start")),
            event("progress", launch=launch("local-1", "reviewer", phase="start", model="R1")),
            event("candidate", identity="A"),
            round_event("local-1", "reject", candidate_identity="A"),
            event("claim", attempt_id="b", worker="worker"),
            event("progress", attempt_id="b", launch=launch("w", phase="start")),
            event("progress", attempt_id="b", launch=launch("local-1", "reviewer", phase="start", model="R2")),
            event("candidate", attempt_id="b", identity="B"),
            event("review", attempt_id="b", identity="B", decision="accept",
                  review_round={"launch_id": "local-1", "verdict": "accept"}))
        result = rows(events)
        reviewers = {r["entity"]["model"]: r for r in result if r["role"] == "reviewer"}
        self.assertEqual(reviewers["R1"]["rejects"], 1)
        self.assertEqual(reviewers["R2"]["accepts"], 1)
        worker = next(r for r in result if r["role"] == "worker")
        self.assertEqual(worker["rating"]["samples"], 1)
        self.assertEqual(worker["rating"]["numerator"], .5)
        detail = task_rating_detail(events[0]["project"]["tasks"][0], events[1:], True)
        self.assertEqual(len(detail["reviews"]), 2)
        self.assertEqual(detail["fix_rounds"], 1)

    def test_lifecycle_review_fills_missing_report(self):
        from dark_factory.performance import task_rating_detail
        events = journal(event("progress", launch=launch("r", "reviewer", phase="start")),
                         round_event("r", "accept", candidate_identity="C"))
        reviewer = next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(reviewer["not_recorded"]["review_report"], 1)
        for fields in ({"review_round": {"launch_id": "r", "verdict": "accept", "report": "review.md"}},
                       {"review_round": {"launch_id": "r", "verdict": "accept"}, "report": "review.md"},
                       {"review_round": {"launch_id": "r", "verdict": "accept"}, "reference": "review.md"}):
            with self.subTest(fields=fields):
                history = events + [event("review", identity="C", decision="accept", **fields)]
                reviewer = next(r for r in rows(history) if r["role"] == "reviewer")
                self.assertEqual(reviewer["review_rounds"], 1)
                self.assertEqual(reviewer["not_recorded"].get("review_report", 0), 0)
                detail = task_rating_detail(history[0]["project"]["tasks"][0], history[1:], False)
                review, = detail["reviews"]
                self.assertEqual(review.get("report") or review.get("reference"), "review.md")

    def test_worker_rating(self):
        from dark_factory.performance import rating
        row = {"role": "worker", "entity": {"runtime": "codex", "model": "W", "reasoning_effort": "high"},
               "candidate_reviews": {"first_pass": 2, "known": 4, "one_fix": 1}, "failed_launches": 99}
        self.assertEqual(rating(row), {"value": 62.5, "numerator": 2.5, "denominator": 4, "samples": 4})
        row["candidate_reviews"] = {"first_pass": 0, "known": 3, "one_fix": 0}
        self.assertEqual(rating(row)["value"], 0)
        row["candidate_reviews"]["known"] = 2
        self.assertIsNone(rating(row)["value"])

    def test_reviewer_rating(self):
        from dark_factory.performance import rating
        row = {"role": "reviewer", "entity": {"runtime": "codex", "model": "R", "reasoning_effort": "high"},
               "accepts_with_identity": 4, "false_accepts": 1}
        self.assertEqual(rating(row), {"value": 75, "numerator": 3, "denominator": 4, "samples": 4})
        row["accepts_with_identity"] = 1
        self.assertIsNone(rating(row)["value"])
        row.update(accepts_with_identity=0, false_accepts=0)
        self.assertIsNone(rating(row)["value"])

    def test_one_fix_acceptance_does_not_require_delivery(self):
        for submitted in (False, True):
            with self.subTest(submitted=submitted):
                events = journal(
                    event("progress", launch=launch("w", phase="start")),
                    *([event("candidate", identity="old")] if submitted else []),
                    round_event("r1", "reject", candidate_identity="old"),
                    event("candidate", identity="new"),
                    round_event("r2", "accept", candidate_identity="new"))
                worker = next(r for r in rows(events) if r["role"] == "worker")
                self.assertEqual(worker["one_fix_accepts"], 1)
                self.assertEqual(worker["rating"]["numerator"], .5)
                self.assertIsNone(worker["rating"]["value"])

    def test_recommend_command_empty_registry(self):
        import os
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            output = subprocess.check_output(
                [sys.executable, "-m", "dark_factory", "recommend", "--kind", "ui", "--role", "reviewer"],
                env=dict(os.environ, XDG_STATE_HOME=directory), text=True)
        self.assertIn("not enough data", output)

    def test_recommend_ranking(self):
        from dark_factory.performance import format_recommendations
        def row(model, accepted, known):
            return {"kind": "ui", "role": "worker",
                    "entity": {"runtime": "pi", "model": model, "reasoning_effort": "high"},
                    "candidate_reviews": {"first_pass": accepted, "known": known, "one_fix": 0},
                    "failed_launches": 0, "launch_outcomes": known}
        output = format_recommendations({"rows": [row("low", 1, 3), row("high", 3, 3),
                                                   row("tiny", 2, 2)], "unavailable": []}, "ui", "worker")
        self.assertLess(output.index("high / high"), output.index("low / high"))
        self.assertIn("not enough data", output)
        self.assertIn("3/3", output)

    def test_board_api_scopes_project_and_keeps_legacy_history(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock
        from dark_factory.monitor import MonitorHandler
        from dark_factory.registry import RunCatalog, RunRegistry
        from dark_factory.state import RunStore

        with TemporaryDirectory() as directory:
            root = Path(directory)
            registry = RunRegistry(root / "state" / "dark-factory")
            def make_run(name, group, structured, kind="ui", model="worker"):
                store = RunStore(root / name)
                delivery = {"adapter": "files", "source": str(root / "work"),
                            "destination": str(root / "dest"), "expected_base": None}
                store.append({"type": "init", "project": {
                    "id": name, "name": name, "outcome": "test", "revision": "1",
                    "inputs": {}, "scope": "fixture", "approval_policy": "explicit", "budget": {},
                    "project_group": {"id": group, "name": group},
                    "tasks": [{"id": "t", "workspace": str(root / "work"), "artifacts": ["file"],
                               "checks": ["check"], "depends_on": [], "kinds": [kind], "delivery": delivery}]}})
                store.append(event("claim", worker="<writer>", model="worker"))
                if structured:
                    store.append(event("progress", message="launch", launch=launch("w", phase="start", label="<writer>", model=model)))
                    store.append(event("progress", message="end", launch=launch("w", phase="end", outcome="exited", model=model,
                                                                                exit_code=0, seconds=2)))
                store.append(event("candidate", identity="sha", evidence=[]))
                fields = {"review_round": {"verdict": "reject", "blocking": 1, "report": "<report>", "model": "reviewer"}} if structured else {}
                store.append(event("review", identity="sha", decision="reject", checks={"check": "fail"},
                                   reviewer="<reviewer>", delivery=delivery, **fields))
                registry.register(store.root)
                return store
            current = make_run("structured", "same", True)
            legacy = make_run("legacy", "same", False)
            make_run("other", "different", True)
            make_run("backend1", "same", True, "backend")
            make_run("backend2", "same", True, "backend")
            catalog = RunCatalog(registry, current.root)
            handler = MonitorHandler.__new__(MonitorHandler)
            handler.server = SimpleNamespace(catalog=catalog)
            handler.local_host = Mock(return_value=True)
            handler.select_run = Mock(return_value="/api/worker-ratings?scope=project")
            handler.run_id = catalog.default_id
            handler.json_response = Mock()
            before = current.journal.read_bytes()
            handler.do_GET()
            status, data = handler.json_response.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual(data["runs_read"], 4)
            self.assertEqual(data["details"]["t"]["launches"][0]["label"], "<writer>")
            self.assertEqual(data["details"]["t"]["reviews"][0]["report"], "<report>")
            self.assertEqual(data["details"]["t"]["fix_rounds"], 1)
            review_choice, = data["details"]["t"]["reviews"][0]["ratings"]
            self.assertEqual(review_choice["rating"]["reason"], "unidentified")
            self.assertIsNone(review_choice["rating"]["value"])
            self.assertEqual(review_choice["rating"]["review_rounds"], 1)
            partial = next(r for r in data["overall"] if r["role"] == "reviewer" and r["entity"]["model"])
            self.assertEqual(partial["review_rounds"], 3)
            self.assertIsNone(partial["rating"]["value"])
            choice, = data["details"]["t"]["launches"][0]["ratings"]
            self.assertEqual(choice["scope"], "overall")
            self.assertEqual(choice["rating"]["value"], 0)
            self.assertEqual(choice["rating"]["samples"], 3)
            self.assertIsNone(choice["kind_rating"]["value"])
            self.assertTrue(all(ref["run_name"] != "other" for row in data["overall"] for ref in row["task_refs"]))
            self.assertEqual(current.journal.read_bytes(), before)
            handler.run_id = registry.register(legacy.root)
            handler.select_run.return_value = "/api/worker-ratings"
            handler.do_GET()
            status, data = handler.json_response.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual(data["runs_read"], 1)
            self.assertEqual(data["details"]["t"]["launches"], [])
            self.assertEqual(data["details"]["t"]["claims"][0]["worker"], "<writer>")
            self.assertEqual(data["details"]["t"]["reviews"][0]["reviewer"], "<reviewer>")
            self.assertIsNone(data["details"]["t"]["fix_rounds"])
            make_run("ui3", "different", True)
            import os
            import subprocess
            import sys
            output = subprocess.check_output(
                [sys.executable, "-m", "dark_factory", "recommend", "--kind", "ui"],
                env=dict(os.environ, XDG_STATE_HOME=str(root / "state")), text=True)
            self.assertIn("codex / worker / high: 0.0/100 (0/3; n=3)", output)
            self.assertIn("Unranked history:", output)
            self.assertIn("unidentified", output)


def sub_task(n, verdict="accept", model="W", kind=None, **note):
    """One plan sub-task: a worker launch, then a review round on a commit nobody submitted."""
    return [event("progress", launch=launch(f"w{n}", phase="start", model=model)),
            event("progress", launch=launch(f"w{n}", phase="end", model=model,
                                            outcome="exited", exit_code=0, seconds=1)),
            event("progress", **note, review_round={"verdict": verdict, "candidate_identity": f"sha{n}",
                                                     "model": "R", "blocking": 0, "report": "r.md",
                                                     **({"kind": kind} if kind else {})})]


def worker_row(events, by="entity"):
    return next(r for r in rows(events, by) if r["role"] == "worker" and r["entity"]["model"] == "W")


class SubTaskRatingTests(unittest.TestCase):
    def test_each_sub_task_review_is_one_sample_of_its_producing_launch(self):
        events = journal(*sub_task(1), *sub_task(3), *sub_task(2, "reject"),
                         event("progress", message="note written later"),  # opaque, after the last review
                         event("finish_delivery"))
        rating = worker_row(events)["rating"]
        self.assertEqual((rating["numerator"], rating["denominator"]), (2, 3))
        self.assertEqual(rating["value"], 100 * 2 / 3)

    def test_fix_by_the_same_launch_is_one_fix_not_two_samples(self):
        events = journal(
            event("progress", launch=launch("w1", phase="start", model="W")),
            event("progress", review_round={"verdict": "reject", "candidate_identity": "a", "blocking": 1}),
            event("progress", review_round={"verdict": "accept", "candidate_identity": "b", "blocking": 0}),
            *sub_task(2), *sub_task(3))
        counts = worker_row(events)["candidate_reviews"]
        self.assertEqual(counts, {"known": 3, "first_pass": 2, "one_fix": 1})

    def test_ratings_split_by_the_kind_on_the_note(self):
        events = journal(*sub_task(1, kind="x"), *sub_task(2, kind="y"))
        workers = [r for r in rows(events, "kind") if r["role"] == "worker" and r["entity"]["model"] == "W"]
        self.assertEqual({r["kind"]: r["candidate_reviews"]["known"] for r in workers}, {"x": 1, "y": 1, "rust": 0, "ui": 0})
        reviewers = [r for r in rows(events, "kind") if r["role"] == "reviewer"]
        self.assertEqual(sorted((r["kind"], r["accepts_with_identity"]) for r in reviewers), [("x", 1), ("y", 1)])

    def test_backfill_notes_keep_history_known_but_are_never_rated(self):
        opaque = event("progress", message="Task 1 done (written afterwards)")
        events = journal(opaque, *sub_task(1), *sub_task(2), *sub_task(3))
        self.assertEqual(worker_row(events)["candidate_reviews"]["known"], 0)  # opaque note: unknown
        events = journal(dict(opaque, backfill=True), *sub_task(1, backfill=True), *sub_task(2), *sub_task(3))
        worker, reviewer = worker_row(events), next(r for r in rows(events) if r["role"] == "reviewer")
        self.assertEqual(worker["candidate_reviews"]["known"], 2)
        self.assertEqual(worker["not_recorded"]["task_review_history"], 0)
        self.assertEqual((reviewer["accepts"], reviewer["accepts_with_identity"]), (3, 2))
        self.assertEqual(reviewer["not_recorded"]["backfilled_rounds"], 1)


class FixLaunchTests(unittest.TestCase):
    """A fix round is usually a new launch; it joins the rejected sub-task, it is no first-pass sample."""

    def rejected_then_fixed_by(self, fixer, *more):
        return journal(*sub_task(1, "reject", model="S"), *sub_task(2, model=fixer), *more)

    def counts(self, events, model):
        row = next(r for r in rows(events) if r["role"] == "worker" and r["entity"]["model"] == model)
        return row["candidate_reviews"]

    def test_fix_by_a_new_launch_of_the_same_entity_is_one_fix(self):
        events = self.rejected_then_fixed_by("S", *sub_task(3, model="S"), *sub_task(4, model="S"))
        self.assertEqual(self.counts(events, "S"), {"known": 3, "first_pass": 2, "one_fix": 1})

    def test_fix_by_another_entity_is_no_first_pass_sample_for_the_fixer(self):
        events = self.rejected_then_fixed_by("H")
        self.assertEqual(self.counts(events, "S"), {"known": 1, "first_pass": 0, "one_fix": 0})
        self.assertEqual(self.counts(events, "H"), {"known": 0, "first_pass": 0, "one_fix": 0})
        events = self.rejected_then_fixed_by("H", *sub_task(3, model="H"))  # its own later work counts
        self.assertEqual(self.counts(events, "H"), {"known": 1, "first_pass": 1, "one_fix": 0})

    def test_a_rejected_fix_by_another_entity_keeps_the_sub_task_open_for_the_next_fixer(self):
        def round_on(n, verdict):
            return event("progress", review_round={"verdict": verdict, "candidate_identity": f"sha{n}",
                                                   "model": "R", "blocking": 0, "report": "r.md"})
        start = lambda n, model: event("progress", launch=launch(f"w{n}", phase="start", model=model))
        events = journal(*sub_task(1, "reject", model="S"),
                         start(2, "H"), round_on(2, "accept"), round_on(20, "reject"),  # H's fix is rejected too
                         start(3, "O"), round_on(3, "accept"))
        self.assertEqual(self.counts(events, "O"), {"known": 0, "first_pass": 0, "one_fix": 0})
        self.assertEqual(self.counts(events, "H"), {"known": 0, "first_pass": 0, "one_fix": 0})

    def test_a_fixing_launch_that_also_submitted_the_candidate_is_still_a_fix(self):
        review = lambda ident: event("progress", review_round={"verdict": "accept", "candidate_identity": ident,
                                                               "model": "R", "blocking": 0, "report": "r.md"})
        events = self.rejected_then_fixed_by("S")[:-3] + [
            event("progress", launch=launch("w2", phase="start", model="H")),
            review("sha2"), event("candidate", identity="c"), review("c")]
        self.assertEqual(self.counts(events, "H"), {"known": 0, "first_pass": 0, "one_fix": 0})
        self.assertEqual(self.counts(events, "S"), {"known": 1, "first_pass": 0, "one_fix": 0})

    def test_a_resolved_sub_task_does_not_absorb_the_next_launch(self):
        events = journal(*sub_task(1, model="S"), *sub_task(2, model="S"), *sub_task(3, model="S"))
        self.assertEqual(self.counts(events, "S"), {"known": 3, "first_pass": 3, "one_fix": 0})

    def test_backfilled_rounds_are_not_a_workers_task_level_first_pass(self):
        events = journal(*sub_task(1, "reject", backfill=True), *sub_task(2), *sub_task(3), *sub_task(4),
                         event("finish_delivery"))
        row = worker_row(events)
        self.assertEqual(row["first_pass"], {"accepted": 1, "known": 1, "not_recorded": 0})
        self.assertEqual(row["fix_rounds"], {"total": 0, "deliveries": 1, "not_recorded": 0})

    def test_an_ambiguous_round_taints_only_the_kind_on_its_note(self):
        starts = [event("progress", launch=launch(i, phase="start", model=m)) for i, m in (("p1", "W"), ("p2", "B"))]
        events = journal(starts[0], event("candidate", identity="c"), starts[1], event("candidate", identity="c"),
                         event("progress", review_round={"verdict": "accept", "candidate_identity": "c",
                                                          "model": "R", "blocking": 0, "kind": "x"}),
                         *sub_task(1, kind="rust"), *sub_task(2, kind="x"))
        known = {(r["entity"]["model"], r["kind"]): r["candidate_reviews"]["known"]
                 for r in rows(events, "kind") if r["role"] == "worker"}
        self.assertEqual((known.get(("W", "x"), 0), known["W", "rust"]), (0, 1))


class BoardKindTests(unittest.TestCase):
    def test_a_record_with_a_note_kind_is_rated_under_that_kind_only(self):
        events = journal(*sub_task(1, kind="rust"))  # the task itself has the kinds rust and ui

        class Catalog:
            def poll_snapshot(self):
                return {"runs": [{"id": "r", "name": "r", "project_group": {"id": "g"}}], "error": None}

            def resolve_many(self, run_ids):
                return {ident: "path" for ident in run_ids}

        state = {"events": events, "tasks": {"t": {"status": "done"}}}
        with mock.patch("dark_factory.performance.read_run", return_value=state):
            detail = board_performance(Catalog(), "r", "run")["details"]["t"]
        tagged = next(review for review in detail["reviews"] if review.get("kind"))
        self.assertEqual([choice["kind"] for choice in tagged["ratings"]], ["rust"])


class LaunchCostTests(unittest.TestCase):
    def worker(self, **fields):
        return journal(event("progress", launch=launch("w", phase="start", model="W", **fields)),
                       event("progress", launch=launch("w", phase="end", model="W", outcome="exited",
                                                       exit_code=0, seconds=1, **fields)))

    def test_no_cost_is_shown_as_none_not_zero(self):
        row = worker_row(self.worker())
        self.assertEqual((row["cost_usd"], row["costed_launches"]), (None, 0))
        self.assertEqual(costed_runs([self.worker()], ["a"]), [])

    def test_explicit_cost_and_claude_result_event_in_the_launch_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, "events.jsonl")
            log.write_text("\n".join(json.dumps(e) for e in (
                {"type": "assistant"}, {"type": "result", "total_cost_usd": 0.25})) + "\n{partial")
            by_log, by_value = self.worker(log=str(log)), self.worker(cost_usd=1.5)
            self.assertEqual(worker_row(by_log)["cost_usd"], 0.25)
            self.assertEqual(worker_row(by_value)["cost_usd"], 1.5)
            self.assertEqual(costed_runs([by_log, by_value, self.worker()], ["a", "b", "c"]),
                             [{"cost_usd": 0.25, "costed_launches": 1, "path": "a"},
                              {"cost_usd": 1.5, "costed_launches": 1, "path": "b"}])
            self.assertIsNone(worker_row(self.worker(log=str(log) + ".missing"))["cost_usd"])
            table = format_table(derive([by_log]) | {"runs_read": 1, "unavailable": [], "run_costs": costed_runs([by_log], ["a"])})
            self.assertIn("Cost: $0.25 over 1 of 1 launches", table)
            self.assertIn("Run cost: $0.25 over 1 launches (a)", table)

    def test_log_is_read_only_after_the_launch_ended_and_from_its_tail(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, "events.jsonl")
            result = json.dumps({"type": "result", "total_cost_usd": 0.5})
            log.write_text(result + "\n" + "x" * 100 + "\n" * 2)
            start_only = journal(event("progress", launch=launch("w", phase="start", model="W", log=str(log))))
            self.assertIsNone(worker_row(start_only)["cost_usd"])  # still running: not read
            self.assertEqual(worker_row(self.worker(log=str(log)))["cost_usd"], 0.5)
            log.write_text(result + "\n" + "x" * (2 << 20) + "\n")  # the result is outside the last 1 MiB
            self.assertIsNone(worker_row(self.worker(log=str(log)))["cost_usd"])
            log.write_text("x" * (2 << 20) + "\n" + result + "\n")
            self.assertEqual(worker_row(self.worker(log=str(log)))["cost_usd"], 0.5)


if __name__ == "__main__":
    unittest.main()
