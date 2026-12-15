import array
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import wave

from audio import validate_wav


CAPTURE = Path(__file__).with_name("audio.py")


@unittest.skipUnless(all(shutil.which(x) for x in ("aplay", "pulseaudio", "pactl", "parec")),
                     "requires ALSA and PulseAudio test tools")
class IsolatedAudioTest(unittest.TestCase):
    def run_capture(self, directory, *command, env_overrides=None):
        target = directory / "game.wav"
        # A broken capture must fail, not play the fixture on the user's speakers.
        env = dict(os.environ, PULSE_SERVER="unix:/nonexistent/desktop",
                   ALSA_CONFIG_PATH="/nonexistent/asound.conf",
                   DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent/session-bus")
        env.update(env_overrides or {})
        return subprocess.run([sys.executable, CAPTURE, target, *command], env=env,
                              capture_output=True, text=True, timeout=15)

    def test_records_the_launched_alsa_stream_off_desktop(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            tone = directory / "fixture.wav"
            samples = array.array("h", (round(12000 * math.sin(i * 2 * math.pi * 440 / 48000))
                                        for i in range(48000)))
            with wave.open(str(tone), "wb") as w:
                w.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                w.writeframes(samples.tobytes())
            r = self.run_capture(directory, "aplay", "-q", str(tone))
            self.assertEqual(r.returncode, 0, r.stderr)
            with wave.open(str(directory / "game.wav")) as w:
                self.assertEqual((w.getsampwidth(), w.getframerate()), (2, 48000))
                left = array.array("h", w.readframes(w.getnframes()))[::w.getnchannels()]
            crossings = sum(a <= 0 < b for a, b in zip(left, left[1:]))
            self.assertGreater(max(left), 4000)
            self.assertTrue(380 < crossings < 510, f"expected one second of 440 Hz, got {crossings}")

    def test_silent_playback_is_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            tone = directory / "silent.wav"
            with wave.open(str(tone), "wb") as w:
                w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                w.writeframes(bytes(48000 * 4))
            result = self.run_capture(directory, "aplay", "-q", str(tone))
            self.assertEqual(result.returncode, 0, result.stderr)
            with wave.open(str(directory / "game.wav")) as w:
                self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (2, 2, 48000))
                self.assertFalse(any(w.readframes(w.getnframes())))

    @unittest.skipUnless(all(shutil.which(x) for x in ("dbus-daemon", "dbus-send")),
                         "requires a disposable D-Bus session")
    def test_private_server_never_registers_on_callers_bus(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            address = f"unix:path={directory / 'bus'}"
            bus = subprocess.Popen(["dbus-daemon", "--session", "--nofork",
                                    f"--address={address}"], stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 3
                while not (directory / "bus").exists() and bus.poll() is None and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue((directory / "bus").exists(), "private test session did not start")
                tone = directory / "silent.wav"
                with wave.open(str(tone), "wb") as w:
                    w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                    w.writeframes(bytes(48000 * 4))
                code = """
import os, subprocess, sys
reply = subprocess.check_output([
    "dbus-send", "--bus=" + os.environ["DBUS_SESSION_BUS_ADDRESS"],
    "--print-reply", "--dest=org.freedesktop.DBus",
    "/org/freedesktop/DBus", "org.freedesktop.DBus.NameHasOwner",
    "string:org.pulseaudio.Server"
])
assert b"boolean false" in reply, reply
subprocess.run(["aplay", "-q", sys.argv[1]], check=True)
"""
                result = self.run_capture(directory, sys.executable, "-c", code, tone,
                                          env_overrides={"DBUS_SESSION_BUS_ADDRESS": address})
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                bus.terminate()
                bus.communicate(timeout=3)

    def test_a_program_that_never_opens_audio_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_capture(Path(tmp), "/bin/true")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no playback stream", result.stderr)

    def test_private_server_failure_fails_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_capture(
                Path(tmp), sys.executable, "-c",
                "import subprocess, time; subprocess.run(['pactl', 'exit'], check=True); time.sleep(2)")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("audio capture stopped early", result.stderr)

    def test_cancel_reaps_game_and_removes_private_server_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            marker = directory / "started"
            command = [
                sys.executable, CAPTURE, directory / "game.wav", sys.executable, "-c",
                "import os, time; from pathlib import Path; "
                "Path('started').write_text(str(os.getpid()) + ' ' + os.environ['PULSE_SERVER']); "
                "time.sleep(60)",
            ]
            env = dict(os.environ, PULSE_SERVER="unix:/nonexistent/desktop",
                       ALSA_CONFIG_PATH="/nonexistent/asound.conf")
            proc = subprocess.Popen(command, env=env, cwd=directory,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 6
                while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(marker.exists(), "game did not start")
                pid, addr = marker.read_text().split()
                proc.terminate()
                _, stderr = proc.communicate(timeout=12)
                self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
                self.assertFalse(Path(addr.removeprefix("unix:")).parent.exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=12)

    def test_game_failure_keeps_its_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_capture(Path(tmp), sys.executable, "-c", "raise SystemExit(7)")
            self.assertEqual(result.returncode, 7)


class WavValidationTest(unittest.TestCase):
    def test_truncated_wav_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "game.wav"
            with wave.open(str(target), "wb") as w:
                w.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
                w.writeframes(bytes(400))
            target.write_bytes(target.read_bytes()[:-4])
            with self.assertRaisesRegex(ValueError, "truncated"):
                validate_wav(target)


if __name__ == "__main__":
    unittest.main()
