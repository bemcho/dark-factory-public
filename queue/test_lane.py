"""Exercise the lane with committed shell phases, without a project toolchain."""
from contextlib import nullcontext, redirect_stdout
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from build_admission import POLICY_VERSION

CLI = Path(__file__).with_name("pwq")
FIXTURE = CLI.with_name("pwq_fixture.py")


class LaneTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "queue@example.invalid")
        self.git("config", "user.name", "Fixture")
        self.env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(self.root / "state"),
                        ROADSIDE_QUEUE_MIN_MEM_GB="0", ROADSIDE_QUEUE_MIN_DISK_GB="0")
        self.env.pop("PWQ_DRIVER", None)
        # Execute the worker separately so the offline fixture needs no user bus.
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        launcher = bin_dir / "systemd-run"
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(0o755)
        ctl = bin_dir / "systemctl"
        ctl.write_text("#!/bin/sh\necho loaded\n")
        ctl.chmod(0o755)
        self.real_path = self.env["PATH"]
        self.env["PATH"] = str(bin_dir) + ":" + self.real_path
        self.real_units = False
        self.config = {
            "env": {"MARK": "fixture"},
            "phases": {
                "check": {"run": ['test "$MARK" = fixture', 'test "$PWD" = "$PWQ_TREE"']},
                "test": {"run": ['printf "%s\\n" "$@" > "$PWQ_OUT/args"']},
                "gate": {"run": ["true", "false", 'touch "$PWQ_OUT/too-late"']},
                "build": {"run": ['echo artifact > "$PWQ_OUT/build"',
                                  'echo warm > "$PWQ_CACHE/proof"']},
                "verify": {"needs": "build", "mem_gb": 0,
                           "run": ['test -f "$PWQ_OUT/build"', 'mkdir -p evidence',
                                   'echo captured > evidence/report', 'ln -sf /etc/hostname evidence/link'],
                           "keep": ["evidence/**"]},
            },
        }
        (self.repo / ".gitignore").write_text("evidence/\n")
        self.commit(self.config)

    def test_discovery_includes_default_current_and_only_marked_siblings(self):
        from queue_lanes import lane_homes
        default = self.root / "roadside-queue"
        current = self.root / "roadside-queue-b"
        for name, marker in [("gpu", "lane.lock"), ("cpu", "submit.lock"), ("old", "other")]:
            home = self.root / ("roadside-queue-" + name)
            home.mkdir()
            (home / marker).touch()
        self.assertEqual(lane_homes(current), {
            "a": default, "b": current, "gpu": self.root / "roadside-queue-gpu",
            "cpu": self.root / "roadside-queue-cpu"})
        self.assertFalse(current.exists())

    def test_custom_home_does_not_hide_the_default_sibling(self):
        from queue_lanes import lane_homes
        default = self.root / "roadside-queue"
        default.mkdir()
        custom = self.root / "private"
        self.assertEqual(lane_homes(custom), {"a": default, "private": custom})

    def test_list_passes_existing_or_explicit_user_bus_to_systemctl(self):
        lane = self.load_lane()
        home = Path(self.env["ROADSIDE_QUEUE_HOME"])
        env = {key: value for key, value in self.env.items()
               if key not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
        ctl = self.root / "bin/systemctl"
        captured = self.root / "bus-env"
        ctl.write_text('#!/bin/sh\n'
                       f'printf "%s\\n" "${{XDG_RUNTIME_DIR-unset}}" "${{DBUS_SESSION_BUS_ADDRESS-unset}}" > "{captured}"\n'
                       'echo loaded\n')
        ctl.chmod(0o755)
        self.record(home, "1", "queued")

        default = f"/run/user/{os.getuid()}"
        custom = str(self.root / "runtime")
        explicit = "unix:path=/explicit/bus"
        for settings, socket_dir, expected in (
            ({}, default, [default, f"unix:path={default}/bus"]),
            ({}, None, ["unset", "unset"]),
            ({"XDG_RUNTIME_DIR": custom}, custom, [custom, f"unix:path={custom}/bus"]),
            ({"XDG_RUNTIME_DIR": custom}, None, [custom, "unset"]),
            ({"XDG_RUNTIME_DIR": custom, "DBUS_SESSION_BUS_ADDRESS": explicit}, custom, [custom, explicit]),
            ({"DBUS_SESSION_BUS_ADDRESS": ""}, default, ["unset", ""]),
        ):
            socket_path = Path(socket_dir) / "bus" if socket_dir else None
            with (self.subTest(settings=settings, socket_dir=socket_dir),
                  patch.dict(os.environ, env | settings, clear=True),
                  patch.object(lane, "ROOT", home),
                  patch.object(sys, "argv", [str(CLI), "list", "--short"]),
                  patch.object(os, "umask"),
                  patch.object(Path, "is_socket", autospec=True, side_effect=lambda path: path == socket_path),
                  redirect_stdout(io.StringIO()) as stdout):
                self.assertEqual(lane.main(), 0)
                self.assertIn("11111111", stdout.getvalue())
                self.assertEqual(captured.read_text().splitlines(), expected)

    def two_lanes(self):
        self.a = self.root / "roadside-queue"
        self.b = self.root / "roadside-queue-b"
        self.env["ROADSIDE_QUEUE_HOME"] = str(self.b)
        self.b.mkdir()
        (self.b / "submit.lock").touch()
        ctl = self.root / "bin/systemctl"
        ctl.write_text("#!/bin/sh\necho loaded\n")
        ctl.chmod(0o755)

    def record(self, home, digit, state, changes=1):
        ident = digit * 32
        job = home / ident
        job.mkdir(parents=True)
        log = job / "run.log"
        log.write_text(f"output from {digit}\n")
        data = dict(id=ident, state=state, changes=changes, kind="check", driver="commands",
                    submitted=time.time(), checkout=str(self.repo), revision="f" * 40,
                    unit=f"roadside-queue-{ident}.service", log=str(log))
        (job / "job.json").write_text(json.dumps(data))
        return job

    def test_rank_scan_batches_stale_units_and_checks_an_unreported_unit_directly(self):
        lane = self.load_lane()
        home = Path(self.env["ROADSIDE_QUEUE_HOME"])
        mine = self.record(home, "9", "queued", changes=1)
        data = json.loads((mine / "job.json").read_text())
        for digit in "1234":
            self.record(home, digit, "queued", changes=int(digit) + 1)
        first = "roadside-queue-" + "4" * 32 + ".service"
        last = "roadside-queue-" + "1" * 32 + ".service"

        def probe(args, **_):
            if "--value" in args:
                return "loaded" if args[3] == last else "not-found"
            self.assertEqual(len(args[args.index("--") + 1:]), 3)
            return "\n\n".join(f"Id={unit}\nLoadState=not-found"
                               for unit in args[args.index("--") + 1:] if unit != last)

        with patch.object(lane.subprocess, "check_output", side_effect=probe) as queries:
            self.assertTrue(lane.better_job_waiting(data, home))
        self.assertEqual(queries.call_count, 3)
        self.assertEqual(queries.call_args_list[0].args[0][3], first)
        self.assertEqual(queries.call_args_list[2].args[0][3], last)

        def stale(args, **_):
            if "--value" in args:
                return "not-found"
            return "\n\n".join(f"Id={unit}\nLoadState=not-found"
                               for unit in args[args.index("--") + 1:])

        with patch.object(lane.subprocess, "check_output", side_effect=stale) as queries:
            self.assertFalse(lane.better_job_waiting(data, home))
        self.assertEqual(queries.call_count, 2)

    def test_lane_scan_keeps_the_direct_fast_path_and_fails_closed(self):
        lane = self.load_lane()
        home = Path(self.env["ROADSIDE_QUEUE_HOME"])
        for digit in "1234":
            self.record(home, digit, "queued")

        with patch.object(lane.subprocess, "check_output", return_value="loaded") as queries:
            self.assertFalse(lane.lane_idle(home))
        self.assertEqual(queries.call_count, 1)
        self.assertIn("--value", queries.call_args.args[0])

        with patch.object(lane.subprocess, "check_output", side_effect=OSError("unit manager offline")):
            self.assertFalse(lane.lane_idle(home))

    def test_multi_lane_views_group_running_then_ranked_waiters_and_peaks(self):
        self.two_lanes()
        self.record(self.a, "1", "running")
        self.record(self.a, "2", "queued", 10)
        self.record(self.a, "3", "queued", 2)
        walk = self.record(self.b, "4", "walking")
        (walk / "run.log").write_text("peak RAM of this job: 3.2 GiB\n")
        self.record(self.b, "5", "passed")
        for action in ("list", "queue"):
            with self.subTest(action=action):
                lines = self.cli(action).stdout.splitlines()
                self.assertIn("LANE", lines[0])
                self.assertEqual([line.split()[0] for line in lines[1:5]], ["a", "a", "a", "b"])
                for line, digit in zip(lines[1:5], "1234"):
                    self.assertIn(digit * 8, line)
                self.assertIn("peak RAM of this job: 3.2 GiB", "\n".join(lines))
                self.assertEqual("55555555" in "\n".join(lines), action == "list")
                self.assertNotIn("11111111", self.cli(action, "--lane", "b").stdout)
                self.assertEqual(self.cli(action, "--lane", "bad", ok=False).returncode, 2)

    def test_queue_and_list_distinguish_detached_playtests_from_lane_builds(self):
        self.two_lanes()
        for digit, kind, state, isolated, active in (
            ("1", "verify", "running", True, True),
            ("2", "verify", "running", True, False),
            ("3", "verify", "running", False, True),
            ("4", "verify", "passed", True, True),
            ("5", "build", "running", False, False),
        ):
            record = self.record(self.a, digit, state) / "job.json"
            data = json.loads(record.read_text())
            data.update(kind=kind, isolated_walks=isolated, playtest_active=active)
            record.write_text(json.dumps(data))
        for args in (("queue",), ("list", "--short")):
            with self.subTest(args=args):
                lines = self.cli(*args).stdout.splitlines()
                detached = [line for line in lines if "(detached playtest)" in line]
                self.assertEqual(len(detached), 1)
                self.assertTrue(detached[0].startswith("a     11111111 verify"))
                for digit in "235":
                    self.assertTrue(any(line.startswith(f"a     {digit * 8}") for line in lines))

    def test_queue_views_report_worker_policy_without_changing_receipts(self):
        home = Path(self.env["ROADSIDE_QUEUE_HOME"])
        stale = POLICY_VERSION + 1
        jobs = []
        for digit, state, version in (("1", "queued", stale), ("2", "queued", None),
                                      ("3", "queued", POLICY_VERSION), ("4", "passed", stale)):
            path = self.record(home, digit, state) / "job.json"
            data = json.loads(path.read_text())
            if version is not None:
                data["admission_policy_version"] = version
                path.write_text(json.dumps(data))
            jobs.append((path, data))
        rows = self.cli("status", *(path.parent.name for path, _ in jobs)).stdout.splitlines()
        status = list(map(json.loads, rows))
        self.assertEqual([row.get("admission_policy_status") for row in status],
                         ["stale", "unreported", "current", None])
        self.assertEqual([row.get("expected_admission_policy_version") for row in status],
                         [POLICY_VERSION] * 3 + [None])
        self.assertEqual(status[3]["admission_policy_version"], stale)

        for args in (("queue",), ("list", "--short"), ("queue", "--lane", "state")):
            with self.subTest(args=args):
                # Exercise the single-home CLI first and the multi-home CLI last.
                if "--lane" in args:
                    self.two_lanes()
                    self.env["ROADSIDE_QUEUE_HOME"] = str(home)
                lines = self.cli(*args).stdout.splitlines()
                self.assertIn(f"stale admission policy v{stale}, expected v{POLICY_VERSION}",
                              next(line for line in lines if "11111111" in line))
                self.assertIn("admission policy unreported", next(line for line in lines if "22222222" in line))
                self.assertIn(f"admission policy v{POLICY_VERSION}", next(line for line in lines if "33333333" in line))
                for line in lines:
                    if "44444444" in line:
                        self.assertNotIn("admission policy", line)
        for path, original in jobs:
            self.assertEqual(json.loads(path.read_text()), original)

    def test_cross_lane_ids_and_private_worker(self):
        self.two_lanes()
        done = self.record(self.a, "1", "passed")
        other = self.record(self.b, "2", "passed")
        for action in ("status", "wait"):
            rows = self.cli(action, done.name, other.name).stdout.splitlines()
            self.assertEqual([json.loads(row)["id"] for row in rows], [done.name, other.name])
        self.assertEqual(self.cli("log", done.name).stdout.strip(), "output from 1")
        queued = self.record(self.a, "3", "queued")
        self.assertNotEqual(self.cli("_run", queued.name, ok=False).returncode, 0)
        self.cli("cancel", queued.name)
        self.assertEqual(json.loads((queued / "job.json").read_text())["error"], "cancelled")

    def test_lane_selection_for_submission_and_listing(self):
        self.two_lanes()
        self.assertEqual(Path(self.submit("check")["job"]).parent, self.b)
        self.assertEqual(Path(self.submit("check", "--lane", "a")["job"]).parent, self.a)
        self.assertEqual(Path(self.submit("--lane", "b", "check")["job"]).parent, self.b)
        self.assertIn("LANE", self.cli("--lane", "a", "list").stdout)
        self.assertEqual(self.cli("check", "--lane", "../bad", ok=False).returncode, 2)

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.repo, text=True).strip()

    def commit(self, config):
        path = self.repo / "pwq.json"
        if config is None:
            path.unlink()
        else:
            path.write_text(json.dumps(config))
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def cli(self, *args, ok=True):
        entry = [CLI] if self.real_units else [FIXTURE, CLI]
        result = subprocess.run([sys.executable, "-B", *entry, *args], cwd=self.repo,
                                env=self.env, capture_output=True, text=True, timeout=30)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result

    def submit(self, *args):
        return json.loads(self.cli(*args).stdout)

    def test_keyed_submission_replays_receipt_without_starting_another_unit(self):
        key = "a" * 32
        launches = self.root / "launches"
        (self.root / "bin/systemd-run").write_text(f"#!/bin/sh\necho launch >> '{launches}'\n")
        first = self.submit("check", "--submission-key", key)
        self.assertEqual(first["id"], key)
        self.assertEqual(first["submission_key"], key)
        self.finish(first)
        replay = self.submit("check", "--submission-key", key)
        self.assertEqual(replay["id"], key)
        self.assertEqual(replay["revision"], first["revision"])
        self.assertEqual(replay["state"], "passed")
        conflict = self.cli("check", "--submission-key", key, "--changes", "42", ok=False)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("different or invalid request", conflict.stderr)
        (Path(first["job"]) / "job.json").unlink()
        missing = self.cli("check", "--submission-key", key, ok=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("no retained job receipt", missing.stderr)
        self.assertEqual(launches.read_text().splitlines(), ["launch"])

    def test_keyed_submission_recovers_on_either_side_of_receipt_publication(self):
        lane = self.load_lane()
        home = Path(self.env["ROADSIDE_QUEUE_HOME"])
        launches = self.root / "launches"
        (self.root / "bin/systemd-run").write_text(f"#!/bin/sh\necho launch >> '{launches}'\n")
        (self.root / "bin/systemctl").write_text("#!/bin/sh\necho not-found\n")
        write = lane.durable_json
        for before_receipt, key in [(True, "b" * 32), (False, "c" * 32)]:
            with self.subTest(before_receipt=before_receipt):
                def interrupt(path, data):
                    if (before_receipt and path.name == "job.json") or data.get("published") is True:
                        raise OSError("submission interrupted")
                    write(path, data)

                with (patch.dict(os.environ, self.env, clear=True), patch.object(lane, "ROOT", home),
                      patch.object(lane, "durable_json", side_effect=interrupt),
                      patch.object(sys, "argv", [str(CLI), "-C", str(self.repo), "check", "--submission-key", key])):
                    _, args, submission = lane.parse()
                    with self.assertRaisesRegex(OSError, "submission interrupted"):
                        lane.submit(args, *submission)
                self.assertEqual(self.submit("check", "--submission-key", key)["id"], key)
                if not before_receipt:
                    result = json.loads(self.cli("status", key).stdout)
                    self.assertEqual(result["state"], "interrupted")
        self.assertEqual(launches.read_text().splitlines(), ["launch"])

    def test_records_the_submitting_branch_even_when_integration_branches_share_a_revision(self):
        revision = self.git("rev-parse", "HEAD")
        linked = self.root / "integration"
        self.git("worktree", "add", "-qb", "integration/agent1", str(linked))
        first = self.submit("-C", str(linked), "build")
        self.git("switch", "-qc", "integration/agent12", cwd=linked)
        second = self.submit("-C", str(linked), "check")
        self.git("switch", "-q", "--detach", cwd=linked)
        detached = self.submit("-C", str(linked), "build")
        self.git("switch", "-q", "integration/agent12", cwd=linked)

        for job, branch in ((first, "integration/agent1"), (second, "integration/agent12"),
                            (detached, None)):
            with self.subTest(branch=branch):
                record = json.loads((Path(job["job"]) / "job.json").read_text())
                self.assertEqual(record, job)
                self.assertEqual(json.loads(self.cli("status", job["id"]).stdout),
                                 dict(record, admission_policy_status="unreported",
                                      expected_admission_policy_version=POLICY_VERSION))
                self.assertEqual(record["checkout"], str(linked))
                self.assertEqual(record["revision"], revision)
                if branch is None:
                    self.assertNotIn("checkout_branch", record)
                else:
                    self.assertEqual(record["checkout_branch"], branch)

    def test_omits_branch_if_head_moves_after_pinning_revision(self):
        lane = self.load_lane()
        revision = self.git("rev-parse", "HEAD")
        self.git("branch", "integration/agent1", revision)
        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(lane, "ROOT", Path(self.env["ROADSIDE_QUEUE_HOME"])),
              patch.object(sys, "argv", [str(CLI), "-C", str(self.repo), "check"])):
            _, args, submission = lane.parse()
            self.git("commit", "-qm", "advance HEAD", "--allow-empty")
            job = lane.submit(args, *submission)

        record = json.loads((Path(job["job"]) / "job.json").read_text())
        self.assertEqual(record["revision"], revision)
        self.assertEqual(record["checkout"], str(self.repo))
        self.assertNotIn("checkout_branch", record)

    def finish(self, data, passed=True):
        result = self.cli("wait" if self.real_units else "_run", data["id"], ok=passed)
        self.assertEqual(result.returncode == 0, passed)
        record = json.loads(self.cli("status", data["id"]).stdout)
        self.assertEqual(record["state"], "passed" if passed else "failed", record)
        return Path(record["out"])

    def test_queue_does_not_inherit_the_worker_guard(self):
        guard = CLI.resolve().parents[1] / "integrations/roadside/cargo-guard-bin"
        self.env.update(DF_WORKER_PATH_PREFIX=str(guard), PATH=f"{guard}:{self.env['PATH']}")
        self.config["phases"]["check"]["run"] += [
            'test -z "$DF_WORKER_PATH_PREFIX"', 'case "$PATH" in *cargo-guard-bin*) exit 1;; esac']
        self.commit(self.config)
        self.finish(self.submit("check"))

    def test_every_phase_and_pinned_arguments(self):
        self.finish(self.submit("check"))
        data = self.submit("test", "--", "-k", "two words")
        (self.repo / "pwq.json").write_text("{}")
        out = self.finish(data)
        self.assertEqual((out / "args").read_text(), "-k\ntwo words\n")
        self.git("restore", "pwq.json")
        self.assertFalse((self.finish(self.submit("gate"), False) / "too-late").exists())
        self.assertEqual((self.finish(self.submit("build")) / "build").read_text(), "artifact\n")
        self.config["phases"]["check"]["run"].append('test -f "$PWQ_CACHE/proof"')
        self.commit(self.config)
        self.finish(self.submit("check"))
        out = self.finish(self.submit("verify"))
        self.assertEqual((out / "evidence/report").read_text(), "captured\n")
        self.assertFalse((out / "evidence/link").exists())

    def test_real_systemd_lane(self):
        available = subprocess.run(["systemctl", "--user", "show-environment"],
                                   capture_output=True).returncode == 0
        if not available:
            self.skipTest("requires a systemd user bus")
        self.env["PATH"] = self.real_path
        self.real_units = True
        self.test_every_phase_and_pinned_arguments()
        self.test_keeps_evidence_after_failure()

    def test_records_build_executable_digest_on_verify(self):
        self.commit({"phases": {
            "build": {"run": ["cp /bin/sh game", "echo log > notes"], "keep": ["game", "notes"]},
            "verify": {"needs": "build", "run": ["test -x game"]},
        }})
        out = self.finish(self.submit("verify"))
        job = json.loads((out.parent / "job.json").read_text())
        self.assertEqual(job["executable_sha256"], {"game": hashlib.sha256((out / "game").read_bytes()).hexdigest()})

    def test_keeps_evidence_after_failure(self):
        self.config["phases"]["verify"]["run"].append("exit 7")
        self.commit(self.config)
        out = self.finish(self.submit("verify"), False)
        self.assertEqual((out / "evidence/report").read_text(), "captured\n")

    def test_host_walk_limit_can_only_lower_project_concurrency(self):
        self.env["XDG_STATE_HOME"] = str(self.root / "isolated-state")
        limit = self.root / "isolated-state/dark-factory/walk-slots"
        limit.parent.mkdir(parents=True)
        limit.write_text("4\n")
        for requested, expected in ((8, 4), (2, 2)):
            self.config["phases"]["verify"].update(
                run=[f'test "$PWQ_WALK_SLOTS" = {expected}'],
                gpu_target=90, walk_groups=[[0, 0]], walk_slots=requested)
            self.commit(self.config)
            out = self.finish(self.submit("verify"))
            receipt = json.loads((out.parent / "job.json").read_text())
            self.assertEqual(receipt["effective_walk_slots"], expected)
            self.assertEqual(receipt["phases"]["verify"]["walk_slots"], requested)

    def test_invalid_host_walk_limit_fails_closed(self):
        from drivers.commands import effective_walk_slots
        limit = self.root / "dark-factory/walk-slots"
        limit.parent.mkdir()
        data = {"state_home": str(self.root)}
        self.assertEqual(effective_walk_slots(data, {"walk_slots": 8}), 8)
        for value in ("", "0", "9", "2.5", "four"):
            limit.write_text(value)
            with self.assertRaisesRegex(ValueError, "walk-slots"):
                effective_walk_slots(data, {"walk_slots": 8})

    def test_grouped_verify_shares_the_pinned_build_snapshot_and_lane(self):
        phases = self.config["phases"]
        phases["build"]["run"] += ['test "$PWQ_GPU_TARGET" = inherited',
                                   'test "${PWQ_WALK_SLOTS-unset}" = unset']
        self.config["env"].update(PWQ_GPU_TARGET="inherited", PWQ_WALK_SLOTS="4",
                                  LANE_PATH=str(self.root / "state/lane.lock"))
        start = (
            'set -eu; test "$PWD" = "$PWQ_TREE"; test "$PWQ_GPU_TARGET" = 90; '
            'test "$PWQ_WALK_SLOTS" = 3; '
            'test -f "$PWQ_OUT/build"; '
            'test "/proc/$$/fd/$PWQ_LANE_FD" -ef "$LANE_PATH"; '
        )
        barrier = (
            'for attempt in $(seq 500); do '
            '  if [ -f "$PWQ_OUT/start-0" ] && [ -f "$PWQ_OUT/start-1" ] && '
            '     [ -f "$PWQ_OUT/start-2" ]; then break; fi; '
            '  sleep .02; '
            'done; test -f "$PWQ_OUT/start-0"; test -f "$PWQ_OUT/start-1"; '
            'test -f "$PWQ_OUT/start-2"; '
        )
        run = []
        for number in range(3):
            run.extend([
                start + f'git rev-parse HEAD > "$PWQ_OUT/start-{number}"; ' + barrier,
                f'test -s "$PWQ_OUT/start-{number}" && '
                f'printf "%s\\n" "$@" > "$PWQ_OUT/done-{number}"',
            ])
        run.append(start + 'test -f "$PWQ_OUT/done-0" || test -f "$PWQ_OUT/done-1" || '
                   'test -f "$PWQ_OUT/done-2"; touch "$PWQ_OUT/done-3"')
        phases["verify"].update(run=run, gpu_target=90, walk_groups=[[0, 1], [2, 3], [4, 5], [6, 6]])
        self.commit(self.config)
        revision = self.git("rev-parse", "HEAD")
        data = self.submit("verify", "--", "two words")
        (self.repo / "later").touch()
        self.commit(self.config)

        out = self.finish(data)

        for number in range(3):
            self.assertEqual((out / f"start-{number}").read_text().strip(), revision)
            self.assertEqual((out / f"done-{number}").read_text(), "two words\n")
        self.assertTrue((out / "done-3").exists())
        self.assertEqual(len(list(out.parent.parent.glob("*/job.json"))), 1)
        log = (out.parent / "run.log").read_text()
        log_lines = log.splitlines()
        finish_positions = []
        for number, (first, last) in enumerate(phases["verify"]["walk_groups"], 1):
            progress = f"== verify group {number}/4 [{first},{last}]"
            self.assertIn(f"{progress}: started", log_lines)
            for command in run[first:last + 1]:
                self.assertIn(f"{progress}: {command}", log_lines)
            finish_positions.append(log.index(f"{progress}: passed\n"))
        self.assertLess(min(finish_positions[:3]), log.index("== verify group 4/4 [6,6]: started\n"))

    def test_grouped_verify_refuses_direct_cargo_tokens_before_launch(self):
        self.config["queue_only_cargo"] = False
        for command in (
            "cargo build",
            '"/opt/rust toolchain/bin/cargo" build',
            "true&&./bin/cargo build",
            "rustup run stable cargo build",
            "echo walk#1 && /opt/rust/bin/cargo build",
            "echo walk#1 && rustup run stable cargo build",
        ):
            with self.subTest(command=command):
                self.config["phases"]["verify"].update(
                    gpu_target=90, walk_groups=[[0, 0], [1, 1]], run=["true", command],
                )
                self.commit(self.config)
                result = self.cli("verify", ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("verify.run[1] must not contain a Cargo token", result.stderr)
        self.assertFalse(list((self.root / "state").glob("*/job.json")))

    def test_grouped_verify_blocks_cargo_from_scripts_in_both_groups(self):
        cargo = self.root / "bin/cargo"
        cargo.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PWQ_OUT/cargo-calls"\n')
        cargo.chmod(0o755)
        (self.repo / "verify-cargo.sh").write_text('touch "$PWQ_OUT/$1-attempt" && cargo +stable b\n')
        phases = self.config["phases"]
        phases["build"]["run"].append("cargo build")
        phases["verify"].update(
            gpu_target=90, walk_groups=[[0, 0], [1, 1]],
            run=["sh verify-cargo.sh first", "sh verify-cargo.sh second"],
        )
        # Omit queue_only_cargo: grouped verification has its own Cargo policy.
        self.commit(self.config)
        out = self.finish(self.submit("verify"), passed=False)

        self.assertTrue((out / "first-attempt").is_file())
        self.assertTrue((out / "second-attempt").is_file())
        self.assertEqual((out / "cargo-calls").read_text().splitlines(),
                         ["build --locked --quiet --message-format=short"])
        log = (out.parent / "run.log").read_text()
        self.assertEqual(log.count("Cargo is disabled during grouped verification"), 2)

    def test_grouped_verify_reports_all_failures_without_losing_evidence(self):
        later_failure = 'printf group-three-error >&2; exit 9 # ' + 'x' * 200
        self.config["phases"]["verify"].update(
            gpu_target=90, walk_groups=[[0, 1], [2, 2], [3, 3]],
            run=['echo group-one-start; sleep 0.1; mkdir -p evidence; '
                 'echo failed > evidence/failed; echo group-one-error >&2; exit 7',
                 'touch "$PWQ_OUT/skipped"',
                 'mkdir -p evidence; echo passed > evidence/passed; echo group-two-passed',
                 later_failure],
        )
        self.commit(self.config)
        data = self.submit("verify")
        out = self.finish(data, passed=False)
        record = json.loads((out.parent / "job.json").read_text())

        self.assertEqual(record["exit_code"], 7)
        self.assertEqual([(failure["group"], failure["commands"])
                          for failure in record["verify_failures"]],
                         [(1, [0, 1]), (3, [3, 3])])
        self.assertIn("group 1 [0,1] exit 7", record["error"])
        self.assertIn("group 3 [3,3] exit 9", record["error"])
        self.assertEqual(len(record["verify_failures"][1]["error"]), 120)
        self.assertTrue(record["verify_failures"][1]["error"].endswith("…"))
        self.assertIn(str(out.parent / "run.log"), record["error"])
        logs = [out.parent / f"verify-group-{number}.log" for number in range(1, 4)]
        self.assertEqual([failure["log"] for failure in record["verify_failures"]],
                         [str(logs[0]), str(logs[2])])
        self.assertEqual([path.read_text() for path in logs],
                         ["group-one-start\ngroup-one-error\n", "group-two-passed\n", "group-three-error"])
        self.assertEqual((out / "evidence/failed").read_text(), "failed\n")
        self.assertEqual((out / "evidence/passed").read_text(), "passed\n")
        self.assertFalse((out / "skipped").exists())
        log = (out.parent / "run.log").read_text()
        self.assertIn("== verify group 1/3 [0,1]: failed:", log)
        self.assertIn("== verify group 2/3 [2,2]: passed", log)
        self.assertIn("== verify group 3/3 [3,3]: failed:", log)
        self.assertIn(later_failure, log)
        self.assertIn("group-one-start\ngroup-one-error\n", log)
        self.assertIn("group-three-error\n== verify group 3/3 [3,3]: failed:", log)

    def test_grouped_verify_keeps_crash_and_helper_failure_evidence_separate(self):
        def output(*lines):
            return shlex.join(["printf", "%s\\n", *lines])

        def marker(**fields):
            return "PWQ_WALK_DIAGNOSTIC " + json.dumps(fields)

        crash = {"game_pid": 2605160, "game_exit": 139, "python_version": "3.10.9",
                 "last_capture": "target/playtest/walk-vigil/vigil-selected.png",
                 "game_log": "target/playtest/walk-vigil/game.log"}
        assertion = {"game_pid": 2605161, "python_version": "3.10.9",
                     "last_capture": "target/playtest/walk-arena/arena-fourth.png"}
        runtime_error = "walk.sh: 2605160 Segmentation fault         (core dumped)"
        parse_error = "firefight: tick-199 ping volley: Invalid isoformat string: '2026-12-14T07:19:04.449717Z'"
        self.config["phases"]["verify"].update(
            gpu_target=90, walk_groups=[[0, 1], [2, 2]],
            run=[output(marker(game_pid=1), "earlier successful command"),
                 output(runtime_error, "game exited 139", marker(**crash)) + "; exit 139",
                 "head -c 10000 /dev/zero | tr '\\000' 'x'; echo; "
                 + output(*("noise " + str(i) for i in range(10)), "y" * 400,
                          "\x1b[31m" + parse_error + "\x1b[0m",
                          marker(**assertion), "PWQ_WALK_DIAGNOSTIC [invalid") + "; exit 1"],
        )
        self.commit(self.config)
        out = self.finish(self.submit("verify"), passed=False)
        record = json.loads((out.parent / "job.json").read_text())
        first, second = [failure["diagnostic"] for failure in record["verify_failures"]]
        self.assertEqual(first, {"command": 1, "exit_code": 139, "walk": crash,
                                 "output_tail": [runtime_error, "game exited 139"]})
        self.assertEqual(second, {"command": 2, "exit_code": 1, "walk": assertion,
                                  "output_tail": ["noise 6", "noise 7", "noise 8", "noise 9",
                                                  "y" * 239 + "…", parse_error]})
        self.assertNotIn(parse_error, record["error"])

    def test_verify_without_group_options_runs_serially(self):
        self.env["PWQ_WALK_SLOTS"] = "4"
        self.config["env"]["PWQ_GPU_TARGET"] = ""
        self.config["phases"]["verify"]["run"] = [
            'test -z "$PWQ_GPU_TARGET" && test "${PWQ_WALK_SLOTS-unset}" = unset && echo first > "$PWQ_OUT/order"',
            'test "$(cat "$PWQ_OUT/order")" = first && echo second >> "$PWQ_OUT/order"',
            "exit 5",
            'touch "$PWQ_OUT/skipped"',
        ]
        self.commit(self.config)
        out = self.finish(self.submit("verify"), passed=False)

        self.assertEqual((out / "order").read_text(), "first\nsecond\n")
        self.assertFalse((out / "skipped").exists())
        self.assertNotIn("verify group", (out.parent / "run.log").read_text())

    def test_refuses_invalid_gpu_groups_before_launch(self):
        cases = [
            ("verify", {"gpu_target": 90}, "walk_groups"),
            ("verify", {"walk_groups": [[0, 3]]}, "gpu_target"),
            ("verify", {"walk_slots": 4}, "walk_slots"),
            *[("verify", {"gpu_target": 90, "walk_groups": [[0, 3]], "walk_slots": slots}, "walk_slots")
              for slots in (True, False, None, 0, -1, 9, 3.0, "4", [], {})],
            *[("verify", {"gpu_target": target, "walk_groups": [[0, 3]]}, "gpu_target")
              for target in (False, None, "90", 90.0, 0, 1, 89, 91, 100, 101)],
            *[("verify", {"gpu_target": 90, "walk_groups": groups}, "walk_groups")
              for groups in (None, {}, [], [0, 3], [[0]], [[0, 3, 3]], [[0, True], [2, 3]],
                             [[0, 3.0]], [[-1, 3]], [[0, 4]], [[1, 0], [1, 3]], [[0, 0], [2, 3]],
                             [[0, 2], [2, 3]], [[2, 3], [0, 1]], [[0, 2]])],
            ("build", {"gpu_target": 90}, "gpu_target"),
            ("build", {"walk_slots": 4}, "walk_slots"),
            ("check", {"walk_groups": [[0, 1]]}, "walk_groups"),
        ]
        for phase, options, key in cases:
            with self.subTest(phase=phase, options=options):
                config = json.loads(json.dumps(self.config))
                config["phases"][phase].update(options)
                self.commit(config)
                result = self.cli("check", ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(key, result.stderr)
        self.assertFalse(list((self.root / "state").glob("*/job.json")))

    def test_refuses_invalid_config_before_launch(self):
        for phase, key, value in [("test", "typo", True), ("verify", "needs", "unknown"),
                                  ("build", "run", "true"), ("verify", "mem_gb", True),
                                  ("verify", "keep", ["../secret"]), ("build", "needs", "verify")]:
            with self.subTest(key=key, value=value):
                config = json.loads(json.dumps(self.config))
                config["phases"][phase][key] = value
                self.commit(config)
                result = self.cli("check", ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(key, result.stderr)
        for key, config in [("unknown", {**self.config, "unknown": 1}),
                            ("deploy", {"phases": {"deploy": {"run": ["true"]}}})]:
            self.commit(config)
            result = self.cli("check", ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(key, result.stderr)
        self.assertFalse(list((self.root / "state").glob("*/job.json")))

    def test_committed_driver_must_be_builtin(self):
        for name in (str(self.root / "custom.py"), "unknown"):
            with self.subTest(name=name):
                self.commit({"driver": name})
                result = self.cli("check", ok=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("only --driver or PWQ_DRIVER", result.stderr)
        self.assertFalse(list((self.root / "state").glob("*/job.json")))

    def test_committed_module_is_refused_before_driver_loading(self):
        lane = self.load_lane()
        custom = self.repo / "custom.py"
        custom.touch()
        self.commit({"driver": str(custom)})
        revision = self.git("rev-parse", "HEAD")
        with patch.object(lane, "load_driver", return_value=(str(custom), object())) as load:
            with self.assertRaisesRegex(ValueError, "only --driver or PWQ_DRIVER"):
                lane.select_driver(None, self.repo, revision)
            load.assert_not_called()

    def test_config_must_be_regular_file(self):
        path = self.repo / "pwq.json"
        path.unlink()
        path.symlink_to('{"driver": "roadside"}')
        self.git("add", ".")
        self.git("commit", "-qm", "symlink")
        with self.subTest(mode="symlink"):
            result = self.cli("check", ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("regular file", result.stderr)
        path.unlink()
        path.mkdir()
        (path / "child").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "tree")
        with self.subTest(mode="tree"):
            result = self.cli("check", ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("regular file", result.stderr)

    def test_git_show_failure_is_not_missing_config(self):
        lane = self.load_lane()
        real_run = subprocess.run

        def failed_show(cmd, *args, **kwargs):
            if cmd[:2] == ["git", "show"]:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad object")
            return real_run(cmd, *args, **kwargs)

        with patch.object(lane.subprocess, "run", side_effect=failed_show):
            with self.assertRaisesRegex(ValueError, "bad object"):
                lane.select_driver(None, self.repo, self.git("rev-parse", "HEAD"))

    def test_roadside_rejects_extra_config_keys(self):
        for key, value in (("phases", {"unknown_phase": {"run": ["true"]}}),
                           ("typo", True)):
            self.commit({"driver": "roadside", key: value})
            result = self.cli("check", ok=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(key, result.stderr)
        self.commit({"phases": self.config["phases"]})
        result = self.cli("--driver", "roadside", "check", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("phases", result.stderr)

    def test_roadside_forwards_ledger_location_and_supported_environment(self):
        self.commit({"driver": "roadside"})
        names = ("RUSTUP_TOOLCHAIN", "RUSTFLAGS", "RUSTC_WRAPPER", "CARGO_HOME",
                 "RUSTUP_HOME", "X11_APP_SCREENSHOT", "ROADSIDE_QUEUE_MIN_MEM_GB",
                 "ROADSIDE_QUEUE_MEM_WAIT_S", "ROADSIDE_QUEUE_MIN_DISK_GB",
                 "ROADSIDE_QUEUE_DISK_WAIT_S", "ROADSIDE_QUEUE_JOB_LIMIT_S",
                 "ROADSIDE_QUEUE_AGING_S")
        self.env.update({key: "1" for key in names})
        self.env.update(ROADSIDE_QUEUE_JOBS="3", ROADSIDE_QUEUE_SCCACHE_SIZE="4G",
                        XDG_STATE_HOME=str(self.root / "xdg-state"), DF_RESOURCE_GROUP="project")
        launcher = self.root / "bin/systemd-run"
        capture = self.root / "launch-args"
        launcher.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{capture}"\n')
        self.env["HOME"] = str(self.root / "submitter")
        for configured, expected in ((self.env["XDG_STATE_HOME"], self.root / "xdg-state"),
                                     ("relative", self.root / "submitter/.local/state"),
                                     ("", self.root / "submitter/.local/state")):
            with self.subTest(configured=configured):
                self.env["XDG_STATE_HOME"] = configured
                self.assertEqual(self.submit("check")["state_home"], str(expected))
                forwarded = {arg for arg in capture.read_text().splitlines() if arg.startswith("--setenv=")}
                self.assertEqual(forwarded, {"--setenv=PATH", f"--setenv=XDG_STATE_HOME={expected}",
                                            f"--setenv=ROADSIDE_QUEUE_HOME={self.root / 'state'}",
                                            *(f"--setenv={key}" for key in names)})

    def load_lane(self):
        loader = importlib.machinery.SourceFileLoader("lane_under_test", str(CLI))
        lane = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(lane)
        return lane

    def test_roadside_rechecks_memory_after_preparing_environment(self):
        lane = self.load_lane()
        _, driver = lane.load_driver("roadside")
        events = []
        data = {"job": str(self.root), "target": str(self.root / "target"), "driver": "roadside",
                "unit": "fixture", "kind": "check"}

        def setup_cache(tree, env):
            events.append("cache")
            env["PWQ_SCCACHE_BIN"] = "fixture"

        def free_ram():
            events.append("memory")
            return 17

        def build(data, tree, env, job, record):
            events.append("build")
            self.assertEqual(env["CARGO_TARGET_DIR"], data["target"])
            self.assertEqual(env["CARGO_BUILD_BUILD_DIR"], data["target"])
            self.assertEqual(env["PWQ_SCCACHE_BIN"], "fixture")

        with (patch.object(lane, "load_driver", return_value=("roadside", driver)),
              patch.object(lane, "ROOT", self.root),
              patch.object(lane, "try_admit", return_value=(nullcontext(), None, None)),
              patch.object(lane, "snapshot", return_value=self.repo),
              patch.object(driver.cargo_cache, "configure", side_effect=setup_cache),
              patch.object(lane, "resource_snapshot", return_value=({}, [])),
              patch.object(driver, "MIN_MEM_GB", 8),
              patch.object(lane.lane_support, "MIN_MEM_GB", 8),
              patch.object(lane.lane_support, "mem_available_gb", side_effect=free_ram),
              patch.object(driver, "build", side_effect=build),
              patch.object(driver.cargo_cache, "report"),
              (self.root / "lane.lock").open("a") as lock,
              lane.take_lane(lock, data, self.root / "job.json") as (prepared, tree, env, _)):
            prepared.perform(data, tree, self.root, self.root / "job.json", env)
        self.assertEqual(events, ["memory", "cache", "memory", "build"])

    def test_short_list_uses_driver_description_and_legacy_fields(self):
        data = self.submit("build")
        self.finish(data)
        path = Path(data["job"]) / "job.json"
        record = json.loads(path.read_text())
        record.update(filter="not a commands field", profile="not a commands field")
        path.write_text(json.dumps(record))
        self.assertIn("repo commands [", self.cli("list", "--short").stdout)
        record.pop("driver")
        record.update(kind="test", filter="old filter", profile="playtest", run_s=12)
        path.write_text(json.dumps(record))
        expected = (f"{data['id'][:8]} test  passed      {data['revision'][:8]} "
                    "      12s repo old filter [1 changes]\n")
        self.assertEqual(self.cli("list", "--short").stdout, expected)
        record["filter"] = ""
        path.write_text(json.dumps(record))
        self.assertEqual(self.cli("list", "--short").stdout,
                         expected.replace("old filter", "playtest"))

    def test_dirty_snapshot_is_refused_with_untracked_names(self):
        self.config["phases"]["check"]["run"].append("touch stray")
        self.commit(self.config)
        self.finish(self.submit("check"))
        data = self.submit("test", "--", "proof")
        result = self.cli("_run", data["id"], ok=False)
        self.assertNotEqual(result.returncode, 0)
        record = json.loads(self.cli("status", data["id"]).stdout)
        self.assertIn("?? stray", record["error"])
        self.assertIn("queue checkout changed", record["error"])

    def finished_job(self, *planted):
        """A passed build job with extra files planted in its folder."""
        data = self.submit("build")
        self.finish(data)
        job = Path(data["job"])
        for name in planted:
            (job / name).parent.mkdir(parents=True, exist_ok=True)
            (job / name).write_text("x" * 1000)
        return data, job

    def tree(self, folder):
        return {str(path.relative_to(folder)) for path in folder.rglob("*")}

    def test_prune_keep_logs_deletes_all_but_logs_and_records(self):
        logs = ["cargo.jsonl", "verify-group-1.log", "walk/game.log", "walk/frames.csv",
                "walk/data/saves/autosave.txt", "walk/report.json"]
        data, job = self.finished_job(*logs, "roadside-picnic", "walk/shot.png", "walk/watch.jpg",
                                      "walk/game.wav", "walk/video.mp4", "media/deep/only.png")
        state = self.root / "state"
        cache = list(state.glob("cache/*/proof"))
        snapshot = self.tree(state / "snapshots")
        status = self.cli("status", data["id"]).stdout
        log = self.cli("log", data["id"]).stdout
        listed = self.cli("list", "--short").stdout

        result = self.cli("prune", "--keep-logs", "--days", "0")

        # The six planted media and binaries, and the build phase's own out/build.
        self.assertTrue(result.stdout.startswith("deleted 7 files from 1 finished jobs, 0.0 MB\n"))
        files = {str(path.relative_to(job)) for path in job.rglob("*") if path.is_file()}
        self.assertEqual(files, {"job.json", "run.log", *logs})
        for emptied in ("media", "out"):
            self.assertFalse((job / emptied).exists(), emptied)
        self.assertEqual(len(cache), 1)
        self.assertTrue(cache[0].is_file())
        self.assertEqual(self.tree(state / "snapshots"), snapshot)
        self.assertEqual(self.cli("status", data["id"]).stdout, status)
        self.assertEqual(self.cli("log", data["id"]).stdout, log)
        self.assertEqual(self.cli("list", "--short").stdout, listed)

    def test_prune_keep_logs_age_is_counted_in_days(self):
        data, job = self.finished_job("shot.png")
        record = json.loads((job / "job.json").read_text())
        for hours, kept in ((23, True), (25, False)):
            record["ended"] = time.time() - hours * 3600
            (job / "job.json").write_text(json.dumps(record))
            self.cli("prune", "--keep-logs", "--days", "1")
            self.assertEqual((job / "shot.png").exists(), kept, hours)

    def test_prune_keep_logs_never_goes_through_a_symlink(self):
        data, job = self.finished_job("shot.png")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "precious.png").write_text("keep")
        (job / "walk").mkdir()
        (job / "walk/dir-link").symlink_to(outside)
        (job / "file-link.png").symlink_to(outside / "precious.png")
        # A job folder that is itself a link is not a job of this queue.
        (outside / "job.json").write_text(json.dumps(dict(state="passed", ended=1.0)))
        (self.root / "state" / ("e" * 32)).symlink_to(outside)

        self.cli("prune", "--keep-logs", "--days", "0")

        self.assertFalse((job / "shot.png").exists())
        self.assertEqual((outside / "precious.png").read_text(), "keep")
        self.assertTrue((job / "walk/dir-link").is_symlink())
        self.assertTrue((job / "file-link.png").is_symlink())

    def test_prune_keep_logs_leaves_unfinished_jobs(self):
        data, job = self.finished_job("shot.png", "roadside-picnic")
        # The unit of an unfinished job is still loaded.
        systemctl = self.root / "bin/systemctl"
        systemctl.write_text("#!/bin/sh\necho loaded\n")
        systemctl.chmod(0o755)
        record = json.loads((job / "job.json").read_text())
        before = self.tree(job)
        for state in ("running", "queued", "walking"):
            record.update(state=state, ended=1.0)
            (job / "job.json").write_text(json.dumps(record))
            result = self.cli("prune", "--keep-logs", "--days", "0")
            self.assertIn("deleted 0 files from 0 finished jobs", result.stdout, state)
            self.assertEqual(self.tree(job), before, state)

    def test_prune_keep_logs_dry_run_changes_nothing(self):
        data, job = self.finished_job("shot.png", "media/only.wav")
        (job / "empty").mkdir()
        before = self.tree(job)
        result = self.cli("prune", "--keep-logs", "--days", "0", "--dry-run")
        self.assertTrue(result.stdout.startswith("would delete 3 files from 1 finished jobs, 0.0 MB\n"))
        self.assertEqual(self.tree(job), before)

    def fixture_caches(self):
        """Two project keys in the fixture state dir (the real one is never touched): aaaa has a cache
        and a snapshot target (the directory Cargo really fills), bbbb only a snapshot target."""
        state = self.root / "state"
        for key in ("aaaa", "bbbb"):
            self.git("worktree", "add", "--detach", "-q", str(state / "snapshots" / key), "HEAD")
        for folder, size in ((state / "cache/aaaa/dep", 3), (state / "snapshots/aaaa/target/debug", 5),
                             (state / "snapshots/bbbb/target", 1)):
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / "artifact").open("wb") as sparse:
                sparse.truncate(size * 2**30)
        (state / "snapshots/aaaa/src").write_text("worktree file")
        return state

    def test_prune_reports_cache_and_snapshot_target_and_removes_none_by_default(self):
        state = self.fixture_caches()
        out = self.cli("prune", "--days", "0").stdout
        self.assertIn("cache aaaa: cache 3.0 GiB, snapshot target 5.0 GiB", out)
        self.assertIn("cache bbbb: snapshot target 1.0 GiB", out)
        self.assertTrue((state / "snapshots/aaaa/target/debug/artifact").is_file())
        self.assertTrue((state / "cache/aaaa/dep/artifact").is_file())

    def test_prune_drop_cache_removes_cache_and_target_but_not_the_worktree(self):
        state = self.fixture_caches()
        dry = self.cli("prune", "--days", "0", "--drop-cache", "aaaa", "--dry-run").stdout
        self.assertIn("would drop cache aaaa", dry)
        self.assertIn("(8.0 GiB)", dry)
        self.assertTrue((state / "snapshots/aaaa/target").is_dir())
        self.assertIn("dropped cache aaaa", self.cli("prune", "--days", "0", "--drop-cache", "aaaa").stdout)
        self.assertFalse((state / "cache/aaaa").exists())
        self.assertFalse((state / "snapshots/aaaa/target").exists())
        self.assertTrue((state / "snapshots/aaaa/src").is_file())
        self.assertTrue((state / "snapshots/bbbb/target").is_dir())

    def test_prune_drop_cache_refuses_unknown_and_escaping_names_before_pruning(self):
        state = self.fixture_caches()
        data, job = self.finished_job()
        for name in ("cccc", "..", ".", "", "../cache/aaaa", "aaaa/target", "/etc"):
            result = self.cli("prune", "--days", "0", "--drop-cache", name, ok=False)
            self.assertNotEqual(result.returncode, 0, name)
            self.assertIn("no cache named", result.stderr)
        self.assertTrue((state / "snapshots/aaaa/target/debug/artifact").is_file())
        self.assertTrue(job.is_dir(), "a bad name must not prune old jobs")

    def test_prune_drop_cache_checks_index_and_head_before_deleting_either_directory(self):
        state = self.fixture_caches()
        tree = state / "snapshots/aaaa"
        tracked = tree / "target/source"
        tracked.write_text("keep")
        self.git("-C", str(tree), "add", "-f", "target/source")
        self.env["GIT_INDEX_FILE"] = str(self.root / "wrong-index")
        for extra in (["--dry-run"], []):
            result = self.cli("prune", "--drop-cache", "aaaa", *extra, ok=False)
            self.assertIn("tracked files", result.stderr)
            self.assertEqual(tracked.read_text(), "keep")
            self.assertTrue((state / "cache/aaaa/dep/artifact").exists())
            if extra:
                self.git("-C", str(tree), "commit", "-qm", "track")
                self.git("-C", str(tree), "rm", "--cached", "target/source")

    def test_prune_drop_cache_skips_linked_cache_parent(self):
        state = self.fixture_caches()
        outside = self.root / "outside"
        (state / "cache").rename(outside)
        (state / "cache").symlink_to(outside)
        self.cli("prune", "--drop-cache", "aaaa")
        self.assertTrue((outside / "aaaa/dep/artifact").exists())

    def test_prune_drop_cache_refuses_a_symlinked_target(self):
        state = self.fixture_caches()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (state / "snapshots/cccc").mkdir()
        (state / "snapshots/cccc/target").symlink_to(outside)
        self.assertIn("no cache named", self.cli("prune", "--drop-cache", "cccc", ok=False).stderr)
        self.assertTrue((outside / "keep").is_file())

    def test_prune_drop_cache_refuses_a_symlinked_snapshot(self):
        state = self.fixture_caches()
        outside = self.root / "outside"
        (outside / "target").mkdir(parents=True)
        (outside / "target/keep").write_text("x")
        (state / "snapshots/wtlink").symlink_to(outside)
        self.assertIn("no cache named", self.cli("prune", "--drop-cache", "wtlink", ok=False).stderr)
        self.assertTrue((outside / "target/keep").is_file())

    def test_prune_drop_cache_refuses_while_a_job_holds_the_lane(self):
        import fcntl
        state = self.fixture_caches()
        with (state / "lane.lock").open("a") as lane:
            fcntl.flock(lane, fcntl.LOCK_EX)
            result = self.cli("prune", "--drop-cache", "aaaa", ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a job is running", result.stderr)
        self.assertTrue((state / "snapshots/aaaa/target/debug/artifact").is_file())
        self.assertIn("dropped cache aaaa", self.cli("prune", "--drop-cache", "aaaa").stdout)

    def test_tree_size_counts_bytes_and_skips_symlinks(self):
        pwq = self.load_lane()
        (self.root / "sized").mkdir()
        (self.root / "sized" / "a").write_bytes(b"x" * 3000)
        (self.root / "sized" / "link").symlink_to(self.root / "sized" / "a")
        self.assertEqual(pwq.tree_size(self.root / "sized"), 3000)

    def test_build_fails_below_the_free_disk_floor(self):
        self.env.update(ROADSIDE_QUEUE_MIN_DISK_GB="1e9", ROADSIDE_QUEUE_DISK_WAIT_S="0")
        data = self.submit("build")
        self.assertNotEqual(self.cli("_run", data["id"], ok=False).returncode, 0)
        record = json.loads((Path(data["job"]) / "job.json").read_text())
        self.assertEqual(record["state"], "failed")
        self.assertIn("GiB disk free", record["error"])
        self.assertFalse((Path(data["job"]) / "out" / "build").exists())

    def test_wait_for_disk_waits_until_space_is_free(self):
        sys.path.insert(0, str(CLI.parent))
        self.addCleanup(sys.path.remove, str(CLI.parent))
        import lane_support
        free = iter([10 * 2**30, 10 * 2**30, 50 * 2**30])
        usage = lambda path: type("U", (), {"free": next(free)})()
        with (patch.object(lane_support, "MIN_DISK_GB", 40.0),
              patch.object(lane_support.shutil, "disk_usage", side_effect=usage),
              patch.object(lane_support.time, "sleep") as sleep):
            lane_support.wait_for_disk(self.root)
        self.assertEqual(sleep.call_count, 2)

    def test_external_driver_executes_on_the_submitted_snapshot(self):
        source = self.repo / "source"
        source.write_text("committed")
        self.commit(None)
        custom = self.root / "custom.py"
        custom.write_text(
            'ENV_NAMES = ()\n'
            'def actions(config): return {"check": "custom proof"}\n'
            'def add_options(parser, action): pass\n'
            'def validate(args, config, root): return {}\n'
            'def memory(data): return 0\n'
            'def prepare(data, tree, job): return {}\n'
            'def perform(data, tree, job, record, env):\n'
            '    out = job / "out"\n'
            '    out.mkdir()\n'
            '    data["out"] = str(out)\n'
            '    (out / "proof").write_text((tree / "source").read_text())\n')
        data = self.submit("--driver", str(custom), "check")
        source.write_text("changed after submission")
        self.assertEqual((self.finish(data) / "proof").read_text(), "committed")

    def test_commands_cache_is_private_to_each_repository_at_the_same_revision(self):
        self.config["phases"]["check"]["run"] = [
            'printf "%s" "$PWQ_CACHE" > "$PWQ_OUT/cache"',
            'test ! -e "$PWQ_CACHE/proof"',
            'printf "%s" "$1" > "$PWQ_CACHE/proof"',
        ]
        self.commit(self.config)
        clone = self.root / "clone"
        self.git("clone", "-q", str(self.repo), str(clone))
        caches = []
        for repo in (self.repo, clone):
            self.repo = repo
            out = self.finish(self.submit("check", "--", repo.name))
            caches.append(Path((out / "cache").read_text()))
        self.assertNotEqual(*caches)
        self.assertEqual([(cache / "proof").read_text() for cache in caches], ["repo", "clone"])

    def test_driver_selection_and_help(self):
        self.assertIn("verify", self.cli("--help").stdout)
        self.assertNotIn("walk", self.cli("--help").stdout)
        (self.repo / "pwq.json").write_text('{"driver": "roadside"}')
        self.assertIn("verify", self.cli("--help").stdout)
        self.git("restore", "pwq.json")
        self.assertEqual(self.submit("check")["driver"], "commands")
        custom = self.root / "custom.py"
        custom.write_text('def actions(config): return {"check": "custom proof"}\n'
                          'def add_options(parser, action): pass\n'
                          'def validate(args, config, root): return {}\n'
                          'ENV_NAMES = ()\n')
        self.env["PWQ_DRIVER"] = str(custom)
        self.assertEqual(self.submit("check")["driver"], str(custom))
        self.assertEqual(self.submit("--driver", "commands", "check")["driver"], "commands")
        self.env.pop("PWQ_DRIVER")
        self.assertEqual(self.submit("--driver", str(custom), "check")["driver"], str(custom))
        self.commit({"driver": "roadside"})
        self.assertEqual(self.submit("check")["driver"], "roadside")
        self.commit(None)
        self.assertEqual(self.submit("check")["driver"], "roadside")
        self.env["PWQ_DRIVER"] = "roadside"
        self.assertEqual(self.submit("check")["driver"], "roadside")

    def test_subcommand_help_outside_checkout(self):
        self.env["GIT_CEILING_DIRECTORIES"] = str(self.root.parent)
        result = self.cli("-C", str(self.root), "check", "--help")
        self.assertIn("usage:", result.stdout)

    def test_stage_queue_uses_manifest_group(self):
        stage_file = CLI.resolve().parents[1] / "integrations/roadside/df_stage.py"
        spec = importlib.util.spec_from_file_location("queue_stage_fixture", stage_file)
        stage = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stage)
        result = subprocess.CompletedProcess([], 0, stdout='{"id": "job"}')
        with (patch.dict(os.environ, DF_RESOURCE_GROUP="ambient"),
              patch.object(stage.subprocess, "run", return_value=result) as run):
            self.assertEqual(stage._queue({"group": "project"}, self.repo, "check"), {"id": "job"})
            self.assertEqual(run.call_args.kwargs["env"]["DF_RESOURCE_GROUP"], "project")
            stage._queue({}, self.repo, "check")
            self.assertNotIn("DF_RESOURCE_GROUP", run.call_args.kwargs["env"])

    def test_generic_lane_has_no_project_implementation(self):
        source = CLI.read_text().lower()
        for word in ("cargo", "sccache", "roadside-picnic", "walk.sh", "filter", "profile"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
