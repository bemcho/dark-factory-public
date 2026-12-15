"""Stalled-attempt detection: a worker that never started or died must show, not look like one at work."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dark_factory.registry import RunCatalog, RunRegistry
from dark_factory.state import RunStore
from dark_factory.watch import stalled_attempts, with_attention, write_heartbeat


def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_dir = self.root / "run"
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.root / "state")}
        project = self.root / "project.json"
        project.write_text(json.dumps({
            "id": "watch-pilot", "name": "Watch Pilot", "outcome": "Stalls show", "revision": "1",
            "inputs": {}, "scope": "local fixture only", "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "work", "depends_on": [], "checks": ["done"], "workspace": str(self.root / "work"),
                       "artifacts": ["out.txt"],
                       "delivery": {"adapter": "files", "source": str(self.root / "draft"),
                                    "destination": str(self.root / "final"), "expected_base": None}}],
        }))
        self.cli("init", str(project))
        self.store = RunStore(self.run_dir)

    def cli(self, *args, run_dir=None):
        return subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir", str(run_dir or self.run_dir), *args],
                              capture_output=True, text=True, env=self.env)

    def record(self, event):
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        done = self.cli("record", str(path))
        self.assertEqual(done.returncode, 0, done.stderr)

    def claim(self, **extra):
        self.record({"type": "claim", "task_id": "work", "attempt_id": "a1", "worker": "worker-work", **extra})

    def later(self, minutes):
        return datetime.now(timezone.utc) + timedelta(minutes=minutes)

    def test_a_quiet_running_attempt_stalls_after_the_threshold_and_not_before(self):
        self.claim()
        self.assertEqual(stalled_attempts(self.store, now=self.later(19), stale_after=1200), [])
        [stalled] = stalled_attempts(self.store, now=self.later(21), stale_after=1200)
        self.assertEqual((stalled["task_id"], stalled["attempt_id"], stalled["worker"]), ("work", "a1", "worker-work"))
        self.assertIn("no journal event since", stalled["reason"])

    def test_a_progress_line_restarts_the_clock(self):
        self.claim()
        self.record({"type": "progress", "task_id": "work", "attempt_id": "a1", "message": "still at it"})
        self.assertEqual(stalled_attempts(self.store, now=self.later(10), stale_after=1200), [])

    def test_a_worker_process_that_is_gone_stalls_at_once(self):
        pid = dead_pid()
        self.claim(process={"pid": pid, "runtime": "pi"})
        [stalled] = stalled_attempts(self.store, stale_after=1200)
        self.assertEqual((stalled["kind"], stalled["pid"]), ("gone", pid))
        self.assertIn("is gone", stalled["reason"])

    def beat(self, **fields):
        done = self.cli("heartbeat", "work", "a1", *[arg for k, v in fields.items() for arg in (f"--{k.replace('_', '-')}", str(v))])
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def iso(self, minutes=0):
        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(timespec="seconds")

    def kinds(self, minutes=0):
        return [entry["kind"] for entry in stalled_attempts(self.store, now=self.later(minutes), stale_after=1200)]

    def test_a_heartbeat_with_a_live_process_and_fresh_output_is_all_clear(self):
        self.claim()
        self.beat(pid=os.getpid(), runtime="pi", activity_at=self.iso())
        self.assertEqual(self.kinds(), [])
        # beats are files, not journal events: the journal does not grow
        self.assertEqual(len(self.store.snapshot()["events"]), 2)
        self.assertTrue((self.run_dir / "heartbeats" / "a1.json").is_file())

    def test_a_worker_that_died_without_a_word_is_gone(self):
        self.claim()
        self.beat(pid=dead_pid(), runtime="codex", activity_at=self.iso())
        self.assertEqual(self.kinds(), ["gone"])

    def test_a_worker_that_ended_is_exited_with_its_code(self):
        self.claim()
        self.beat(pid=dead_pid(), exit_code=0, activity_at=self.iso())
        [entry] = stalled_attempts(self.store, stale_after=1200)
        self.assertEqual(entry["kind"], "exited")
        self.assertIn("code 0", entry["reason"])

    def test_a_progress_note_after_the_exit_acknowledges_it(self):
        catalog = RunCatalog(RunRegistry(self.root / "state"), self.run_dir)

        def card():
            [run] = catalog.describe()["runs"]
            return run["tasks"][0]

        self.claim(process={"pid": os.getpid()})
        self.assertNotIn("heartbeat", card())
        self.beat(pid=dead_pid(), exit_code=7, activity_at=self.iso())
        self.assertEqual(self.kinds(), ["exited"])
        task = json.loads(self.cli("status").stdout)["tasks"]["work"]
        self.assertEqual(task["heartbeat"], "stopped")
        self.assertIn("exited with code 7", card()["stall_reason"])
        self.assertEqual(self.cli("watch").returncode, 3)
        self.record({"type": "progress", "task_id": "work", "attempt_id": "a1", "message": "report collected"})
        journal = self.store.journal.read_bytes()
        status = json.loads(self.cli("status").stdout)
        self.assertNotIn("attention", status)
        self.assertEqual(status["tasks"]["work"], task | {"awaiting_supervisor": True})
        self.assertEqual(self.cli("watch").returncode, 0)
        self.assertEqual((card()["status"], card()["heartbeat"]), ("running", "stopped"))
        self.assertIs(card()["awaiting_supervisor"], True)
        self.assertNotIn("stall_reason", card())
        self.beat(pid=os.getpid(), runtime="pi", activity_at=self.iso(-20))
        self.assertEqual(card()["heartbeat"], "unhealthy")
        self.assertNotIn("awaiting_supervisor", card())
        self.assertIn("nothing produced", card()["stall_reason"])
        self.beat(pid=os.getpid(), runtime="pi", activity_at=self.iso())
        self.assertEqual(card()["heartbeat"], "healthy")
        self.assertNotIn("stall_reason", card())
        self.assertEqual(self.store.journal.read_bytes(), journal)

    def test_missing_report_stays_visible_through_unrelated_events(self):
        catalog = RunCatalog(RunRegistry(self.root / "state"), self.run_dir)
        self.claim()
        write_heartbeat(self.store, "a1", pid=os.getpid(), launch_id="first",
                        exit_code=0, completion="missing-report")
        attempt = {"task_id": "work", "attempt_id": "a1"}
        unrelated = [
            {"type": "annotate_worker_model", "actor": "supervisor", "model": "fixture",
             "reason": "Verified model"},
            {"type": "progress", "message": "Historical note", "backfill": True},
            {"type": "progress", "message": "Worker started",
             "process": {"pid": os.getpid(), "launch_id": "second"}},
            {"type": "progress", "message": "Report from another launch",
             "launch": {"id": "second", "role": "reviewer", "phase": "end", "outcome": "exited",
                        "exit_code": 0, "seconds": 1, "completion": "reported", "report": "/fixture-report.md"}},
        ]
        for event in unrelated:
            with self.subTest(event=event):
                self.record(attempt | event)
                self.assertEqual(self.cli("watch").returncode, 3)
                task = catalog.describe()["runs"][0]["tasks"][0]
                self.assertIn("without a nonempty result report", task["stall_reason"])
                self.assertNotIn("awaiting_supervisor", task)

        self.record(attempt | {"type": "progress", "message": "Missing report verified. Will retry.",
                               "process": {"pid": os.getpid()}})
        task = catalog.describe()["runs"][0]["tasks"][0]
        self.assertIs(task["awaiting_supervisor"], True)
        self.assertNotIn("stall_reason", task)
        write_heartbeat(self.store, "a1", pid=os.getpid(), launch_id="retry", activity_at=self.iso())
        task = catalog.describe()["runs"][0]["tasks"][0]
        self.assertEqual(task["heartbeat"], "healthy")
        self.assertNotIn("awaiting_supervisor", task)

    def test_a_relaunch_on_the_same_attempt_does_not_inherit_the_old_exit(self):
        self.claim()
        self.beat(pid=dead_pid(), exit_code=0, activity_at=self.iso())
        self.beat(pid=os.getpid(), runtime="codex", activity_at=self.iso())
        beat = json.loads((self.run_dir / "heartbeats" / "a1.json").read_text())
        self.assertNotIn("exit_code", beat)
        self.assertEqual(self.kinds(), [])

    def test_a_quiet_claude_process_with_a_result_is_still_outstanding(self):
        self.claim()
        write_heartbeat(self.store, "a1", pid=os.getpid(), runtime="claude", result_seen=True, activity_at=self.iso(-20))
        self.assertEqual(self.kinds(), ["finished-lingering"])
        self.assertEqual(self.kinds(minutes=1), ["silent"])
        write_heartbeat(self.store, "a1", pid=os.getpid(), runtime="claude", launch_id="retry", activity_at=self.iso(-20))
        self.assertEqual(self.kinds(), ["hung"])

    def test_a_live_worker_that_produces_nothing_is_hung(self):
        self.claim()
        self.beat(pid=os.getpid(), activity_at=self.iso(-20))
        self.assertEqual(self.kinds(), ["hung"])
        self.beat(pid=os.getpid(), activity_at=self.iso())  # it speaks again
        self.assertEqual(self.kinds(), [])

    def test_beats_that_stop_mean_the_launcher_or_the_machine_is_gone(self):
        self.claim()
        self.beat(pid=os.getpid(), activity_at=self.iso())
        self.assertEqual(self.kinds(minutes=0.2), [])  # 12 s: within BEAT_LATE (30 s)
        self.assertEqual(self.kinds(minutes=1), ["silent"])

    def test_a_heartbeat_for_an_unknown_task_is_refused(self):
        done = self.cli("heartbeat", "nope", "a1", "--pid", "1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Unknown task", done.stderr)

    def test_a_live_worker_process_does_not_stall_until_the_journal_is_quiet(self):
        self.claim(process={"pid": os.getpid()})
        self.assertEqual(stalled_attempts(self.store, stale_after=1200), [])
        self.assertTrue(stalled_attempts(self.store, now=self.later(30), stale_after=1200))

    def test_the_newest_process_on_record_is_the_one_checked(self):
        self.claim(process={"pid": dead_pid()})
        self.record({"type": "progress", "task_id": "work", "attempt_id": "a1", "message": "restarted",
                     "process": {"pid": os.getpid()}})
        self.assertEqual(stalled_attempts(self.store, stale_after=1200), [])

    def test_nothing_that_is_not_running_is_flagged(self):
        self.assertEqual(stalled_attempts(self.store, now=self.later(600)), [])  # pending, never claimed
        self.claim()
        self.record({"type": "cancel", "task_id": "work", "attempt_id": "a1", "reason": "stopped",
                     "confirmed_stopped": True})
        self.assertEqual(stalled_attempts(self.store, now=self.later(600)), [])

    def test_status_gains_attention_only_while_something_has_stopped(self):
        self.claim(process={"pid": dead_pid()})
        status = json.loads(self.cli("status").stdout)
        self.assertEqual([entry["task_id"] for entry in status["attention"]], ["work"])
        self.record({"type": "progress", "task_id": "work", "attempt_id": "a1", "message": "back",
                     "process": {"pid": os.getpid()}})
        self.assertNotIn("attention", json.loads(self.cli("status").stdout))
        self.assertNotIn("attention", with_attention(self.store, {"tasks": {}}))

    def test_the_watch_command_exits_3_when_something_stopped(self):
        self.claim(process={"pid": dead_pid()})
        done = self.cli("watch")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(json.loads(done.stdout)[0]["task_id"], "work")
        self.record({"type": "progress", "task_id": "work", "attempt_id": "a1", "message": "alive again",
                     "process": {"pid": os.getpid()}})
        done = self.cli("watch")
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, []))
        self.assertEqual(self.cli("watch", "--stale-after", "0").returncode, 3)

    def test_all_runs_looks_at_every_registered_run(self):
        self.claim(process={"pid": dead_pid()})
        self.assertEqual(self.cli("register", "--allow-temp").returncode, 0)
        done = self.cli("watch", "--all-runs", run_dir=self.root / "nowhere")
        self.assertEqual(done.returncode, 3, done.stderr)
        [entry] = json.loads(done.stdout)
        self.assertEqual(entry["run"], str(self.run_dir.resolve()))


if __name__ == "__main__":
    unittest.main()
