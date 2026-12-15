"""Exercise cleanup after an isolated worker dies ahead of its reader."""
from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

import isolated_walks
import test_lane


class ScratchRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.lane = test_lane.LaneTest()
        self.lane.setUp()
        self.addCleanup(self.lane.doCleanups)
        self.lane.env["DF_ISOLATED_WALKS"] = "1"
        self.lane.env.pop("PWQ_COMPLETION_HOOK", None)
        (self.lane.repo / ".gitignore").write_text("target/\n")
        (self.lane.repo / "asset").write_text("retained asset\n")
        self.phases = {
            "build": {"run": ["mkdir -p target; cp /bin/sh target/game"], "keep": ["target/game"]},
            "verify": {"needs": "build", "gpu_target": 90, "walk_slots": 1,
                       "walk_groups": [[0, 0]], "run": [], "keep": ["evidence/**"]},
        }

    def until(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.02)
        self.fail("timed out waiting for isolated reader")

    def test_interrupted_worker_defers_cleanup_until_reader_exits(self):
        self.phases["verify"]["run"] = [
            'test "/proc/$$/fd/$PWQ_LANE_FD" -ef "$PWQ_TREE/.." || exit 1; '
            'touch "$PWQ_OUT/ready"; '
            'for attempt in $(seq 500); do test ! -f "$PWQ_OUT/release" || break; sleep .02; done; '
            'cat asset > "$PWQ_OUT/proof"'
        ]
        self.lane.commit({"phases": self.phases})
        command = self.lane.root / "unit-arguments"
        (self.lane.root / "bin/systemd-run").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{command}"\n')
        data = self.lane.submit("verify")
        self.assertIn(f'"_finish" "{data["id"]}"', command.read_text())
        job = Path(data["job"])
        out = job / "out"
        worker = subprocess.Popen([sys.executable, "-B", test_lane.FIXTURE, test_lane.CLI, "_run", data["id"]],
                                  cwd=self.lane.repo, env=self.lane.env)
        try:
            self.until((out / "ready").is_file)
            (scratch,) = job.glob("playtest-*")
            worker.kill()
            worker.wait(timeout=5)
            self.lane.cli("_finish", data["id"])
            self.assertTrue((scratch / "tree/asset").exists())
            (out / "release").touch()
            self.until((out / "proof").is_file)

            def unlocked():
                with ExitStack() as opened:
                    fd = isolated_walks.open_directory(scratch, opened)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False
                return True

            self.until(unlocked)
            self.lane.finish(self.lane.submit("build"))
            self.assertFalse(scratch.exists())
            self.assertEqual((out / "proof").read_text(), "retained asset\n")
            self.assertEqual(json.loads((job / "job.json").read_text())["state"], "interrupted")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)
            if out.is_dir():
                (out / "release").touch()

    def test_unpublished_evidence_and_unmarked_scratch_are_preserved(self):
        job = self.lane.root / ("a" * 32)
        job.mkdir()
        (job / "job.json").write_text(json.dumps({
            "id": job.name, "driver": "commands", "kind": "verify", "isolated_walks": True, "phases": self.phases,
        }))
        legacy = job / "playtest-unmarked"
        legacy.mkdir()
        outside = self.lane.root / "private-data"
        outside.mkdir(mode=0o700)
        (outside / isolated_walks.LEASE_MARKER).touch()
        (job / "playtest-escape").symlink_to(outside, target_is_directory=True)
        with isolated_walks.leased_scratch(job, ["evidence/**"]) as (scratch, _):
            unpublished = scratch / "tree/evidence/nested/proof"
            unpublished.parent.mkdir(parents=True)
            unpublished.write_text("partial evidence")
        self.assertEqual(isolated_walks.reclaim_job(job), 0)
        evidence = job / "out/evidence/nested/proof"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("partial evidence")
        self.assertEqual(isolated_walks.reclaim_job(job), 1)
        self.assertFalse(scratch.exists())
        self.assertTrue(evidence.exists() and legacy.exists())
        self.assertTrue(outside.is_dir())
