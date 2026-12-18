"""Exercise the queue contract with fake games, X servers and NVIDIA samples."""

import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import gpu_admission
from dark_factory import budgets


WALK = Path(__file__).resolve().with_name("walk.sh")
QUEUE = WALK.parents[3] / "queue"
FAKE_TOOL = r'''
import json, os, signal, sys, time
from pathlib import Path

root = Path(os.environ["FIXTURE"])
out = Path(os.environ.get("FIXTURE_OUT") or os.environ["ROADSIDE_WALK_OUT"])
name = Path(sys.argv[0]).name
args = sys.argv[1:]

def lock_fds():
    return [os.readlink(fd) for fd in Path('/proc/self/fd').iterdir()
            if fd.exists() and 'roadside-walk-internal.lock' in os.readlink(fd)]

if name == 'Xvfb':
    (out / 'xvfb.json').write_text(json.dumps([os.getpid(), args, lock_fds()]))
    os.write(3, (str(os.getpid()) + '\n').encode())
    time.sleep(120)
elif name == 'nvidia-smi':
    if '-l' in args:
        assert not lock_fds()
        held = [os.readlink(fd) for fd in Path('/proc/self/fd').iterdir() if fd.exists()]
        (out / 'logger.tmp').write_text(json.dumps(dict(pid=os.getpid(), held=held)))
        (out / 'logger.tmp').rename(out / 'logger.json')
        while True:
            print('gpu sample', flush=True)
            time.sleep(.025)
    assert args == ['--query-gpu=utilization.gpu,memory.free,memory.total',
                    '--format=csv,noheader,nounits'], args
    assert not lock_fds()
    sample = (root / 'telemetry').read_text()
    with (root / 'samples').open('a') as log:
        log.write(sample.strip() + '\n')
    print(sample, end='')
elif name == 'awk':
    (root / 'ram-probes').touch()
    print(int(float((root / 'ram').read_text()) * 1024 * 1024))
elif name == 'pgrep':
    sys.exit(int(os.environ.get('FIXTURE_PGREP_STATUS', 1)))
elif name == 'xdpyinfo':
    sys.exit(0)
elif name in ('pulseaudio', 'parec', 'pactl'):
    assert not lock_fds()
    if name == 'pactl':
        print('ready')
    else:
        time.sleep(120)
elif name == 'fake-xlib-python':
    assert not lock_fds()
    if args == ['--version']:
        print('Python 3.10.9')
    elif args[0].endswith('game_window.py') and args[1] == '--wait-visible-frame':
        (out / 'frame-window').write_text(args[2])
        if os.environ.get('FIXTURE_WAIT_FOR_FRAME'):
            while not (out / 'presented').exists():
                time.sleep(.025)
    elif args[0].endswith('game_window.py'):
        (out / 'window').touch()
        sys.stdout.write(os.environ.get('FIXTURE_WINDOW_STDOUT', '0x222\n'))
        sys.stderr.write(os.environ.get('FIXTURE_WINDOW_STDERR', ''))
        sys.exit(int(os.environ.get('FIXTURE_WINDOW_STATUS', 0)))
    elif args[0].endswith('steps.py') and args[1] == 'capture':
        (out / 'capture-window').write_text(args[-1])
    elif args[0].endswith('xinput.py'):
        while not (out / 'finish').exists():
            time.sleep(.025)
        (out / 'quit-args').write_text(json.dumps(args[1:]))
        (out / 'quit').touch()
elif name in ('fake-game', 'demogame'):
    settings = Path(args[args.index('--settings') + 1]) if '--settings' in args else None
    info = dict(pid=os.getpid(), display=os.environ['DISPLAY'], locks=sorted(lock_fds()),
                settings=str(settings) if settings else None,
                config=os.environ.get('XDG_CONFIG_HOME'), data=os.environ['XDG_DATA_HOME'],
                boot_time=time.clock_gettime(time.CLOCK_BOOTTIME), args=args, cwd=os.getcwd())
    if settings:
        info['settings_input'] = settings.read_text()
        settings.write_text(out.name + '\n')
    if '--scenario' in args:
        info['scenario'] = Path(args[args.index('--scenario') + 1]).read_text()
    if '--trace-frames' in args:
        Path(args[args.index('--trace-frames') + 1]).write_text('fresh frames\n')
    (out / 'started.tmp').write_text(json.dumps(info))
    (out / 'started.tmp').rename(out / 'started.json')
    ready = False
    while not (out / 'quit').exists():
        if not ready and (root / f'{out.name}.ready').exists():
            print('Entered the Zone', flush=True)
            ready = True
        if (out / 'crash').exists():
            sys.exit(139)
        time.sleep(.025)
'''


class WalkAdmissionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = self.root / "roadside-walk-internal.lock"
        self.tickets = self.root / "roadside-walk-internal.lock.wait"
        self.commands = []
        self.addCleanup(self.stop_walks)
        shim = self.root / "shim"
        shim.write_text(f"#!{sys.executable}\n{FAKE_TOOL}")
        shim.chmod(0o755)
        for name in ("Xvfb", "nvidia-smi", "awk", "pgrep", "xdpyinfo", "fake-xlib-python", "fake-game",
                     "pulseaudio", "parec", "pactl"):
            (self.root / name).symlink_to(shim)
        (self.root / "xinput.py").touch()
        (self.root / "capture.sh").touch(mode=0o755)
        kit = self.root / "kit"
        self.walker = kit / "integrations/roadside/walk/walk.sh"
        shutil.copytree(WALK.parent, self.walker.parent,
                        ignore=shutil.ignore_patterns("test_*", "__pycache__"))
        package = kit / "dark_factory"
        package.mkdir()
        budgets_source = Path(budgets.__file__)
        for source in (budgets_source, budgets_source.with_name("__init__.py"),
                       budgets_source.with_name("file_events.py")):
            shutil.copy2(source, package)
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                        XDG_RUNTIME_DIR=str(self.root), X11_APP_SCREENSHOT=str(self.root),
                        XDG_DATA_HOME=str(self.root / "player"), FIXTURE=str(self.root),
                        XDG_STATE_HOME=str(self.root / "state"),
                        PYTHONDONTWRITEBYTECODE="1",
                        XLIB_PYTHON=str(self.root / "fake-xlib-python"))
        self.env.pop("PWQ_LANE_FD", None)
        self.env.pop("PWQ_WALK_SLOTS", None)
        self.env.pop("ROADSIDE_WALK_OUT", None)
        self.env.pop("DF_RESOURCE_GROUP", None)
        self.env.pop("PYTHONPATH", None)
        self.tree = self.root / "snapshots" / "fixture"
        self.playtest = self.tree / "target" / "playtest"
        self.playtest.mkdir(parents=True)
        (self.playtest / "demogame").symlink_to(shim)
        self.job = self.root / "receipt"
        self.job.mkdir()
        self.pwq_out = self.job / "out"
        self.telemetry("25, 14336, 16384\n")
        (self.root / "ram").write_text("64")

    def telemetry(self, sample):
        path = self.root / "telemetry.tmp"
        path.write_text(sample)
        path.replace(self.root / "telemetry")

    def reserve(self, group, **holds):
        with (patch.dict(os.environ, XDG_STATE_HOME=self.env["XDG_STATE_HOME"]),
              patch.object(budgets, "_gpu_capacity", return_value={"gpu_percent": 100, "vram_gb": 16}),
              patch.object(budgets, "_ram_capacity", return_value=64)):
            return budgets.reserve(group, self.root, holds)["token"]

    def release(self, token):
        with patch.dict(os.environ, XDG_STATE_HOME=self.env["XDG_STATE_HOME"]):
            budgets.release(token)

    def wait_for(self, condition, message, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.025)
        self.fail(message)

    def launch(self, name, *args, parallel=True, ready=True, seconds=35):
        if ready:
            (self.root / f"{name}.ready").touch()
        env = dict(self.env, PWQ_GPU_TARGET="90" if parallel else "",
                   ROADSIDE_WALK_OUT=str(self.root / name))
        return self.spawn([self.walker, "-c", self.root, "-b", self.root / "fake-game",
                           "-t", name, "-T", str(seconds), *args], self.root / name, env)

    def command_walk(self, tag, *args, checkout=None, seconds=20, ready=True):
        out = self.playtest / f"walk-{tag}"
        self.pwq_out.mkdir(exist_ok=True)
        if ready:
            (self.root / f"{out.name}.ready").touch()
        env = dict(self.env, PWQ_GPU_TARGET="90", PWQ_TREE=str(self.tree), PWQ_OUT=str(self.pwq_out),
                   FIXTURE_OUT=str(out))
        return self.spawn([self.walker, "-c", checkout or self.tree, "-b", self.playtest / "demogame",
                           "-t", tag, "-T", str(seconds), *args], out, env)

    def spawn(self, argv, out, env):
        proc = subprocess.Popen(argv, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.commands.append((out, proc))
        return proc

    def stop_walks(self):
        for out, proc in reversed(self.commands):
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.communicate(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=2)
            # Also clean fixtures when a test deliberately killed the walker.
            for file in ("started.json", "xvfb.json", "logger.json"):
                info = out / file
                if info.exists():
                    data = json.loads(info.read_text())
                    pid = data["pid"] if isinstance(data, dict) else data[0]
                    try:
                        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                        if os.fsencode(f"FIXTURE={self.root}") in env:
                            os.kill(pid, signal.SIGKILL)
                    except (FileNotFoundError, ProcessLookupError):
                        pass

    def started(self, name):
        return (self.root / name / "started.json").exists()

    def info(self, name):
        self.wait_for(lambda: self.started(name), f"{name} never launched")
        return json.loads((self.root / name / "started.json").read_text())

    def finish(self, name, proc):
        (self.root / name / "finish").touch()
        _, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)

    def exclusive_available(self):
        with self.lock.open("a") as lock:
            return gpu_admission.try_lock(lock)

    def test_failed_queued_walk_reports_observed_game_exit_and_helper_version(self):
        proc = self.command_walk("crash", ready=False)
        out = self.playtest / "walk-crash"
        self.wait_for(lambda: (out / "started.json").is_file(), "game never launched")
        (out / "crash").touch()
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 139, stderr)
        prefix = "PWQ_WALK_DIAGNOSTIC "
        lines = [line.removeprefix(prefix) for line in stdout.splitlines() if line.startswith(prefix)]
        self.assertEqual(len(lines), 1, stdout)
        game_pid = json.loads((out / "started.json").read_text())["pid"]
        self.assertEqual(json.loads(lines[0]), {"game_pid": game_pid, "game_exit": 139,
                                                "python_version": "3.10.9", "last_capture": None,
                                                "game_log": "target/playtest/walk-crash/game.log"})
        self.assertEqual(list(out.glob(".capture-record.*")), [])

    def test_window_discovery_keeps_diagnostics_and_targets_only_the_id(self):
        warning = "Xlib.xauth: warning, no xauthority details available"
        diagnostic = "X11 helper diagnostic on stderr"
        self.env.update(FIXTURE_WINDOW_STDOUT=f"{warning}\n0x200002\n",
                        FIXTURE_WINDOW_STDERR=f"{diagnostic}\n")
        proc = self.launch("noisy-window", "-s", "0", parallel=False)
        out = self.root / "noisy-window"
        self.wait_for(lambda: out.exists(), "walk output directory was not created")
        (out / "finish").touch()
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertNotIn(warning, stdout)
        self.assertIn(warning, stderr)
        self.assertIn(diagnostic, stderr)
        self.assertEqual((out / "capture-window").read_text(), "0x200002")
        self.assertEqual(json.loads((out / "quit-args").read_text()), ["center-id:0x200002", "key:q:0.2"])

    def test_frame_readiness_delays_capture(self):
        self.env["FIXTURE_WAIT_FOR_FRAME"] = "1"
        proc = self.launch("frame-delay", "-s", "0", parallel=False)
        out = self.root / "frame-delay"
        self.wait_for(lambda: (out / "frame-window").exists(), "walk did not probe for a frame")
        self.assertEqual((out / "frame-window").read_text(), "0x222")
        self.assertFalse((out / "capture-window").exists())
        (out / "presented").touch()
        self.finish("frame-delay", proc)
        self.assertEqual((out / "capture-window").read_text(), "0x222")

    def test_blank_startup_times_out_before_capture_or_quit_input(self):
        self.env["FIXTURE_WAIT_FOR_FRAME"] = "1"
        proc = self.launch("blank-startup", "-F", "1", "-s", "0", parallel=False)
        out = self.root / "blank-startup"
        _, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 124, stderr)
        self.assertIn("no nonblack startup frame from 0x222 within 1s", stderr)
        self.assertIn(str(out / "game.log"), stderr)
        self.assertFalse((out / "capture-window").exists())
        self.assertFalse((out / "quit-args").exists())
        self.assertTrue(self.exclusive_available())

    def test_frame_check_can_be_disabled_for_black_startup_scenes(self):
        self.env["FIXTURE_WAIT_FOR_FRAME"] = "1"
        proc = self.launch("frame-opt-out", "-F", "0", "-s", "0", parallel=False)
        out = self.root / "frame-opt-out"
        self.wait_for(lambda: (out / "capture-window").exists(), "walk skipped the capture")
        self.finish("frame-opt-out", proc)
        self.assertFalse((out / "frame-window").exists())

    def test_window_discovery_rejects_missing_or_ambiguous_ids(self):
        for name, output, count in (
            ("noise-only", "X11 warning mentions 0x200002\n", 0),
            ("invalid-ids", "0x0\n0x100000000\n0xzz\n", 0),
            ("multiple-ids", "0x200002\n0x200003\n", 2),
            ("duplicate-ids", "0x200002\n0x200002\n", 2),
        ):
            with self.subTest(name=name):
                self.env["FIXTURE_WINDOW_STDOUT"] = output
                proc = self.launch(name, "-s", "0", parallel=False)
                _, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 1, stderr)
                self.assertIn(f"expected one window ID from discovery, found {count}", stderr)
                if count == 0:
                    self.assertIn(output, stderr)
                self.assertFalse((self.root / name / "capture-window").exists())
                self.assertFalse((self.root / name / "quit-args").exists())

    def test_window_discovery_preserves_a_failed_lookup_status(self):
        self.env.update(FIXTURE_WINDOW_STDOUT="lookup diagnostic\n0x200002\n",
                        FIXTURE_WINDOW_STDERR="picker failed\n", FIXTURE_WINDOW_STATUS="7")
        proc = self.launch("lookup-failed", "-s", "0", parallel=False)
        _, stderr = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 7, stderr)
        self.assertIn("lookup diagnostic", stderr)
        self.assertIn("picker failed", stderr)
        self.assertFalse((self.root / "lookup-failed" / "capture-window").exists())
        self.assertFalse((self.root / "lookup-failed" / "quit-args").exists())

    def test_first_walk_recovers_from_low_ram_without_holding_gpu_lock(self):
        (self.root / "ram").write_text("11.5")
        proc = self.command_walk("recover", seconds=10)
        out = self.playtest / "walk-recover"
        self.wait_for(lambda: (self.root / "ram-probes").exists(), "no RAM measurement")
        self.wait_for(self.exclusive_available, "RAM wait retained legacy lock")
        self.assertIsNone(proc.poll())
        self.assertFalse((out / "started.json").exists())
        self.assertTrue(list(self.tickets.glob("ticket-*")))
        ready = self.root / "new-ram"
        ready.write_text("12")
        ready.replace(self.root / "ram")
        self.wait_for(lambda: (out / "window").exists(), "walk did not start at 12 GiB", 6)
        (out / "finish").touch()
        _, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("11.50 GiB available", err)
        self.assertIn("12 GiB required", err)

    def test_serial_low_ram_reports_measurement_and_expires_at_original_deadline(self):
        (self.root / "ram").write_text("9")
        proc = self.launch("low-ram", parallel=False, seconds=2)
        _, err = proc.communicate(timeout=6)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(err.count("9.00 GiB available"), 1, err)
        self.assertIn("timed out waiting for the GPU slot", err)
        self.assertNotIn("another game", err)
        self.assertFalse(self.started("low-ram"))
        self.assertTrue(self.exclusive_available())
        self.assertFalse(list(self.tickets.glob("ticket-*")))

    def test_first_walk_distinguishes_unmanaged_game_and_process_probe_failure(self):
        for status, reason in (("0", "unmanaged roadside-picnic"), ("2", "pgrep exited 2")):
            with self.subTest(status=status):
                self.env["FIXTURE_PGREP_STATUS"] = status
                proc = self.launch("busy-" + status, seconds=20)
                _, err = proc.communicate(timeout=5)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(reason, err)
                self.assertNotIn("GiB", err)
                self.assertFalse(self.started("busy-" + status))
                self.assertTrue(self.exclusive_available())

    def test_first_shared_walk_waits_for_foreign_vram_and_times_out(self):
        # 14 GiB free, with 5 GiB needed for the walk and its VRAM margin.
        self.reserve("renderer", vram_gb=9.25)
        proc = self.launch("first", seconds=2)
        _, err = proc.communicate(timeout=6)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("insufficient VRAM with 9.25 GiB reserved", err)
        self.assertIn("timed out waiting for the GPU slot", err)
        self.assertFalse(self.started("first"))
        self.assertTrue(self.exclusive_available())
        self.assertEqual(list(self.tickets.glob("ticket-*")), [])

    def test_serial_walk_waits_for_gpu_telemetry_then_ram_without_locking_out_legacy(self):
        self.telemetry("N/A, N/A, N/A\n")
        (self.root / "ram").write_text("14")
        token = self.reserve("renderer", gpu_percent=10)
        ram = self.reserve("builder", ram_gb=2.25)
        proc = self.launch("serial", parallel=False)
        samples = self.root / "samples"
        self.wait_for(lambda: samples.exists() and samples.read_text().count("N/A, N/A, N/A") >= 2,
                      "serial walk did not retry missing GPU telemetry")
        self.wait_for(self.exclusive_available, "waiting serial walk retained the legacy lock")
        self.assertFalse(self.started("serial"))

        self.release(token)
        self.wait_for(lambda: (self.root / "ram-probes").exists(), "RAM was not reprobed after GPU release")
        self.assertFalse(self.started("serial"))
        self.wait_for(self.exclusive_available, "RAM wait retained the legacy lock")
        self.release(ram)
        self.info("serial")
        self.finish("serial", proc)

    def test_parallel_walk_respects_foreign_compute_and_keeps_fifo(self):
        self.env["DF_RESOURCE_GROUP"] = "walker"
        self.reserve("walker", gpu_percent=74)
        first = self.launch("first")
        self.info("first")
        slot = Path(f"{self.lock}.slot-0")
        self.wait_for(lambda: slot.stat().st_size, "first walk never registered readiness")
        slot.write_text("0")
        token = self.reserve("renderer", gpu_percent=15)
        self.telemetry("N/A, N/A, N/A\n")
        second = self.launch("second", ready=False)
        samples = self.root / "samples"
        self.wait_for(lambda: samples.read_text().count("N/A, N/A, N/A") >= 2,
                      "parallel telemetry was not reprobed")
        self.assertFalse(self.started("second"))
        self.telemetry("75, 14336, 16384\n")
        self.wait_for(lambda: samples.read_text().count("75,") >= 2, "parallel compute was not reprobed")
        self.assertFalse(self.started("second"))
        late = self.launch("late")
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 2, "late walk did not queue")
        self.assertFalse(self.started("late"))
        self.release(token)
        self.info("second")
        self.assertFalse(self.started("late"), "late walk passed a cold slot")
        (self.root / "second.ready").touch()
        self.finish("second", second)
        self.info("late")
        self.finish("late", late)
        self.finish("first", first)

    def test_three_slots_fifo_serial_and_private_resources(self):
        template = self.root / "requested settings.txt"
        template.write_text("display.size = 1280x720\n")
        with self.lock.open("a") as old_walk:
            fcntl.flock(old_walk, fcntl.LOCK_EX)
            first = self.launch("first", "--", "--settings", template, ready=False)
            self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 1, "no queue ticket")
            self.assertFalse(self.started("first"))
        first_info = self.info("first")

        second = self.launch("second", "-S", "1280x720", "--", "--settings", template)
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 1, "second did not queue")
        self.assertFalse(self.started("second"))
        (self.root / "first.ready").touch()
        slot = Path(f"{self.lock}.slot-0")
        self.wait_for(lambda: slot.stat().st_size, "readiness never registered")
        self.assertFalse(self.started("second"), "started inside the warmup interval")
        second_info = self.info("second")
        self.assertGreaterEqual(second_info["boot_time"] - float(slot.read_text()), 5)

        third = self.launch("third")
        third_info = self.info("third")
        self.assertFalse(self.exclusive_available())
        fourth = self.launch("fourth", seconds=2)
        _, err = fourth.communicate(timeout=5)
        self.assertIn("timed out waiting for the GPU slot", err)
        self.assertFalse(self.started("fourth"))

        serial = self.launch("serial", parallel=False)
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 1, "serial did not queue")
        late = self.launch("late")
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 2, "late walk did not queue")
        for name, proc in (("first", first), ("second", second), ("third", third)):
            self.assertFalse(self.started("late"))
            self.assertFalse(self.started("serial"))
            self.finish(name, proc)
        serial_info = self.info("serial")
        self.assertEqual(serial_info["display"], ":8")
        self.assertFalse(self.started("late"))
        self.finish("serial", serial)
        self.info("late")
        self.finish("late", late)

        infos = [first_info, second_info, third_info]
        self.assertEqual(len({info["display"] for info in infos}), 3)
        for index, (name, info) in enumerate(zip(("first", "second", "third"), infos)):
            out = self.root / name
            pid, args, inherited = json.loads((out / "xvfb.json").read_text())
            self.assertFalse(Path(f"/proc/{pid}").exists())
            self.assertEqual(args[:3], ["-displayfd", "3", "-screen"])
            self.assertEqual(args[-2:], ["-nolisten", "tcp"])
            self.assertEqual(info["display"], f":{pid}")
            self.assertEqual(inherited, [])
            self.assertEqual(info["locks"], [str(self.lock), f"{self.lock}.slot-{index}"])
            self.assertEqual(info["settings"], str(out / "settings.txt"))
            self.assertEqual(info["config"], str(out / "config"))
            self.assertEqual(info["data"], str(out / "data"))
            self.assertEqual((out / "settings.txt").read_text(), name + "\n")
        self.assertEqual(first_info["settings_input"], "display.size = 1280x720\n")
        self.assertEqual(second_info["settings_input"], first_info["settings_input"])
        self.assertEqual(template.read_text(), first_info["settings_input"])
        self.assertTrue(self.exclusive_available())

    def test_headroom_is_required_after_warmup_and_bad_telemetry_drains(self):
        self.telemetry("90, 14336, 16384\n")
        first = self.launch("first")
        self.info("first")
        second = self.launch("second")
        samples = self.root / "samples"
        self.wait_for(lambda: samples.read_text().count("90,") >= 2, "no post-warmup sample")
        self.assertFalse(self.started("second"))
        self.telemetry("25, 5119, 6144\n")
        self.wait_for(lambda: "5119" in samples.read_text(), "VRAM was not checked")
        self.assertFalse(self.started("second"))
        (self.root / "ram").write_text("15")
        self.telemetry("25, 14336, 16384\n")
        self.wait_for(lambda: samples.read_text().count("14336") >= 4, "no sample under low RAM")
        self.assertFalse(self.started("second"))
        self.telemetry("N/A, N/A, N/A\n")
        self.wait_for(lambda: "N/A" in samples.read_text(), "telemetry loss went unobserved")
        self.assertFalse(self.started("second"))
        self.finish("first", first)
        info = self.info("second")
        self.assertEqual(info["locks"], [str(self.lock)])
        self.assertFalse(self.exclusive_available())
        self.finish("second", second)

    def test_waiting_legacy_writer_drains_shared_slots(self):
        first = self.launch("first")
        self.info("first")
        slot = Path(f"{self.lock}.slot-0")
        self.wait_for(lambda: slot.stat().st_size, "first walk never registered readiness")
        slot.write_text("0")  # Make another shared slot immediately eligible.
        started = self.root / "legacy-started"
        finish = self.root / "legacy-finish"
        script = ("from pathlib import Path; import sys, time\n"
                  "Path(sys.argv[1]).touch()\n"
                  "while not Path(sys.argv[2]).exists(): time.sleep(.025)\n")
        legacy = subprocess.Popen(["flock", "-w", "25", self.lock, sys.executable, "-c", script,
                                   started, finish], start_new_session=True)
        try:
            lock = self.lock.stat()
            identity = f"{os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino}"
            self.wait_for(lambda: gpu_admission.legacy_writer_waiting(identity), "legacy writer never blocked")
            later = self.launch("later")
            self.wait_for(lambda: list(self.tickets.glob("ticket-*")), "later walk did not queue")
            with self.assertRaises(subprocess.TimeoutExpired):
                later.wait(timeout=1.5)
            self.assertFalse(self.started("later"), "admitted a shared walk ahead of the blocked writer")
            self.finish("first", first)
            self.wait_for(started.exists, "legacy writer did not acquire the drained lock")
            self.assertFalse(self.started("later"))
            finish.touch()
            self.assertEqual(legacy.wait(timeout=5), 0)
            self.info("later")
            self.finish("later", later)
        finally:
            if legacy.poll() is None:
                os.killpg(legacy.pid, signal.SIGKILL)
                legacy.wait()

    def test_cancelled_wait_and_walk_during_a_step_release_their_locks(self):
        running = self.launch("running", "-s", "60")
        info = self.info("running")
        waiter = self.launch("waiter", parallel=False)
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 1, "waiter did not queue")
        waiter.terminate()
        waiter.communicate(timeout=5)
        self.assertEqual(waiter.returncode, 143)
        slot = Path(f"{self.lock}.slot-0")
        self.wait_for(lambda: slot.stat().st_size, "readiness never registered")
        running.terminate()
        running.communicate(timeout=5)
        self.assertEqual(running.returncode, 143)
        self.assertFalse(Path(f"/proc/{info['pid']}").exists())
        self.assertTrue(self.exclusive_available())
        after = self.launch("after")
        self.info("after")
        self.finish("after", after)

    def test_game_holds_gpu_locks_if_walker_is_killed(self):
        running = self.launch("running", ready=False)
        self.info("running")
        waiter = self.launch("waiter", parallel=False)
        self.wait_for(lambda: len(list(self.tickets.glob("ticket-*"))) == 1, "waiter did not queue")
        waiter.kill()
        waiter.communicate(timeout=5)
        self.wait_for(lambda: not list(self.tickets.glob("ticket-*")), "orphaned waiter kept its place")
        running.kill()
        running.communicate(timeout=5)
        self.assertFalse(self.exclusive_available())
        with Path(f"{self.lock}.slot-0").open("a") as slot:
            self.assertFalse(gpu_admission.try_lock(slot))
        (self.root / "running" / "quit").touch()
        self.wait_for(self.exclusive_available, "locks outlived their game")

    def test_audio_wrapper_passes_gpu_locks_only_to_the_game(self):
        running = self.launch("audio", "-A", ready=False)
        info = self.info("audio")
        self.assertEqual(info["locks"], [str(self.lock), f"{self.lock}.slot-0"])
        running.terminate()
        running.communicate(timeout=6)
        self.assertEqual(running.returncode, 143)
        self.assertFalse(Path(f"/proc/{info['pid']}").exists())
        self.assertTrue(self.exclusive_available())

    def test_rejects_unsafe_options_and_existing_output(self):
        for i, args in enumerate((("-d", ":10"), ("--", "--trace-frames", "relative.csv"),
                                  ("--", "--dump-colliders=shared.csv"), ("--", "--vram", "20"),
                                  ("--", "--gpu-quality=4"), ("--", "--target-fps", "30"),
                                  ("--", "--settings"))):
            with self.subTest(args=args):
                name = f"unsafe-{i}"
                proc = self.launch(name, *args)
                _, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 2, err)
                self.assertFalse((self.root / name).exists())
        (self.root / "existing").mkdir()
        evidence = self.root / "existing" / "frames.csv"
        evidence.write_text("keep me")
        proc = self.launch("existing")
        _, err = proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0, err)
        self.assertEqual(evidence.read_text(), "keep me")

    def test_grouped_commands_can_overlap_two_walks_on_a_6_gib_gpu(self):
        self.telemetry("25, 5018, 6144\n")
        first = self.command_walk("first")
        first_out = self.playtest / "walk-first"
        self.wait_for(lambda: (first_out / "window").exists(), "first walk never became ready")
        second = self.command_walk("second")
        second_out = self.playtest / "walk-second"
        self.wait_for(lambda: (second_out / "window").exists(), "second walk did not overlap the first")
        first_info = json.loads((first_out / "started.json").read_text())
        second_info = json.loads((second_out / "started.json").read_text())
        self.assertIsNone(first.poll())
        self.assertNotEqual(first_info["display"], second_info["display"])
        self.assertEqual(second_info["locks"], [str(self.lock), f"{self.lock}.slot-1"])
        self.telemetry("25, 2400, 6144\n")
        third = self.command_walk("third", seconds=8)
        samples = self.root / "samples"
        _, err = third.communicate(timeout=10)
        self.assertIn("2400", samples.read_text())
        self.assertIn("timed out waiting for the GPU slot", err)
        self.assertFalse((self.playtest / "walk-third" / "started.json").exists())
        for out, proc in ((first_out, first), (second_out, second)):
            (out / "finish").touch()
            _, err = proc.communicate(timeout=8)
            self.assertEqual(proc.returncode, 0, err)

    def test_grouped_command_with_lower_cap_waits_for_eighth_slot(self):
        self.env["PWQ_WALK_SLOTS"] = "1"
        out = self.playtest / "walk-low-cap"
        with self.lock.open("a") as legacy, Path(f"{self.lock}.slot-7").open("w") as high_slot:
            # Model a ready walk from a higher-cap lane after the lower slots drain.
            fcntl.flock(legacy, fcntl.LOCK_SH)
            fcntl.flock(high_slot, fcntl.LOCK_EX)
            high_slot.write("0\n")
            high_slot.flush()
            proc = self.command_walk("low-cap")
            self.wait_for(lambda: list(self.tickets.glob("ticket-*")), "walk did not queue")
            with self.assertRaises(subprocess.TimeoutExpired):
                proc.wait(timeout=1.5)
            self.assertFalse((out / "started.json").exists())
            self.assertFalse((self.root / "samples").exists())
        self.wait_for(lambda: (out / "window").exists(), "walk did not start after the eighth slot drained")
        (out / "finish").touch()
        _, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)

    def test_grouped_command_refuses_nine_slots_before_admission(self):
        self.env["PWQ_WALK_SLOTS"] = "9"
        proc = self.command_walk("invalid-cap")
        _, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 2, err)
        self.assertIn("PWQ_WALK_SLOTS must be an integer from 1 to 8", err)
        self.assertFalse(self.lock.exists())

    def test_grouped_command_tag_is_locked_while_waiting_and_running(self):
        out = self.playtest / "walk-shared"
        out.mkdir()
        log = out / "game.log"
        log.write_text("previous evidence\n")
        with self.lock.open("a") as legacy:
            fcntl.flock(legacy, fcntl.LOCK_EX)
            running = self.command_walk("shared")
            self.wait_for(lambda: list(self.tickets.glob("ticket-*")), "walk did not queue")
            duplicate = self.command_walk("shared")
            _, err = duplicate.communicate(timeout=5)
            self.assertIn("walk tag is already in use", err)
            self.assertEqual(log.read_text(), "previous evidence\n")
        self.wait_for(lambda: (out / "window").exists(), "walk did not start")
        duplicate = self.command_walk("shared")
        _, err = duplicate.communicate(timeout=5)
        self.assertIn("walk tag is already in use", err)
        self.assertIn("Entered the Zone", log.read_text())
        (out / "finish").touch()
        _, err = running.communicate(timeout=8)
        self.assertEqual(running.returncode, 0, err)
        fd = os.open(out, os.O_RDONLY)
        try:
            self.assertTrue(gpu_admission.try_lock(fd), "tag lock outlived the walk")
        finally:
            os.close(fd)

    def test_grouped_gpu_logger_exits_with_killed_walker(self):
        out = self.playtest / "walk-logger"
        proc = self.command_walk("logger", "-g", ready=False)
        marker = out / "logger.json"
        self.wait_for(marker.exists, "logger did not start")
        self.wait_for(lambda: (out / "started.json").exists(), "game did not start")
        logger = json.loads(marker.read_text())
        self.assertNotIn(str(out), logger["held"])
        proc.kill()
        proc.communicate(timeout=5)

        def logger_stopped():
            try:
                stat = Path(f"/proc/{logger['pid']}/stat").read_text()
            except FileNotFoundError:
                return True
            return stat.rsplit(")", 1)[1].split()[0] in ("Z", "X")

        self.wait_for(logger_stopped, "logger survived the walker", seconds=3)
        tag = os.open(out, os.O_RDONLY)
        try:
            self.assertFalse(gpu_admission.try_lock(tag), "game lost the tag early")
            (out / "quit").touch()
            self.wait_for(lambda: gpu_admission.try_lock(tag), "tag outlived its game")
        finally:
            os.close(tag)

    def test_grouped_command_accepts_private_game_paths(self):
        out = self.playtest / "walk-paths"
        out.mkdir()
        settings = out / "settings.txt"
        settings.write_text("private settings\n")
        trace = out / "custom.csv"
        (out / "finish").touch()
        proc = self.command_walk("paths", "--", "--settings", settings.relative_to(self.tree),
                                 "--trace-frames", trace)
        _, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(settings.read_text(), "walk-paths\n")
        self.assertEqual(trace.read_text(), "fresh frames\n")

    def test_grouped_command_rejects_shared_paths_and_gpu_overrides(self):
        out = self.playtest / "walk-paths"
        out.mkdir()
        other = self.playtest / "walk-other"
        other.mkdir()
        shared = other / "shared.txt"
        shared.write_text("keep me\n")
        (out / "symlink.txt").symlink_to(shared)
        (out / "hardlink.txt").hardlink_to(shared)
        (out / "sidecar.tmp").symlink_to(shared)
        for args in (
            ("--", "--settings", shared),
            ("--", "--settings", out / "sidecar.txt"),
            ("--", "--settings", out / "hardlink.txt"),
            ("--", "--settings"),
            ("--", "--settings", out / "one.txt", "--settings", out / "two.txt"),
            ("--", "--trace-frames", out / "symlink.txt"),
            ("--", "--trace-frames", out / "../walk-other/shared.txt"),
            ("-f", "--", "--trace-frames", out / "frames.csv"),
            ("--", f"--trace-frames={shared}"),
            ("--", "--record", shared),
            ("--", "--dump-colliders", shared),
            ("--", "--vram", "20"),
            ("--", "--gpu-tier=ultra"),
            ("--", "--gpu-quality", "4"),
            ("--", "--allow-slow-gpu"),
        ):
            with self.subTest(args=args):
                proc = self.command_walk("paths", *args)
                _, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 2, err)
                self.assertFalse((out / "started.json").exists())
        (out / "paths-0.png").symlink_to(shared)
        proc = self.command_walk("paths", "-s", "0")
        _, err = proc.communicate(timeout=5)
        self.assertIn("screenshot to name a private file", err)
        (out / "data/demogame").mkdir(parents=True)
        (out / "data/demogame/settings.txt").symlink_to(shared)
        proc = self.command_walk("paths")
        _, err = proc.communicate(timeout=5)
        self.assertIn("XDG files must be private", err)
        self.assertEqual(shared.read_text(), "keep me\n")

    def test_grouped_command_refuses_other_checkouts_fixed_display_and_linked_output(self):
        other = self.root / "unrelated"
        other.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.playtest / "walk-linked").symlink_to(outside, target_is_directory=True)
        for proc, message in (
            (self.command_walk("wrong-tree", checkout=other), "require the PWQ checkout"),
            (self.command_walk("fixed", "-d", ":8"), "disallow -d"),
            (self.command_walk("linked"), "output must not use a symlink"),
        ):
            _, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 2, err)
            self.assertIn(message, err)
        self.assertFalse((other / "target").exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_commands_driver_keeps_prepared_files_and_uses_private_xvfb(self):
        runs = []
        for tag, screen in (("default", []), ("resized", ["-S", "1280x720"])):
            out = self.playtest / f"walk-{tag}"
            settings = out / "data/demogame/settings.txt"
            settings.parent.mkdir(parents=True)
            settings.write_text("display.size = 1280x720\n")
            scenario = out / "fixture.ron"
            scenario.write_text("scenario fixture\n")
            (out / "input.png").write_bytes(b"prepared input")
            (out / "frames.csv").write_text("stale frames\n")
            (out / "finish").touch()
            (self.root / f"{out.name}.ready").touch()
            # Match DemoGame's verify shell command, including a relative binary.
            env_arg = "-u ROADSIDE_WALK_OUT" if not screen else "ROADSIDE_WALK_OUT="
            walker = shlex.join([str(self.walker), "-t", tag, "-T", "10", "-f", *screen])
            scenario_arg = shlex.quote(str(scenario))
            runs.append(f'env {env_arg} FIXTURE_OUT={shlex.quote(str(out))} {walker}'
                        f' -c "$PWQ_TREE" -b target/playtest/demogame -- --scenario {scenario_arg}')

        data = {"kind": "verify", "env": {}, "args": [], "phases": {"verify": {
            "run": runs, "keep": ["target/playtest/walk-*/game.log", "target/playtest/walk-*/frames.csv"],
        }}}
        driver = """
import json, sys
from pathlib import Path
from drivers import commands

tree, job = map(Path, sys.argv[1:3])
data = json.loads(sys.argv[3])
commands.perform(data, tree, job, job / "job.json", commands.prepare(data, tree, job))
"""
        result = subprocess.run([sys.executable, "-B", "-c", driver, self.tree, self.job, json.dumps(data)],
                                env=dict(self.env, PYTHONPATH=str(QUEUE), PWQ_GPU_TARGET="90",
                                         ROADSIDE_QUEUE_MIN_DISK_GB="0"),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for tag, screen in (("default", "1920x1080x24"), ("resized", "1280x720x24")):
            out = self.playtest / f"walk-{tag}"
            info = json.loads((out / "started.json").read_text())
            pid, args, inherited = json.loads((out / "xvfb.json").read_text())
            self.assertEqual(args, ["-displayfd", "3", "-screen", "0", screen, "-nolisten", "tcp"])
            self.assertEqual(inherited, [])
            self.assertEqual(info["display"], f":{pid}")
            self.assertEqual(info["cwd"], str(self.tree))
            self.assertEqual(info["config"], str(out / "config"))
            self.assertEqual(info["data"], str(out / "data"))
            self.assertIsNone(info["settings"])
            self.assertNotIn("--continue", info["args"])
            self.assertEqual(info["scenario"], "scenario fixture\n")
            self.assertFalse((out / "settings.txt").exists())
            self.assertFalse((out / "data/roadside-picnic").exists())
            self.assertEqual((out / "data/demogame/settings.txt").read_text(), "display.size = 1280x720\n")
            self.assertEqual((out / "input.png").read_bytes(), b"prepared input")
            kept = self.pwq_out / out.relative_to(self.tree)
            self.assertIn("Entered the Zone", (kept / "game.log").read_text())
            self.assertEqual((kept / "frames.csv").read_text(), "fresh frames\n")


class TelemetryTest(unittest.TestCase):
    def test_full_slot_wakes_on_release_between_recheck_and_wait(self):
        with tempfile.NamedTemporaryFile() as slot, open(slot.name, "a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)

            def release():
                owner.close()
                return 10

            start = time.monotonic()
            gpu_admission.wait_for_slot([slot.fileno()], 1, release)
            self.assertTrue(owner.closed)
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(gpu_admission.slot_status([slot.fileno()]), ([0], []))

    def test_fifo_wakes_when_earlier_ticket_is_removed(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            ticket = directory / "ticket-00000000000000000000-first"
            with ticket.open("x") as owner:
                fcntl.flock(owner, fcntl.LOCK_EX)

                def release():
                    ticket.unlink()
                    owner.close()
                    return 10

                start = time.monotonic()
                with gpu_admission.admission_turn(directory, release):
                    self.assertTrue(owner.closed)
                    self.assertLess(time.monotonic() - start, 1)

    def test_new_reservation_during_probe_retries_with_lock_released(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_STATE_HOME=root), \
                tempfile.TemporaryFile() as lock:
            def publish(*args, **kwargs):
                with patch.object(budgets, "_ram_capacity", return_value=64):
                    budgets.reserve("remote", root, {"ram_gb": 1})
            with patch.object(gpu_admission, "check_single_walk", side_effect=publish), \
                    patch.object(gpu_admission, "ram_blocker", return_value=None), \
                    patch.object(gpu_admission, "pause", side_effect=TimeoutError):
                with self.assertRaises(TimeoutError):
                    gpu_admission.admit(lambda: 1, lock.fileno(), [], 1536, None)
            with open(f"/proc/self/fd/{lock.fileno()}", "rb") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_contended_ledger_obeys_timeout(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, XDG_STATE_HOME=root), \
                tempfile.TemporaryFile() as lock, budgets._locked(write=True), \
                patch.object(gpu_admission, "pause", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                gpu_admission.admit(lambda: 1, lock.fileno(), [], 1536, None)

    def test_parallel_reservations_preserve_measured_vram_and_ram_floor(self):
        floor = gpu_admission.MIN_COMMAND_WALK_VRAM_MIB
        sample = (25, 3584, 6144)  # 2560 MiB measured plus 1024 MiB margin.
        blocker = gpu_admission.gpu_reservation_blocker
        self.assertIn("insufficient VRAM", blocker({"vram_gb": 0.125}, sample, 1, floor))
        self.assertIsNone(blocker({"cpu": 2, "disk_gb": 10}, None, 0, floor))
        result = subprocess.CompletedProcess([], 0, str(16 * 1024 * 1024))
        with patch.object(gpu_admission, "probe", return_value=result):
            self.assertIn("16.5 GiB required including 0.5 GiB reserved",
                          gpu_admission.ram_blocker(1, 0.5, None))
            self.assertIsNone(gpu_admission.ram_blocker(1, 0, None))

    def test_bad_ram_probe_fails_closed(self):
        for status, value in ((1, "99999999"), (0, ""), (0, "unknown"), (0, "-1")):
            result = subprocess.CompletedProcess([], status, value)
            with self.subTest(value=value), patch.object(gpu_admission, "probe", return_value=result):
                with self.assertRaisesRegex(ValueError, "cannot measure MemAvailable"):
                    gpu_admission.ram_blocker(0, 0, None)

    def test_command_headroom_uses_measured_vram_above_the_floor(self):
        command = gpu_admission.MIN_COMMAND_WALK_VRAM_MIB
        roadside = gpu_admission.MIN_WALK_VRAM_MIB
        self.assertTrue(gpu_admission.has_gpu_headroom((25, 5018, 6144), 1, command))
        self.assertFalse(gpu_admission.has_gpu_headroom((25, 5018, 6144), 1, roadside))
        self.assertTrue(gpu_admission.has_gpu_headroom((89, 3584, 6144), 1, command))
        self.assertFalse(gpu_admission.has_gpu_headroom((90, 5018, 6144), 1, command))
        self.assertFalse(gpu_admission.has_gpu_headroom((25, 3583, 6144), 1, command))
        self.assertFalse(gpu_admission.has_gpu_headroom((25, 2400, 6144), 2, command))
        self.assertTrue(gpu_admission.has_gpu_headroom((25, 2560, 4096), 2, command))
        self.assertFalse(gpu_admission.has_gpu_headroom((25, 2559, 4096), 2, command))

    def test_only_one_complete_numeric_device_is_accepted(self):
        for data in ("", "15, 4000, 8000\n25, 6000, 10000\n", "N/A, 4000, 8000\n",
                     "101, 4000, 8000\n", "15, 8001, 8000\n", "15, 0, 0\n"):
            with self.subTest(data=data), patch.object(gpu_admission, "probe", return_value=
                                                      subprocess.CompletedProcess([], 0, data)):
                self.assertIsNone(gpu_admission.telemetry(lambda: 1))
        for err in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 2)):
            with self.subTest(err=err), patch.object(gpu_admission, "probe", side_effect=err):
                self.assertIsNone(gpu_admission.telemetry(lambda: 1))


if __name__ == "__main__":
    unittest.main()
