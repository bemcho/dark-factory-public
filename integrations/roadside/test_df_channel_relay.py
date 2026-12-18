"""Exercise the actual Linux wakeup and durable channel delivery contract."""
from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import channel, channel_relay as relay


CLI = Path(__file__).with_name("df-channel")


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home)))
        self.command = [str(CLI), "--project", "project", "--lane", "lane"]
        self.run_hook = self.enterContext(patch.object(relay.subprocess, "run"))
        self.run_hook.return_value.returncode = 0

    def send(self, to="all", sender="owner"):
        return channel.send("project", sender, to, "untrusted content")

    def deliver(self):
        return relay.deliver("project", "lane", "/hook", {})

    def test_subscribe_coalesce_and_restart_without_acknowledgement(self):
        old = self.send()
        relay.subscribe("project", "lane")
        self.send("other")
        self.send(sender="lane")
        self.assertIsNone(self.deliver())
        direct, broadcast = self.send("lane"), self.send()
        self.assertEqual(self.deliver(), 0)
        event = json.loads(self.run_hook.call_args.kwargs["input"])
        self.assertEqual(event, dict(event="channel", project="project", lane="lane", count=2,
                                     id=broadcast["id"]))
        self.send("other")
        relay.subscribe("project", "lane")
        self.assertIsNone(self.deliver())
        self.run_hook.assert_called_once()
        self.assertEqual(channel.inbox("project", "lane"), [old, direct, broadcast])
        self.assertEqual(channel.inbox("project", "lane", 2, notice=event["id"]), [direct, broadcast])

    def test_writer_contention_keeps_lane_bound_and_delivers_once(self):
        def contend(*args):
            self.send()
            lock.enter_context(channel._connection("project", write=True))
            return 300

        def release(delay):
            self.assertTrue(relay.status("project", "lane")["bound"])
            if delay >= 0.5:
                lock.close()

        with ExitStack() as lock, patch.object(channel, "_connection", partial(channel._connection, timeout=0.01)), \
                patch.object(relay.credit_wait, "process", contend), patch.object(relay.time, "sleep", release), \
                patch.object(relay, "wait_for_change", side_effect=StopIteration), patch("sys.stderr") as log:
            with self.assertRaises(StopIteration):
                relay.run("project", "lane", "/bin/true", {})
            self.assertEqual(sum("Relay retrying" in str(c) for c in log.write.call_args_list), 1)
        self.assertIsNone(self.deliver())
        self.run_hook.assert_called_once()

    def test_writer_after_hook_retries_only_cursor_update(self):
        relay.subscribe("project", "lane")
        self.send()

        def hook(*args, **kwargs):
            lock.enter_context(channel._connection("project", write=True))
            return self.run_hook.return_value

        self.run_hook.side_effect = hook
        with ExitStack() as lock, patch.object(channel, "_connection", partial(channel._connection, timeout=0.01)), \
                patch.object(relay.time, "sleep", lambda delay: lock.close()):
            self.assertEqual(self.deliver(), 0)
        self.assertIsNone(relay.status("project", "lane")["pending"])
        self.assertIsNone(self.deliver())
        self.run_hook.assert_called_once()

    def test_non_lock_failure_exits(self):
        with patch.object(relay, "claim", side_effect=channel.ChannelError("store disappeared")), \
                patch.object(relay.time, "sleep", side_effect=AssertionError):
            with self.assertRaisesRegex(channel.ChannelError, "store disappeared"):
                self.deliver()

    def test_busy_retries_only_still_unread_messages(self):
        relay.subscribe("project", "lane")
        first = self.send()
        self.run_hook.return_value.returncode = 75
        self.assertEqual(self.deliver(), 75)
        channel.ack("project", "lane", first["id"])
        self.assertIsNone(self.deliver())
        self.send()
        self.assertEqual(self.deliver(), 75)
        self.run_hook.return_value.returncode = 0
        self.assertEqual(self.deliver(), 0)
        self.assertIsNone(self.deliver())

    def test_ambiguous_delivery_waits_for_explicit_ack_across_restart(self):
        relay.subscribe("project", "lane")
        message = self.send()
        self.run_hook.return_value.returncode = 2
        self.assertEqual(self.deliver(), 2)
        relay.subscribe("project", "lane")
        self.send()
        self.assertIsNone(self.deliver())
        channel.ack("project", "lane", message["id"])
        self.run_hook.return_value.returncode = 0
        self.assertEqual(self.deliver(), 0)
        self.assertEqual(self.run_hook.call_count, 2)

    def test_broadcast_independent_claims_and_crash_before_hook(self):
        for lane in ("lane", "other"):
            relay.subscribe("project", lane)
        self.send()
        self.assertIsNotNone(relay.claim("project", "lane"))
        self.assertIsNotNone(relay.claim("project", "other"))
        self.assertIsNone(relay.claim("project", "lane"))

    def launch(self, *args):
        process = subprocess.Popen([*self.command, *args], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(process.terminate)
        return process

    def test_status_is_read_only_even_after_an_ambiguous_dispatch(self):
        def status():
            process = self.launch("relay-status", "--json")
            return json.loads(process.communicate(timeout=5)[0])

        self.assertIsNone(status()["through"])
        self.assertFalse((self.home / "dark-factory").exists())
        self.send()
        self.assertIsNone(status()["through"])
        relay.subscribe("project", "lane")
        message = self.send()
        relay.claim("project", "lane")
        result = status()
        self.assertFalse(result["bound"])
        self.assertEqual(result["pending"], message["id"])
        self.assertIn("--notice " + message["id"], result["inbox"])
        self.assertIsNone(relay.claim("project", "lane"))
        self.assertEqual(len(channel.inbox("project", "lane")), 2)
        channel.ack("project", "lane", message["id"])
        self.assertIsNone(status()["pending"])

    def test_session_rotation_requires_previous_relay_to_stop(self):
        def check_binding(expected):
            process = self.launch("relay-status", "--json", "--require-bound")
            self.assertEqual(json.loads(process.communicate(timeout=5)[0])["bound"], expected)
            self.assertEqual(process.returncode, 0 if expected else 1)

        check_binding(False)
        args = ("relay", "--hook", "/bin/true")
        first = self.launch(*args)
        self.assertTrue(select.select([first.stdout], [], [], 5)[0])
        self.assertIn("Listening", first.stdout.readline())
        check_binding(True)
        with self.assertRaisesRegex(channel.ChannelError, "cannot bind"):
            relay.run("project", "lane", "/bin/true", {})
        first.terminate()
        first.wait(timeout=5)
        check_binding(False)
        second = self.launch(*args)
        self.assertTrue(select.select([second.stdout], [], [], 5)[0])
        self.assertIn("Listening", second.stdout.readline())

    def test_ranked_lead_keeps_lane_listener_and_recovers_early_blocker(self):
        self.send()  # A broadcast before the first escalation should stay in history.
        blocker = self.send(channel.PROJECT_OWNER)
        lane = self.launch("relay", "--hook", "/bin/true")
        self.assertTrue(select.select([lane.stdout], [], [], 5)[0])
        self.assertIn("Listening", lane.stdout.readline())
        candidates = ["lane=5", "offline=9"]
        self.assertEqual(relay.select_lead("project", candidates), {"action": "bind", "selected": "lane"})
        hook = self.home / "handler"
        hook.write_text("#!/bin/sh\ncat\necho\n")
        hook.chmod(0o700)
        lead = self.launch("relay", "--hook", str(hook), "--candidate", "lane=5", "--candidate", "offline=9")
        self.assertTrue(select.select([lead.stdout], [], [], 5)[0])
        self.assertIn("project/DF-orc-1", lead.stdout.readline())
        self.assertTrue(select.select([lead.stdout], [], [], 5)[0])
        self.assertEqual(json.loads(lead.stdout.readline())["id"], blocker["id"])
        self.assertTrue(relay.status("project", "lane")["bound"])
        self.assertEqual(relay.select_lead("project", candidates)["action"], "keep")
        lead.terminate()
        lead.wait(timeout=5)
        self.assertEqual(relay.select_lead("project", candidates)["action"], "restore")

    def test_selection_needs_a_unique_available_supervisor(self):
        def bound(project, lane):
            return {"bound": lane != channel.PROJECT_OWNER, "through": None}

        with patch.object(relay, "status", side_effect=bound), patch.object(relay.credit_wait, "status") as waits:
            waits.return_value = []
            for roster in ([], ["one=2", "two=2"]):
                self.assertEqual(relay.select_lead("project", roster)["action"], "ask")
            roster = ["one=2", "two=5"]
            self.assertEqual(relay.select_lead("project", roster)["selected"], "two")
            waits.side_effect = lambda project, lane: [{"scope": "supervisor" if lane == "two" else "worker"}]
            self.assertEqual(relay.select_lead("project", roster)["selected"], "one")
            for invalid in (["one=1", "one=2"], ["one=0"], ["one=high"], ["df-maintenance=1"]):
                with self.assertRaises(channel.ChannelError):
                    relay.select_lead("project", invalid)

    def test_real_watch_and_one_shot_waiter(self):
        hook = self.home / "handler"
        hook.write_text("#!/bin/sh\ncat\necho\n")
        hook.chmod(0o700)
        service = self.launch("relay", "--hook", str(hook))
        self.assertTrue(select.select([service.stdout], [], [], 10)[0])
        self.assertIn("Listening", service.stdout.readline())
        waiter = self.launch("inbox", "--wait", "--json")
        self.send("other")
        message = self.send()
        self.assertTrue(select.select([service.stdout], [], [], 10)[0])
        self.assertEqual(json.loads(service.stdout.readline())["id"], message["id"])
        self.assertEqual(json.loads(waiter.communicate(timeout=10)[0]), [message])
        channel.ack("project", "lane", message["id"])
        self.assertFalse(select.select([service.stdout], [], [], .2)[0])
