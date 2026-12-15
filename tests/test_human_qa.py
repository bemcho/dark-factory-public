"""Human QA operates on exact candidates and cannot approve delivery."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dark_factory.state import RunStore


class QATests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run = self.root / "run"
        self.store = RunStore(self.run)
        self.delivery = {"adapter": "files", "source": str(self.root / "draft"),
                         "destination": str(self.root / "final"), "expected_base": None}
        self.check = {"id": "read", "title": "Read the report",
                      "instructions": "Compare figures with source", "required": True}

    def init(self, checks=()):
        self.store.append({"type": "init", "project": {
            "id": "report", "name": "Report", "revision": "1",
            "inputs": {}, "scope": "local", "outcome": "Read figures",
            "approval_policy": "explicit", "budget": {}, "tasks": [{
                "id": "report", "workspace": str(self.root / "work"),
                "delivery": self.delivery, "depends_on": [],
                "artifacts": ["report.md"], "checks": ["totals"],
                "qa_checks": list(checks),
            }],
        }})

    def event(self, kind, **kwargs):
        return self.store.append({"type": kind, "task_id": "report", **kwargs})

    def candidate(self, attempt="one", identity="h1"):
        self.event("claim", worker="writer", attempt_id=attempt)
        self.event("candidate", attempt_id=attempt, identity=identity, evidence=[{
            "check_id": "totals", "candidate_identity": identity, "method": "read",
            "result": "pass", "reference": "totals.txt", "source": "worker",
            "timestamp": "2026-12-04T12:00:00Z",
        }])

    def review(self, decision="accept", attempt="one", identity="h1"):
        self.event("review", attempt_id=attempt, identity=identity,
                   reviewer="reviewer", decision=decision, delivery=self.delivery,
                   checks={"totals": "pass"})

    def qa_event(self, kind="qa_claim", **kwargs):
        return {"type": kind, "task_id": "report", "attempt_id": "one",
                "identity": "h1", "check_id": "read", "claim_id": "q1",
                "actor": "Human", "promoted_identity": None, **kwargs}

    def test_required_check_gates_review_and_does_not_approve(self):
        self.init([self.check])
        self.candidate()
        with self.assertRaises(ValueError):
            self.review()
        claim = self.qa_event()
        self.store.append(claim)
        with self.assertRaises(ValueError):
            self.review()
        with self.assertRaises(ValueError):
            self.store.append(self.qa_event("qa_result", actor="Other", result="pass",
                                            notes="Looks right", reference="report.md"))
        self.store.append(self.qa_event("qa_result", result="fail",
                                        notes="Wrong", reference="report.md"))
        with self.assertRaises(ValueError):
            self.review()
        self.store.append(self.qa_event(claim_id="q2"))
        self.store.append(self.qa_event("qa_result", claim_id="q2", result="pass",
                                        notes="Verified corrected view", reference="report.md"))
        self.review()
        self.assertEqual(self.store.snapshot()["tasks"]["report"]["status"], "awaiting-approval")
        with self.assertRaises(ValueError):
            self.store.begin_delivery("report")
        self.assertEqual(len(self.store.snapshot()["tasks"]["report"]["attempts"][0]["qa"]), 2)

    def test_contention_release_and_stale_result(self):
        self.init([self.check | {"required": False}])
        self.candidate()
        def reserve(event):
            try:
                self.store.append(event)
                return event
            except ValueError:
                return None
        claims = [self.qa_event(), self.qa_event(actor="Other", claim_id="q2")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [claim for claim in pool.map(reserve, claims) if claim]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        with self.assertRaises(ValueError):
            self.store.append(winner)
        self.store.append(winner | {"type": "qa_release"})
        with self.assertRaises(ValueError):
            self.store.append(winner | {"type": "qa_result", "result": "pass",
                                       "notes": "Too late", "reference": "report.md"})
        self.store.append(self.qa_event(claim_id="q3"))
        self.review("reject")
        self.candidate("two", "h2")
        with self.assertRaises(ValueError):
            self.store.append(self.qa_event("qa_result", claim_id="q3", result="pass",
                                            notes="Stale", reference="report.md"))
        self.store.append(self.qa_event(attempt_id="two", identity="h2", claim_id="q4"))
        state = RunStore(self.run).snapshot()
        self.assertEqual(state["tasks"]["report"]["attempts"][0]["qa"][-1]["claim"]["claim_id"], "q3")
        self.assertEqual(state["tasks"]["report"]["attempts"][1]["qa"][-1]["claim"]["claim_id"], "q4")

    def test_optional_offer_after_delivery_binds_promoted_identity(self):
        self.init()
        self.candidate()
        self.review()
        self.event("approve", attempt_id="one", identity="h1", approver="operator",
                   delivery=self.delivery)
        self.store.begin_delivery("report")
        receipt = {"status": "delivered", "identity": "h1", "promoted_identity": "h-final",
                   "destination": self.delivery["destination"]}
        self.store.finish_delivery("report", receipt, verify=lambda _: True)
        self.event("qa_offer", check=self.check | {"required": False})
        before = self.store.snapshot()["tasks"]["report"]["receipt"]
        with self.assertRaises(ValueError):
            self.store.append(self.qa_event())
        self.store.append(self.qa_event(promoted_identity="h-final"))
        self.store.append(self.qa_event("qa_result", promoted_identity="h-final", result="fail",
                                        notes="Needs follow-up", reference="report.md"))
        final = self.store.snapshot()["tasks"]["report"]
        self.assertEqual(final["status"], "delivered")
        self.assertEqual(final["receipt"], before)
        self.assertEqual(final["qa_offers"], [self.check | {"required": False}])
        self.assertEqual(self.store.snapshot()["project"]["tasks"][0]["qa_checks"], [])

    def test_invalid_offers_and_unavailable_candidate(self):
        self.init()
        with self.assertRaises(ValueError):
            self.event("qa_offer", check=self.check)
        offered = self.check | {"required": False}
        self.event("qa_offer", check=offered)
        with self.assertRaises(ValueError):
            self.event("qa_offer", check=offered)
        self.event("claim", attempt_id="one", worker="writer")
        with self.assertRaises(ValueError):
            self.store.append(self.qa_event())

    def test_browser_launcher_reads_private_key_without_printing_it(self):
        from dark_factory.__main__ import main
        self.init()
        key = self.root / "key"
        token = "fixture-private-token-" + "x" * 32
        key.write_text(token)
        key.chmod(0o600)
        with patch("webbrowser.open_new_tab", return_value=True) as browser:
            self.assertEqual(main(["--run-dir", str(self.run), "open-qa",
                                   "--port", "8765", "--qa-key-file", str(key)]), 0)
            browser.assert_called_once_with(f"http://127.0.0.1:8765/#qa={token}")
        key.chmod(0o644)
        with patch("webbrowser.open_new_tab") as browser:
            self.assertEqual(main(["--run-dir", str(self.run), "open-qa",
                                   "--qa-key-file", str(key)]), 1)
            browser.assert_not_called()

    def test_http_is_explicitly_enabled_and_limited_to_qa_events(self):
        self.init([self.check | {"required": False}])
        self.candidate()
        key = self.root / "key"
        key.write_text("fixture-private-token-" + "x" * 32)
        key.chmod(0o600)
        command = [sys.executable, "-m", "dark_factory", "--run-dir", str(self.run),
                   "monitor", "--port", "0", "--human-qa", "--qa-key-file", str(key)]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.terminate(), process.communicate(timeout=5)))
        url = process.stdout.readline().strip()
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/$")
        headers = {"Origin": url.rstrip("/"), "Content-Type": "application/json",
                   "X-Dark-Factory-QA": key.read_text()}
        def post(event, supplied=headers):
            request = Request(url + "api/qa", data=json.dumps(event).encode(), headers=supplied)
            with urlopen(request, timeout=5) as response:
                return json.loads(response.read())
        for supplied, event, code in [
            (headers | {"X-Dark-Factory-QA": "wrong"}, self.qa_event(), 403),
            (headers | {"Origin": "http://example.invalid"}, self.qa_event(), 403),
            (headers, {"type": "approve"}, 400),
        ]:
            with self.assertRaises(HTTPError) as error:
                post(event, supplied)
            self.assertEqual(error.exception.code, code)
            error.exception.close()
        self.assertIn("sequence", post(self.qa_event()))
        with self.assertRaises(HTTPError) as error:
            post(self.qa_event())
        self.assertEqual(error.exception.code, 409)
        error.exception.close()
        self.assertIn("sequence", post(self.qa_event("qa_result", result="pass",
                                                     notes="OK", reference="report.md")))
        self.assertNotIn(key.read_text(), self.store.journal.read_text())


if __name__ == "__main__":
    unittest.main()
