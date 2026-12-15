import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import channel, supervisor, verification_handoff as handoff
from dark_factory.work_queue import durable_json


SOURCE = "1" * 32
OTHER = "2" * 32
CHECK = "3" * 32
REVISION = "a" * 40
EXPIRES = 200
UNTIL = datetime.fromtimestamp(EXPIRES, timezone.utc).isoformat()


class VerificationHandoffTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = state / "dark-factory"
        self.queue = state / "roadside-queue"
        self.spare = state / "roadside-queue-b"
        for home in (self.queue, self.spare):
            home.mkdir()
            (home / "submit.lock").touch()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(state), ROADSIDE_QUEUE_HOME=str(self.queue)))
        self.clock = self.enterContext(patch.object(handoff.time, "time", return_value=100))
        self.units = self.enterContext(patch.object(handoff, "live_units", return_value=set()))
        self.path = handoff.state_path(self.root, "demo")
        self.receipt(SOURCE, "running")

    def receipt(self, ident, state, *, home=None, **extra):
        job = (home or self.queue) / ident
        job.mkdir(exist_ok=True)
        row = dict(id=ident, job=str(job), unit=handoff.queue_unit(ident), state=state,
                   common=str(self.queue.parent / "repo" / ".git"), revision=REVISION,
                   driver="commands", resource_group="demo-one", kind="verify")
        durable_json(job / "job.json", dict(row, **extra))

    def arm(self, ident=SOURCE, source="one", owner="two", until=UNTIL):
        return handoff.arm(self.root, "demo", ident, source, owner, until)

    def cycle(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            supervisor.run("demo", ["one", "two"], once=True)
        return json.loads(out.getvalue())["handoff"]

    def test_waits_for_cross_project_walk_and_queued_verify_on_spare(self):
        self.arm()
        self.assertIn("pinned verification", self.cycle()["waiting"])
        self.receipt(SOURCE, "passed")
        self.receipt(OTHER, "queued", home=self.spare, resource_group="peer-two",
                     common="/another/repo/.git")
        self.receipt(CHECK, "running", kind="check")
        self.units.return_value = {handoff.queue_unit(OTHER), handoff.queue_unit(CHECK)}
        self.assertIn(OTHER, self.cycle()["waiting"])
        self.receipt(OTHER, "walking", home=self.spare, kind="walk", resource_group="peer-two")
        self.assertIn("walk", self.cycle()["waiting"])
        self.assertEqual(channel.recent("demo"), [])
        self.receipt(OTHER, "passed", home=self.spare, kind="walk")
        result = self.cycle()
        self.assertEqual(result["status"], "complete")
        notice, = channel.recent("demo")
        self.assertEqual((notice["id"], notice["to"]), (result["notice"], "two"))
        self.assertIn("verification queue is quiet", notice["text"])
        self.assertEqual(self.cycle(), result)
        self.assertEqual(self.arm(), result)
        self.assertEqual(channel.recent("demo"), [notice])

    def test_failure_wakes_owner_even_while_another_verification_waits(self):
        self.arm()
        self.receipt(OTHER, "running", home=self.spare)
        self.units.return_value = {handoff.queue_unit(OTHER)}
        self.receipt(SOURCE, "failed")
        self.assertEqual(self.cycle()["status"], "failed")
        notice, = channel.recent("demo")
        self.assertIn("failed", notice["text"])
        self.assertIn("Preserve existing holds and approvals", notice["text"])
        self.units.assert_not_called()

    def test_expiry_beats_a_pass_discovered_after_restart(self):
        self.arm()
        self.receipt(SOURCE, "passed")
        self.clock.return_value = EXPIRES
        self.assertEqual(self.cycle()["status"], "expired")
        self.assertEqual(self.cycle()["status"], "expired")
        notice, = channel.recent("demo")
        self.assertIn("expiry", notice["text"])
        self.units.assert_not_called()

    def test_busy_or_unavailable_queue_can_expire(self):
        self.arm()
        self.receipt(SOURCE, "passed")
        self.units.side_effect = subprocess.TimeoutExpired("systemctl", 3)
        self.assertEqual(self.cycle()["waiting"], "live queue status unavailable")
        self.assertFalse(channel.recent("demo"))
        self.clock.return_value = EXPIRES
        self.assertEqual(self.cycle()["status"], "expired")

    def test_missing_live_queue_receipt_prevents_quiet_notice(self):
        self.arm()
        self.receipt(SOURCE, "passed")
        self.units.return_value = {handoff.queue_unit(OTHER)}
        self.assertEqual(self.cycle()["waiting"], "queue receipt unavailable")
        self.assertFalse(channel.recent("demo"))

    def test_invalid_reservation_leaves_normal_supervision_running(self):
        self.arm()
        self.path.write_text("invalid json")
        self.assertEqual(self.cycle()["status"], "unavailable")
        incidents = self.root / "supervisors" / "demo.json"
        self.assertIn("one", json.loads(incidents.read_text()))
        self.assertFalse(channel.recent("demo"))

    def test_restart_recovers_notice_written_before_reservation_update(self):
        self.arm()
        self.receipt(SOURCE, "passed")
        writes = []

        def lose_second_write(path, data):
            writes.append(dict(data))
            if len(writes) == 2:
                raise OSError("restart after delivery")
            durable_json(path, data)

        with patch.object(handoff, "durable_json", side_effect=lose_second_write):
            self.assertEqual(self.cycle()["status"], "unavailable")
        notice, = channel.recent("demo")
        self.assertEqual(handoff.read(self.path)["status"], "pending")
        self.receipt(SOURCE, "failed")
        self.clock.return_value = EXPIRES
        result = self.cycle()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["notice"], notice["id"])
        self.assertEqual(channel.recent("demo"), [notice])

    def test_wrong_pins_and_conflicting_arm_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "source project lane"):
            self.arm(source="wrong")
        with self.assertRaisesRegex(ValueError, "full 32-character"):
            self.arm(ident=SOURCE[:8])
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            self.arm(until="1970-01-01T00:03:20")
        reservation = self.arm()
        self.assertEqual(self.arm(), reservation)
        with self.assertRaisesRegex(ValueError, "already pending"):
            self.arm(owner="three")
        for changed in (dict(revision="b" * 40), dict(common="/otro/.git"), dict(resource_group="wrong-one")):
            with self.subTest(changed=changed):
                self.receipt(SOURCE, "passed", **changed)
                self.assertIn("pinned verification receipt unavailable or changed", self.cycle()["waiting"])
                self.assertFalse(channel.recent("demo"))

    def test_event_loop_wakes_on_atomic_receipt_change(self):
        self.arm()
        real_select = select.select
        waits = []

        def idle(fds, write, error, delay):
            waits.append(delay)
            self.assertTrue(fds)
            self.assertEqual(real_select(fds, [], [], 0)[0], [])
            if len(waits) == 1:
                self.receipt(SOURCE, "passed")
                return real_select(fds, write, error, 0)
            raise StopIteration

        with patch.object(supervisor.select, "select", side_effect=idle):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(StopIteration):
                supervisor.run("demo", ["one", "two"])
        self.assertEqual(waits, [30, 30])
        self.assertEqual(handoff.read(self.path)["status"], "complete")

    def test_arm_and_status_cli_do_not_send(self):
        until = "2099-12-15T12:00:00+02:00"
        cli = [sys.executable, "-B", "-m", "dark_factory.supervisor", "demo"]
        armed = subprocess.run([*cli, "--arm-handoff", SOURCE, "--from-lane", "one",
                                "--next-owner", "two", "--until", until],
                               check=True, text=True, capture_output=True)
        status = subprocess.run([*cli, "--handoff-status"], check=True, text=True, capture_output=True)
        self.assertEqual(json.loads(armed.stdout), json.loads(status.stdout))
        self.assertFalse(channel.recent("demo"))
