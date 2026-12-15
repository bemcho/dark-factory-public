"""Verify the commands driver and walker share the configured concurrency cap."""

import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from test_gpu_admission import FAKE_TOOL, QUEUE, WALK


WORKER = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from drivers import commands

tree, job = map(Path, sys.argv[1:3])
config = json.loads(sys.argv[3])
commands.actions(config)
data = commands.validate(SimpleNamespace(command_args=[]), config, tree)
data["kind"] = "verify"
data["log"] = str(job / "test.log")
commands.perform(data, tree, job, job / "job.json", commands.prepare(data, tree, job))
"""


class WalkSlotsTest(unittest.TestCase):
    def test_grouped_walks_overlap_up_to_project_cap(self):
        for configured, limit in ((None, 3), (1, 1), (2, 2), (4, 4), (8, 8)):
            with self.subTest(walk_slots=configured), tempfile.TemporaryDirectory() as directory:
                self.check_overlap(Path(directory), configured, limit)

    def test_shared_limit_holds_fifth_walk_until_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "state").mkdir(mode=0o700)
            (root / "state/dark-factory").mkdir(mode=0o700)
            (root / "state/dark-factory/walk-slots").write_text("4\n")
            self.check_overlap(root, 8, 4)

    def check_overlap(self, root, configured, limit):
        tree = root / "snapshot"
        playtest = tree / "target/playtest"
        playtest.mkdir(parents=True)
        job = root / "job"
        job.mkdir()
        shim = root / "fake-tool"
        shim.write_text(f"#!{sys.executable}\n{FAKE_TOOL}")
        shim.chmod(0o755)
        for name in ("Xvfb", "nvidia-smi", "awk", "pgrep", "fake-xlib-python"):
            (root / name).symlink_to(shim)
        (playtest / "demogame").symlink_to(shim)
        (root / "capture.sh").touch(mode=0o755)
        (root / "xinput.py").touch()
        (root / "telemetry").write_text("25, 14336, 16384\n")
        (root / "ram").write_text("64\n")
        env = dict(PATH=f"{root}:/usr/bin:/bin", HOME=str(Path.home()),
                   X11_APP_SCREENSHOT=str(root), FIXTURE=str(root),
                   XDG_RUNTIME_DIR=str(root), XDG_STATE_HOME=str(root / "state"),
                   XLIB_PYTHON=str(root / "fake-xlib-python"), PYTHONPATH=str(QUEUE),
                   PYTHONDONTWRITEBYTECODE="1", PWQ_WALK_SLOTS="4")

        runs = []
        outputs = []
        # Queue one extra group to check that it waits for an active walk to exit.
        for index in range(limit + 1):
            tag = f"fixture-{index}"
            out = playtest / f"walk-{tag}"
            outputs.append(out)
            (root / f"{out.name}.ready").touch()
            walker = shlex.join([str(WALK), "-t", tag, "-T", "45", "-f"])
            runs.append(f'test "$PWQ_WALK_SLOTS" = {limit} && '
                        f'touch "$PWQ_OUT/invoked-{index}" && '
                        f'FIXTURE_OUT={shlex.quote(str(out))} {walker}'
                        ' -c "$PWQ_TREE" -b target/playtest/demogame')
        verify = dict(run=runs, walk_groups=[[i, i] for i in range(len(runs))], gpu_target=90,
                      keep=["target/playtest/walk-*/frames.csv"])
        if configured is not None:
            verify["walk_slots"] = configured
        config = {"env": {"PWQ_WALK_SLOTS": "5"}, "phases": {"verify": verify}}
        log = job / "test.log"
        with log.open("w") as stream:
            worker = subprocess.Popen([sys.executable, "-B", "-c", WORKER, tree, job, json.dumps(config)],
                                      env=env, stdout=stream, stderr=stream, start_new_session=True)
        try:
            lock = root / "roadside-walk-internal.lock"
            warmed = set()
            active = []
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and worker.poll() is None:
                # Backdate the fake game's readiness to skip the GPU warmup delay.
                for slot in root.glob(f"{lock.name}.slot-*"):
                    if slot not in warmed and slot.stat().st_size:
                        slot.write_text("0\n")
                        warmed.add(slot)
                active = [out for out in outputs if (out / "started.json").is_file()]
                if len(active) >= limit:
                    break
                time.sleep(.025)
            self.assertEqual(len(active), limit, log.read_text())
            self.assertEqual(len(list((job / "out").glob("invoked-*"))), limit, log.read_text())
            self.assertEqual(active, outputs[:limit])

            infos = [json.loads((out / "started.json").read_text()) for out in active]
            self.assertEqual(len({info["display"] for info in infos}), limit)
            self.assertEqual({tuple(info["locks"]) for info in infos},
                             {(str(lock), f"{lock}.slot-{index}") for index in range(limit)})
            for out, info in zip(active, infos):
                os.kill(info["pid"], 0)
                self.assertEqual(info["cwd"], str(tree))
                self.assertEqual(info["config"], str(out / "config"))
                self.assertEqual(info["data"], str(out / "data"))

            for out in outputs:
                out.mkdir(exist_ok=True)
                (out / "finish").touch()
            self.assertEqual(worker.wait(timeout=15), 0, log.read_text())
            for out in outputs:
                kept = job / "out" / out.relative_to(tree)
                self.assertEqual((kept / "frames.csv").read_text(), "fresh frames\n")
        finally:
            if worker.poll() is None:
                for out in outputs:
                    out.mkdir(exist_ok=True)
                    (out / "quit").touch()
                os.killpg(worker.pid, signal.SIGTERM)
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait()
