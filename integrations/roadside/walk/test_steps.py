import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import steps as walker_steps


STEPS = Path(__file__).with_name("steps.py")


class CheckpointTest(unittest.TestCase):
    def test_bad_checkpoint_is_rejected_before_inputs_or_output(self):
        for steps in ("key:w:1 shot:../bad", "shot:0", "shot:", "shot:one shot:one"):
            result = subprocess.run([sys.executable, STEPS, "names", steps],
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("checkpoint", result.stderr)

    def test_a_capture_that_never_returns_fails_the_walk(self):
        # `import` on a window that is gone waits for a click for ever.
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "capture.sh"
            helper.write_text("#!/bin/sh\nsleep 60\n")
            helper.chmod(0o755)
            (Path(tmp) / "xinput.py").write_text("")
            r = subprocess.run([sys.executable, STEPS, "run", "shot:gone", tmp, "pilot", "0x1"],
                               env=dict(os.environ, X11_APP_SCREENSHOT=tmp, WALK_CAPTURE_TIMEOUT="1"),
                               timeout=15, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("pilot-gone.png did not finish in 1 s", r.stderr)
            self.assertIn("game window", r.stderr)

    def test_partial_capture_does_not_replace_last_successful_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / "capture.sh"
            helper.write_text('#!/bin/sh\nprintf fake-png > "$3"\ncase "$3" in *bad.png) exit 1 ;; esac\n')
            helper.chmod(0o755)
            (root / "xinput.py").touch()
            record = root / "capture-record"
            env = dict(os.environ, X11_APP_SCREENSHOT=tmp, PWQ_WALK_CAPTURE_RECORD=str(record))
            result = subprocess.run([sys.executable, STEPS.resolve(), "run", "shot:done shot:bad",
                                     tmp, "pilot", "0x1"], cwd=root, env=env,
                                    timeout=5, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((root / "pilot-bad.png").exists())
            self.assertEqual(record.read_text(), "pilot-done.png")

    def test_cancelling_a_step_stops_the_capture_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper = root / "capture.sh"
            helper.write_text("#!/bin/sh\ntrap '' TERM\nsleep 60 &\n"
                              "printf '%s %s\\n' \"$PPID\" \"$!\" > capture.pids\nwait\n")
            helper.chmod(0o755)
            proc = subprocess.Popen([sys.executable, STEPS.resolve(), "capture", root / "shot.png", "0x1"],
                                    cwd=root, env=dict(os.environ, X11_APP_SCREENSHOT=tmp),
                                    start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            group = None
            try:
                marker = root / "capture.pids"
                deadline = time.monotonic() + 5
                while not (marker.exists() and marker.stat().st_size):
                    self.assertLess(time.monotonic(), deadline, "capture never started")
                    time.sleep(.025)
                group, worker = map(int, marker.read_text().split())
                self.assertEqual(os.getpgid(worker), group)
                proc.terminate()
                _, err = proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, 143, err)
                self.assertFalse(Path(f"/proc/{group}").exists(), "timeout was not reaped")
                group = None
            finally:
                if group is not None:
                    try:
                        os.killpg(group, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=3)

    def test_input_and_capture_order_in_one_x_window(self):
        # Run this test under xvfb-run; never focus an interactive user's display.
        if not os.getenv("RPQ_FIXTURE_DISPLAY"):
            self.skipTest("requires isolated xvfb-run display")
        xpython = os.getenv("XLIB_PYTHON", str(Path.home() / ".cache/agentic-xlib-venv/bin/python"))
        with tempfile.TemporaryDirectory() as tmp:
            window = subprocess.Popen(
                ["/usr/bin/python3", "-u", "-c",
                 "import tkinter as t; r=t.Tk(); r.title('roadside-steps-fixture');"
                 "r.geometry('160x120+10+10'); r.configure(bg='#ff0000');"
                 "r.bind('<space>',lambda e:r.configure(bg='#0000ff'));"
                 "r.after(100,lambda:print('ready')); r.mainloop()"],
                stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(window.stdout.readline().strip(), "ready")
                r = subprocess.run([xpython, STEPS, "run",
                                    "shot:idle key:space:0.1 sleep:0.1 shot:changed",
                                    tmp, "pilot"], timeout=15, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                for name, rgb in (("idle", b"\xff\x00\x00"), ("changed", b"\x00\x00\xff")):
                    pixel = subprocess.check_output(["convert", str(Path(tmp)/f"pilot-{name}.png"),
                                                     "-crop", "1x1+80+60", "-depth", "8", "rgb:-"])
                    self.assertEqual(pixel, rgb)
            finally:
                window.terminate()
                window.wait(timeout=5)
                window.stdout.close()


class WaitlogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / "game.log"
        self.trace = self.root / "trace"
        self.log.write_text("Game ready\n")
        (self.root / "xinput.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "with Path('trace').open('a') as trace:\n"
            "    print(*sys.argv[1:], file=trace)\n"
            "if 'key:space:0.1' in sys.argv:\n"
            "    with Path('game.log').open('a') as log:\n"
            "        print('Sim 1199: SectionDetached', 'Sim 1377: SectionGone', sep='\\n', file=log)\n"
        )
        capture = self.root / "capture.sh"
        capture.write_text('#!/bin/sh\nprintf "%s\\n" "${3##*/}" >>trace\nprintf image >"$3"\n')
        capture.chmod(0o755)

    def dispatch(self, steps):
        return subprocess.run([sys.executable, STEPS.resolve(), "run", steps, self.root, "pilot", "0x1"],
                              cwd=self.root, env=dict(os.environ, X11_APP_SCREENSHOT=str(self.root)),
                              text=True, capture_output=True, timeout=5)

    def test_waitlog_dispatches_inputs_and_shots_in_order(self):
        result = self.dispatch(r"key:space:0.1 waitlog:Sim\s+1199:\s+SectionDetached:1 shot:falling "
                               r"down:w waitlog:Sim\s+1377\x3a\s+SectionGone shot:gone up:w")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace.read_text().splitlines(),
                         ["center-id:0x1 key:space:0.1", "pilot-falling.png", "down:w", "pilot-gone.png", "up:w"])

    def test_waitlog_polls_until_the_line_is_complete(self):
        self.log.write_bytes(b"Sim 1199: SectionDetached")

        def finish_line(seconds):
            self.assertGreater(seconds, 0)
            with self.log.open("ab") as log:
                log.write(b"\n")

        with patch.object(walker_steps.time, "sleep", side_effect=finish_line) as sleep:
            offset = walker_steps.wait_for_log(self.log, 0, re.compile("SectionDetached"), 1)
        sleep.assert_called_once()
        self.assertEqual(offset, self.log.stat().st_size)

    def test_waitlog_timeout_does_not_reuse_a_match_or_take_the_next_shot(self):
        self.log.write_text("Sim 1199: SectionDetached\n")
        result = self.dispatch("waitlog:SectionDetached waitlog:SectionDetached:0.05 shot:missed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("waitlog timed out after 0.05 s waiting for 'SectionDetached'", result.stderr)
        self.assertIn(str(self.log), result.stderr)
        self.assertFalse((self.root / "pilot-missed.png").exists())

    def test_waitlog_reports_a_missing_log(self):
        self.log.unlink()
        result = self.dispatch("waitlog:SectionDetached")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"waitlog could not read {self.log}", result.stderr)
        self.assertIn("SectionDetached", result.stderr)

    def test_waitlog_validation_in_the_names_preflight(self):
        cases = [("", "empty waitlog regex"), ("[", "invalid waitlog regex")]
        cases.extend((f"ready:{bad}", "invalid waitlog timeout")
                     for bad in ("", "0", "-1", "NaN", "inf", "soon"))
        for token, message in cases:
            with self.subTest(token=token):
                result = subprocess.run([sys.executable, STEPS, "names", f"waitlog:{token} shot:ready"],
                                        text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_walk_help_describes_waitlog_without_x11_helpers(self):
        result = subprocess.run([STEPS.with_name("walk.sh"), "--help"],
                                env=dict(os.environ, X11_APP_SCREENSHOT=str(self.root / "missing")),
                                text=True, capture_output=True, timeout=5, check=True)
        self.assertIn("waitlog:REGEX[:TIMEOUT]", result.stdout)


if __name__ == "__main__":
    unittest.main()
