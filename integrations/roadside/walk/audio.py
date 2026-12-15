"""Run the game against a private playback-only server, saving its mixed output."""
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import wave


def stop(proc, sig=signal.SIGTERM):
    if proc.poll() is None:
        proc.send_signal(sig)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def validate_wav(target):
    with wave.open(str(target)) as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (2, 2, 48000):
            raise ValueError("unexpected game audio format")
        frames = wav.getnframes()
        if not frames:
            raise ValueError("empty game audio")
        # The header can declare frames that never made it to disk.
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != 4:
            raise ValueError("truncated game audio")


def capture(target, command):
    # No hardware discovery: only a null sink and an authenticated-by-directory
    # local socket. Do not load modules into the user's running audio server.
    with tempfile.TemporaryDirectory(prefix="rp-audio-", dir="/tmp") as tmp, ExitStack() as stack:
        root = Path(tmp)
        addr = f"unix:{root}/socket"
        diagnostic = stack.enter_context((target.parent / "audio.log").open("w"))
        # The server must not register org.pulseaudio.Server on the caller's
        # desktop bus, even when it is unowned there. The native socket needs
        # no D-Bus; a private nonexistent address disables that connection.
        audio_env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path={root}/no-dbus")
        server = subprocess.Popen(
            ["pulseaudio", "-n", "--daemonize=no", "--use-pid-file=no", "--exit-idle-time=-1",
             "--log-target=stderr", "-L", "module-null-sink sink_name=game rate=48000 channels=2",
             "-L", f"module-native-protocol-unix socket={root}/socket auth-anonymous=1"],
            env=dict(audio_env, XDG_CONFIG_HOME=tmp, PULSE_RUNTIME_PATH=tmp, PULSE_STATE_PATH=tmp,
                     PULSE_COOKIE=str(root / "cookie")), stderr=diagnostic)
        stack.callback(stop, server)

        def listing(kind):
            cmd = ["pactl", "--server", addr, "list", "short", kind]
            return subprocess.run(cmd, env=audio_env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=3).stdout.strip()

        def ready(proc, kind):
            deadline = time.monotonic() + 5
            while not listing(kind):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise ValueError(f"private audio {kind} not ready; see {diagnostic.name}")
                time.sleep(.05)

        ready(server, "sinks")
        recorder = subprocess.Popen(
            ["parec", "--server", addr, "--device=game.monitor", "--file-format=wav",
             "--format=s16le", "--rate=48000", "--channels=2", "--latency-msec=20", str(target)],
            env=audio_env, stderr=diagnostic)
        stack.callback(stop, recorder, signal.SIGINT)
        ready(recorder, "source-outputs")

        # Bevy/cpal on Linux can reach audio through ALSA rather than libpulse.
        config = root / "asound.conf"
        config.write_text(f'pcm.!default {{ type pulse server "{addr}" device "game" }}\n'
                          f'ctl.!default {{ type pulse server "{addr}" }}\n')
        # The game holds the GPU slot and the queued snapshot even if its
        # wrappers are stopped. The audio server and recorder hold neither.
        lane_fd = os.environ.get("PWQ_LANE_FD")
        game_fds = os.environ.get("ROADSIDE_WALK_GPU_FDS", "").split()
        if lane_fd:
            game_fds.append(lane_fd)
        game = subprocess.Popen(command, env=dict(os.environ, PULSE_SERVER=addr, PULSE_SINK="game",
                                                  ALSA_CONFIG_PATH=str(config)),
                                pass_fds=tuple(map(int, game_fds)))
        stack.callback(stop, game)
        connected = False
        while game.poll() is None:
            if server.poll() is not None or recorder.poll() is not None:
                raise ValueError(f"audio capture stopped early; see {diagnostic.name}")
            connected = connected or bool(listing("sink-inputs"))
            try:
                game.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                pass
        if game.returncode:
            raise subprocess.CalledProcessError(game.returncode, command)
        if server.poll() is not None or recorder.poll() is not None:
            raise ValueError(f"audio capture stopped early; see {diagnostic.name}")
        if not connected:
            raise ValueError("no playback stream reached the private game sink")
        stop(recorder, signal.SIGINT)
        if recorder.returncode not in (0, -signal.SIGINT):
            raise ValueError(f"audio recorder exited {recorder.returncode}; see {diagnostic.name}")
        validate_wav(target)


if __name__ == "__main__":
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    if len(sys.argv) < 3:
        sys.exit("usage: audio.py OUTPUT.wav PROGRAM [ARG ...]")
    try:
        capture(Path(sys.argv[1]), sys.argv[2:])
    except subprocess.CalledProcessError as err:
        print(err, file=sys.stderr)
        sys.exit(err.returncode if err.returncode > 0 else 128 - err.returncode)
    except (OSError, EOFError, ValueError, wave.Error, subprocess.SubprocessError) as err:
        sys.exit(str(err))
