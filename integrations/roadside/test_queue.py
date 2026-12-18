import importlib.machinery
import importlib.util
import json
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
import time
import unittest
import wave


CLI = Path(__file__).with_name("pwq")


def copy_queue_kit(destination):
    """Include the resource ledger used by queued walk admission."""
    source = CLI.resolve().parent
    shutil.copytree(source, destination.parent)
    shutil.copytree(source.parent / "dark_factory", destination.parent.parent / "dark_factory")


class QueueTest(unittest.TestCase):
    def test_list_can_show_older_records_when_the_default_view_is_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ids = [f"{index:08x}" + "0" * 24 for index in range(23)]
            for index, job_id in enumerate(ids):
                job = state / job_id
                job.mkdir()
                record = job / "job.json"
                record.write_text(json.dumps({"id": job_id, "kind": "check", "state": "passed",
                                              "revision": "a" * 40, "checkout": "/tmp/worktree",
                                              "profile": "playtest"}))
                os.utime(record, (index, index))

            def list_jobs(*args):
                return subprocess.run([sys.executable, CLI, "list", *args],
                                      env=dict(os.environ, ROADSIDE_QUEUE_HOME=tmp),
                                      capture_output=True, text=True, timeout=10)

            default = list_jobs()
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual([json.loads(line)["id"] for line in default.stdout.splitlines()],
                             list(reversed(ids[-20:])))
            self.assertIn("showing 20 of 23 jobs", default.stderr)

            limited = list_jobs("-n", "3", "--short")
            self.assertEqual(limited.returncode, 0, limited.stderr)
            self.assertEqual([line.split()[0] for line in limited.stdout.splitlines()],
                             [job_id[:8] for job_id in reversed(ids[-3:])])
            self.assertIn("showing 3 of 23 jobs", limited.stderr)

            all_jobs = list_jobs("--all")
            self.assertEqual(all_jobs.returncode, 0, all_jobs.stderr)
            self.assertEqual([json.loads(line)["id"] for line in all_jobs.stdout.splitlines()],
                             list(reversed(ids)))
            self.assertEqual(all_jobs.stderr, "")
            self.assertEqual(list_jobs("-n", "0").returncode, 2)
            self.assertEqual(list_jobs("--all", "-n", "3").returncode, 2)

    def test_independent_revisions_serialize_and_failure_does_not_block_next_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(root / "state"),
                       ROADSIDE_QUEUE_TARGET=str(root / "cargo-target"),
                       ROADSIDE_QUEUE_MIN_MEM_GB="0")
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

            git("init", "-q")
            git("config", "user.email", "queue@example.invalid")
            git("config", "user.name", "Queue fixture")
            (repo / "src").mkdir()
            (repo / "Cargo.toml").write_text(
                '[package]\nname="roadside-picnic"\nversion="0.1.0"\nedition="2021"\n'
                '[profile.playtest]\ninherits="dev"\n')
            gate = root / "release"
            entered = root / "entered"
            (repo / "src/main.rs").write_text('fn main() {}\n#[test] fn proof() {\n'
                f'std::fs::write("{entered}", "ready").unwrap();\n'
                f'for _ in 0..400 {{ if std::path::Path::new("{gate}").exists() {{ break; }} '
                'std::thread::park_timeout(std::time::Duration::from_millis(100)); }\n'
                'panic!("controlled failure"); }\n')
            subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True)
            git("add", "src/main.rs", "Cargo.toml", "Cargo.lock")
            git("commit", "-qm", "test result: ok. 1 passed; an old run")
            first = git("rev-parse", "HEAD")
            other = root / "other"
            git("worktree", "add", "-qb", "green", str(other))
            code = other / "src/main.rs"
            code.write_text('fn main() {}\n#[test] fn proof() { assert_eq!(2 + 2, 4); }\n')
            subprocess.run(["git", "-C", other, "commit", "-qam", "green revision"], check=True)
            second = subprocess.check_output(["git", "-C", other, "rev-parse", "HEAD"], text=True).strip()

            def cli(*args, cwd=repo, ok=True, timeout=30):
                r = subprocess.run([sys.executable, CLI, *args], cwd=cwd, env=env,
                                   capture_output=True, text=True, timeout=timeout)
                if ok:
                    self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                return r

            a = json.loads(cli("test", "proof").stdout)
            try:
                deadline = time.monotonic() + 40
                while not entered.exists() and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertTrue(entered.exists(), Path(a["log"]).read_text())
                b = json.loads(cli("test", "proof", cwd=other).stdout)
                self.assertEqual(json.loads(cli("status", b["id"]).stdout)["state"], "queued")
                # A job queued by the older CLI had no explicit capture field.
                record = Path(b["job"]) / "job.json"
                legacy = json.loads(record.read_text())
                del legacy["nocapture"]
                replacement = record.with_suffix(".tmp")
                replacement.write_text(json.dumps(legacy))
                replacement.replace(record)
                code.write_text('compile_error!("editing the submitter after submission");')
                self.assertNotEqual(cli("test", "proof", cwd=other, ok=False).returncode, 0)
            finally:
                gate.touch()
            self.assertNotEqual(cli("wait", a["id"], ok=False).returncode, 0)
            self.assertEqual(json.loads(cli("status", a["id"]).stdout)["revision"], first)
            self.assertIn("controlled failure", Path(a["log"]).read_text())
            result = json.loads(cli("wait", b["id"]).stdout)
            self.assertEqual((result["state"], result["revision"]), ("passed", second))
            self.assertGreater(result["started"], a["submitted"])
            self.assertTrue(Path(result["log"]).is_absolute())
            no_matches = json.loads(cli("test", "typo_matches_nothing").stdout)
            self.assertNotEqual(cli("wait", no_matches["id"], ok=False).returncode, 0)
            build = json.loads(cli("build").stdout)
            built = json.loads(cli("wait", build["id"]).stdout)
            self.assertTrue(os.access(built["binary"], os.X_OK))

            # Exercise the actual queue-to-walker contract without starting a GPU game.
            copy = root / "kit/queue/pwq"
            copy_queue_kit(copy)
            walk = root / "kit/integrations/roadside/walk/walk.sh"
            walk.parent.mkdir(parents=True)
            shutil.copy2(CLI.parent / "walk/steps.py", walk.parent)
            self.assertNotEqual(cli("walk", "--gaps", "", ok=False).returncode, 0)
            for expected, line, named in [(0, "INFO ready", True),
                                          (1, "\\033[31mERROR\\033[0m render", True),
                                          (1, "INFO ready", False)]:
                walk.write_text('#!/bin/sh\nset -eu\n"$4"\nmkdir "$ROADSIDE_WALK_OUT"\n'
                                'cd "$ROADSIDE_WALK_OUT"\nprintf "1,0.2\\n" > frames.csv\n'
                                f'printf "{line}\\n" > game.log\nprintf "fixture" > "$6-0.png"\n'
                                + ('printf "fixture" > "$6-before.png"\n' if named else ''))
                walk.chmod(0o755)
                w = json.loads(subprocess.check_output([copy, "walk", "--inputs", "shot:before",
                                                       "--gaps", ""], env=env, cwd=repo))
                self.assertEqual(cli("wait", w["id"], ok=False).returncode, expected)

    def test_walk_takes_gpu_slot_before_touching_the_scratch_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Admission must stop before any display or capture helper runs.
            (root / "xinput.py").touch()
            (root / "capture.sh").symlink_to("/bin/false")
            with (root / "roadside-walk-internal.lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = subprocess.run(
                    [CLI.parent / "walk/walk.sh",
                     "-c", tmp, "-b", "/bin/false", "-T", "1", "-t", "guard"],
                    env=dict(os.environ, XDG_RUNTIME_DIR=tmp, X11_APP_SCREENSHOT=tmp,
                             ROADSIDE_WALK_OUT=str(root / "out")),
                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("GPU slot", result.stderr)
            self.assertFalse((root / "out").exists())


GOOD = ("fn main() {}\n\n#[test]\nfn alpha() {\n    assert_eq!(String::from(\"a\").len(), 1);\n}\n\n"
        "#[test]\nfn beta() {\n    assert_eq!(String::from(\"bb\").len(), 2);\n}\n")
SLOW = "#[test]\n#[ignore]\nfn slow_one() {\n    assert_eq!(String::from(\"ccc\").len(), 3);\n}\n"


class Fixture:
    """A tiny committed crate named like the game, a private queue home and target."""

    def __init__(self, testcase, tmp, **env):
        self.case = testcase
        self.root = Path(tmp)
        self.env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(self.root / "state"),
                        ROADSIDE_QUEUE_TARGET=str(self.root / "cargo-target"))
        self.env.update({"ROADSIDE_QUEUE_MIN_MEM_GB": "0", **env})
        self.repo = self.root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "tests").mkdir()
        (self.repo / "Cargo.toml").write_text(
            '[package]\nname = "roadside-picnic"\nversion = "0.1.0"\nedition = "2021"\n\n'
            '[profile.playtest]\ninherits = "dev"\n')
        (self.repo / "src/main.rs").write_text(GOOD)
        (self.repo / "tests/it.rs").write_text(SLOW)
        self.git("init", "-q")
        self.git("config", "user.email", "queue@example.invalid")
        self.git("config", "user.name", "Queue fixture")
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.repo, check=True)
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True).strip()

    def cli(self, *args, ok=True, timeout=120, binary=CLI):
        r = subprocess.run([sys.executable, binary, *args], cwd=self.repo, env=self.env,
                           capture_output=True, text=True, timeout=timeout)
        if ok:
            self.case.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def job(self, *args, **kw):
        return json.loads(self.cli(*args, **kw).stdout)

    def finish(self, job, ok=True):
        r = self.cli("wait", job["id"], ok=ok)
        return json.loads(r.stdout.strip().splitlines()[-1])


class ExtensionsTest(unittest.TestCase):
    def test_alternating_revisions_keep_dependencies_fresh_and_code_correct(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            # An unchanged local dependency makes this fixture fully offline.
            dep = q.root / "warm-dep"
            (dep / "src").mkdir(parents=True)
            (dep / "Cargo.toml").write_text(
                '[package]\nname = "warm-dep"\nversion = "0.1.0"\nedition = "2021"\n')
            (dep / "src/lib.rs").write_text("pub fn number() -> u32 { 42 }\n")
            with (q.repo / "Cargo.toml").open("a") as manifest:
                manifest.write(f'\n[dependencies]\nwarm-dep = {{ path = "{dep}" }}\n')
            # Even a checkout-level build-dir configuration must not redirect
            # the queue's intermediate artifacts outside its reserved target.
            (q.repo / ".cargo").mkdir()
            foreign = q.root / "foreign-build"
            (q.repo / ".cargo/config.toml").write_text(
                f'[build]\nbuild-dir = "{foreign}"\n'
                '[net]\noffline = true\n')

            def source(letter):
                return (f'fn main() {{ println!("{letter}:{{}}", warm_dep::number()); }}\n'
                        f'#[test] fn branch_{letter}() {{ assert_eq!(warm_dep::number(), 42); }}\n')

            main = q.repo / "src/main.rs"
            main.write_text(source("a"))
            subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=q.repo, check=True)
            q.git("add", ".cargo", "Cargo.toml", "Cargo.lock", "src/main.rs")
            q.git("commit", "-qm", "revision A")
            a = q.git("rev-parse", "HEAD")
            main.write_text(source("b"))
            q.git("commit", "-qam", "revision B")
            b = q.git("rev-parse", "HEAD")

            copies = []
            for i, (rev, letter) in enumerate(((a, "a"), (b, "b"), (a, "a"))):
                q.git("switch", "--detach", rev)
                result = q.finish(q.job("build"))
                self.assertEqual(result["revision"], rev)
                self.assertEqual(subprocess.check_output([result["binary"]], text=True).strip(),
                                 f"{letter}:42")
                copies.append(result["binary"])
                if i:
                    messages = map(json.loads, (Path(result["job"]) / "cargo.jsonl").read_text().splitlines())
                    self.assertEqual([msg["fresh"] for msg in messages
                                      if msg.get("reason") == "compiler-artifact"
                                      and msg["target"]["name"] == "warm_dep"], [True])
                proof = q.finish(q.job("test", f"branch_{letter}"))
                self.assertIn("test result: ok. 1 passed", Path(proof["log"]).read_text())
            # A → B → A reuses dependencies, but only the latest executable survives.
            for old in copies[:-1]:
                self.assertFalse(Path(old).exists())
                self.assertTrue(Path(old).with_name("job.json").is_file())
            self.assertEqual(subprocess.check_output([copies[-1]], text=True).strip(), "a:42")
            self.assertFalse(foreign.exists())

    def test_several_names_an_integration_target_and_ignored_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            both = q.finish(q.job("test", "alpha", "beta"))
            self.assertEqual(both["filters"], ["alpha", "beta"])
            self.assertEqual(q.cli("test", "-x", ok=False).returncode, 2)
            self.assertEqual(q.cli("test", ok=False).returncode, 2)
            self.assertEqual(q.cli("test", "--ignored", ok=False).returncode, 2)
            # An ignored test runs only when asked for, in its integration target.
            q.finish(q.job("test", "--test", "it", "--ignored"))
            plain = q.finish(q.job("test", "--test", "it", "slow_one"), ok=False)
            self.assertEqual(plain["state"], "failed")
            self.assertIn("no passing test matched", plain["error"])
            miss = q.finish(q.job("test", "alpha", "typo_matches_nothing"), ok=False)
            self.assertEqual(miss["state"], "failed")

    def test_test_output_is_retained_only_when_nocapture_is_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            marker = "measured fixture: 33.3 ms"
            warning = "measured fixture: stderr"
            (q.repo / "src/main.rs").write_text(
                GOOD
                + f'\n#[test] fn measured() {{ println!("{marker}"); eprintln!("{warning}"); }}\n'
            )
            q.git("commit", "-qam", "measurement fixture")
            normal = q.finish(q.job("test", "measured"))
            self.assertFalse(normal.get("nocapture", False))
            self.assertNotIn(marker, Path(normal["log"]).read_text())
            self.assertNotIn(warning, Path(normal["log"]).read_text())

            submitted = q.job("test", "--nocapture", "measured", "alpha")
            self.assertTrue(submitted["nocapture"])
            retained = q.finish(submitted)
            self.assertIn(marker, Path(retained["log"]).read_text())
            self.assertIn(warning, Path(retained["log"]).read_text())
            self.assertEqual(Path(retained["log"]).read_text().count("test result: ok. 1 passed"), 2)
            self.assertTrue(retained["nocapture"])

            ignored = q.finish(q.job("test", "--test", "it", "--ignored", "--nocapture"))
            self.assertEqual(ignored["state"], "passed")
            miss = q.finish(q.job("test", "--nocapture", "typo_matches_nothing"), ok=False)
            self.assertEqual(miss["state"], "failed")
            self.assertIn("no passing test matched", miss["error"])

    def test_gate_passes_fmt_clippy_and_tests_then_stops_at_the_first_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            passed = q.finish(q.job("gate"))
            self.assertEqual((passed["profile"], passed["tests"]["failed"]), ("playtest", 0))
            shipping = q.finish(q.job("gate", "--profile", "release"))
            self.assertEqual(shipping["profile"], "release")
            self.assertGreaterEqual(passed["tests"]["passed"], 2)
            self.assertIn("gate passed", Path(passed["log"]).read_text())
            (q.repo / "src/main.rs").write_text(GOOD.replace("fn main() {}", "fn   main( ) { }"))
            q.git("commit", "-qam", "unformatted")
            bad = q.finish(q.job("gate"), ok=False)
            self.assertEqual(bad["state"], "failed")
            log = Path(bad["log"]).read_text()
            self.assertIn("Diff in", log)
            self.assertNotIn("== cargo clippy", log)
            self.assertIn("Diff in", q.cli("log", bad["id"]).stdout)

    def test_check_lints_and_type_checks_tests_without_running_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            passed = q.finish(q.job("check"))
            self.assertEqual(passed["kind"], "check")
            self.assertIn("check passed", Path(passed["log"]).read_text())
            self.assertNotIn("== cargo test", Path(passed["log"]).read_text())
            # A test that would fail is not run: only the gate finds that out.
            (q.repo / "src/main.rs").write_text(
                GOOD + '\n#[test]\nfn red() {\n    panic!("runs only in a gate");\n}\n')
            q.git("commit", "-qam", "a failing test")
            self.assertEqual(q.finish(q.job("check"))["state"], "passed")
            # Test code that does not compile stops it.
            (q.repo / "src/main.rs").write_text(
                GOOD + '\n#[cfg(test)]\nmod broken {\n    fn f() -> u32 {\n        "text"\n    }\n}\n')
            q.git("commit", "-qam", "test code that does not compile")
            bad = q.finish(q.job("check"), ok=False)
            self.assertEqual(bad["state"], "failed")
            self.assertIn("mismatched types", Path(bad["log"]).read_text())

    def test_walk_passes_save_lines_game_flags_and_reports_the_aid(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            copy = Path(tmp) / "kit/queue/pwq"
            copy_queue_kit(copy)
            walk = Path(tmp) / "kit/integrations/roadside/walk/walk.sh"
            walk.parent.mkdir(parents=True)
            walk.write_text('#!/bin/sh\nset -eu\nmkdir "$ROADSIDE_WALK_OUT"\ncd "$ROADSIDE_WALK_OUT"\n'
                            'printf "%s\\n" "$@" > args\nprintf "1,0.2\\n" > frames.csv\n'
                            'printf "INFO Playtest aid: placed a mutt\\n" > game.log\n'
                            'printf "fixture" > "$6-0.png"\n')
            walk.chmod(0o755)
            job = q.job("walk", "-x", "1", "-y", "-2.2129629", "-z", "2", "--car", "30 0 10 -1.5708",
                        "--extra", "chapter1 done|finished 1",
                        "--timeout", "90", "--", "--place", "mutt", "3", "4", "--orders", "5,6 7,8",
                        binary=copy)
            done = q.finish(job)
            args = (Path(done["walk_output"]) / "args").read_text().splitlines()
            self.assertEqual(args[-7:], ["--", "--place", "mutt", "3", "4", "--orders", "5,6 7,8"])
            self.assertIn("chapter1 done|finished 1", args)
            self.assertEqual(args[args.index("-y") + 1], "-2.2129629")
            self.assertEqual(args[args.index("-k") + 1], "30 0 10 -1.5708")
            self.assertIn("-T", args)
            self.assertEqual(done["aid_lines"], ["INFO Playtest aid: placed a mutt"])
            self.assertTrue(Path(done["screenshots"][0]).is_file())
            self.assertNotIn("-A", args)
            self.assertNotIn("audio_wav", done)
            missing = q.finish(q.job("walk", "--audio", binary=copy), ok=False)
            previous_args = (Path(missing["walk_output"]) / "args").read_text().splitlines()
            self.assertNotIn("-y", previous_args)
            self.assertEqual(missing["state"], "failed")
            wav = Path(tmp) / "fixture.wav"
            with wave.open(str(wav), "wb") as w:
                w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            with walk.open("a") as script:
                script.write(f'cp "{wav}" game.wav\n')
            empty = q.finish(q.job("walk", "--audio", binary=copy), ok=False)
            self.assertIn("empty game audio", empty["error"])
            with wave.open(str(wav), "wb") as w:
                w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                w.writeframes(bytes(4800 * 4))
            audio = q.finish(q.job("walk", "--audio", binary=copy))
            self.assertIn("-A", (Path(audio["walk_output"]) / "args").read_text().splitlines())
            self.assertEqual(audio["audio_seconds"], 0.1)
            self.assertTrue(Path(audio["audio_wav"]).is_file())
            self.assertTrue(Path(audio["audio_wav"]).is_absolute())
            missing_watch = q.finish(q.job("walk", "--watch", binary=copy), ok=False)
            self.assertEqual(missing_watch["state"], "failed")
            with walk.open("a") as script:
                script.write('printf "fixture frame" > watch.jpg\nprintf "fixture video" > "$6.mp4"\n')
            watched = q.finish(q.job("walk", "--watch", "--video", binary=copy))
            args = (Path(watched["walk_output"]) / "args").read_text().splitlines()
            self.assertIn("-W", args)
            self.assertIn("-V", args)
            self.assertTrue(Path(watched["watch_frame"]).is_file())
            self.assertTrue(Path(watched["video_mp4"]).is_file())
            self.assertNotIn("-S", args)
            self.assertNotIn("-g", args)
            self.assertNotIn("gpu_csv", watched)
            self.assertIn("--screen requires WxH",
                          q.cli("walk", "--screen", "2560", ok=False, binary=copy).stderr)
            missing_gpu = q.finish(q.job("walk", "--gpu-log", binary=copy), ok=False)
            self.assertIn("gpu.csv", missing_gpu["error"])
            with walk.open("a") as script:
                script.write('printf "fixture P0" > gpu.csv\n')
            sized = q.finish(q.job("walk", "--gpu-log", "--screen", "2560x1440", binary=copy))
            args = (Path(sized["walk_output"]) / "args").read_text().splitlines()
            self.assertEqual(args[args.index("-S") + 1], "2560x1440")
            self.assertIn("-g", args)
            self.assertEqual(sized["gpu_csv"], str(Path(sized["walk_output"]) / "gpu.csv"))

    def test_cancel_prune_list_and_the_memory_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp)
            (q.repo / "src/main.rs").write_text(GOOD + "\n#[test]\nfn hang() {\n"
                "    std::thread::sleep(std::time::Duration::from_secs(300));\n}\n")
            q.git("commit", "-qam", "hang")
            hung = q.job("test", "hang")
            deadline = time.monotonic() + 60
            while json.loads(q.cli("status", hung["id"]).stdout)["state"] != "running":
                self.assertLess(time.monotonic(), deadline, "never started")
                time.sleep(.2)
            self.assertEqual(json.loads(q.cli("cancel", hung["id"]).stdout)["state"], "interrupted")
            self.assertEqual(q.cli("wait", hung["id"], ok=False).returncode, 1)
            self.assertIn("interrupted", q.cli("list", "--short").stdout)
            kept = q.cli("prune", "--days", "7").stdout
            self.assertIn("removed 0", kept)
            self.assertIn("would remove 1", q.cli("prune", "--days", "0", "--dry-run").stdout)
            self.assertIn("removed 1", q.cli("prune", "--days", "0").stdout)
            self.assertFalse(Path(hung["job"]).exists())
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp, ROADSIDE_QUEUE_MIN_MEM_GB="100000", ROADSIDE_QUEUE_MEM_WAIT_S="1")
            starved = q.finish(q.job("test", "alpha"), ok=False)
            self.assertEqual(starved["state"], "failed")
            self.assertIn("GiB RAM free", starved["error"])

    def test_waiting_jobs_run_in_submission_order_and_the_limit_counts_only_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp, ROADSIDE_QUEUE_JOB_LIMIT_S="600")
            (q.repo / "src/main.rs").write_text(GOOD + "\n#[test]\nfn hang() {\n"
                "    std::thread::sleep(std::time::Duration::from_secs(300));\n}\n")
            q.git("commit", "-qam", "hang")
            hung = q.job("test", "hang")
            deadline = time.monotonic() + 60
            while json.loads(q.cli("status", hung["id"]).stdout)["state"] != "running":
                self.assertLess(time.monotonic(), deadline, "never started")
                time.sleep(.2)
            waiting = [q.job("test", name) for name in ("alpha", "beta", "alpha", "beta")]
            q.cli("cancel", hung["id"])
            started = [q.finish(job)["started"] for job in waiting]
            self.assertEqual(started, sorted(started))
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp, ROADSIDE_QUEUE_JOB_LIMIT_S="3")
            (q.repo / "src/main.rs").write_text(GOOD + "\n#[test]\nfn hang() {\n"
                "    std::thread::sleep(std::time::Duration::from_secs(300));\n}\n")
            q.git("commit", "-qam", "hang")
            slow = q.finish(q.job("test", "hang"), ok=False)
            self.assertEqual(slow["state"], "interrupted")


def load_pwq(state):
    """The pwq script as a module whose queue home is `state`."""
    os.environ["ROADSIDE_QUEUE_HOME"] = str(state)
    loader = importlib.machinery.SourceFileLoader("pwq_under_test", str(CLI))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("pwq_under_test", loader))
    loader.exec_module(module)
    return module


class PriorityTest(unittest.TestCase):
    def test_changes_are_the_task_branches_merged_beyond_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

            def commit(name):
                (repo / name).write_text(name)
                git("add", name)
                git("commit", "-qm", name)

            pwq = load_pwq(root / "state")
            git("init", "-q", "-b", "main")
            git("config", "user.email", "queue@example.invalid")
            git("config", "user.name", "Queue fixture")
            commit("base")
            base = git("rev-parse", "HEAD")
            for feature in ("f1", "f2", "f3"):
                git("switch", "-qc", feature, "main")
                for part in (1, 2, 3):
                    commit(f"{feature}-{part}")
            # A plain task branch is one change however many commits it has.
            self.assertEqual(pwq.count_changes(repo, git("rev-parse", "f1")), 1)
            git("switch", "-qc", "integration", "main")
            for feature in ("f1", "f2", "f3"):
                git("merge", "-q", "--no-ff", "-m", f"Merge {feature}", feature)
            self.assertEqual(pwq.count_changes(repo, git("rev-parse", "integration")), 3)
            # Main moves on and the branch merges it: that merge is not a change.
            git("switch", "-q", "main")
            commit("hotfix")
            git("switch", "-q", "integration")
            git("merge", "-q", "--no-ff", "-m", "Merge main into integration", "main")
            self.assertEqual(pwq.count_changes(repo, git("rev-parse", "integration")), 3)
            # A build of main counts from the last passed gate; with none it is one change.
            git("switch", "-q", "main")
            self.assertEqual(pwq.count_changes(repo, git("rev-parse", "main")), 1)
            for feature in ("f1", "f2"):
                git("merge", "-q", "--no-ff", "-m", f"Merge {feature}", feature)
            common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
            gate = pwq.ROOT / ("g" * 32)
            gate.mkdir(parents=True)
            (gate / "job.json").write_text(json.dumps(dict(kind="gate", state="passed", common=common,
                                                          revision=base, ended=1)))
            self.assertEqual(pwq.count_changes(repo, git("rev-parse", "main")), 3)

    def test_rank_prefers_more_changes_then_the_earlier_job_and_ages_small_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwq = load_pwq(Path(tmp))
            small, large = dict(changes=1, submitted=0.0), dict(changes=3, submitted=100.0)
            self.assertGreater(pwq.rank(large, 100.0), pwq.rank(small, 100.0))
            self.assertGreater(pwq.rank(dict(changes=2, submitted=1.0), 5.0),
                               pwq.rank(dict(changes=2, submitted=2.0), 5.0))
            large["changes"] = 1000
            self.assertGreater(pwq.rank(large, 899.0), pwq.rank(small, 899.0))
            self.assertGreater(pwq.rank(small, 900.0), pwq.rank(large, 900.0))
            self.assertGreater(pwq.rank(small, 1000.0), pwq.rank(large, 1000.0))
            self.assertEqual(pwq.rank(dict(submitted=0.0), 0.0)[1], 1)

    def test_a_build_or_playtest_under_five_changes_is_told_to_consolidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwq = load_pwq(Path(tmp))
            self.assertIn("fewer than 5", pwq.consolidation_note("gate", 2, None))
            self.assertIsNone(pwq.consolidation_note("gate", 5, None))
            self.assertIsNone(pwq.consolidation_note("walk", 1, "a repro that must run alone"))
            self.assertIsNone(pwq.consolidation_note("check", 1, None))

    def test_the_queue_listing_skips_a_job_whose_unit_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            dead = Path(tmp) / ("d" * 32)
            dead.mkdir()
            (dead / "job.json").write_text(json.dumps(dict(
                id="d" * 32, unit="roadside-queue-" + "d" * 32 + ".service", kind="gate", state="queued",
                revision="a" * 40, checkout="/tmp/worktree", profile="playtest", changes=9, submitted=1.0)))
            listed = subprocess.run([sys.executable, CLI, "queue"], capture_output=True, text=True, timeout=30,
                                    env=dict(os.environ, ROADSIDE_QUEUE_HOME=tmp))
            self.assertEqual((listed.returncode, listed.stdout), (0, ""), listed.stderr)

    def test_the_lane_goes_to_the_job_with_the_most_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Fixture(self, tmp, ROADSIDE_QUEUE_JOB_LIMIT_S="600")
            (q.repo / "src/main.rs").write_text(GOOD + "\n#[test]\nfn hang() {\n"
                "    std::thread::sleep(std::time::Duration::from_secs(300));\n}\n")
            q.git("commit", "-qam", "hang")
            hung = q.job("test", "hang")
            deadline = time.monotonic() + 60
            while json.loads(q.cli("status", hung["id"]).stdout)["state"] != "running":
                self.assertLess(time.monotonic(), deadline, "never started")
                time.sleep(.2)
            small = q.cli("test", "alpha", "--changes", "1", "--single", "a fixture that runs alone")
            self.assertNotIn("consolidation", small.stderr)
            small = json.loads(small.stdout)
            self.assertEqual((small["changes"], small["single"]), (1, "a fixture that runs alone"))
            noted = q.cli("test", "beta", "--changes", "2")
            self.assertIn("fewer than 5", noted.stderr)
            noted = json.loads(noted.stdout)
            large = json.loads(q.cli("test", "alpha", "--changes", "6").stdout)
            self.assertEqual([line.split()[1] for line in q.cli("queue").stdout.splitlines()],
                             ["rank"] * 3)
            self.assertEqual([line.split()[3] for line in q.cli("queue").stdout.splitlines()],
                             [large["id"][:8], noted["id"][:8], small["id"][:8]])
            self.assertIn("[6 changes]", q.cli("list", "--short").stdout)
            q.cli("cancel", hung["id"])
            started = {name: q.finish(job)["started"]
                       for name, job in (("large", large), ("noted", noted), ("small", small))}
            self.assertLess(started["large"], started["noted"])
            self.assertLess(started["noted"], started["small"])


class SccacheWrapperTest(unittest.TestCase):
    """Run the dependency wrapper with local compiler and cache stand-ins."""

    def run_wrapper(self, source="registry/src/index/dep", *, compiler=("echo", "rustc"), rustc_args=(), cache=None, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "sccache"
            if cache != "":
                fake.write_text('#!/bin/sh\n' + (cache if cache is not None else
                                'test "${#TMPDIR}" -gt 108 && test "$TMPDIR" -ef "$FIXTURE_TMP" || exit 99\n'
                                'test "$SCCACHE_SERVER_PORT" = 4226 && test -z "$SCCACHE_START_SERVER" || exit 98\n'
                                'test -z "$CARGO_TARGET_DIR$CARGO_BUILD_BUILD_DIR$CARGO_BUILD_JOBS" || exit 97\n'
                                'echo "via-sccache $@"\n'))
                fake.chmod(0o755)
            manifest = Path(tmp) / source
            manifest.mkdir(parents=True)
            env = {"PATH": os.defpath, "CARGO_HOME": tmp, "CARGO_MANIFEST_DIR": str(manifest),
                   "PWQ_SCCACHE_BIN": str(fake), "TMPDIR": tmp, "FIXTURE_TMP": tmp,
                   "CARGO_TARGET_DIR": "target", "CARGO_BUILD_BUILD_DIR": "build", "CARGO_BUILD_JOBS": "4",
                   "SCCACHE_SERVER_PORT": "1234", "SCCACHE_START_SERVER": "1", **extra}
            wrapper = CLI.with_name("sccache-deps")
            return subprocess.run([wrapper, *compiler, *rustc_args],
                                  env=env, text=True, capture_output=True)

    def test_registry_and_git_dependencies_use_sccache(self):
        for source in ("registry/src/index/dep", "git/checkouts/dep/hash"):
            with self.subTest(source=source):
                result = self.run_wrapper(source, rustc_args=("args",))
                self.assertEqual((0, "via-sccache echo rustc args\n"), (result.returncode, result.stdout))

    def test_workspace_and_incremental_compiles_skip_sccache(self):
        for source, args, extra in (
            ("registry/src/index/dep", (), {"CARGO_PRIMARY_PACKAGE": "1"}),
            ("snapshot/crates/game", (), {}),
            ("registry/src-other/dep", (), {}),
            ("registry/src/index/dep", ("-C", "incremental=target/incremental"), {}),
        ):
            with self.subTest(source=source, args=args, extra=extra):
                result = self.run_wrapper(source, rustc_args=args, **extra)
                self.assertEqual((0, " ".join(("rustc", *args)) + "\n"), (result.returncode, result.stdout))

    def test_workspace_incremental_setting_does_not_skip_nonincremental_dependencies(self):
        for key in ("CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"):
            result = self.run_wrapper(**{key: "1"})
            self.assertEqual(result.stdout, "via-sccache echo rustc\n")

    def test_missing_and_failed_cache_fall_back_to_rustc(self):
        for cache in ("", "echo 'sccache: error: offline' >&2\nexit 2\n"):
            with self.subTest(cache=cache):
                result = self.run_wrapper(cache=cache)
                self.assertEqual((0, "rustc\n", ""), (result.returncode, result.stdout, result.stderr))

            retained = self.run_wrapper(cache=cache, compiler=("printenv",), rustc_args=(
                "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "CARGO_BUILD_JOBS"))
            self.assertEqual(retained.stdout.splitlines(), ["target", "build", "4"])

    def test_compiler_failure_keeps_diagnostics_and_status(self):
        result = self.run_wrapper(cache="echo 'error: rustc failed' >&2\nexit 6\n")
        self.assertEqual((6, "", "error: rustc failed\n"),
                         (result.returncode, result.stdout, result.stderr))



class DfNoteTest(unittest.TestCase):
    """df-note writes the next numbered handoff and records it through the factory."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.folder = self.dir / "docs" / "2026-12-05-demo-factory"
        (self.folder / "handoffs").mkdir(parents=True)
        (self.folder / "handoffs" / "02-workspace-ready.json").write_text("{}")
        # A stand-in factory package that records the file it was given.
        package = self.dir / "factory" / "dark_factory"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(
            "import sys, pathlib\n"
            "args = sys.argv[1:]\n"
            "if 'BREAK' in pathlib.Path(args[-1]).read_text():\n"
            "    sys.exit('dark_factory: refused')\n"
            "pathlib.Path(args[1], 'recorded.txt').write_text(args[-1])\n")
        (self.folder / "run").mkdir()

    def note(self, *args):
        env = {**os.environ, "DF_DOCS": str(self.dir / "docs"), "DF_FACTORY": str(self.dir / "factory")}
        return subprocess.run([sys.executable, str(Path(__file__).with_name("df-note")), "demo", *args],
                              env=env, text=True, capture_output=True)

    def test_a_note_is_the_next_numbered_progress_event_and_is_recorded(self):
        done = self.note("Fix round: worker Pi deepseek-flash, brief x")
        self.assertEqual(done.returncode, 0, done.stderr)
        written = self.folder / "handoffs" / "03-fix-round-worker-pi.json"
        event = json.loads(written.read_text())
        self.assertEqual(event, {"type": "progress", "task_id": "demo", "attempt_id": "demo-attempt-1",
                                 "message": "Fix round: worker Pi deepseek-flash, brief x"})
        temporary = written.with_suffix(".json.tmp")
        self.assertEqual((self.folder / "run" / "recorded.txt").read_text(), str(temporary))
        self.assertTrue(written.is_file())
        self.assertFalse(temporary.exists())
        self.assertEqual(self.note("Second").returncode, 0)
        self.assertTrue((self.folder / "handoffs" / "04-second.json").exists())

    def test_the_attempt_is_chosen_and_a_refused_record_leaves_no_file(self):
        self.assertEqual(self.note("Rework", "--attempt", "2").returncode, 0)
        event = json.loads(next((self.folder / "handoffs").glob("03-*.json")).read_text())
        self.assertEqual(event["attempt_id"], "demo-attempt-2")
        before = sorted(p.name for p in (self.folder / "handoffs").iterdir())
        refused = self.note("BREAK it")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(sorted(p.name for p in (self.folder / "handoffs").iterdir()), before)

    def test_an_unknown_run_or_an_empty_message_is_refused(self):
        env = {**os.environ, "DF_DOCS": str(self.dir / "docs"), "DF_FACTORY": str(self.dir / "factory")}
        tool = str(Path(__file__).with_name("df-note"))
        missing = subprocess.run([sys.executable, tool, "nope", "x"], env=env, text=True, capture_output=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertNotEqual(self.note("   ").returncode, 0)


class DfLaunchTest(unittest.TestCase):
    """df-launch starts a worker, proves it started, beats, and journals its start and end (stub runtimes)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.folder = self.dir / "docs" / "2026-12-05-demo-factory"
        (self.folder / "handoffs").mkdir(parents=True)
        (self.folder / "run").mkdir()
        package = self.dir / "factory" / "dark_factory"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(
            "import json, os, sys\nopen(os.environ['DF_STUB_LOG'], 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n")
        (package / "watch.py").write_text(
            "import json, os\n"
            "def write_heartbeat(store, attempt_id, **fields):\n"
            "    open(os.environ['DF_STUB_BEATS'], 'a').write(json.dumps({'run': str(store.root), 'attempt': attempt_id, **fields}) + '\\n')\n")
        self.wt = self.dir / "wt"
        (self.wt / "reports").mkdir(parents=True)
        self.work = self.wt / "demo"
        self.work.mkdir()
        self.brief = self.dir / "brief.md"
        self.brief.write_text("do the work")
        self.calls = self.dir / "calls.log"
        self.argv_log = self.dir / "argv.log"
        self.env = {**os.environ, "DF_DOCS": str(self.dir / "docs"), "DF_FACTORY": str(self.dir / "factory"),
                    "DF_PYTHON": sys.executable,
                    "DF_WT": str(self.wt), "DF_STUB_LOG": str(self.calls), "DF_STUB_BEATS": str(self.dir / "beats.log"),
                    "DF_LAUNCH_BEAT": "0.2",
                    "DF_PI_SESSIONS": str(self.dir / "sessions")}

    def stub(self, name, body):
        path = self.dir / name
        path.write_text("#!/usr/bin/env python3\nimport json, os, sys, time\n"
                        "open(os.environ['ARGV_LOG'], 'a').write(json.dumps(sys.argv[1:] + [sys.stdin.read() if "
                        "not sys.stdin.isatty() else '']) + '\\n')\n" + body)
        path.chmod(0o755)
        return str(path)

    def launch(self, runtime, binary, *args):
        env = {**self.env, f"DF_LAUNCH_{runtime.upper()}": binary, "ARGV_LOG": str(self.argv_log)}
        return subprocess.run([sys.executable, str(Path(__file__).with_name("df-launch")), "demo", "--runtime", runtime,
                               "--foreground", "--brief", str(self.brief), "--cwd", str(self.work), *args],
                              env=env, text=True, capture_output=True, timeout=60)

    def events(self):
        return [json.loads(p.read_text()) for p in sorted((self.folder / "handoffs").glob("*.json"))]

    def beats(self):
        return [json.loads(line) for line in (self.dir / "beats.log").read_text().splitlines()]

    def codex_stub(self):
        return self.stub("codex", dedent("""\
            from pathlib import Path
            report = Path(sys.argv[sys.argv.index("-o") + 1])
            report.write_text("Codex fixture result.\\n", encoding="utf-8")
            print("{}", flush=True)
        """))

    def assert_codex_report(self, argv):
        end = self.events()[-1]["launch"]
        self.assertEqual(end["completion"], "reported")
        self.assertEqual(end["report"], argv[argv.index("-o") + 1])
        self.assertEqual(Path(end["report"]).read_text(encoding="utf-8"), "Codex fixture result.\n")

    def test_a_worker_that_runs_is_journaled_confirmed_and_beaten_and_its_end_recorded(self):
        # Keep the stub alive until the supervisor has confirmed it and sent a periodic beat.
        pi = self.stub("pi", dedent(f"""\
            from pathlib import Path
            print('working', flush=True)
            handoffs = Path({str(self.folder / 'handoffs')!r})
            beats = Path(os.environ['DF_STUB_BEATS'])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if beats.is_file() and any(handoffs.glob('*-launch-confirmed.json')) and beats.read_text().count('\\n') >= 2:
                    sys.exit(0)
                time.sleep(0.05)
            sys.exit('supervisor did not confirm and beat')
        """))
        done = self.launch("pi", pi)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        events = self.events()
        self.assertEqual(len(events), 4, events)
        requested, started, confirmed, ended = events
        launch = requested["launch"]
        self.assertEqual((launch["phase"], launch["runtime"], launch["model"], launch["reasoning_effort"]),
                         ("start", "pi", "deepseek/deepseek-flash", "max"))
        self.assertNotIn("process", requested)
        self.assertTrue(started["message"].startswith("Worker started"), started)
        pid = started["process"]["pid"]
        self.assertGreater(pid, 0)
        self.assertEqual(started["process"], {"pid": pid, "runtime": "pi", "launch_id": launch["id"]})
        self.assertEqual(confirmed["process"], started["process"])
        self.assertTrue(confirmed["message"].startswith("Worker confirmed alive: output seen"), confirmed)
        end = ended["launch"]
        self.assertEqual((end["id"], end["phase"], end["outcome"], end["exit_code"], end["completion"]),
                         (launch["id"], "end", "exited", 0, "reported"))
        self.assertEqual(Path(end["report"]).read_text(), "working\n")
        beats = self.beats()
        self.assertGreaterEqual(len(beats), 3)  # start, at least one on the way, the end
        for beat in beats:
            self.assertEqual((beat["attempt"], beat["task_id"], beat["runtime"], beat["pid"], beat["run"]),
                             ("demo-attempt-1", "demo", "pi", pid, str(self.folder / "run")))
        self.assertTrue(all(beat.get("exit_code") is None for beat in beats[:-1]), beats)
        self.assertEqual(beats[-1]["exit_code"], 0)

    def test_a_worker_that_starts_but_never_speaks_is_killed_and_reported(self):
        pi = self.stub("pi", "time.sleep(60)\n")
        done = self.launch("pi", pi, "--confirm-seconds", "1.5")
        self.assertEqual(done.returncode, 2, done.stderr + done.stdout)
        events = self.events()
        self.assertEqual(len(events), 3, events)
        requested, started, ended = events
        launch = requested["launch"]
        self.assertEqual(launch["phase"], "start")
        self.assertTrue(started["message"].startswith("Worker started"), started)
        self.assertEqual(started["process"]["launch_id"], launch["id"])
        pid = started["process"]["pid"]
        end = ended["launch"]
        self.assertEqual((end["id"], end["phase"], end["outcome"], end["exit_code"], end["returncode"]),
                         (launch["id"], "end", "did-not-start", -signal.SIGKILL, 2))
        self.assertIn("alive but no output", ended["message"])
        beat = self.beats()[-1]
        self.assertEqual((beat["pid"], beat["exit_code"], beat["startup_error"]), (pid, 2, ended["message"]))

    def test_a_worker_that_exits_at_once_without_output_did_not_start(self):
        pi = self.stub("pi", "sys.exit(3)\n")
        done = self.launch("pi", pi)
        self.assertEqual(done.returncode, 3)
        self.assertEqual(self.events()[-1]["launch"]["outcome"], "did-not-start")

    def test_codex_gets_the_ruled_model_the_brief_on_stdin_and_the_git_dir_to_commit(self):
        repo = self.dir / "repo"
        repo.mkdir()
        run = lambda *args, cwd=repo: subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        run("init", "-q", "-b", "main")
        run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i")
        worktree = self.dir / "linked"
        run("worktree", "add", "-q", "-b", "task", str(worktree))
        codex = self.codex_stub()
        done = self.launch("codex", codex, "--cwd", str(worktree))
        self.assertEqual(done.returncode, 0, done.stderr)
        argv = json.loads(self.argv_log.read_text().splitlines()[0])
        self.assertEqual(argv[:3], ["exec", "-C", str(worktree)])
        for pair in (["--sandbox", "workspace-write"], ["-m", "gpt-6.2-sol"], ["-c", "model_reasoning_effort=high"]):
            self.assertIn(pair, [argv[i:i + 2] for i in range(len(argv))])
        pairs = [argv[i:i + 2] for i in range(len(argv))]
        git_dir = str(repo / ".git" / "worktrees" / "linked")
        self.assertIn(["--add-dir", git_dir], pairs)
        for shared in ("objects", "refs", "logs"):  # the shared database a commit writes to
            self.assertIn(["--add-dir", str(repo / ".git" / shared)], pairs)
        self.assertNotIn(["--add-dir", str(repo / ".git")], pairs, "not the whole common dir (config, hooks)")
        self.assertEqual(argv[-2], "-")  # the launch brief is on stdin
        self.assertTrue(argv[-1].startswith("do the work\n\n"))
        self.assertIn(f"assigned linked worktree `{worktree}`", argv[-1])
        self.assertEqual(self.brief.read_text(), "do the work")
        self.assert_codex_report(argv)

    def test_a_read_only_reviewer_gets_no_writable_dirs_and_a_chosen_model(self):
        codex = self.codex_stub()
        done = self.launch("codex", codex, "--sandbox", "read-only", "--model", "gpt-6.1-terra", "--effort", "max")
        self.assertEqual(done.returncode, 0, done.stderr)
        argv = json.loads(self.argv_log.read_text().splitlines()[0])
        self.assertNotIn("--add-dir", argv)
        self.assertIn("read-only", argv)
        self.assertIn("model_reasoning_effort=max", argv)
        self.assertIn("gpt-6.1-terra", argv)
        self.assertEqual(argv[-2:], ["-", self.brief.read_text()])
        self.assert_codex_report(argv)


class DfCloseTest(unittest.TestCase):
    """df-close records the close-out and checks for delivery (stub factory)."""

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.destination), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def commit(self, name):
        (self.destination / name).write_text(name)
        self.git("add", name)
        self.git("commit", "-m", name)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        # a tiny real destination: OLD (the pinned base) <- BASE (main's tip) <- SHA (the task branch)
        self.destination = self.dir / "destination"
        self.destination.mkdir()
        self.git("init", "-b", "main")
        self.OLD, self.BASE = self.commit("old"), self.commit("base")
        self.git("checkout", "-b", "demo")
        self.SHA = self.commit("task")
        self.git("checkout", "main")
        self.folder = self.dir / "docs" / "2026-12-05-demo-factory"
        (self.folder / "handoffs").mkdir(parents=True)
        (self.folder / "run").mkdir()
        package = self.dir / "factory" / "dark_factory"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text(dedent("""\
            import json, os, sys
            from pathlib import Path

            command, *args = sys.argv[3:]
            log = Path(os.environ['STUB_LOG'])
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            recorded = {call[1]['type']: call[1] for call in calls if call[0] == 'record'}
            approval = recorded.get('approve')
            if command == 'packet':
                base = recorded.get('rebase', {}).get('expected_base', os.environ['STUB_BASE'])
                delivery = {'adapter': 'git', 'branch': 'demo', 'paths': ['x'], 'target_branch': 'main',
                            'destination': os.environ['STUB_DEST'], 'expected_base': base}
                task = {'current_attempt': 'demo-attempt-1', 'status': 'running',
                        'spec': {'checks': ['alpha', 'beta'], 'delivery': delivery}}
                if approval:
                    task.update(status='accepted', attempts=[{'approval': approval}])
                print(json.dumps({'task': task}))
                sys.exit(0)
            if command == 'record':
                args = [json.loads(Path(args[0]).read_text())]
            elif command == 'deliver' and approval and args[:2] == ['demo', '--integration-merge']:
                print(json.dumps({'status': 'delivered', 'verified': True, 'identity': approval['identity'],
                                  'promoted_identity': args[2]}))
            else:
                sys.exit(f'unexpected factory call: {command} {args}')
            with log.open('a') as stream:
                stream.write(json.dumps([command, *args]) + '\\n')
        """))
        self.log = self.dir / "record.log"
        self.env = {**os.environ, "DF_DOCS": str(self.dir / "docs"), "DF_FACTORY": str(self.dir / "factory"),
                    "DF_PYTHON": sys.executable,
                    "STUB_LOG": str(self.log), "STUB_DEST": str(self.destination), "STUB_BASE": self.OLD}
        self.spec = self.dir / "spec.json"
        self.write_spec({"alpha": {"method": "m1", "reference": "/r1"}, "beta": {"method": "m2", "reference": "/r2"}})

    def write_spec(self, evidence, **extra):
        self.spec.write_text(json.dumps({"reviewer": "rev", "review_reference": "/rev.md", "approver": "boss",
                                         "authority": "ruling", "source": "me", "evidence": evidence, **extra}))

    def close(self, *args):
        return subprocess.run([sys.executable, str(Path(__file__).with_name("df-close")), "demo", "--spec",
                               str(self.spec), "--sha", self.SHA, *args], env=self.env, capture_output=True, text=True)

    def events(self):
        return sorted((self.folder / "handoffs").glob("*.json"))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_records_rebase_candidate_review_and_approve_in_order_with_one_evidence_entry_per_check(self):
        done = self.close("--base", self.BASE)
        self.assertEqual(done.returncode, 0, done.stderr)
        names = [path.name for path in self.events()]
        self.assertEqual([n.split("-", 1)[1] for n in names], ["rebase.json", "candidate.json", "review.json", "approve.json"])
        self.assertEqual([n[:2] for n in names], ["01", "02", "03", "04"])
        self.assertEqual(json.loads(self.events()[0].read_text())["expected_base"], self.BASE)
        candidate = json.loads(self.events()[1].read_text())
        self.assertEqual([e["check_id"] for e in candidate["evidence"]], ["alpha", "beta"])
        self.assertEqual({e["candidate_identity"] for e in candidate["evidence"]}, {self.SHA})
        review = json.loads(self.events()[2].read_text())
        self.assertEqual(review["checks"], {"alpha": "pass", "beta": "pass"})
        self.assertNotIn("paths", review["delivery"])
        self.assertEqual(review["delivery"]["expected_base"], self.BASE)
        self.assertEqual(self.calls(), [["record", json.loads(path.read_text())] for path in self.events()])
        self.assertIn(f"status accepted; next: merge {self.SHA} into main", done.stdout)
        self.assertEqual(self.git("rev-parse", "refs/heads/main"), self.BASE)

    def test_no_rebase_when_the_base_is_already_pinned_and_delivery_is_verified(self):
        self.env["STUB_BASE"] = self.BASE
        # Represent a landing that already happened using a two-parent commit in the scratch repo.
        tree = self.git("rev-parse", f"{self.SHA}^{{tree}}")
        landing = self.git("commit-tree", tree, "-p", self.BASE, "-p", self.SHA, "-m", "Landing")
        self.git("update-ref", "refs/heads/main", landing, self.BASE)
        done = self.close("--base", self.BASE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([p.name.split("-", 1)[1] for p in self.events()], ["candidate.json", "review.json", "approve.json"])
        self.assertEqual(self.calls(), [["record", json.loads(path.read_text())] for path in self.events()]
                         + [["deliver", "demo", "--integration-merge", landing]])
        self.assertIn("demo: verified delivery to main", done.stdout)
        self.assertEqual(json.loads(done.stdout.splitlines()[-1]), {
            "status": "delivered", "verified": True, "identity": self.SHA, "promoted_identity": landing})
        self.assertEqual(self.git("rev-parse", "refs/heads/main"), landing)

    def test_a_check_without_evidence_or_an_unknown_one_is_refused_and_nothing_is_written(self):
        # STUB_BASE stays OLD (a stale pin): a rebase would be recorded first if the evidence were not checked before it
        self.write_spec({"alpha": {"method": "m", "reference": "/r"}})
        missing = self.close()
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("missing ['beta']", missing.stderr)
        self.write_spec({"alpha": {"method": "m", "reference": "/r"}, "beta": {"method": "m", "reference": "/r"},
                         "gamma": {"method": "m", "reference": "/r"}})
        unknown = self.close()
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("unknown ['gamma']", unknown.stderr)
        self.assertEqual(self.events(), [])

    def test_dry_run_records_nothing_and_a_short_hash_is_refused(self):
        dry = self.close("--dry-run", "--base", self.BASE)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("[dry run] candidate", dry.stdout)
        self.assertEqual(self.events(), [])
        self.assertFalse(self.log.exists())
        short = subprocess.run([sys.executable, str(Path(__file__).with_name("df-close")), "demo", "--spec", str(self.spec),
                                "--sha", "abc123"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(short.returncode, 0)
        self.assertIn("40-hex", short.stderr)

if __name__ == "__main__":
    unittest.main()
