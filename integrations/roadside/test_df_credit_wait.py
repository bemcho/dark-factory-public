import os
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import channel, channel_relay, credit_wait as credit


class CreditTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.clock = self.enterContext(patch.object(credit.time, "time", return_value=1000))
        self.args = ("project", "agent2", "supervisor", "1970-01-01T01:00:00+00:00", "agent1")

    def test_estimate_retries_and_ack(self):
        row = credit.schedule(*self.args, estimate=True)
        self.assertEqual(row, credit.schedule(*self.args, estimate=True))
        self.clock.return_value = 3599
        self.assertEqual(credit.process("project"), 1)
        self.assertEqual(channel.recent("project"), [])
        self.clock.return_value = 3600
        credit.process("project")
        channel_relay.subscribe("project", "other")
        credit.process("project")
        notice, = channel.recent("project")
        self.assertEqual(notice["to"], "agent2")
        channel.ack("project", "agent2", notice["id"])
        self.clock.return_value += 700
        credit.process("project")
        self.assertEqual(credit.status("project", "agent2"), [])
        self.assertEqual(len(channel.recent("project")), 1)

    def test_short_wait_and_unanswered_backup(self):
        self.clock.return_value = 3500
        credit.schedule(*self.args)
        self.assertFalse(channel.recent("project"))
        self.clock.return_value = 3700
        credit.process("project")
        self.clock.return_value = 4299
        self.assertEqual(credit.process("project"), 1)
        self.clock.return_value += 1
        credit.process("project")
        credit.process("project")
        self.assertEqual([m["to"] for m in channel.recent("project")], ["agent2", "agent1"])

    def test_provider_rejection_replaces_estimate_once(self):
        credit.schedule(*self.args, estimate=True)
        event = dict(type="assistant", isApiErrorMessage=True, apiError="usage_limit_reached",
                     apiErrorStatus=429, quotaLimits=dict(status="rejected", resetsAt=5000))
        for change in (dict(type="user"), dict(isApiErrorMessage=False), dict(apiError="overload"),
                       dict(quotaLimits=dict(status="allowed", resetsAt=5000))):
            credit.observe_claude(*self.args[:3], event | change, "agent1")
        self.assertFalse(channel.recent("project"))
        for _ in range(2):
            credit.observe_claude(*self.args[:3], event, "agent1")
        row, = credit.status("project", "agent2")
        self.assertEqual(row["reset"], 5000)
        self.assertFalse(row["estimate"])
        self.assertEqual([m["to"] for m in channel.recent("project")], ["agent1"])

    def test_clear_and_invalid_times(self):
        row = credit.schedule(*self.args)
        with self.assertRaises(channel.ChannelError):
            credit.clear("project", "agent1", row["id"])
        credit.clear("project", "agent2", row["id"])
        for until in ("1970-01-01T01:00:00", "1970-01-01T00:01:00Z", "bad"):
            with self.assertRaises(channel.ChannelError):
                credit.schedule(*self.args[:3], until)
        self.clock.return_value = 5000
        credit.process("project")
        self.assertFalse(channel.inbox("project", "agent2"))

    def test_watch_session_and_heartbeat(self):
        import json
        from pathlib import Path
        from df_heartbeat import snapshot
        home = Path(os.environ["XDG_STATE_HOME"])
        path = home / "bound.jsonl"
        event = dict(type="assistant", sessionId="bound", isApiErrorMessage=True,
                     apiError="usage_limit_reached", apiErrorStatus=429,
                     quotaLimits=dict(status="rejected", resetsAt=5000))
        path.write_text(json.dumps(event | dict(sessionId="other")) + "\n" + json.dumps(event)[:20])

        def wake(*args):
            if path.stat().st_size < 2 * len(json.dumps(event)):
                self.assertFalse(credit.status("project", "agent2"))
                with path.open("a") as stream:
                    stream.write(json.dumps(event)[20:] + "\n")
                return
            raise InterruptedError

        with patch("select.select", side_effect=wake), self.assertRaises(InterruptedError):
            credit.watch_claude("project", "agent2", str(path), "agent1")
        beat = snapshot(dict(group="project-agent2", jobs={}), dict(jobs=[], lane="agent2", cap=1), {})
        self.assertIn("credit reported reset", beat["summary"])
        self.assertEqual(beat["credit_waits"][0]["reset"], 5000)
