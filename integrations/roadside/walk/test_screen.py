"""Which X display walk.sh starts, with stand-ins for the X server and the game."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

WALK = Path(__file__).with_name("walk.sh")

# A stand-in Xvfb: records its arguments and, asked with -displayfd, reports display 99.
XVFB = '#!/bin/sh\necho "$@" >> "$XVFB_LOG"\n[ "$1" != -displayfd ] || echo 99 >&3\nexec sleep 30\n'


class ScreenTest(unittest.TestCase):
    def walk(self, *options, display_up=True):
        """Run walk.sh up to its game, which exits at once; return (result, Xvfb's argument lines)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = {"Xvfb": XVFB, "xdpyinfo": f"#!/bin/sh\nexit {0 if display_up else 1}\n",
                     "pgrep": "#!/bin/sh\nexit 1\n", "awk": "#!/bin/sh\necho 67108864\n",  # a free GPU slot
                     "capture.sh": "#!/bin/sh\n", "xinput.py": ""}
            for name, text in tools.items():
                (root / name).write_text(text)
                (root / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", XVFB_LOG=str(root / "xvfb"),
                       X11_APP_SCREENSHOT=tmp, XDG_RUNTIME_DIR=tmp, XDG_DATA_HOME=str(root / "player"),
                       XDG_STATE_HOME=str(root / "state"), ROADSIDE_WALK_OUT=str(root / "out"))
            result = subprocess.run([WALK, "-c", tmp, "-b", "/bin/true", "-t", "screen", *options],
                                    env=env, capture_output=True, text=True, timeout=20)
            log = root / "xvfb"
            return result, log.read_text().splitlines() if log.exists() else []

    def test_a_screen_size_starts_a_private_display_even_when_one_is_up(self):
        result, servers = self.walk("-S", "2560x1440")
        self.assertIn("game exited early", result.stderr)
        self.assertEqual(servers, ["-displayfd 3 -screen 0 2560x1440x24 -nolisten tcp"])

    def test_without_a_screen_size_a_running_display_is_reused(self):
        result, servers = self.walk()
        self.assertIn("game exited early", result.stderr)
        self.assertEqual(servers, [])

    def test_without_a_screen_size_a_missing_display_is_started_full_hd(self):
        _, servers = self.walk(display_up=False)
        self.assertEqual(servers, [":8 -screen 0 1920x1080x24"])

    def test_a_bad_screen_size_is_refused_before_anything_starts(self):
        for size in ("", "1920", "0x720", "1280x720x24", "wide"):
            with self.subTest(size=size):
                result, servers = self.walk("-S", size)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("invalid screen", result.stderr)
                self.assertEqual(servers, [])


if __name__ == "__main__":
    unittest.main()
