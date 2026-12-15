"""Real X11 fixtures for game-window ownership, input and capture."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import x11_tools  # noqa: E402

X11 = x11_tools.folder()
XPYTHON = os.getenv("XLIB_PYTHON", str(Path.home() / ".cache/agentic-xlib-venv/bin/python"))

# The same properties Winit writes. A game launched beneath a wrapper inherits
# its session. Make the unrelated window's name match the old selector.
FIXTURE = """
from Xlib import X, Xatom, display
import os, sys
d = display.Display()
root = d.screen().root
w = root.create_window(int(sys.argv[2]), 20, 160, 120, 0, d.screen().root_depth,
                       X.InputOutput, X.CopyFromParent,
                       background_pixel=int(sys.argv[3], 16), event_mask=X.KeyPressMask)
w.set_wm_name(sys.argv[1])
w.change_property(d.intern_atom('_NET_WM_PID'), Xatom.CARDINAL, 32, [os.getpid()])
w.map()
if sys.argv[1] == 'ambiguous':
    other = root.create_window(200, 20, 160, 120, 0, d.screen().root_depth,
                               X.InputOutput, X.CopyFromParent)
    other.change_property(d.intern_atom('_NET_WM_PID'), Xatom.CARDINAL, 32, [os.getpid()])
    other.map()
d.sync()
print(w.id, flush=True)
while True:
    event = d.next_event()
    if event.type == X.KeyPress:
        w.change_attributes(background_pixel=0x0000ff)
        w.clear_area()
        d.sync()
"""

# Emit the log marker before X11 maps or paints the game window. The curtain
# lasts less than the walker's old log polling interval.
PLAYTEST = """
from Xlib import X, Xatom, display
import os
import sys
import time

d = display.Display()
screen = d.screen()
time.sleep(0.1)
if '--curtain' in sys.argv:
    print('Loading the Zone', flush=True)
else:
    print('Entered the Zone', flush=True)
time.sleep(0.3)
window = screen.root.create_window(20, 20, 160, 120, 0, screen.root_depth,
                                   X.InputOutput, X.CopyFromParent,
                                   background_pixel=0, event_mask=X.KeyPressMask)
window.change_property(d.intern_atom('_NET_WM_PID'), Xatom.CARDINAL, 32, [os.getpid()])
window.map()
d.sync()
time.sleep(0.2 if '--curtain' in sys.argv else 2.0)

def paint(color):
    window.change_attributes(background_pixel=color)
    window.clear_area()
    d.sync()

if '--curtain' in sys.argv:
    paint(0x430028)
    time.sleep(1.0)
    paint(0x0000ff)
    print('Entered the Zone', flush=True)
else:
    paint(0x0000ff)
d.next_event()
"""


class OwnedWindowTest(unittest.TestCase):
    def setUp(self):
        if not os.getenv("RPQ_FIXTURE_DISPLAY"):
            self.skipTest("requires isolated xvfb-run display")

    def fixture(self, title, x, color, wrapped=False):
        cmd = [XPYTHON, "-u", "-c", FIXTURE, title, str(x), color]
        if wrapped:
            cmd = ["/bin/sh", "-c", '"$@" & wait', "wrapper", *cmd]
        proc = subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(self.stop, proc)
        return proc, proc.stdout.readline().strip()

    def stop(self, proc):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)

    def pixel(self, path):
        return subprocess.check_output(["convert", str(path), "-crop", "1x1+80+60",
                                        "-depth", "8", "rgb:-"])

    def walk(self, directory, *args):
        executable = directory / "fixture"
        executable.write_text(f"#!{XPYTHON}\n{PLAYTEST}")
        executable.chmod(0o755)
        env = dict(PATH=os.environ["PATH"], HOME=str(directory), XLIB_PYTHON=XPYTHON,
                   X11_APP_SCREENSHOT=str(X11), XDG_RUNTIME_DIR=str(directory))
        run = subprocess.run([HERE / "walk.sh", "-c", directory, "-b", executable,
                              "-S", "320x240", "-t", "pilot", "-T", "10",
                              *args], env=env, text=True, capture_output=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("startup frame visible:", run.stdout)
        return directory / "target/playtest/walk-pilot"

    def test_walk_captures_the_curtain_and_the_ready_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.walk(Path(tmp), "-r", "Loading the Zone", "-i",
                            r"shot:curtain waitlog:Entered\s+the\s+Zone:5 shot:ready",
                            "--", "--curtain")
            self.assertEqual(self.pixel(out / "pilot-curtain.png"), b"\x43\x00\x28")
            self.assertEqual(self.pixel(out / "pilot-ready.png"), b"\x00\x00\xff")

    def test_walk_keeps_the_default_ready_marker_and_frame_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.walk(Path(tmp), "-i", "shot:ready")
            self.assertEqual(self.pixel(out / "pilot-ready.png"), b"\x00\x00\xff")

    def test_archived_and_canonical_game_titles_target_owned_window(self):
        self.fixture("roadside-decoy", 220, "00ff00")
        for title in ("avatar-directional-rolls-factory-roadside-picnic", "roadside-picnic"):
            with self.subTest(title=title), tempfile.TemporaryDirectory() as tmp:
                game, expected = self.fixture(title, 20, "ff0000", wrapped=True)
                lookup = subprocess.run([XPYTHON, HERE / "game_window.py", str(game.pid)],
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(lookup.returncode, 0, lookup.stderr)
                self.assertEqual(int(lookup.stdout.strip(), 0), int(expected))
                window = lookup.stdout.strip()
                run = subprocess.run([XPYTHON, HERE / "steps.py", "run",
                                      "shot:idle center:roadside key:space:0.1 sleep:0.1 shot:changed",
                                      tmp, "pilot", window],
                                     text=True, capture_output=True, timeout=15)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.pixel(Path(tmp) / "pilot-idle.png"), b"\xff\x00\x00")
                self.assertEqual(self.pixel(Path(tmp) / "pilot-changed.png"), b"\x00\x00\xff")
                resize = subprocess.run([XPYTHON, HERE / "steps.py", "run",
                                         "resize:roadside:180:140 shot:resized", tmp,
                                         "pilot", window], text=True, capture_output=True, timeout=15)
                self.assertEqual(resize.returncode, 0, resize.stderr)
                dimensions = subprocess.check_output(["identify", "-format", "%wx%h",
                                                      str(Path(tmp) / "pilot-resized.png")])
                self.assertEqual(dimensions, b"180x140")
                tail = Path(tmp) / "tail.png"
                subprocess.run([X11 / "capture.sh", "-id", window, tail], check=True)
                self.assertEqual(self.pixel(tail), b"\x00\x00\xff")
                video = Path(tmp) / "frame.png"
                subprocess.run(["ffmpeg", "-v", "error", "-f", "x11grab",
                                "-window_id", window, "-framerate", "2", "-draw_mouse", "0",
                                "-i", os.environ["DISPLAY"], "-frames:v", "1",
                                "-threads", "1", str(video)], check=True, timeout=10)
                self.assertEqual(self.pixel(video), b"\x00\x00\xff")
                self.stop(game)

    def test_waits_until_an_initially_black_window_is_painted(self):
        # The window is partly off-screen. The X11 probe must clip its read.
        _, window = self.fixture("startup-frame", -40, "000000")
        frame = subprocess.Popen([XPYTHON, HERE / "game_window.py", "--wait-visible-frame", window],
                                 start_new_session=True, stderr=subprocess.PIPE, text=True)
        self.addCleanup(frame.stderr.close)
        self.addCleanup(self.stop, frame)
        with self.assertRaises(subprocess.TimeoutExpired):
            frame.wait(timeout=0.4)
        subprocess.run([XPYTHON, X11 / "xinput.py", f"center-id:{window}", "key:space:0.1"],
                       check=True, timeout=5)
        _, err = frame.communicate(timeout=5)
        self.assertEqual(frame.returncode, 0, err)

    def test_a_capture_of_a_gone_window_fails_instead_of_hanging(self):
        game, window = self.fixture("roadside-picnic", 20, "ff0000")
        self.stop(game)
        with tempfile.TemporaryDirectory() as tmp:
            run = subprocess.run([XPYTHON, HERE / "steps.py", "capture", Path(tmp) / "gone.png", window],
                                 env=dict(os.environ, WALK_CAPTURE_TIMEOUT="3"),
                                 text=True, capture_output=True, timeout=15)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("did not finish in 3 s", run.stderr)

    def test_unowned_windows_are_not_a_fallback(self):
        self.fixture("roadside-picnic", 20, "ff0000")
        proc = subprocess.Popen(["sleep", "10"], start_new_session=True)
        self.addCleanup(self.stop, proc)
        lookup = subprocess.run([XPYTHON, HERE / "game_window.py", str(proc.pid)],
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(lookup.returncode, 0)
        self.assertIn("owned game window", lookup.stderr)

    def test_ambiguous_owned_windows_fail(self):
        proc, _ = self.fixture("ambiguous", 20, "ff0000")
        lookup = subprocess.run([XPYTHON, HERE / "game_window.py", str(proc.pid)],
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(lookup.returncode, 0)
        self.assertIn("found 2", lookup.stderr)


if __name__ == "__main__":
    unittest.main()
