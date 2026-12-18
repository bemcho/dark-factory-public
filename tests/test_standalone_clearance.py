import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import approvals, channel, clearances, registry


class StandaloneStartTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.enterContext(patch("time.time", return_value=100))
        lead = channel.PROJECT_OWNER
        pin = "f" * 40
        request = approvals.request("demo", lead, "four", "job", "key", pin, ["file"], "Repair")
        self.receipt = request["id"]
        self.approve = lambda: approvals.finish("demo", self.receipt, "approved", "", expected=request)
        self.row = clearances.issue("demo", lead, "four", "job", "slot", "Check scope")
        path = Path(home) / "run"
        run = registry.run_identity(path)
        launch = "a" * 32
        self.args = [lead, self.row["id"], self.receipt, "other", run, launch]
        record = dict(id=run, path=str(path), project_id="other-job", project_group=dict(id="other"))
        self.enterContext(patch.object(registry.RunRegistry, "records", return_value=[record]))
        task = dict(id="job", workspace="/work", delivery=dict(expected_base=pin))
        self.spec = dict(id="other-job", project_group=dict(id="other"), inputs=dict(base_commit=pin),
                         tasks=[task], outcome="Repair under receipt " + self.receipt)
        event = dict(task_id="job", attempt_id="one", timestamp="1970-01-01T00:02:00+00:00")
        self.start = dict(id=launch, role="worker", phase="start", cwd="/work")
        self.process = dict(launch_id=launch, pid=42)
        self.events = [dict(event, type="claim", workspace="/work"),
                       dict(event, type="progress", launch=self.start),
                       dict(event, type="progress", process=self.process)]
        self.enterContext(patch.object(registry, "read_run", return_value=dict(project=self.spec, events=self.events)))

    def confirm(self):
        with patch("time.time", return_value=150):
            return clearances.confirm_standalone("demo", *self.args)

    def test_explicit_match(self):
        with self.assertRaises(channel.ChannelError):
            self.confirm()
        approved = self.approve()
        for index, wrong in enumerate(["four", "b"*32, "c"*32, "demo-four", "d"*64, "e"*32]):
            with self.subTest(index=index), patch("time.time", return_value=150), self.assertRaises(channel.ChannelError):
                clearances.confirm_standalone("demo", *self.args[:index], wrong, *self.args[index+1:])
        self.assertEqual(self.confirm()["status"], "started")
        self.assertEqual(approvals.listing("demo", ident=self.receipt), [approved])
        with self.assertRaises(channel.ChannelError):
            self.confirm()

    def test_approval_ahead_of_base_cannot_confirm_start(self):
        self.approve()
        self.spec["inputs"]["base_commit"] = "b" * 40
        self.spec["tasks"][0]["delivery"]["expected_base"] = "b" * 40
        with self.assertRaisesRegex(channel.ChannelError, "inputs.base_commit.*delivery.expected_base.*approval.revision"):
            self.confirm()
        self.assertEqual(clearances.listing("demo"), [self.row])

    def test_reject_mismatches(self):
        self.approve()
        for obj, change in [(self.spec, dict(outcome="Unlinked")),
                            (self.spec["inputs"], dict(base_commit="b"*40)),
                            (self.spec["tasks"][0], dict(id="wrong")),
                            (self.events[0], dict(timestamp="1970-01-01T00:01:40+00:00")),
                            (self.events[1], dict(timestamp="1970-01-01T00:03:00+00:00")),
                            (self.start, dict(role="reviewer")), (self.start, dict(cwd="/elsewhere")),
                            (self.events[2], dict(attempt_id="two")), (self.process, dict(pid=True)),
                            (self.process, dict(launch_id="b"*32))]:
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(channel.ChannelError):
                self.confirm()
        self.events.pop()
        with self.assertRaises(channel.ChannelError):
            self.confirm()
        self.assertEqual(clearances.listing("demo"), [self.row])
