"""Standalone completion reporting through the queue CLI and real user units."""
import json
from pathlib import Path
import time
import subprocess
import unittest

import test_lane


class CompletionTests(unittest.TestCase):
    def setUp(self):
        fixture = test_lane.LaneTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.lane = fixture
        self.home = fixture.root / "state"
        self.results = fixture.root / "events"
        self.hook = fixture.root / "callback with spaces"
        self.hook.write_text(f'#!/bin/sh\ncat >> "{self.results}"\n')
        self.hook.chmod(0o700)

    def test_watch_reports_wait_reason_changes_once(self):
        import completion
        from unittest.mock import Mock, patch
        queued = {"state": "queued", "wait_reason": "disk"}
        admission = {"state": "queued", "admission_wait": "slots"}
        passed = {"state": "passed"}
        walking = {"state": "running", "playtest_active": True, "effective_walk_slots": 4}
        status = Mock(side_effect=[queued, queued, admission, admission, walking, walking, passed])
        with patch("completion.time.sleep"), patch("builtins.print") as output:
            self.assertEqual(completion.watch(["id"], status, {"passed"}, 0), 0)
        self.assertEqual([json.loads(call.args[0]) for call in output.call_args_list], [queued, admission, walking, passed])

    def test_watch_subscribes_before_read_and_rearms_after_atomic_replacement(self):
        import completion
        from unittest.mock import patch
        job = self.lane.record(self.home, "1", "queued")
        states = iter([{"state": "queued", "admission_policy_version": 1},
                       {"state": "running"}, {"state": "passed"}])

        def status(directory):
            receipt = directory / "job.json"
            data = json.loads(receipt.read_text())
            if data["state"] != "passed":
                temp = directory / "new"
                temp.write_text(json.dumps(next(states)))
                temp.replace(receipt)
            return data

        with patch("completion.time.sleep", side_effect=AssertionError("unexpected polling")), \
                patch("builtins.print") as output:
            self.assertEqual(completion.watch([job], status, {"passed"}, 1), 0)
        self.assertEqual([json.loads(call.args[0])["state"] for call in output.call_args_list],
                         ["queued", "queued", "running", "passed"])

    def test_watch_does_not_hide_finished_jobs_behind_a_waiter(self):
        first = self.lane.record(self.home, "1", "queued")
        second = self.lane.record(self.home, "2", "passed")
        result = self.lane.cli("watch", first.name, second.name, "--timeout", "1", ok=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual([json.loads(line)["state"] for line in result.stdout.splitlines()], ["queued", "passed"])
        self.assertEqual(self.lane.cli("wait", first.name, "--timeout", "1", ok=False).returncode, 2)
        self.lane.record(self.home, "3", "failed")
        for action in ("wait", "watch"):
            self.assertEqual(self.lane.cli(action, "3" * 32, second.name, ok=False).returncode, 1)
            self.lane.cli(action, second.name)

    def test_hook_failure_preserves_result_and_never_replays(self):
        self.lane.env["PWQ_COMPLETION_HOOK"] = str(self.hook)
        job = self.lane.record(self.home, "1", "passed")
        self.hook.write_text(self.hook.read_text() + "exit 7\n")
        for _ in range(2):
            self.lane.cli("_finish", job.name)
        self.assertEqual(json.loads(self.results.read_text())["state"], "passed")
        self.assertEqual(json.loads((job / "completion.json").read_text())["returncode"], 7)
        self.assertEqual(json.loads(self.lane.cli("status", job.name).stdout)["state"], "passed")

    def test_stopped_job_reports_interruption(self):
        self.lane.env.update(PWQ_COMPLETION_HOOK=str(self.hook), SERVICE_RESULT="signal")
        job = self.lane.record(self.home, "1", "running")
        self.lane.cli("_finish", job.name)
        self.assertEqual(json.loads(self.results.read_text())["state"], "interrupted")
        self.assertEqual(json.loads((job / "job.json").read_text())["state"], "interrupted")

    def test_reject_relative_hook_before_submission(self):
        self.lane.env["PWQ_COMPLETION_HOOK"] = "./untrusted"
        result = self.lane.cli("build", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PWQ_COMPLETION_HOOK", result.stderr)
        self.assertFalse(list(self.home.glob("*/job.json")))

    def enable_retry(self):
        self.lane.env.update(PWQ_COMPLETION_HOOK=str(self.hook), PWQ_COMPLETION_RETRY="1")

    def unit_absent(self):
        (self.lane.root / "bin/systemctl").write_text("#!/bin/sh\necho not-found\n")

    def test_recovery_of_failed_submission_after_missing_stop_hook(self):
        self.enable_retry()
        launcher = self.lane.root / "bin/systemd-run"
        launcher.write_text("#!/bin/sh\nexit 7\n")
        self.unit_absent()
        self.lane.cli("check", ok=False)
        job, = self.home.glob("*/job.json")
        self.assertFalse(self.results.exists())
        self.lane.cli("recover-completion")
        event = json.loads(self.results.read_text())
        self.assertEqual((event["id"], event["state"], event["exit_code"]), (job.parent.name, "failed", 7))

    def test_recovery_waits_for_unit_absence_then_records_interruption(self):
        self.enable_retry()
        queued = self.lane.submit("check")
        self.lane.cli("recover-completion", queued["id"])
        self.assertFalse(self.results.exists())
        self.assertEqual(json.loads(Path(queued["job"], "job.json").read_text())["state"], "queued")
        self.unit_absent()
        self.lane.cli("recover-completion", queued["id"])
        self.assertEqual(json.loads(self.results.read_text())["state"], "interrupted")
        self.assertEqual(json.loads(Path(queued["job"], "job.json").read_text())["state"], "interrupted")

    def test_recovery_after_delivery_before_acknowledgment(self):
        self.enable_retry()
        job = self.lane.submit("check")
        self.lane.cli("_run", job["id"])
        record = Path(job["job"], "completion.json")
        # Receiver commits its result before sender saves acknowledgment.
        self.lane.cli("_finish", job["id"])
        event = json.loads(self.results.read_text())
        record.write_text(json.dumps(dict(event, delivery="uncertain")))
        self.hook.write_text(
            '#!/bin/sh\n'
            f'cat > "{self.results}.retry"\n'
            f'cmp "{self.results}" "{self.results}.retry"\n'
        )
        self.unit_absent()
        self.lane.cli("prune", "--days", "0")
        self.assertTrue(record.is_file())
        self.lane.cli("recover-completion")
        self.assertEqual(json.loads(record.read_text())["delivery"], "delivered")
        self.assertEqual(self.results.with_suffix(".retry").read_text(), self.results.read_text())
        self.results.with_suffix(".retry").unlink()
        self.lane.cli("recover-completion")
        self.assertFalse(self.results.with_suffix(".retry").exists())
        self.lane.cli("prune", "--days", "0")
        self.assertFalse(record.exists())

    def test_recovery_requires_matching_handler(self):
        self.enable_retry()
        job = self.lane.submit("check")
        self.unit_absent()
        self.lane.env["PWQ_COMPLETION_HOOK"] = "/usr/bin/true"
        denied = self.lane.cli("recover-completion", job["id"], ok=False)
        self.assertEqual(denied.returncode, 1)
        self.assertIn("no retry request for this handler", denied.stderr)
        self.assertFalse(Path(job["job"], "completion.json").exists())

    def test_failed_cancel_keeps_assignment_active(self):
        job = self.lane.record(self.home, "1", "running")
        (self.lane.root / "bin/systemctl").write_text('#!/bin/sh\n[ "$2" != stop ] || exit 1\necho loaded\n')
        self.assertNotEqual(self.lane.cli("cancel", job.name, ok=False).returncode, 0)
        self.assertEqual(json.loads((job / "job.json").read_text())["state"], "running")

    def test_real_completion_hook(self):
        if subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode:
            self.skipTest("requires a systemd user bus")
        self.lane.env.update(PATH=self.lane.real_path, PWQ_COMPLETION_HOOK=str(self.hook))
        self.lane.real_units = True
        for phase, state in (("build", "passed"), ("gate", "failed")):
            job = self.lane.submit(phase)
            result = self.lane.cli("watch", job["id"], "--timeout", "20", ok=False)
            self.assertEqual(result.returncode, int(state == "failed"), result.stderr)
            # Wait for the stop hook independently of job completion.
            receipt = self.home / job["id"] / "completion.json"
            for _ in range(100):
                if receipt.exists() and '"delivered"' in receipt.read_text():
                    break
                time.sleep(0.05)
            self.assertEqual(json.loads(receipt.read_text())["delivery"], "delivered")
            events = [json.loads(line) for line in self.results.read_text().splitlines()]
            self.assertEqual(events[-1]["id"], job["id"])
            self.assertEqual(events[-1]["state"], state)
