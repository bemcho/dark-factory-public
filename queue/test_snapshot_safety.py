"""Offline snapshot regressions using temporary repositories and queue homes."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


QUEUE = Path(__file__).resolve().parent


class SnapshotSafetyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.state = self.root / "roadside-queue"
        self.bin = self.root / "bin"
        self.repo.mkdir()
        self.bin.mkdir()
        self.script(self.bin / "systemd-run", "exit 0")
        self.script(self.bin / "systemctl", "echo loaded")
        self.cli = QUEUE / "pwq"
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        ROADSIDE_QUEUE_HOME=str(self.state),
                        ROADSIDE_QUEUE_MIN_MEM_GB="0", ROADSIDE_QUEUE_MIN_DISK_GB="0",
                        ROADSIDE_QUEUE_JOB_LIMIT_S="90", CARGO_NET_OFFLINE="true",
                        CARGO_HOME=str(self.root / "cargo-home"), RUSTC_WRAPPER="",
                        RUSTC_WORKSPACE_WRAPPER="", GIT_CONFIG_GLOBAL="/dev/null",
                        GIT_CONFIG_NOSYSTEM="1")
        self.env.pop("PWQ_DRIVER", None)
        self.env.pop("CARGO_TARGET_DIR", None)
        self.env.pop("CARGO_BUILD_BUILD_DIR", None)
        self.env.pop("ROADSIDE_QUEUE_TARGET", None)
        self.git("init", "-q")
        self.git("config", "user.email", "queue@example.invalid")
        self.git("config", "user.name", "Queue fixture")

    def install_kit(self):
        kit = self.root / "kit"
        for package in ("queue", "dark_factory"):
            shutil.copytree(QUEUE.parent / package, kit / package)
        self.cli = kit / "queue/pwq"
        return kit

    def script(self, path, body):
        path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        path.chmod(0o755)

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.repo,
                                       env=self.env, text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def phases(self, *, env=None, **phases):
        (self.repo / "pwq.json").write_text(json.dumps({
            "env": env or {},
            "phases": {name: {"run": run} for name, run in phases.items()},
        }))

    def queue(self, *args, home=None):
        return subprocess.run([sys.executable, "-B", QUEUE / "pwq_fixture.py", self.cli, *args], cwd=self.repo,
                              env=self.worker_env(home), capture_output=True, text=True, timeout=30)

    def worker_env(self, home):
        return dict(self.env, ROADSIDE_QUEUE_HOME=str(home or self.state))

    def submit(self, *args, home=None):
        result = self.queue(*args, home=home)
        self.assertEqual(result.returncode, 0, result.stderr)
        return Path(json.loads(result.stdout)["job"])

    def record(self, job):
        return json.loads((job / "job.json").read_text())

    def finish(self, job, *, home=None, state="passed"):
        result = self.queue("_run", job.name, home=home)
        self.assertEqual(result.returncode == 0, state == "passed", (job / "run.log").read_text())
        record = self.record(job)
        self.assertEqual(record["state"], state, record)
        return record

    def test_stale_cargo_lock_fails_its_own_job_and_preserves_warm_private_target(self):
        if not shutil.which("cargo"):
            self.skipTest("requires Cargo")
        (self.repo / "src").mkdir()
        (self.repo / "src/main.rs").write_text(
            'fn main() { for arg in std::env::args().skip(1) { println!("{arg}"); } }\n')
        manifest = self.repo / "Cargo.toml"
        manifest.write_text('[package]\nname="snapshot-test"\nversion="0.1.0"\nedition="2021"\n')
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.repo,
                       env=self.env, check=True, capture_output=True)
        lock = (self.repo / "Cargo.lock").read_bytes()
        (self.repo / ".gitignore").write_text("/target/\n")
        # A harness flag after -- must never be treated as Cargo's own lock flag.
        self.phases(check=['cargo --color never r --offline -- --locked "two words" > "$PWQ_OUT/args"'])
        good = self.commit("consistent lock")
        finished = self.finish(self.submit("check"))
        self.assertEqual((Path(finished["out"]) / "args").read_text(), "--locked\ntwo words\n")
        tree, = (self.state / "snapshots").iterdir()
        target = tree / "target"
        self.assertTrue((target / "debug/snapshot-test").is_file())
        (target / "warm").touch()
        manifest.write_text(manifest.read_text().replace("0.1.0", "0.2.0"))
        stale = self.commit("stale lock")
        failed = self.submit("check")
        self.assertEqual(self.finish(failed, state="failed")["revision"], stale)
        self.assertIn("--locked was passed", (failed / "run.log").read_text())
        self.assertEqual((tree / "Cargo.lock").read_bytes(), lock)
        self.assertEqual(self.git("status", "--porcelain", cwd=tree), "")

        # Submit the clean earlier revision while leaving the first submitter alone.
        linked = self.root / "clean-revision"
        self.git("worktree", "add", "--detach", str(linked), good)
        self.env.update(CARGO_TARGET_DIR=str(self.root / "foreign-target"),
                        CARGO_BUILD_BUILD_DIR=str(self.root / "foreign-build"))
        self.finish(self.submit("-C", str(linked), "check"))
        self.assertTrue((target / "warm").is_file())
        for directory in ("foreign-target", "foreign-build"):
            self.assertFalse((self.root / directory).exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), stale)
        self.assertEqual((self.repo / "Cargo.lock").read_bytes(), lock)

    def test_cargo_shim_defaults_only_compiler_output(self):
        self.script(self.bin / "cargo", 'printf "%s\\n" "$@"')
        compact = ["--locked", "--quiet", "--message-format=short"]
        prefix = ["+fixture", "--config", "build.jobs=3", "--color", "never"]
        private_config = ['--config=build.target-dir="<target>"', '--config=build.build-dir="<target>"']
        cases = [
            *[([command], [command, *compact])
              for command in ("b", "bench", "build", "c", "check", "d", "doc", "fix",
                              "r", "run", "rustc", "rustdoc", "t", "test")],
            ([*prefix, "clippy", "--", "-D", "warnings"],
             [*prefix, "clippy", *compact, *private_config, "--", "-D", "warnings"]),
            (["fmt", "--", "--check"], ["fmt", "--", "--check"]),
            (["metadata", "--format-version", "1"], ["metadata", "--locked", "--format-version", "1"]),
            (["--version"], ["--version"]),
            (["custom", "--verbose"], ["custom", "--verbose"]),
            (["check", "--locked"], ["check", *compact[1:], "--locked"]),
            (["test", "--frozen"], ["test", *compact[1:], "--frozen"]),
            (["-vv", "check", "--message-format", "json"],
             ["-vv", "check", "--locked", "--message-format", "json"]),
            (["b", "-rv", "--message-format=human"], ["b", "--locked", "-rv", "--message-format=human"]),
            (["build", "--verbose"], ["build", "--locked", "--message-format=short", "--verbose"]),
            (["check", "-q"], ["check", "--locked", "--message-format=short", "-q"]),
            (["check", "--quiet"], ["check", "--locked", "--message-format=short", "--quiet"]),
            (["t", "--", "-q"], ["t", "--locked", "--message-format=short", "--", "-q"]),
            (["run", "--", "--quiet", "-v", "--message-format=json", "--locked"],
             ["run", *compact, "--", "--quiet", "-v", "--message-format=json", "--locked"]),
        ]
        self.phases(env={"PATH": str(self.bin)}, check=[
            f'cargo {shlex.join(args)} > "$PWQ_OUT/{index}"' for index, (args, _) in enumerate(cases)
        ])
        self.commit("argument fixture")
        out = Path(self.finish(self.submit("check"))["out"])
        tree, = (self.state / "snapshots").iterdir()
        for index, (args, expected) in enumerate(cases):
            with self.subTest(args=args):
                self.assertEqual((out / str(index)).read_text().splitlines(),
                                 [arg.replace("<target>", str(tree / "target")) for arg in expected])

    def test_commands_cargo_enforces_snapshot_output_paths(self):
        self.cargo_output_fixture()
        foreign = self.root / "shared-target"
        for option in (f"--target-dir {shlex.quote(str(foreign))}",
                       shlex.quote(f"--target-dir={foreign}")):
            with self.subTest(option=option):
                self.phases(check=[f"cargo check --offline {option}"])
                self.commit("unsafe Cargo target")
                job = self.submit("check")
                self.finish(job, state="failed")
                self.assertIn("--target-dir must select the snapshot's target directory",
                              (job / "run.log").read_text())
                self.assertFalse(foreign.exists())

        config = shlex.quote(f'build.build-dir="{foreign}"')
        self.phases(check=[f"cargo check --offline --target-dir=target --config {config}",
                           "cargo check --offline --target-dir target"])
        self.commit("lane-local Cargo target")
        self.finish(self.submit("check"))
        tree, = (self.state / "snapshots").iterdir()
        self.assertTrue((tree / "target/debug").is_dir())
        self.assertFalse(foreign.exists())

    def cargo_output_fixture(self):
        if not shutil.which("cargo"):
            self.skipTest("requires Cargo")
        (self.repo / "src").mkdir()
        (self.repo / "Cargo.toml").write_text(
            '[package]\nname="roadside-picnic"\nversion="0.1.0"\nedition="2021"\n')
        (self.repo / ".gitignore").write_text("/target/\n")
        source = self.repo / "src/main.rs"
        source.write_text('fn main() { let unused = 42; println!("fixture binary"); }\n'
                          '#[test] fn green() {}\n'
                          '#[test] fn red() { panic!("fixture panic"); }\n')
        target = str(self.repo / "target")
        self.env.update(CARGO_TERM_COLOR="never", CARGO_TARGET_DIR=target,
                        CARGO_BUILD_BUILD_DIR=target)
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.repo, env=self.env,
                       check=True, capture_output=True)
        return source

    def assert_quiet_cargo(self, log):
        for progress in ("   Compiling ", "    Checking ", "    Finished ", "     Running "):
            self.assertNotIn(progress, log)

    def test_commands_cargo_keeps_quiet_test_summaries_and_diagnostics(self):
        source = self.cargo_output_fixture()
        self.phases(test=['cargo t -- "$@"'], check=["cargo c"])
        self.commit("Cargo output fixture")
        green = self.submit("test", "--", "green")
        self.finish(green)
        log = (green / "run.log").read_text()
        self.assert_quiet_cargo(log)
        self.assertIn("test result: ok. 1 passed", log)
        self.assertNotIn("test green ... ok", log)
        self.assertRegex(log, r"src/main\.rs:\d+:\d+: warning: unused variable")

        # A libtest quiet option still works without Cargo passing a duplicate.
        self.finish(self.submit("test", "--", "green", "--quiet"))
        red = self.submit("test", "--", "red")
        self.finish(red, state="failed")
        log = (red / "run.log").read_text()
        self.assertIn("test result: FAILED. 0 passed; 1 failed", log)
        self.assertIn("fixture panic", log)

        source.write_text('compile_error!("fixture compile error");\n')
        self.commit("Cargo compiler error fixture")
        broken = self.submit("check")
        self.finish(broken, state="failed")
        log = (broken / "run.log").read_text()
        self.assert_quiet_cargo(log)
        self.assertRegex(log, r"src/main\.rs:\d+:\d+: error: fixture compile error")

    def test_roadside_cargo_keeps_quiet_test_and_build_evidence(self):
        source = self.cargo_output_fixture()
        # Omit the sccache wrapper so this fixture only needs local Cargo.
        self.install_kit()
        self.commit("Roadside Cargo output fixture")

        build = self.submit("build", "--profile", "dev")
        record = self.finish(build)
        log = (build / "run.log").read_text()
        self.assert_quiet_cargo(log)
        self.assertRegex(log, r"src/main\.rs:\d+:\d+: warning: unused variable")
        messages = [json.loads(line) for line in (build / "cargo.jsonl").read_text().splitlines()]
        artifact, = [message for message in messages if message.get("executable")]
        self.assertEqual(artifact["reason"], "compiler-artifact")
        self.assertEqual(Path(artifact["executable"]).parent, self.state / "target/debug")
        self.assertEqual(subprocess.check_output([record["binary"]], text=True), "fixture binary\n")

        green = self.submit("test", "--profile", "dev", "green")
        self.finish(green)
        log = (green / "run.log").read_text()
        self.assert_quiet_cargo(log)
        self.assertIn("test result: ok. 1 passed", log)
        self.assertNotIn("test green ... ok", log)
        self.assertRegex(log, r"src/main\.rs:\d+:\d+: warning: unused variable")
        red = self.submit("test", "--profile", "dev", "red")
        self.finish(red, state="failed")
        log = (red / "run.log").read_text()
        self.assertIn("test result: FAILED. 0 passed; 1 failed", log)
        self.assertIn("fixture panic", log)

        source.write_text('compile_error!("fixture compile error");\n')
        self.commit("Roadside compiler error fixture")
        broken = self.submit("build", "--profile", "dev")
        self.finish(broken, state="failed")
        log = (broken / "run.log").read_text()
        self.assert_quiet_cargo(log)
        self.assertRegex(log, r"src/main\.rs:\d+:\d+: error: fixture compile error")

    def start_worker(self, job):
        proc = subprocess.Popen([sys.executable, "-B", QUEUE / "pwq_fixture.py", self.cli, "_run", job.name],
                                cwd=self.repo, env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_worker, proc)
        return proc

    def stop_worker(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    def wait_for_file(self, path):
        deadline = time.monotonic() + 10
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(path.exists(), f"timed out waiting for {path}")

    def test_walk_keeps_its_assets_after_worker_death_while_another_lane_builds(self):
        kit = self.install_kit()
        walk = kit / "integrations/roadside/walk/walk.sh"
        walk.parent.mkdir(parents=True)
        self.script(walk, 'test "$DF_RESOURCE_GROUP" = "walk-project"\n'
                          'exec "$4" "$2" "$ROADSIDE_WALK_OUT"')
        game = self.root / "game"
        self.script(game, 'mkdir "$2"\ncat "$1/assets/shader" > "$2/first"\n'
                          'touch "$2/ready"\ntries=0\n'
                          'until [ -e "$2/release" ]; do\n'
                          '  tries=$((tries + 1))\n  [ "$tries" -lt 600 ] || exit 1\n  sleep .02\ndone\n'
                          'cat "$1/assets/shader" > "$2/last"\ntouch "$2/done"')
        self.script(self.bin / "cargo", "echo '" + json.dumps({
            "executable": str(game), "target": {"name": "roadside-picnic"},
        }) + "'")
        asset = self.repo / "assets/shader"
        asset.parent.mkdir()
        asset.write_text("first revision\n")
        first = self.commit("walk revision")
        with patch.dict(self.env, DF_RESOURCE_GROUP="walk-project"):
            walking = self.submit("walk", "--single", "snapshot fixture")
        with patch.dict(self.env, DF_RESOURCE_GROUP="worker-only"):
            worker = self.start_worker(walking)
        walk_out = walking / "walk"
        try:
            self.wait_for_file(walk_out / "ready")
            asset.write_text("second revision\n")
            self.phases(check=['cat assets/shader > "$PWQ_OUT/shader"'])
            self.commit("check revision")
            second = self.submit("check")
            other_home = self.root / "roadside-queue-b"
            other = self.finish(self.submit("check", home=other_home), home=other_home)
            self.assertEqual((Path(other["out"]) / "shader").read_text(), "second revision\n")

            worker.kill()
            worker.wait(timeout=10)
            with (self.state / "lane.lock").open() as lane:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checker = self.start_worker(second)
            tree, = (self.state / "snapshots").iterdir()
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=tree), first)
            self.assertEqual(self.record(second)["state"], "queued")
        finally:
            if walk_out.is_dir():
                (walk_out / "release").touch()
        self.wait_for_file(walk_out / "done")
        self.assertEqual(checker.wait(timeout=10), 0, (second / "run.log").read_text())
        self.assertEqual((walk_out / "first").read_text(), "first revision\n")
        self.assertEqual((walk_out / "last").read_text(), "first revision\n")
        self.assertEqual((second / "out/shader").read_text(), "second revision\n")

    def test_lane_refuses_snapshots_linked_to_another_lane(self):
        self.phases(check=["true"])
        first = self.commit("original revision")
        self.finish(self.submit("check"))
        original, = (self.state / "snapshots").iterdir()
        other_home = self.root / "roadside-queue-b"
        other_home.mkdir()
        (other_home / "snapshots").symlink_to(original.parent)
        self.phases(check=["false"])
        self.commit("other revision")
        job = self.submit("check", home=other_home)
        record = self.finish(job, home=other_home, state="failed")
        self.assertIn("snapshot must be private", record["error"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=original), first)

    def test_walker_passes_the_lane_lock_to_the_game_only(self):
        self.script(self.bin / "pgrep", "exit 1")
        self.script(self.bin / "awk", "echo 67108864")
        self.script(self.bin / "capture.sh", "exit 0")
        (self.bin / "xinput.py").touch()
        probe = ('if [ "/proc/$$/fd/$PWQ_LANE_FD" -ef "$LANE_PATH" ]; then\n'
                 '  echo held > "$PROBE_DIR/$1"\nelse\n  echo closed > "$PROBE_DIR/$1"\nfi\n')
        self.script(self.bin / "Xvfb", 'set -- server\n' + probe + 'echo 99 >&3\nexec sleep 20')
        game = self.bin / "game"
        self.script(game, 'set -- game\n' + probe)
        lane = self.root / "lane.lock"
        walker = QUEUE.parent / "integrations/roadside/walk/walk.sh"
        with lane.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            env = dict(self.env, XDG_STATE_HOME=str(self.root / "walk-state"), PWQ_LANE_FD=str(stream.fileno()), LANE_PATH=str(lane),
                       PROBE_DIR=str(self.root), X11_APP_SCREENSHOT=str(self.bin), XDG_RUNTIME_DIR=str(self.root),
                       XDG_DATA_HOME=str(self.root / "player"),
                       ROADSIDE_WALK_OUT=str(self.root / "walk-out"))
            result = subprocess.run([walker, "-c", self.repo, "-b", game, "-t", "fixture", "-S", "640x480"],
                                    env=env, pass_fds=(stream.fileno(),), capture_output=True, text=True, timeout=10)
        self.assertIn("game exited early", result.stderr)
        self.assertEqual((self.root / "server").read_text(), "closed\n")
        self.assertEqual((self.root / "game").read_text(), "held\n")


if __name__ == "__main__":
    unittest.main()
