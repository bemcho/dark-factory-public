"""Focused tests for semantic Codex progress published by df-launch."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from df_launch_progress import CodexProgress  # noqa: E402


class CodexProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.events = root / "events.jsonl"
        self.progress = root / "progress.json"
        self.monitor = CodexProgress(self.events, self.progress, started_at=100, stall_after=10)

    def event(self, value, *, newline=True):
        with self.events.open("ab") as stream:
            stream.write(json.dumps(value).encode() + (b"\n" if newline else b""))

    def read(self):
        return json.loads(self.progress.read_text())

    def test_capacity_retries_do_not_advance_progress_and_eventually_stall(self):
        self.event({"type": "error", "message": "Server overloaded; retrying request (attempt 2/5)"})
        self.event({"type": "error", "message": "Rate limit reached, retrying after backoff"})

        state = self.monitor.update(now=105)
        self.assertIsNone(state["last_progress_at"])
        self.assertFalse(state["stalled"])
        self.assertEqual(state["retry_count"], 2)
        self.assertIn("Rate limit", state["retry_reason"])

        state = self.monitor.update(now=111)
        self.assertTrue(state["stalled"])
        self.assertEqual(state["last_progress"], None)

    def test_real_work_clears_capacity_retry_and_resets_stall_clock(self):
        self.event({"type": "error", "message": "Capacity unavailable; retrying"})
        self.monitor.update(now=105)
        self.event({"type": "item.completed", "item": {
            "type": "command_execution", "command": "cargo test --locked", "exit_code": 0}})

        state = self.monitor.update(now=106)
        self.assertEqual(state["last_progress_at"], 106)
        self.assertEqual(state["last_progress"]["summary"], "cargo test --locked")
        self.assertIsNone(state["retry_reason"])
        self.assertEqual(state["retry_count"], 0)
        self.assertFalse(state["stalled"])

    def test_partial_json_line_is_processed_when_completed(self):
        self.event({"type": "item.started", "item": {"type": "command_execution", "command": "git status"}},
                   newline=False)
        state = self.monitor.update(now=102)
        self.assertIsNone(state["last_progress_at"])

        with self.events.open("ab") as stream:
            stream.write(b"\n")
        state = self.monitor.update(now=103)
        self.assertEqual(state["last_progress_at"], 103)
        self.assertEqual(state["last_progress"]["summary"], "git status")

    def test_progress_snapshot_replaces_atomically(self):
        self.monitor.update(now=101)
        self.assertEqual(self.read()["updated_at"], 101)
        self.assertEqual(list(self.progress.parent.glob(".progress-*")), [])


if __name__ == "__main__":
    unittest.main()
