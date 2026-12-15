"""Exercise detached queue workers using the real walker and fake GPU tools."""
import fcntl
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_gpu_admission import FAKE_TOOL, QUEUE, WALK


class IsolatedWalksTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.home = self.root / "queue"
        self.repo.mkdir()
        self.workers = {}
        self.warmed = set()
        self.addCleanup(self.stop_workers)
        self.env = dict(PATH=f"{self.root}:/usr/bin:/bin", HOME=str(self.root),
                        XDG_STATE_HOME=str(self.root / "state"), XDG_RUNTIME_DIR=str(self.root),
                        X11_APP_SCREENSHOT=str(self.root), XLIB_PYTHON=str(self.root / "fake-xlib-python"),
                        FIXTURE=str(self.root), DF_RESOURCE_GROUP="submitter",
                        ROADSIDE_QUEUE_HOME=str(self.home), ROADSIDE_QUEUE_MIN_MEM_GB="0",
                        ROADSIDE_QUEUE_MIN_DISK_GB="0", PYTHONDONTWRITEBYTECODE="1")
        self.script("systemd-run", "true")
        self.script("systemctl", '''if [ "$2" = stop ]; then
    job=${3#roadside-queue-}
    cp "$ROADSIDE_QUEUE_HOME/${job%.service}/job.json" "$FIXTURE/$3.tmp"
    mv "$FIXTURE/$3.tmp" "$FIXTURE/$3.stopped"
else
    echo loaded
fi''')
        shim = self.root / "shim"
        shim.write_text(f"#!{sys.executable}\n{FAKE_TOOL}")
        shim.chmod(0o755)
        for name in ("Xvfb", "nvidia-smi", "awk", "pgrep", "fake-xlib-python"):
            (self.root / name).symlink_to(shim)
        (self.root / "capture.sh").touch(mode=0o755)
        (self.root / "xinput.py").touch()
        (self.root / "telemetry").write_text("25, 14336, 16384\n")
        (self.root / "ram").write_text("64\n")
        (self.root / "walk-same.ready").touch()
        self.git("init", "-q")
        self.git("config", "user.email", "queue@example.invalid")
        self.git("config", "user.name", "Fixture")
        (self.repo / ".gitignore").write_text("target/\n")
        self.config = {
            "env": {"DF_RESOURCE_GROUP": "config", "XDG_STATE_HOME": "/decoy",
                    "XDG_RUNTIME_DIR": "/decoy", "PWQ_LANE_FD": "42", "ROADSIDE_WALK_OUT": "/decoy"},
            "phases": {
                "build": {"run": ['mkdir -p target/playtest && '
                                  'cp --remove-destination "$FIXTURE/shim" target/playtest/demogame',
                                  'printf "# built from " >> target/playtest/demogame && '
                                  'cat scenario >> target/playtest/demogame && touch target/unkept'],
                          "keep": ["target/playtest/demogame"]},
                "verify": {"needs": "build", "walk_groups": [[0, 0], [1, 1]], "walk_slots": 4,
                           "gpu_target": 90, "keep": ["target/playtest/walk-same/**", "target/proof"],
                           "run": [self.walk_command(), 'printf "%s" "$1" > target/proof; exit "${2:-0}"']},
            },
        }

    def script(self, name, body):
        path = self.root / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def commit(self, scenario):
        (self.repo / "scenario").write_text(f"{scenario}\n")
        (self.repo / "pwq.json").write_text(json.dumps(self.config))
        self.git("add", ".")
        self.git("commit", "-qm", scenario)

    def walk_command(self):
        return ('test "$PWD" = "$PWQ_TREE" && test "$DF_RESOURCE_GROUP" = submitter && '
                'test "$XDG_STATE_HOME" = "$FIXTURE/state" && test "$XDG_RUNTIME_DIR" = "$FIXTURE" && '
                'test "/proc/$$/fd/$PWQ_LANE_FD" -ef "$(dirname "$PWQ_TREE")" && '
                'test -z "$ROADSIDE_WALK_OUT" && '
                'test ! -e target/unkept && test ! -e .git && '
                '! git rev-parse --is-inside-work-tree 2>/dev/null && '
                'test "$HOME" = "$(dirname "$PWQ_TREE")/home"')

    def command(self, *args):
        return [sys.executable, "-B", QUEUE / "pwq_fixture.py", QUEUE / "pwq", *args]

    def cli(self, *args, isolated=False, ok=True):
        env = self.env | ({"DF_ISOLATED_WALKS": "1"} if isolated else {})
        result = subprocess.run(self.command(*args), cwd=self.repo, env=env, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout if ok else result.stderr

    def submit(self, *args, isolated=True):
        return json.loads(self.cli(*args, isolated=isolated))

    def start(self, receipt, **settings):
        job = Path(receipt["job"])
        env = self.env | {"DF_RESOURCE_GROUP": "worker", "ROADSIDE_QUEUE_HOME": str(job.parent)} | settings
        self.workers[job] = subprocess.Popen(self.command("_run", receipt["id"]), cwd=self.repo,
                                             env=env, start_new_session=True)
        return job

    def stop_workers(self):
        for job in self.workers:
            for out in job.glob("playtest-*/tree/target/playtest/walk-same"):
                (out / "finish").touch()
        for job, worker in self.workers.items():
            if worker.poll() is None:
                try:
                    worker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(worker.pid, signal.SIGTERM)
                    try:
                        worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(worker.pid, signal.SIGKILL)
                        worker.wait()

    def wait_for(self, condition, *jobs):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if result := condition():
                return result
            if any(self.workers[job].poll() is not None for job in jobs):
                break
            time.sleep(.025)
        self.fail("\n".join(f"{job}:\n{(job / 'run.log').read_text()}" for job in jobs))

    def record(self, job):
        return json.loads((job / "job.json").read_text())

    def finish(self, job, code=0):
        self.assertEqual(self.workers[job].wait(timeout=15), code, (job / "run.log").read_text())
        self.assertEqual(self.record(job)["state"], "passed" if code == 0 else "failed")
        self.assertFalse(list(job.glob("playtest-*")))
        return job / "out"

    def started(self, job):
        return next(job.glob("playtest-*/tree/target/playtest/walk-same/started.json"), None)

    def warm_slots(self, lock):
        for slot in self.root.glob(f"{lock.name}.slot-*"):
            # Backdate fake readiness to skip the driver's warmup delay.
            if slot not in self.warmed and slot.stat().st_size:
                slot.write_text("0\n")
                self.warmed.add(slot)

    def walk_ready(self, job, lock):
        def ready():
            self.warm_slots(lock)
            return self.started(job)

        return self.wait_for(ready, job)

    def assert_unlocked(self, path):
        with path.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def snapshot(self):
        snapshot, = (self.home / "snapshots").iterdir()
        return snapshot

    def test_build_handoff_and_eight_shared_slots_across_lanes(self):
        verify = self.config["phases"]["verify"]
        verify["walk_slots"] = 8
        verify["run"][0] += (
            ' && test "$CARGO_TARGET_DIR" = "$PWQ_TREE/target" && '
            'test "$CARGO_BUILD_BUILD_DIR" = "$PWQ_TREE/target" && '
            'test "$PWQ_CACHE" = "$(dirname "$HOME")/pwq-cache" && '
            'FIXTURE_OUT="$PWQ_TREE/target/playtest/walk-same" '
            f'{shlex.quote(str(WALK))} -t same -T 40 -c "$PWQ_TREE" -b target/playtest/demogame'
            ' -f -- --scenario scenario')
        self.commit("first revision")
        first = self.submit("verify", "--", "first")
        self.assertIs(first["isolated_walks"], True)
        self.assertNotIn("playtest_active", first)
        active = [self.start(first)]
        lock = self.root / "roadside-walk-internal.lock"
        started = [self.walk_ready(active[0], lock)]
        record = json.loads(self.cli("status", first["id"]))
        self.assertEqual((record["state"], record["id"], record["resource_group"]),
                         ("running", first["id"], "submitter"))
        self.assertIs(record["playtest_active"], True)
        self.assert_unlocked(self.home / "lane.lock")
        reservations = list(self.root.glob(".pwq-admission-*/lane-*"))
        self.assertEqual(len(reservations), 1)
        self.assert_unlocked(reservations[0])

        lane_idle = runpy.run_path(str(QUEUE / "pwq"))["lane_idle"]
        with patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(lane_idle(self.home))
            self.commit("second revision")
            build = self.submit("build")
            self.assertNotIn("isolated_walks", build)
            self.assertFalse(lane_idle(self.home))
        out = self.finish(self.start(build))
        self.assertIn(b"# built from second revision", (out / "target/playtest/demogame").read_bytes())
        self.assertTrue(started[0].is_file())
        first_binary = started[0].parent.parent / "demogame"
        self.assertEqual(first_binary.stat().st_nlink, 1)
        self.assertIn(b"# built from first revision", first_binary.read_bytes())

        second_lane = self.root / "roadside-queue-b"
        second_lane.mkdir()
        (second_lane / "lane.lock").touch()
        for index in range(1, 8):
            lane = ("--lane", "b") if index >= 4 else ()
            active.append(self.start(self.submit(*lane, "verify", "--", str(index))))
            started.append(self.walk_ready(active[-1], lock))
        self.assertEqual([job.parent for job in active], [self.home] * 4 + [second_lane] * 4)
        self.wait_for(lambda: started[-1].with_name("window").exists(), *active)
        self.warm_slots(lock)
        ninth = self.start(self.submit("--lane", "b", "verify", "--", "ninth", "7"))
        self.wait_for(lambda: list(Path(f"{lock}.wait").glob("ticket-*")), ninth)
        self.assertIs(self.record(ninth)["playtest_active"], True)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.workers[ninth].wait(timeout=1.5)
        self.assertIsNone(self.started(ninth))
        infos = [json.loads(path.read_text()) for path in started]
        self.assertEqual(len({info["display"] for info in infos}), 8)
        self.assertEqual(len({info["cwd"] for info in infos}), 8)
        self.assertEqual({tuple(info["locks"]) for info in infos},
                         {(str(lock), f"{lock}.slot-{index}") for index in range(8)})
        self.assertEqual([info["scenario"] for info in infos], ["first revision\n"] + ["second revision\n"] * 7)
        for info in infos:
            os.kill(info["pid"], 0)

        started[0].with_name("finish").touch()
        started.append(self.walk_ready(ninth, lock))
        for path in started[1:]:
            path.with_name("finish").touch()
        for job, proof in zip([*active, ninth], ["first", *map(str, range(1, 8)), "ninth"]):
            out = self.finish(job, code=7 if job == ninth else 0)
            self.assertIs(self.record(job)["playtest_active"], False)
            self.assertEqual((out / "target/proof").read_text(), proof)
            self.assertEqual((out / "target/playtest/walk-same/frames.csv").read_text(), "fresh frames\n")

    def test_deadline_still_runs_during_detached_verify(self):
        release = self.root / "release"
        self.addCleanup(release.touch)
        self.config["phases"]["verify"]["run"][0] = 'until [ -e "$FIXTURE/release" ]; do sleep .025; done'
        self.commit("deadline")
        receipt = self.submit("verify")
        job = self.start(receipt, ROADSIDE_QUEUE_JOB_LIMIT_S="3")
        self.wait_for(lambda: self.record(job).get("playtest_active"), job)
        stopped = self.root / f"{receipt['unit']}.stopped"
        self.wait_for(stopped.is_file, job)
        self.assertIs(json.loads(stopped.read_text())["playtest_active"], True)
        release.touch()
        self.finish(job)

    def test_copies_materialized_assets_from_pinned_checkout(self):
        self.git("config", "filter.fixture.smudge", "sed s/pointer/materialized/")
        self.git("config", "filter.fixture.clean", "sed s/materialized/pointer/")
        (self.repo / ".gitattributes").write_text("asset filter=fixture\n")
        (self.repo / "asset").write_text("materialized\n")
        self.config["phases"]["verify"]["run"][0] = 'cat asset > "$PWQ_OUT/materialized"'
        self.commit("filtered asset")
        out = self.finish(self.start(self.submit("verify")))
        self.assertEqual((out / "materialized").read_text(), "materialized\n")

    def test_refuses_unqualified_opt_in_at_submission(self):
        verify = self.config["phases"]["verify"]
        del verify["walk_slots"]
        self.commit("implicit slots")
        self.assertIn("requires verify.needs=build", self.cli("verify", isolated=True, ok=False))
        self.assertNotIn("isolated_walks", self.submit("verify", isolated=False))
        verify["walk_slots"] = 4
        for path, error in (("target/playtest/*", "requires explicit file paths"),
                            ("target/playtest/demogame/", "requires explicit file paths"),
                            ("target/../scenario", "must stay inside the tree"),
                            (".git", "without .git")):
            with self.subTest(path=path):
                self.config["phases"]["build"]["keep"] = [path]
                self.commit(path)
                self.assertIn(error, self.cli("verify", isolated=True, ok=False))

    def test_second_revision_cannot_reuse_first_revisions_kept_binary(self):
        phases = self.config["phases"]
        phases["verify"]["run"][0] = "./target/playtest/demogame --help >/dev/null"
        # A tiny executable suffices to prove the walk actually runs the copied artifact.
        self.script("tiny-game", "exit 0")
        phases["build"]["run"] = ['mkdir -p target/playtest && cp "$FIXTURE/tiny-game" target/playtest/demogame']
        self.commit("first binary")
        first = self.submit("verify")
        self.finish(self.start(first))
        binary = self.snapshot() / "target/playtest/demogame"
        self.assertTrue(binary.is_file())

        phases["build"]["run"] = ["true"]
        self.commit("second build leaves binary alone")
        second = self.submit("verify")
        self.assertNotEqual(first["revision"], second["revision"])
        job = self.start(second)
        out = self.finish(job, code=1)
        self.assertIn("require a regular file", self.record(job)["error"])
        self.assertNotIn("playtest_active", self.record(job))
        self.assertFalse(binary.exists())
        self.assertFalse((out / "target/playtest/demogame").exists())

    def test_warm_build_recreates_kept_link_and_uses_pinned_state_home(self):
        self.env.pop("XDG_STATE_HOME")
        self.script("tiny-game", "exit 0")
        phases = self.config["phases"]
        phases["build"]["keep"] = ["./target/playtest/demogame"]
        phases["build"]["run"] = [
            'mkdir -p target/playtest/deps && '
            'if [ ! -f target/playtest/deps/cached-game ]; then '
            'cp "$FIXTURE/tiny-game" target/playtest/deps/cached-game; fi',
            'test ! -e target/playtest/demogame && ln target/playtest/deps/cached-game target/playtest/demogame',
        ]
        phases["verify"]["run"][0] = self.walk_command().replace(
            '"$FIXTURE/state"', '"$FIXTURE/.local/state"') + " && ./target/playtest/demogame"
        self.commit("relink cached executable")
        first = self.submit("verify")
        self.assertEqual(first["state_home"], str(self.root / ".local/state"))
        self.finish(self.start(first, XDG_STATE_HOME=str(self.root / "different-worker-state")))
        playtest = self.snapshot() / "target/playtest"
        dependency = playtest / "deps/cached-game"
        binary = playtest / "demogame"
        cache_before = dependency.stat()
        self.assertTrue(binary.samefile(dependency))
        (playtest / "unlisted").write_text("leave this alone")

        second = self.submit("verify")
        out = self.finish(self.start(second, XDG_STATE_HOME=str(self.root / "different-worker-state")))
        self.assertTrue(binary.samefile(dependency))
        self.assertEqual(dependency.stat().st_ino, cache_before.st_ino)
        self.assertEqual(dependency.stat().st_mtime_ns, cache_before.st_mtime_ns)
        self.assertEqual((playtest / "unlisted").read_text(), "leave this alone")
        self.assertEqual((out / "target/playtest/demogame").read_bytes(), dependency.read_bytes())

    def test_rejects_unsafe_existing_keeps_before_unlinking_or_building(self):
        build = self.config["phases"]["build"]
        keep = "target/other/nested/output"
        build["keep"].append(keep)
        self.commit("unsafe keep fixture")
        self.finish(self.start(self.submit("build")))
        snapshot = self.snapshot()
        artifact = snapshot / build["keep"][0]
        original_artifact = artifact.read_bytes()
        outside = self.root / "outside"
        outside.mkdir()
        sentinel = outside / "output"
        sentinel.write_text("outside source")
        leaf = snapshot / keep
        leaf.parent.mkdir(parents=True)
        cases = [
            (leaf, lambda: leaf.symlink_to(sentinel)),
            (leaf, lambda: leaf.symlink_to(outside / "missing")),
            (leaf, lambda: os.mkfifo(leaf)),
            (leaf, leaf.mkdir),
            (leaf.parent, lambda: leaf.parent.symlink_to(outside, target_is_directory=True)),
        ]
        for path, create in cases:
            with self.subTest(path=path):
                if path == leaf.parent:
                    path.rmdir()
                create()
                job = self.start(self.submit("verify"))
                self.finish(job, code=1)
                self.assertNotIn("== build:", (job / "run.log").read_text())
                self.assertNotIn("playtest_active", self.record(job))
                self.assertEqual(artifact.read_bytes(), original_artifact)
                self.assertEqual(sentinel.read_text(), "outside source")
                if path.is_symlink() or not path.is_dir():
                    path.unlink()
                else:
                    path.rmdir()

    def test_rejects_tracked_and_unignored_keeps_before_building(self):
        build = self.config["phases"]["build"]
        tracked = "target/source"
        (self.repo / tracked).parent.mkdir()
        (self.repo / tracked).write_text("tracked source under ignored directory\n")
        self.git("add", "-f", tracked)
        for path, error in ((tracked, "cannot clear a tracked path"), ("unignored", "require a Git-ignored path")):
            with self.subTest(path=path):
                build["keep"] = [path]
                self.commit(path)
                job = self.start(self.submit("verify"))
                self.finish(job, code=1)
                self.assertIn(error, self.record(job)["error"])
                self.assertNotIn("== build:", (job / "run.log").read_text())
                self.assertEqual((self.snapshot() / tracked).read_text(), "tracked source under ignored directory\n")

    def test_refuses_unsafe_or_stale_snapshot_before_detaching(self):
        cases = {
            "missing artifact": ('rm target/playtest/demogame', "require a regular file"),
            "symlinked artifact": ('rm target/playtest/demogame && ln -s "$FIXTURE/shim" target/playtest/demogame',
                                   "require a regular file"),
            "symlinked directory": ('rm -r target/playtest && ln -s "$FIXTURE" target/playtest',
                                    "require a directory without symlinks"),
            "changed source": ("echo dirty > scenario", "require an unchanged pinned checkout"),
        }
        build = self.config["phases"]["build"]["run"]
        build.append("")
        for label, (command, error) in cases.items():
            with self.subTest(label=label):
                build[-1] = command
                self.commit(label)
                job = self.start(self.submit("verify"))
                self.finish(job, code=1)
                self.assertIn(error, self.record(job)["error"])
                self.assertNotIn("playtest_active", self.record(job))
                # Reset unsafe outputs intentionally left by this case.
                playtest = self.snapshot() / "target/playtest"
                for path in (playtest, playtest / "demogame"):
                    if path.is_symlink():
                        path.unlink()

    def test_refuses_tracked_symlink_before_detaching(self):
        (self.repo / "asset-link").symlink_to(self.root / "shim")
        self.commit("tracked symlink")
        job = self.start(self.submit("verify"))
        self.finish(job, code=1)
        record = self.record(job)
        self.assertIn("cannot copy a symlink or submodule: asset-link", record["error"])
        self.assertNotIn("playtest_active", record)


if __name__ == "__main__":
    unittest.main()
