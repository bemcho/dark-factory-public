"""Read-only monitor view of opt-in flow state and launch progress."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from dark_factory.monitor import FLOW_JSON_LIMIT, flow_snapshot


class FlowSnapshotTests(unittest.TestCase):
    def test_pending_schedule_is_separate_from_assigned_work_and_private_notes(self):
        from dark_factory import channel, clearances
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, XDG_STATE_HOME=home):
            (Path(home) / "dark-factory").mkdir(mode=0o700)
            for name in ("sample-agent3", "sample-agent4"):
                lane = Path(home) / "dark-factory/flows" / name
                lane.mkdir(parents=True)
                (lane / "state.json").write_text(json.dumps(dict(group=name, jobs={})))
                beat = dict(event="heartbeat", group=name, timestamp=int(time.time()), manifest_job_ids=[])
                (lane / "heartbeat.json").write_text(json.dumps(beat))
            row = clearances.issue("sample", channel.PROJECT_OWNER, "agent4", "tide", "slot", "private scope")
            other, target = flow_snapshot()
            self.assertEqual(other["pending_clearances"], [])
            self.assertEqual(target["assignments"], [])
            self.assertEqual(target["pending_clearances"], [{"job": "tide", "acknowledged": False}])
            self.assertNotIn("private scope", json.dumps(target))
            channel.ack("sample", "agent4", row["id"])
            self.assertTrue(flow_snapshot()[1]["pending_clearances"][0]["acknowledged"])
            clearances.finish("sample", row["id"], "withdrawn", actor=channel.PROJECT_OWNER)
            self.assertFalse(flow_snapshot()[1]["pending_clearances"])

    def test_large_lane_only_attributes_fresh_manifest_jobs(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, XDG_STATE_HOME=home):
            lane = Path(home) / "dark-factory/flows/sample-agent1"
            lane.mkdir(parents=True)
            jobs = {"current": {"phase": "working"}, "old": {"phase": "ready"},
                    "held": {"phase": "blocked"}, "done": {"phase": "verified"}}
            state = lane / "state.json"
            state.write_text(json.dumps(dict(jobs=jobs, history="x" * FLOW_JSON_LIMIT)))
            beat = dict(event="heartbeat", group=lane.name, timestamp=int(time.time()),
                        manifest_job_ids=["current", "held", "done"],
                        main_sync=dict(conflict=True, reason="private details"))
            heartbeat = lane / "heartbeat.json"
            heartbeat.write_text(json.dumps(beat))
            flow, = flow_snapshot()
            self.assertEqual(flow["assignments"], ["current", "held"])
            self.assertEqual(flow["controller_heartbeat"], beat["timestamp"])
            self.assertTrue(flow["sync_conflict"])
            self.assertNotIn("private details", json.dumps(flow))
            self.assertEqual(len(flow["jobs"]), 4)
            heartbeat.write_text(json.dumps(dict(beat, manifest_job_ids=None)))
            flow, = flow_snapshot()
            self.assertIsNone(flow["assignments"])
            self.assertEqual(flow["controller_heartbeat"], beat["timestamp"])
            for stale in (dict(beat, timestamp=1), dict(beat, group="other"),
                          dict(beat, timestamp=beat["timestamp"] + 3600)):
                heartbeat.write_text(json.dumps(stale))
                flow, = flow_snapshot()
                self.assertIsNone(flow["assignments"])
                self.assertIsNone(flow["controller_heartbeat"])
            heartbeat.write_text(json.dumps(beat))
            with state.open("ab") as stream:
                stream.truncate(17 * FLOW_JSON_LIMIT)
            self.assertEqual(flow_snapshot()[0]["state_unavailable"], True)

    def test_attempt_limit_reports_next_action_without_review_text(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, XDG_STATE_HOME=home):
            lane = Path(home) / "dark-factory/flows/sample"
            lane.mkdir(parents=True)
            record = dict(phase="blocked", attempt=3, revision="a" * 40, feedback="private",
                          reason="review requested repair; retry limit reached")
            (lane / "state.json").write_text(json.dumps(dict(jobs={"job": record})))
            job, = flow_snapshot()[0]["jobs"]
            self.assertIn("successor", job["wait_reason"])
            self.assertIn("3", job["wait_reason"])
            self.assertNotIn("private", json.dumps(job))

    def test_hold_details_and_age(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, XDG_STATE_HOME=home):
            state = Path(home) / "dark-factory/flows/sample"
            state.mkdir(parents=True)
            wait = dict(phase="ready", reason="manifest blocker present", since=99,
                        hold=dict(by="agent2", reason="reserve file", until="peer stages"))
            record = dict(group="sample", jobs={"task": {"phase": "ready"}},
                          scheduler=dict(waiting_jobs={"task": wait}))
            path = state / "state.json"
            path.write_text(json.dumps(record))
            job, = flow_snapshot()[0]["jobs"]
            self.assertIn("agent2 · reserve file · until peer stages", job["wait_reason"])
            self.assertEqual(job["wait_since"], 99)

            del wait["hold"]
            wait["hold_note"] = "No hold owner, reason or release condition recorded. Request a hold review."
            path.write_text(json.dumps(record))
            job, = flow_snapshot()[0]["jobs"]
            self.assertEqual(job["wait_reason"], f"manifest blocker present · {wait['hold_note']}")
            self.assertEqual(job["wait_since"], 99)

    def test_reads_df_flow_state_and_codex_progress_without_raw_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state" / "dark-factory" / "flows" / "sample"
            state.mkdir(parents=True)
            (state / "state.json").write_text(json.dumps({
                "group": "sample", "integration": str(root / "integration"),
                "worktree_root": str(root / "project-worktrees"),
                "refill": {"ready": 2, "threshold": 3, "status": "retry", "created": 100, "id": "secret"},
                "scheduler": {"waiting_jobs": {
                    "first": {"phase": "ready", "reason": "outdated wait"},
                    "second": {"phase": "repair", "reason": "waiting for repair checkout ownership", "since": 99},
                }},
                "target": "integration", "jobs": {
                    "first": {"phase": "verified", "reason": "", "updated": 100,
                              "attempt": 1, "revision": "abc"},
                    "second": {"phase": "repair", "reason": "private failure details", "updated": 101,
                               "attempt": 2, "revision": "def", "in_flight": "repair",
                               "run_name": "second-retry-2"},
                },
            }))
            reports = root / "project-worktrees" / "reports"
            launch = reports / "launch-second-retry-2-attempt2-123456-test"
            launch.mkdir(parents=True)
            (launch / "progress.json").write_text(json.dumps({
                "schema": 1, "runtime": "codex", "updated_at": 1765533600.0,
                "last_progress_at": 1765533600.0,
                "last_progress": {"type": "item.completed", "item_type": "command_execution",
                                  "summary": "private command and arguments"},
                "stalled": False, "retry_reason": "private retry message", "retry_count": 0,
            }))
            for unrelated in (
                reports / "launch-second-retry-2-other-attempt2-123456-test",
                root / "worktrees" / "reports" / "launch-second-retry-2-attempt2-123456-test",
            ):
                unrelated.mkdir(parents=True)
                (unrelated / "progress.json").write_text(json.dumps({
                    "last_progress_at": 1765533700.0, "last_progress": {"type": "turn.completed"},
                }))
            (launch / "events.jsonl").write_text(json.dumps({
                "type": "item.completed", "message": "private raw event log message",
            }) + "\n")
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"),
                                         "DF_WT": str(root / "worktrees")}):
                with patch.object(Path, "glob", autospec=True, side_effect=Path.glob) as scan:
                    flows = flow_snapshot()
                scan.assert_called_once_with(reports, "launch-*")
            self.assertEqual(flows[0]["refill"], {"ready": 2, "threshold": 3, "status": "retry", "created": 100})
            self.assertEqual(flows[0]["throughput"], {"verified": 1, "total": 2})
            self.assertEqual(flows[0]["jobs"][1]["phase"], "repair")
            self.assertEqual(flows[0]["jobs"][1]["attempt"], 2)
            self.assertEqual(flows[0]["last_activity"], {
                "job": "second", "item_type": "command_execution", "timestamp": 1765533600.0,
            })
            serialized = json.dumps(flows)
            for private_text in ("private failure", "private command", "private retry", "private raw"):
                self.assertNotIn(private_text, serialized)
            self.assertNotIn("wait_reason", flows[0]["jobs"][0])
            self.assertEqual(flows[0]["jobs"][1]["wait_reason"], "waiting for repair checkout ownership")
            self.assertEqual(flows[0]["jobs"][1]["wait_since"], 99)
            self.assertNotIn("reason", flows[0]["jobs"][1])
            self.assertNotIn("depends_on", flows[0]["jobs"][1])

    def test_only_structured_current_upstream_pins_are_visible(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
            root = Path(directory) / "dark-factory/flows/sample-agent2"
            root.mkdir(parents=True)
            edge = dict(source="agent1/start", revision="a" * 40, status="verifying")
            (root / "state.json").write_text(json.dumps({
                "jobs": {"held": {"phase": "ready"}, "old": {"phase": "verified"}},
                "upstream": {"held": [edge | dict(private="secret"), edge | dict(status="secret"), None],
                             "old": [edge]}}))
            self.assertEqual(flow_snapshot()[0]["upstream"], [edge | dict(job="held")])

    def test_cross_lane_cycle_does_not_mark_a_downstream_waiter(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"XDG_STATE_HOME": directory}):
            for lane, source in ((1, 2), (2, 1), (3, 1)):
                root = Path(directory) / f"dark-factory/flows/sample-agent{lane}"
                root.mkdir(parents=True)
                edge = dict(source=f"agent{source}/job", revision="a" * 40, status="ready")
                (root / "state.json").write_text(json.dumps({
                    "jobs": {"job": {"phase": "ready"}}, "upstream": {"job": [edge]}}))
            self.assertEqual([row["upstream"][0].get("cycle", False) for row in flow_snapshot()],
                             [True, True, False])

    def test_missing_state_is_empty_and_frontend_is_wired(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                "XDG_STATE_HOME": directory, "DF_WT": directory}):
            self.assertEqual(flow_snapshot(), [])
        base = Path(__file__).parents[1] / "dark_factory" / "static"
        self.assertIn(b'id="flow-jobs"', (base / "index.html").read_bytes())
        self.assertIn(b"renderFlows", (base / "roadside.js").read_bytes())
        self.assertIn(b"/api/flows", (base / "monitor.js").read_bytes())

    def test_progress_file_heartbeat_is_not_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state" / "dark-factory" / "flows" / "sample"
            state.mkdir(parents=True)
            (state / "state.json").write_text(json.dumps({
                "group": "sample", "jobs": {"worker": {"phase": "working"}},
            }))
            launch = root / "worktrees" / "reports" / "launch-worker-attempt1-123456-test"
            launch.mkdir(parents=True)
            (launch / "progress.json").write_text(json.dumps({
                "schema": 1, "runtime": "codex", "updated_at": 120,
                "last_progress_at": None, "last_progress": None,
                "stalled": False, "retry_reason": "private retry message", "retry_count": 1,
            }))
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"),
                                         "DF_WT": str(root / "worktrees")}):
                self.assertIsNone(flow_snapshot()[0]["last_activity"])

    def test_oversized_progress_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state" / "dark-factory" / "flows" / "sample"
            state.mkdir(parents=True)
            (state / "state.json").write_text(json.dumps({
                "group": "sample", "jobs": {"worker": {"phase": "working"}},
            }))
            launch = root / "worktrees" / "reports" / "launch-worker-attempt1-123456-test"
            launch.mkdir(parents=True)
            (launch / "progress.json").write_bytes(b" " * (FLOW_JSON_LIMIT + 1))
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"),
                                         "DF_WT": str(root / "worktrees")}):
                self.assertIsNone(flow_snapshot()[0]["last_activity"])


if __name__ == "__main__":
    unittest.main()
