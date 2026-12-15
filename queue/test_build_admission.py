"""Exercise automatic routing and worker admission with a fake systemd launcher."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch

import build_admission as admission
from queue_lanes import CHECKS_ONLY_MARKER


CLI = Path(__file__).with_name("pwq").resolve()
GIB = admission.GIB
FIXTURE_CLI = """
import os
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(sys.argv[1]).parent))
import build_admission
import lane_support
from pwq_fixture import install_ledger

if "FIXTURE_HOLDS" in os.environ:
    install_ledger()
os.cpu_count = lambda: 8

def free(resource, default):
    path = os.environ.get(f"FIXTURE_FREE_{resource}")
    return int(Path(path).read_text()) if path else default

lane_support.mem_available_gb = lambda: free("RAM", 12)
lane_support.shutil.disk_usage = lambda path: SimpleNamespace(free=free("DISK", 20) * 2**30)
build_admission.memory_budget = lambda: int(Path(os.environ["FIXTURE_BUDGET"]).read_text())
build_admission.service_peak_bytes = lambda unit: 2**31
build_admission.HOST_RUNTIME = Path(os.environ["FIXTURE_RUNTIME"])
sleep = time.sleep
time.sleep = lambda seconds: sleep(min(seconds, 0.05))
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class ParallelBuildTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.a = self.root / "roadside-queue"
        self.b = self.root / "roadside-queue-b"
        self.b.mkdir(mode=0o700)
        (self.b / "submit.lock").touch(mode=0o600)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.launches = self.root / "launches"
        self.script("systemd-run", 'printf "%s\n" "$@" >> "$FIXTURE_LAUNCHES"')
        self.script("systemctl", "echo loaded")
        self.script("cargo", 'printf "%s\n" "$CARGO_TARGET_DIR" "$CARGO_BUILD_BUILD_DIR" > "$PWQ_OUT/cargo"')
        self.budget = self.root / "budget"
        runtime = self.root / "runtime"
        runtime.mkdir(mode=0o700)
        self.holds = self.root / "holds.json"
        self.set_holds({})
        self.budget.write_text(str(20 * GIB))
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        ROADSIDE_QUEUE_HOME=str(self.a), ROADSIDE_QUEUE_JOBS="6",
                        ROADSIDE_QUEUE_MIN_MEM_GB="0", ROADSIDE_QUEUE_MIN_DISK_GB="0",
                        FIXTURE_LAUNCHES=str(self.launches), FIXTURE_BUDGET=str(self.budget),
                        FIXTURE_HOLDS=str(self.holds), FIXTURE_RUNTIME=str(runtime))
        for key in ("DF_TASK", "DF_ATTEMPT", "DF_RESOURCE_GROUP", "DF_ISOLATED_WALKS", "PWQ_DRIVER"):
            self.env.pop(key, None)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "queue@example.invalid")
        self.git("config", "user.name", "Fixture")
        self.config = {
            "parallel_builds": True,
            "phases": {
                "check": {"run": ["true"]},
                "build": {"run": ["cargo build",
                                  # Publish readiness from the same shell that holds the lock until release.
                                  'printf "%s\n" "$PWQ_TREE" "$PWQ_CACHE" > "$PWQ_OUT/paths.tmp" && '
                                  'mv "$PWQ_OUT/paths.tmp" "$PWQ_OUT/paths" && '
                                  'while [ ! -f "$PWQ_OUT/release" ]; do sleep .02; done']},
                "verify": {"needs": "build", "run": ["true"]},
                "package-dev": {"run": ["true"]},
                "test": {"run": ["true"]},
                "gate": {"run": ["true"]},
            },
        }
        self.commit_config()

    def script(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True, env=self.env).strip()

    def commit_config(self):
        (self.repo / "pwq.json").write_text(json.dumps(self.config))
        self.git("add", "pwq.json")
        self.git("commit", "-qm", "configure fixture")

    def set_holds(self, records):
        tmp = self.holds.with_suffix(".tmp")
        tmp.write_text(json.dumps(records))
        tmp.replace(self.holds)

    def invoke(self, *args, home=None):
        env = dict(self.env, ROADSIDE_QUEUE_HOME=str(home)) if home is not None else self.env
        return subprocess.Popen([sys.executable, "-B", "-c", FIXTURE_CLI, str(CLI), *args],
                                cwd=self.repo, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def receipt(self, process):
        stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        return json.loads(stdout)

    def submit(self, *args, home=None):
        return self.receipt(self.invoke(*args, home=home))

    def home(self, data):
        return Path(data["job"]).parent

    def cache_key(self, data):
        return hashlib.sha256(os.fsencode(data["common"])).hexdigest()[:16]

    def seed(self, data, **changes):
        home, key = self.home(data), self.cache_key(data)
        cache = home / "cache" / key
        cache.mkdir(parents=True, exist_ok=True)
        state = admission.cache_state(cache, home / "snapshots" / key / "target", record=True)
        data.update(state="passed", exit_code=0, ended=time.time(), run_s=20, peak_bytes=2 * GIB,
                    cache_state=state)
        data.update(changes)
        (Path(data["job"]) / "job.json").write_text(json.dumps(data))

    def worker(self, data):
        process = subprocess.Popen([sys.executable, "-B", "-c", FIXTURE_CLI, str(CLI), "_run", data["id"]],
                                   env=dict(self.env, ROADSIDE_QUEUE_HOME=str(self.home(data))),
                                   start_new_session=True)
        self.addCleanup(self.stop_worker, process)
        return process

    def stop_worker(self, process):
        if process.poll() is None:
            os.killpg(process.pid, 9)
            process.wait(timeout=5)

    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("worker did not make progress")
            time.sleep(.025)

    def record(self, data):
        return json.loads((Path(data["job"]) / "job.json").read_text())

    def out_path(self, data, name):
        return Path(data["job"]) / "out" / name

    def add_lane(self, letter, *, checks_only=False):
        home = self.a.with_name(f"roadside-queue-{letter}")
        home.mkdir()
        (home / "submit.lock").touch()
        if checks_only:
            (home / CHECKS_ONLY_MARKER).touch()
        return home

    def hold_checks(self):
        # Use the same fake Cargo command and release handshake as the build fixture.
        commands = self.config["phases"]["build"]["run"]
        self.config["phases"]["check"]["run"] = ["cargo check", commands[1]]

    def start_held(self, job):
        worker = self.worker(job)
        self.wait_for(lambda: self.out_path(job, "paths").is_file())
        return worker

    def release(self, job, worker):
        self.out_path(job, "release").touch()
        self.assertEqual(worker.wait(timeout=8), 0)

    def test_two_build_admissions_include_checks_and_block_spillover(self):
        self.hold_checks()
        self.commit_config()
        (self.b / CHECKS_ONLY_MARKER).touch()
        self.add_lane("c", checks_only=True)
        spare = self.add_lane("d")
        for args in (("build",), ("--lane", "b", "check"), ("--lane", "c", "check"),
                     ("--lane", "d", "build")):
            self.seed(self.submit(*args))

        build = self.submit("build")
        check = self.submit("--lane", "b", "check")
        waiting = self.submit("--lane", "c", "check")
        build_worker = self.start_held(build)
        # One occupied slot still permits spillover onto the warm unreserved home.
        routed = self.submit("build")
        self.assertEqual(self.home(routed), spare)
        self.seed(routed)
        check_worker = self.start_held(check)
        waiting_worker = self.worker(waiting)
        self.wait_for(lambda: "parallel build slots" in self.record(waiting).get("wait_reason", ""))
        self.assertEqual(self.record(waiting)["state"], "queued")
        self.assertFalse(self.out_path(waiting, "paths").exists())
        self.wait_for(lambda: not admission.locked(self.home(waiting) / "lane.lock"))
        self.assertEqual(self.home(self.submit("build")), self.a)

        self.release(build, build_worker)
        self.wait_for(lambda: self.out_path(waiting, "paths").is_file())
        self.assertEqual(self.record(check)["state"], "running")
        self.assertNotIn("wait_reason", self.record(waiting))
        self.release(waiting, waiting_worker)
        self.release(check, check_worker)

    def test_long_measured_test_allows_short_checks_with_ram_headroom(self):
        self.hold_checks()
        self.config["phases"]["test"]["run"] = self.config["phases"]["check"]["run"]
        self.commit_config()
        self.add_lane("c", checks_only=True)
        self.seed(self.submit("test"), run_s=270, peak_bytes=8 * GIB)
        self.seed(self.submit("--lane", "b", "check"))
        self.seed(self.submit("--lane", "c", "check"))

        test = self.submit("test")
        test_worker = self.start_held(test)
        # 8 GiB measured plus 10% headroom, plus the 2 GiB check.
        needed = (88 * GIB + 9) // 10 + 2 * GIB
        self.budget.write_text(str(needed))
        check = self.submit("--lane", "b", "check")
        check_worker = self.worker(check)
        self.wait_for(lambda: "insufficient memory" in self.record(check).get("admission_wait", ""))
        self.budget.write_text(str(needed + 1))
        self.wait_for(lambda: self.out_path(check, "paths").is_file())
        self.assertEqual(self.record(test)["state"], "running")

        waiting = self.submit("--lane", "c", "check")
        waiting_worker = self.worker(waiting)
        self.wait_for(lambda: "parallel build slots" in self.record(waiting).get("wait_reason", ""))
        self.release(check, check_worker)
        self.wait_for(lambda: self.out_path(waiting, "paths").is_file())
        self.release(waiting, waiting_worker)
        self.release(test, test_worker)

    def test_build_ceiling_is_shared_by_distinct_queue_parents(self):
        self.hold_checks()
        self.commit_config()
        other = self.root / "other" / "roadside-queue"
        self.seed(self.submit("build"))
        self.seed(self.submit("--lane", "b", "check"))
        self.seed(self.submit("check", home=other))

        build = self.submit("build")
        check = self.submit("--lane", "b", "check")
        waiting = self.submit("check", home=other)
        build_worker = self.start_held(build)
        check_worker = self.start_held(check)
        waiting_worker = self.worker(waiting)
        self.wait_for(lambda: "parallel build slots" in self.record(waiting).get("wait_reason", ""))
        self.assertEqual(self.record(waiting)["state"], "queued")
        self.release(build, build_worker)
        self.wait_for(lambda: self.out_path(waiting, "paths").is_file())
        self.assertEqual(self.record(check)["state"], "running")
        self.release(waiting, waiting_worker)
        self.release(check, check_worker)

    def test_released_detached_playtest_leaves_both_build_slots_free(self):
        self.hold_checks()
        self.config["phases"]["build"] = {
            "run": ["mkdir -p target && touch target/game && chmod +x target/game"],
            "keep": ["target/game"],
        }
        self.config["phases"]["verify"].update(gpu_target=90, walk_slots=1, walk_groups=[[0, 0]],
                                               run=[self.config["phases"]["check"]["run"][1]])
        (self.repo / ".gitignore").write_text("/target/\n")
        self.git("add", ".gitignore")
        self.commit_config()
        self.env["DF_ISOLATED_WALKS"] = "1"
        playtest = self.submit("verify")
        playtest_worker = self.start_held(playtest)
        self.assertTrue(self.record(playtest)["playtest_active"])
        self.seed(self.submit("--lane", "a", "check"))
        self.seed(self.submit("--lane", "b", "check"))
        checks = [self.submit("--lane", lane, "check") for lane in ("a", "b")]
        workers = [self.start_held(job) for job in checks]
        self.assertTrue(self.record(playtest)["playtest_active"])
        for job, worker in zip(checks, workers):
            self.release(job, worker)
        self.release(playtest, playtest_worker)

    def test_single_waits_for_foreign_ram_without_blocking_its_owner(self):
        self.set_holds({"owner": {"ram_gb": 13}})
        blocked = self.submit("test", "--single", "exclusive", "--changes", "10")
        self.assertIsNone(blocked["resource_group"])
        worker = self.worker(blocked)
        self.wait_for(lambda: "RAM" in self.record(blocked).get("wait_reason", ""))
        self.assertFalse(admission.locked(self.a / "lane.lock"))
        self.assertFalse(admission.Admission(self.a).active([self.a]))
        with self.invoke("queue") as proc:
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertIn("13 GiB reserved by other groups", stdout)

        self.env["DF_RESOURCE_GROUP"] = "owner"
        owner = self.submit("test")
        self.assertEqual(owner["resource_group"], "owner")
        self.assertEqual(self.worker(owner).wait(timeout=8), 0)
        self.assertEqual(self.record(blocked)["state"], "queued")
        self.set_holds({})
        self.assertEqual(worker.wait(timeout=8), 0)
        self.assertNotIn("wait_reason", self.record(blocked))

    def test_ram_and_disk_holds_are_added_to_configured_floors(self):
        self.config["phases"]["test"]["mem_gb"] = 4
        self.commit_config()
        self.env.update(ROADSIDE_QUEUE_MIN_MEM_GB="8", ROADSIDE_QUEUE_MEM_WAIT_S="0",
                        ROADSIDE_QUEUE_MIN_DISK_GB="4", ROADSIDE_QUEUE_DISK_WAIT_S="0")
        for holds, expected in (({"ram_gb": 9}, "waiting for RAM"),
                                ({"disk_gb": 17}, "waiting for disk")):
            with self.subTest(holds=holds):
                self.set_holds({"other": holds})
                job = self.submit("test", "--single", "exclusive")
                self.assertEqual(self.worker(job).wait(timeout=8), 1)
                self.assertIn(expected, self.record(job)["error"])
                self.assertFalse(self.out_path(job, "").exists())

        self.env["ROADSIDE_QUEUE_MIN_DISK_GB"] = "0"
        self.set_holds({"other": {"disk_gb": 21}})
        job = self.submit("test")
        self.assertEqual(self.worker(job).wait(timeout=8), 1)
        self.assertIn("21 GiB reserved by other groups", self.record(job)["error"])

    def check_capacity_drop_during_snapshot(self, resource, low, holds):
        free = self.root / "free-gib"
        free.write_text("17")
        self.env[f"FIXTURE_FREE_{resource.upper()}"] = str(free)
        real_git = shlex.quote(shutil.which("git"))
        filename = shlex.quote(str(free))
        self.script("git", f'''
if [ "$3" = worktree ] && [ "$4" = add ]; then
    {real_git} "$@" || exit "$?"
    printf '%s\\n' {low} > {filename}
else
    exec {real_git} "$@"
fi
''')
        if resource == "RAM":
            self.env["ROADSIDE_QUEUE_MIN_MEM_GB"] = "8"
            self.config["phases"]["test"]["mem_gb"] = 8
            self.commit_config()
        else:
            self.env["ROADSIDE_QUEUE_MIN_DISK_GB"] = "8"
        self.set_holds({"owner": holds})
        blocked = self.submit("test", "--changes", "10")
        worker = self.worker(blocked)
        self.wait_for(lambda: f"waiting for {resource}" in self.record(blocked).get("wait_reason", ""))
        self.wait_for(lambda: not admission.locked(self.a / "lane.lock"))
        self.assertEqual(self.record(blocked)["state"], "queued")
        self.assertFalse(admission.Admission(self.a).active([self.a]))
        self.assertFalse(self.out_path(blocked, "").exists())

        self.env["DF_RESOURCE_GROUP"] = "owner"
        other = self.submit("check")
        self.assertEqual(self.worker(other).wait(timeout=8), 0)
        self.assertEqual(self.record(blocked)["state"], "queued")
        restored = free.with_suffix(".tmp")
        restored.write_text("17")
        restored.replace(free)
        self.assertEqual(worker.wait(timeout=8), 0)
        self.assertNotIn("wait_reason", self.record(blocked))

    def test_worker_rechecks_foreign_ram_and_floor_after_snapshot(self):
        self.check_capacity_drop_during_snapshot("RAM", 13, {"ram_gb": 8})

    def test_worker_releases_lane_when_ram_drops_below_floor_after_snapshot(self):
        self.check_capacity_drop_during_snapshot("RAM", 7, {})

    def test_worker_rechecks_foreign_disk_and_floor_after_snapshot(self):
        self.check_capacity_drop_during_snapshot("disk", 13, {"disk_gb": 8})

    def test_foreign_ram_reduces_routing_and_parallel_worker_budget(self):
        self.budget.write_text(str(5 * GIB))
        self.seed(self.submit("build"))
        self.seed(self.submit("--lane", "b", "build"))
        first = self.submit("build")
        first_worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        self.set_holds({"other": {"ram_gb": 2}})
        queued = self.submit("build")
        self.assertEqual(self.home(queued), self.a)
        # Test admitted workers separately from automatic routing.
        other = self.submit("--lane", "b", "build")
        other_worker = self.worker(other)
        self.wait_for(lambda: "parallel RAM budget" in self.record(other).get("wait_reason", ""))
        self.assertFalse(self.out_path(other, "paths").exists())
        self.set_holds({})
        self.wait_for(lambda: self.out_path(other, "paths").is_file())
        for job, worker in ((first, first_worker), (other, other_worker)):
            self.out_path(job, "release").touch()
            self.assertEqual(worker.wait(timeout=8), 0)

    def test_cpu_hold_and_group_are_applied_from_receipt_to_cargo_and_walk(self):
        self.script("cargo", 'printf "%s\n" "$CARGO_BUILD_JOBS" "$@"')
        self.config["env"] = {"DF_RESOURCE_GROUP": "forged", "PWQ_JOBS": "99",
                              "PWQ_CPU_JOBS_LIMIT": "99", "CARGO_BUILD_JOBS": "99"}
        self.config["phases"]["build"]["run"] = [
            'cargo build --jobs 20 > "$PWQ_OUT/cargo"',
            'cargo check -j1 > "$PWQ_OUT/lower"',
            'cargo package --jobs 20 > "$PWQ_OUT/package"',
        ]
        self.config["phases"]["verify"].update(gpu_target=90, walk_groups=[[0, 0]], run=[
            'printf "%s\n" "$DF_RESOURCE_GROUP" "$PWQ_JOBS" > "$PWQ_OUT/walk"'
        ])
        self.commit_config()
        self.set_holds({"mine": {"cpu": 4}, "other": {"cpu": 8}})
        self.env["DF_RESOURCE_GROUP"] = "mine"
        job = self.submit("verify")
        self.env["DF_RESOURCE_GROUP"] = "different-worker-group"
        worker = self.worker(job)
        self.wait_for(lambda: "CPU" in self.record(job).get("wait_reason", ""))
        self.set_holds({"mine": {"cpu": 4}, "other": {"cpu": 5.5}})
        self.assertEqual(worker.wait(timeout=8), 0)
        self.assertEqual(self.record(job)["resource_group"], "mine")
        self.assertEqual(self.out_path(job, "walk").read_text().splitlines(), ["mine", "2"])
        for name, flag, value in (("cargo", "--jobs", "2"), ("lower", "-j1", None),
                                  ("package", "--jobs", "2")):
            args = self.out_path(job, name).read_text().splitlines()
            self.assertEqual(args[0], "2")
            self.assertIn(flag, args)
            if value:
                self.assertEqual(args[args.index(flag) + 1], value)

    def test_submission_pins_real_ledger_for_worker_and_grouped_walk(self):
        from dark_factory.budgets import reserve

        state = self.root / "submitter" / ".local/state"
        self.env.pop("FIXTURE_HOLDS")
        self.env.pop("XDG_STATE_HOME", None)
        self.env["HOME"] = str(state.parent.parent)
        self.config["env"] = {"XDG_STATE_HOME": str(self.root / "committed-state")}
        self.config["phases"]["verify"].update(gpu_target=90, walk_groups=[[0, 0]], run=[
            'printf "%s\\n" "$XDG_STATE_HOME" "$PWQ_JOBS" > "$PWQ_OUT/walk"'
        ])
        self.config["phases"]["verify"].pop("needs")
        self.commit_config()
        with patch.dict(os.environ, XDG_STATE_HOME=str(state)), patch.object(os, "cpu_count", return_value=8):
            reserve("other", self.repo, {"cpu": 6})
        job = self.submit("verify")
        self.assertEqual(job["state_home"], str(state))
        self.assertIn(f"--setenv=XDG_STATE_HOME={state}", self.launches.read_text().splitlines())

        self.env["XDG_STATE_HOME"] = str(self.root / "worker-state")
        self.assertEqual(self.worker(job).wait(timeout=8), 0)
        self.assertEqual(self.out_path(job, "walk").read_text().splitlines(), [str(state), "2"])

    def test_old_receipt_uses_no_group_and_bad_ledger_fails_the_job(self):
        self.config["env"] = {"DF_RESOURCE_GROUP": "project"}
        self.config["phases"]["check"]["run"] = ['test -z "${DF_RESOURCE_GROUP+x}"']
        self.commit_config()
        self.env["DF_RESOURCE_GROUP"] = "controller"
        legacy = self.submit("check")
        record = Path(legacy["job"]) / "job.json"
        legacy.pop("resource_group")
        record.write_text(json.dumps(legacy))
        self.assertEqual(self.worker(legacy).wait(timeout=8), 0)

        broken = self.submit("check")
        self.holds.write_text("{")
        self.assertEqual(self.worker(broken).wait(timeout=8), 1)
        self.assertIn("Expecting property name", self.record(broken)["error"])
        self.assertFalse(self.out_path(broken, "").exists())

    def test_committed_boolean_and_supported_phases(self):
        for phase in ("check", "test", "gate", "build", "package-dev"):
            self.assertIn("build_signature", self.submit(phase))
        self.assertNotIn("build_signature", self.submit("verify"))
        self.config["phases"]["gate"]["needs"] = "verify"
        self.commit_config()
        self.assertNotIn("build_signature", self.submit("gate"))
        self.assertIn("MemoryAccounting=yes", self.launches.read_text())
        self.config["parallel_builds"] = 1
        self.commit_config()
        with self.invoke("check") as process:
            _, stderr = process.communicate(timeout=10)
            self.assertNotEqual(process.returncode, 0)
            self.assertIn("parallel_builds must be a boolean", stderr)

    def test_lane_defaults_single_verify_and_bad_candidate(self):
        self.seed(self.submit("build"))
        self.seed(self.submit("--lane", "b", "build"))
        primary = self.submit("build")
        self.assertEqual(self.home(primary), self.a)
        self.assertEqual(self.home(self.submit("--lane", "a", "build")), self.a)
        self.assertEqual(self.home(self.submit("build", "--single", "one lane")), self.a)
        self.assertEqual(self.home(self.submit("verify")), self.a)
        self.assertEqual(self.home(self.submit("package-dev")), self.a)  # no comparable history
        (self.b / "cache").rename(self.b / "saved-cache")
        (self.b / "cache").symlink_to(self.a / "cache", target_is_directory=True)
        self.assertEqual(self.home(self.submit("build")), self.a)
        (self.b / "cache").unlink()
        del self.config["phases"]["package-dev"]
        self.config["parallel_builds"] = False
        self.commit_config()
        self.assertEqual(self.home(self.submit("build")), self.a)
        self.assertEqual(self.home(self.submit("--lane", "b", "build")), self.b)

    def test_custom_build_uses_history_for_its_committed_commands_and_arguments(self):
        self.seed(self.submit("--lane", "b", "package-dev", "--", "first"))
        self.assertEqual(self.home(self.submit("check")), self.a)
        self.assertEqual(self.home(self.submit("package-dev", "--", "other")), self.a)
        self.assertEqual(self.home(self.submit("package-dev", "--", "first")), self.b)
        self.config["phases"]["package-dev"]["run"] = ["echo changed"]
        self.commit_config()
        self.assertEqual(self.home(self.submit("package-dev", "--", "first")), self.a)

    def test_competing_submitters_only_claim_a_spare_once(self):
        self.seed(self.submit("--lane", "b", "build"))
        self.assertEqual(self.home(self.submit("build")), self.a)
        with self.invoke("build") as first, self.invoke("build") as second:
            self.assertCountEqual([self.home(self.receipt(first)), self.home(self.receipt(second))],
                                  [self.a, self.b])

    def test_waiting_build_uses_newly_free_lane_without_moving_receipt(self):
        self.seed(self.submit("build"))
        warm_spare = self.submit("--lane", "b", "build")
        self.seed(warm_spare)
        first = self.submit("--lane", "a", "build")
        blocker = self.submit("--lane", "b", "build")
        first_worker = self.start_held(first)
        blocker_worker = self.start_held(blocker)
        late = self.submit("build")
        self.assertEqual(self.home(late), self.a)
        late_worker = self.worker(late)
        self.wait_for(lambda: self.record(late).get("admission_wait"))
        self.release(blocker, blocker_worker)
        self.wait_for(lambda: self.out_path(late, "paths").is_file())
        self.assertEqual(self.record(first)["state"], "running")
        self.assertEqual(self.record(late)["execution_home"], str(self.b))
        self.assertEqual(self.home(self.submit("status", late["id"])), self.a)
        self.assertFalse((self.b / late["id"]).exists())
        with self.invoke("--lane", "b", "list", "--short") as listed:
            stdout, stderr = listed.communicate(timeout=10)
            self.assertEqual(listed.returncode, 0, stdout + stderr)
            self.assertIn(f"b     {late['id'][:8]} build running", stdout)
        key = self.cache_key(late)
        self.assertEqual(self.out_path(late, "paths").read_text().splitlines(),
                         [str(self.b / "snapshots" / key), str(self.b / "cache" / key)])
        self.assertTrue(admission.locked(self.b / "lane.lock"))
        self.release(late, late_worker)
        completed = self.record(late)
        self.assertEqual(completed["cache_state"], self.record(blocker)["cache_state"])
        # A relocated receipt becomes usable history in the execution lane.
        for job in (warm_spare, blocker):
            (Path(job["job"]) / "job.json").unlink()
        self.assertIsNotNone(admission.estimate(completed, self.b, completed["cache_state"], time.time()))
        self.release(first, first_worker)

    def test_waiting_check_can_use_checks_only_lane(self):
        self.hold_checks()
        self.commit_config()
        (self.b / CHECKS_ONLY_MARKER).touch()
        self.seed(self.submit("--lane", "a", "build"))
        self.seed(self.submit("--lane", "b", "check"))
        first = self.submit("--lane", "a", "build")
        blocker = self.submit("--lane", "b", "check")
        first_worker = self.start_held(first)
        blocker_worker = self.start_held(blocker)
        pinned = self.submit("--lane", "a", "check", "--changes", "1")
        # Keep the older explicit receipt below the automatic candidate's
        # priority while proving it cannot claim the spare.
        late = self.submit("check", "--changes", "2")
        self.assertEqual(self.home(late), self.a)
        late_worker = self.worker(late)
        self.wait_for(lambda: self.record(late).get("admission_wait"))
        self.release(blocker, blocker_worker)
        self.wait_for(lambda: self.out_path(late, "paths").is_file())
        self.assertEqual(self.record(late)["execution_home"], str(self.b))
        self.release(late, late_worker)
        pinned_worker = self.worker(pinned)
        self.wait_for(lambda: self.record(pinned).get("admission_wait"))
        self.assertNotIn("execution_home", self.record(pinned))
        self.release(first, first_worker)
        self.wait_for(lambda: self.out_path(pinned, "paths").is_file())
        self.release(pinned, pinned_worker)

    def test_aged_check_beats_large_new_job_across_lanes(self):
        self.hold_checks()
        self.commit_config()
        older = self.submit("--lane", "b", "check", "--changes", "1")
        path = Path(older["job"]) / "job.json"
        path.write_text(json.dumps(older | {"submitted": time.time() - 901}))
        later = self.submit("--lane", "a", "build", "--changes", "100")
        later_worker = self.worker(later)
        self.wait_for(lambda: "higher-priority" in self.record(later).get("admission_wait", ""))
        self.assertFalse(self.out_path(later, "paths").exists())
        older_worker = self.start_held(older)
        self.release(older, older_worker)
        self.wait_for(lambda: self.out_path(later, "paths").is_file())
        self.release(later, later_worker)

    def test_checks_only_marker_excludes_spillover_and_preserves_receipts(self):
        helper = CLI.parents[1] / "integrations" / "roadside" / "df-prepare-lanes"

        def prepare(*args):
            result = subprocess.run([sys.executable, "-B", str(helper), *args], cwd=self.repo,
                                    env=self.env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

        e = self.a.with_name("roadside-queue-e")
        prepare("e")
        self.seed(self.submit("--lane", "b", "build"))
        self.seed(self.submit("--lane", "e", "build"))
        self.assertEqual(self.home(self.submit("build")), self.a)

        prepare("--checks-only", "b")
        routed = self.submit("build")
        self.assertEqual(self.home(routed), e)
        prepare("--checks-only", "e")
        old = self.submit("status", routed["id"])
        self.assertEqual((self.home(old), old["id"], old["state"]), (e, routed["id"], "queued"))
        self.assertEqual(self.home(self.submit("--lane", "e", "check")), e)
        self.assertEqual(self.home(self.submit("build")), self.a)

        marker = self.b / CHECKS_ONLY_MARKER
        marker.unlink()
        marker.symlink_to(self.root / "missing")
        self.assertEqual(self.home(self.submit("build")), self.a)
        marker.unlink()
        self.assertEqual(self.home(self.submit("build")), self.b)

    def test_cold_spare_warms_serially_then_can_route_with_enough_ram(self):
        self.seed(self.submit("build"))
        first = self.submit("build")
        self.assertEqual(self.home(self.submit("build")), self.a)
        cold = self.submit("--lane", "b", "build")
        first_worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        cold_worker = self.worker(cold)
        self.wait_for(lambda: (self.b / "lane.lock").is_file())
        time.sleep(.15)
        self.assertEqual(self.record(cold)["state"], "queued")
        self.out_path(first, "release").touch()
        self.assertEqual(first_worker.wait(timeout=8), 0)
        self.wait_for(lambda: self.out_path(cold, "paths").is_file())
        self.out_path(cold, "release").touch()
        self.assertEqual(cold_worker.wait(timeout=8), 0)
        cold_result = self.record(cold)
        self.assertIsNotNone(cold_result["cache_state"])
        self.assertTrue(cold_result["cold_cache"])
        self.assertEqual(self.home(self.submit("build")), self.a)
        # A long bootstrap receipt must not invalidate a later warm measurement.
        (Path(cold["job"]) / "job.json").write_text(json.dumps(cold_result | {"run_s": 121}))
        warm = self.submit("--lane", "b", "build")
        warm_worker = self.worker(warm)
        self.wait_for(lambda: self.out_path(warm, "paths").is_file())
        self.out_path(warm, "release").touch()
        self.assertEqual(warm_worker.wait(timeout=8), 0)
        self.assertFalse(self.record(warm)["cold_cache"])
        self.budget.write_text(str(2 * GIB))
        self.assertEqual(self.home(self.submit("build")), self.a)
        self.budget.write_text(str(20 * GIB))
        self.assertEqual(self.home(self.submit("build")), self.b)

    def test_automatic_serial_measurement_then_overlap_without_extra_jobs(self):
        self.seed(self.submit("build"))
        cold = self.submit("--lane", "b", "build")
        worker = self.start_held(cold)
        (self.b / "snapshots" / self.cache_key(cold) / "target").mkdir(exist_ok=True)
        self.release(cold, worker)
        measurement = self.submit("build")
        self.assertEqual(self.home(measurement), self.b)
        self.assertEqual(measurement["serial_measurement"], self.record(cold)["cache_state"])
        sample_worker = self.start_held(measurement)
        other = self.submit("build")
        other_worker = self.worker(other)
        self.wait_for(lambda: self.record(other).get("admission_wait"))
        self.assertFalse(self.out_path(other, "paths").exists())
        self.release(measurement, sample_worker)
        self.wait_for(lambda: self.out_path(other, "paths").is_file())
        self.assertFalse(self.record(measurement)["cold_cache"])
        overlap = self.submit("build")
        self.assertEqual(self.home(overlap), self.b)
        self.assertNotIn("serial_measurement", overlap)
        overlap_worker = self.start_held(overlap)
        self.release(other, other_worker)
        self.release(overlap, overlap_worker)
        self.assertEqual(self.home(self.submit("build")), self.a)

    def test_automatic_serial_measurement_fills_missing_test_history(self):
        cold = self.submit("--lane", "b", "build")
        cold_worker = self.start_held(cold)
        (self.b / "snapshots" / self.cache_key(cold) / "target").mkdir(exist_ok=True)
        self.release(cold, cold_worker)
        cold_receipt = self.record(cold)
        primary = self.submit("test")
        self.assertEqual(self.home(primary), self.a)
        self.seed(primary, run_s=180)

        measurement = self.submit("test")
        self.assertEqual(self.home(measurement), self.b)
        self.assertEqual(measurement["serial_measurement"], cold_receipt["cache_state"])
        self.assertTrue(measurement["serial_admission"])
        self.assertEqual(self.worker(measurement).wait(timeout=8), 0)
        receipt = self.record(measurement)
        self.assertFalse(receipt["cold_cache"])
        self.assertEqual(receipt["cache_state"], cold_receipt["cache_state"])
        self.assertEqual(self.home(self.submit("test")), self.a)

    def test_failed_automatic_gate_measurement_is_not_repeated(self):
        cold = self.submit("--lane", "b", "build")
        (self.b / "snapshots" / self.cache_key(cold) / "target").mkdir(parents=True)
        self.seed(cold, cold_cache=True)
        primary = self.submit("--lane", "a", "gate")
        self.seed(primary)

        measurement = self.submit("gate")
        self.assertEqual(self.home(measurement), self.b)
        self.assertTrue(measurement["serial_admission"])
        self.seed(measurement, state="failed", exit_code=1, cache_state=None)
        next_gate = self.submit("gate")
        self.assertEqual(self.home(next_gate), self.a)
        self.assertNotIn("serial_measurement", next_gate)

    def test_legacy_bootstrap_needs_fresh_checkout_log_and_matching_birth_times(self):
        cold = self.submit("--lane", "b", "build")
        key = self.cache_key(cold)
        (self.b / "snapshots" / key / "target").mkdir(parents=True)
        now = time.time() + 60
        self.seed(cold, started=now - 778, ended=now, run_s=778)
        cache = cold["cache_state"]
        log = Path(cold["log"])
        self.assertFalse(admission.needs_measurement(cold, self.b, cache, now))
        log.write_text(f"Preparing worktree (detached HEAD {cold['revision'][:7]})\n")
        stamp = "1970-01-01 01:00:00.123456789 +0100"
        with patch.object(admission.subprocess, "check_output", return_value=(stamp + "\n") * 4):
            self.assertFalse(admission.needs_measurement(cold, self.b, cache, now))
        stamp = admission.datetime.fromtimestamp(time.time()).astimezone().isoformat()
        with patch.object(admission.subprocess, "check_output", return_value=(stamp + "\n") * 4):
            self.assertTrue(admission.needs_measurement(cold, self.b, cache, now))
            self.assertIsNone(admission.estimate(cold, self.b, cache, now))
            warm = self.submit("--lane", "b", "build")
            self.seed(warm, cold_cache=False)
            self.assertFalse(admission.needs_measurement(cold, self.b, cache, now))
            self.assertEqual(admission.estimate(cold, self.b, cache, now), 2 * GIB)
        log.write_text("existing checkout")
        # No proof of bootstrap. Include the long sample with its full margin.
        self.assertEqual(admission.estimate(cold, self.b, cache, now), (22 * GIB + 9) // 10)

    def test_pruning_a_spare_cache_invalidates_history_at_submission_and_execution(self):
        self.seed(self.submit("build"))
        prior = self.submit("--lane", "b", "build")
        self.seed(prior)
        first = self.submit("build")
        routed = self.submit("build")
        self.assertEqual(self.home(routed), self.b)
        with self.invoke("prune", "--days", "99", "--drop-cache", self.cache_key(prior), home=self.b) as proc:
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, stdout + stderr)
        self.assertEqual(self.record(prior)["state"], "passed")
        self.assertEqual(self.home(self.submit("build")), self.a)
        first_worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        routed_worker = self.worker(routed)
        self.wait_for(lambda: (self.b / "lane.lock").is_file())
        time.sleep(.15)
        self.assertEqual(self.record(routed)["state"], "queued")
        self.out_path(first, "release").touch()
        self.assertEqual(first_worker.wait(timeout=8), 0)
        self.wait_for(lambda: self.out_path(routed, "paths").is_file())
        self.out_path(routed, "release").touch()
        self.assertEqual(routed_worker.wait(timeout=8), 0)
        self.assertNotEqual(self.record(routed)["cache_state"], prior["cache_state"])

    def test_two_long_measured_builds_share_slots_only_with_both_margins(self):
        self.seed(self.submit("build"), run_s=351.881)
        self.seed(self.submit("--lane", "b", "build"), run_s=271.209)
        first = self.submit("build")
        first_worker = self.start_held(first)
        second = self.submit("build")
        self.assertEqual(self.home(second), self.b)
        needed = 2 * ((22 * GIB + 9) // 10)
        self.budget.write_text(str(needed))
        second_worker = self.worker(second)
        self.wait_for(lambda: "insufficient memory" in self.record(second).get("admission_wait", ""))
        self.budget.write_text(str(needed + 1))
        self.wait_for(lambda: self.out_path(second, "paths").is_file())
        self.assertEqual(self.record(first)["state"], "running")
        self.release(second, second_worker)
        self.release(first, first_worker)

    def test_idle_spare_reports_missing_build_history_until_admitted(self):
        first = self.submit("build")
        first_worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        second = self.submit("build")
        second_worker = self.worker(second)
        self.wait_for(lambda: self.record(second).get("admission_wait"))
        waiting = self.record(second)
        self.assertIn("lane b: no qualifying warm build history", waiting["admission_wait"])
        self.assertNotIn("wait_reason", waiting)
        self.release(first, first_worker)
        self.wait_for(lambda: self.out_path(second, "paths").is_file())
        self.assertNotIn("admission_wait", self.record(second))
        self.release(second, second_worker)

    def test_contended_slot_records_admission_wait_without_changing_rank(self):
        first = self.submit("build")
        first_worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        second = self.submit("verify")
        self.assertNotIn("admission_policy_version", second)
        second_worker = self.worker(second)
        self.wait_for(lambda: self.record(second).get("admission_wait"))
        waiting = self.record(second)
        self.assertEqual(waiting["admission_policy_version"], admission.POLICY_VERSION)
        self.assertEqual(waiting["admission_wait"], "waiting for this queue slot to become available")
        self.assertNotIn("wait_reason", waiting)
        self.release(first, first_worker)
        self.wait_for(lambda: self.out_path(second, "paths").is_file())
        self.assertNotIn("admission_wait", self.record(second))
        self.release(second, second_worker)
        self.assertEqual(self.record(second)["admission_policy_version"], admission.POLICY_VERSION)

    def test_unmanaged_worker_waits_for_child_that_outlives_worker(self):
        first = self.submit("build")
        second = self.submit("--lane", "b", "verify")
        worker = self.worker(first)
        self.wait_for(lambda: self.out_path(first, "paths").is_file())
        try:
            worker.kill()
            worker.wait(timeout=5)
            self.assertTrue(admission.locked(self.a / "lane.lock"))
            second_worker = self.worker(second)
            self.wait_for(lambda: (self.b / "lane.lock").is_file())
            time.sleep(.15)
            self.assertEqual(self.record(second)["state"], "queued")
        finally:
            self.out_path(first, "release").touch()
        self.wait_for(lambda: self.out_path(second, "paths").is_file())
        self.out_path(second, "release").touch()
        self.assertEqual(second_worker.wait(timeout=8), 0)

    def test_read_only_state_parent_preserves_submissions_and_serializes_workers(self):
        self.a.mkdir()
        self.launches.touch()
        if os.geteuid() == 0:
            admission.Admission(self.a).directory.touch()
        self.root.chmod(0o500)
        self.addCleanup(self.root.chmod, 0o700)
        first = self.submit("build")
        self.assertEqual(self.home(first), self.a)
        self.assertTrue(first["serial_admission"])
        del self.config["phases"]["package-dev"]
        self.config["parallel_builds"] = False
        self.commit_config()
        second = self.submit("--lane", "b", "verify")
        self.assertNotIn("build_signature", second)
        self.assertTrue(second["serial_admission"])
        processes = [self.worker(first), self.worker(second)]
        jobs = [first, second]
        self.wait_for(lambda: any(self.out_path(job, "paths").is_file() for job in jobs))
        running = next(job for job in jobs if self.out_path(job, "paths").is_file())
        waiting = next(job for job in jobs if job is not running)
        time.sleep(.15)
        self.assertEqual(self.record(waiting)["state"], "queued")
        self.out_path(running, "release").touch()
        self.wait_for(lambda: self.out_path(waiting, "paths").is_file())
        self.out_path(waiting, "release").touch()
        for process in processes:
            self.assertEqual(process.wait(timeout=8), 0)

    def test_parallel_workers_use_distinct_paths_and_record_peaks(self):
        self.seed(self.submit("build"))
        self.seed(self.submit("--lane", "b", "build"))
        jobs = [self.submit("build"), self.submit("build")]
        self.assertEqual([self.home(job) for job in jobs], [self.a, self.b])
        processes = [self.worker(job) for job in jobs]
        for job in jobs:
            self.wait_for(lambda: self.out_path(job, "paths").is_file())
            self.assertEqual(self.record(job)["state"], "running")
            tree, cache = map(Path, self.out_path(job, "paths").read_text().splitlines())
            self.assertEqual(tree.parent, self.home(job) / "snapshots")
            self.assertEqual(cache.parent, self.home(job) / "cache")
            targets = self.out_path(job, "cargo").read_text().splitlines()
            self.assertEqual(targets, [str(tree / "target")] * 2)
        for job, process in zip(jobs, processes):
            self.out_path(job, "release").touch()
            self.assertEqual(process.wait(timeout=8), 0)
            self.assertEqual(self.record(job)["peak_bytes"], 2 * GIB)

    def test_worker_rejects_target_symlink_introduced_by_checkout(self):
        (self.repo / "target").symlink_to(self.root / "shared-target", target_is_directory=True)
        self.git("add", "-f", "target")
        self.git("commit", "-qm", "add shared target symlink")
        job = self.submit("build")
        self.assertNotEqual(self.worker(job).wait(timeout=8), 0)
        self.assertIn("queue build paths must be private", self.record(job)["error"])
        self.assertFalse(self.out_path(job, "cargo").exists())

    def test_worker_rechecks_budget_after_submission_and_releases_waiting_lane(self):
        self.seed(self.submit("build"))
        self.seed(self.submit("--lane", "b", "build"))
        jobs = [self.submit("build"), self.submit("build")]
        self.assertEqual([self.home(job) for job in jobs], [self.a, self.b])
        # Route optimistically, then leave room for only one reservation before either worker starts.
        self.budget.write_text(str(4 * GIB))
        processes = [self.worker(job) for job in jobs]
        self.wait_for(lambda: any(self.out_path(job, "paths").is_file() for job in jobs))
        running = next(job for job in jobs if self.out_path(job, "paths").is_file())
        waiting = next(job for job in jobs if job is not running)
        waiting_lock = self.home(waiting) / "lane.lock"
        self.wait_for(waiting_lock.exists)
        time.sleep(.15)
        self.assertEqual(self.record(waiting)["state"], "queued")
        self.assertFalse(self.out_path(waiting, "paths").exists())
        self.wait_for(lambda: not admission.locked(waiting_lock))
        self.out_path(running, "release").touch()
        self.wait_for(lambda: self.out_path(waiting, "paths").is_file())
        self.out_path(waiting, "release").touch()
        for process in processes:
            self.assertEqual(process.wait(timeout=8), 0)


class AdmissionPolicyTest(unittest.TestCase):
    def test_release_wakes_waiter_and_missing_watch_uses_fallback(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch) / "lane"
            scope = admission.Admission(home)
            reservation = scope.reserve(home, True, 1, time.time())
            self.addCleanup(reservation.close)
            with patch.object(admission.ctypes, "CDLL", side_effect=OSError), patch.object(time, "sleep") as sleep:
                admission.wait_for_release(scope, None)
                sleep.assert_called_once_with(3)
            timer = threading.Timer(.2, reservation.close)
            timer.start()
            self.addCleanup(timer.join)
            start = time.monotonic()
            admission.wait_for_release(scope, None, timeout=3)
            self.assertTrue(reservation.closed)
            self.assertLess(time.monotonic() - start, 2)

    def test_reuse_only_terminal_history_within_one_decision(self):
        with tempfile.TemporaryDirectory() as scratch:
            scope = admission.Admission(Path(scratch) / "lane")
            receipt = Path(scratch) / "job.json"
            receipt.write_text('{"state":"queued"}')
            with patch.object(admission, "read_record", wraps=admission.read_record) as read:
                with scope.lock():
                    self.assertEqual(admission.read_job(receipt)["state"], "queued")
                    receipt.write_text('{"state":"passed","peak_bytes":12}')
                    self.assertEqual(admission.read_job(receipt)["state"], "passed")
                    self.assertEqual(admission.read_job(receipt)["peak_bytes"], 12)
                    self.assertEqual(read.call_count, 2)
                with scope.lock():
                    admission.read_job(receipt)
                    self.assertEqual(read.call_count, 3)

    def test_history_is_specific_recent_successful_and_complete(self):
        now = time.time()
        build = dict(common="/project/.git", driver="commands", kind="test",
                     build_signature="digest", build_jobs=6, build_mem_gb=3)
        cache = ["generation", None]
        measured = dict(build, state="passed", exit_code=0, run_s=119.999, cache_state=cache,
                        ended=now, peak_bytes=2 * GIB)
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            job = home / "job"
            job.mkdir()
            record = job / "job.json"
            record.write_text(json.dumps(measured))
            self.assertEqual(admission.estimate(build, home, cache, now), 3 * GIB)
            for change in (dict(common="/other/.git"), dict(kind="check"),
                           dict(build_signature="other"), dict(build_jobs=8), dict(state="failed"),
                           dict(ended=now - admission.HISTORY_S - 1), dict(run_s=-1),
                           dict(run_s=None), dict(peak_bytes=None), dict(peak_bytes=0),
                           dict(cache_state=None), dict(cache_state=["old-generation", None])):
                with self.subTest(change=change):
                    record.write_text(json.dumps(measured | change))
                    self.assertIsNone(admission.estimate(build, home, cache, now))
            for change, expected in ((dict(run_s=None), "valid duration"),
                                     (dict(peak_bytes=None), "valid memory peak"),
                                     (dict(kind="build"), "no qualifying warm build history"),
                                     (dict(run_s=float("inf")), "valid duration")):
                record.write_text(json.dumps(measured | change))
                peak, reason = admission.estimate_with_reason(build, home, cache, now)
                self.assertIsNone(peak)
                self.assertIn(expected, reason)
            record.write_text(json.dumps(measured))
            self.assertIsNone(admission.estimate(build | {"single": "serial"}, home, cache, now))
            old = home / "another"
            old.mkdir()
            (old / "job.json").write_text(json.dumps(measured | {"run_s": 121}))
            self.assertEqual(admission.estimate(build, home, cache, now), 3 * GIB)

    def test_long_reservation_requires_current_complete_measurements(self):
        now = time.time()
        build = dict(common="/project/.git", driver="commands", kind="test",
                     build_signature="digest", build_jobs=6, build_mem_gb=0)
        cache = ["generation", [1, 2]]
        receipt = dict(build, state="passed", exit_code=0, run_s=270, cache_state=cache,
                       ended=now, peak_bytes=8 * GIB, cold_cache=False)
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch)
            job = home / "job"
            job.mkdir()
            path = job / "job.json"
            path.write_text(json.dumps(receipt))
            measured, error = admission.measured_estimate(build, home, cache, now)
            self.assertIsNone(error)
            self.assertEqual(measured.peak_bytes, (88 * GIB + 9) // 10)
            self.assertEqual(measured.longest_s, 270)
            self.assertEqual(admission.estimate(build, home, cache, now), measured.peak_bytes)
            for change in (dict(ended=now - admission.HISTORY_S - 1), dict(peak_bytes=None),
                           dict(cold_cache=True), dict(cache_state=["old-generation", [1, 2]])):
                path.write_text(json.dumps(receipt | change))
                self.assertIsNone(admission.measured_estimate(build, home, cache, now)[0])
        active = dict(managed=True, bytes=measured.peak_bytes, started=now,
                      overlap_window_s=measured.longest_s)
        with patch.object(admission, "memory_budget", return_value=20 * GIB):
            self.assertTrue(admission.fits(2 * GIB, [active], now + 269))
            self.assertFalse(admission.fits(2 * GIB, [active], now + 270))
            limited = dict(active, overlap_window_s=90)
            self.assertTrue(admission.fits(2 * GIB, [limited], now + 89))
            self.assertFalse(admission.fits(2 * GIB, [limited], now + 90))
            self.assertFalse(admission.fits(2 * GIB, [dict(active, overlap_window_s=float("inf"))], now))

    def test_budget_accounts_for_mem_available_and_refuses_unknown_reservations(self):
        with patch.object(Path, "read_text", return_value="MemTotal: 10000 kB\nMemAvailable: 6000 kB\n"):
            self.assertEqual(admission.memory_budget(), 5000 * 1024)
        with patch.object(Path, "read_text", return_value="MemTotal: 10000 kB\n"):
            self.assertIsNone(admission.memory_budget())
        now = time.time()
        active = dict(managed=True, bytes=2 * GIB, started=now)
        with patch.object(admission, "memory_budget", return_value=5 * GIB):
            self.assertTrue(admission.fits(2 * GIB, [active], now))
            self.assertFalse(admission.fits(3 * GIB, [active], now))
            self.assertFalse(admission.fits(2 * GIB, [active], now + 120))
            self.assertFalse(admission.fits(2 * GIB, [None], now))
            self.assertFalse(admission.fits(2 * GIB, [dict(active, bytes=None)], now))

    def test_inherited_lane_lock_with_no_worker_has_unknown_memory(self):
        with tempfile.TemporaryDirectory() as scratch:
            home = Path(scratch) / "roadside-queue"
            home.mkdir()
            guard = admission.Admission(home)
            with guard.lock(), (home / "lane.lock").open("a") as lane:
                fcntl.flock(lane, fcntl.LOCK_EX)
                now = time.time()
                with guard.reserve(home, True, GIB, now):
                    self.assertEqual(guard.active([home]), [
                        dict(home=str(home), managed=True, bytes=GIB, started=now)])
                self.assertEqual(guard.active([home]), [None])
            with guard.lock():
                self.assertEqual(guard.active([home]), [])

    def test_peak_comes_from_job_service_cgroup(self):
        def contents(path):
            return {"/proc/self/cgroup": "0::/user.slice/my-job.service\n",
                    "/sys/fs/cgroup/user.slice/my-job.service/memory.peak": "123456\n"}[str(path)]

        with patch.object(Path, "read_text", autospec=True, side_effect=contents):
            self.assertEqual(admission.service_peak_bytes("my-job.service"), 123456)
            self.assertIsNone(admission.service_peak_bytes("other.service"))


if __name__ == "__main__":
    unittest.main()
