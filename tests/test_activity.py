"""Verify dashboard reports using isolated channel and flow state."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from dark_factory import activity, channel
from dark_factory.monitor import MonitorHandler


class ActivityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "state"
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home)))
        self.clock = self.enterContext(patch.object(activity.time, "time", return_value=1000))
        self.handler = MonitorHandler.__new__(MonitorHandler)
        self.handler.local_host = Mock(return_value=True)
        self.handler.select_run = Mock(return_value="/api/flows")
        self.handler.json_response = Mock()

    def monitor(self):
        self.handler.json_response.reset_mock()
        self.handler.do_GET()
        self.handler.json_response.assert_called_once()
        status, data = self.handler.json_response.call_args.args
        self.assertEqual(status, 200)
        return data

    def test_reads_create_no_store_and_discover_future_report_only_projects(self):
        self.assertFalse(activity.clear("missing", "lead", "artist", "models"))
        self.assertEqual(self.monitor(), {"flows": [], "activity": []})
        self.assertFalse(self.home.exists())
        channel.send("legacy", "agent1", "lead", "Private channel text")
        self.assertEqual(self.monitor(), {"flows": [], "activity": []})

        first = activity.report("legacy", "lead", "artist", "models", "working", "Importing models")
        self.assertEqual(self.monitor(), {"flows": [], "activity": [first]})
        second = activity.report("new-project", "lead", "artist", "models", "planned", "Make a rig")
        self.assertEqual(self.monitor(), {"flows": [], "activity": [first, second]})
        self.assertEqual(channel.recent("new-project"), [])
        self.assertEqual(len(channel.recent("legacy")), 1)

    def test_ownership_refresh_expiry_and_clear(self):
        first = activity.report("project", "lead", "agent2", "models", "working", "Working")
        self.assertEqual(first, dict(project="project", lane="lead", owner="agent2", task="models",
                                     status="working", note="Working", updated=1000, expires=4600))
        second = activity.report("project", "agent2", "agent2", "models", "working", "Still working")
        self.assertFalse(activity.clear("project", "agent3", "agent2", "models"))
        self.clock.return_value = 1100
        updated = activity.report("project", "lead", "agent2", "models", "done", "Completed",
                                  ttl_minutes=1)
        self.assertEqual(updated["updated"], 1100)
        self.assertEqual(updated["expires"], 1160)
        self.assertCountEqual(activity.snapshot(), [updated, second])
        self.clock.return_value = 1160
        self.assertEqual(activity.snapshot(), [second])
        self.assertTrue(activity.clear("project", "agent2", "agent2", "models"))
        self.assertFalse(activity.clear("project", "agent2", "agent2", "models"))
        self.assertEqual(activity.snapshot(), [])

    def test_invalid_reports_leave_no_store(self):
        valid = dict(project="project", lane="lead", owner="agent2", task="models",
                     status="working", note="Preparing a scene")
        for update in (dict(project="../bad"), dict(lane="all"), dict(owner="a/b"),
                       dict(task="0" * 129), dict(status="approved"), dict(note=" "),
                       dict(note="invalid\nline"), dict(note="bidi override \u202e"),
                       dict(note="é" * 2049), dict(ttl_minutes=True), dict(ttl_minutes=0),
                       dict(ttl_minutes=481)):
            with self.subTest(update=update.keys()), self.assertRaises(channel.ChannelError):
                activity.report(**(valid | update))
        self.assertFalse(self.home.exists())

    def test_unavailable_channel_does_not_hide_other_projects_or_flows(self):
        activity.report("bad", "lead", "agent2", "models", "working", "Private to unavailable project")
        (self.home / "dark-factory/channels/bad.sqlite3").chmod(0o644)
        report = activity.report("ok", "lead", "agent2", "models", "waiting", "Awaiting import")
        flow = {"group": "ok-agent2", "assignments": ["check"]}
        with patch("dark_factory.monitor.flow_snapshot", return_value=[flow]):
            self.assertEqual(self.monitor(), {"flows": [flow], "activity": [report]})
