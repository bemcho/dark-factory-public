"""Interleave screenshots and game-log waits with the existing XTEST input steps."""
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


WAITLOG_DEFAULT = 30
WAITLOG_POLL = 0.05


def x11(name):
    """An X11 helper's path. Looked up only when a step runs: the queue imports this file just for `checkpoints`."""
    from x11_tools import folder
    return folder() / name


def checkpoints(steps):
    names = []
    for step in steps:
        if step.startswith("shot:"):
            name = step[5:]
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", name) or name in names:
                raise ValueError(f"invalid or duplicate checkpoint: {step!r}")
            names.append(name)
    return names


def parse_waitlog(step):
    payload = step[len("waitlog:"):]
    pattern, separator, seconds = payload.rpartition(":")
    if not separator:
        pattern, seconds = payload, str(WAITLOG_DEFAULT)
    if not pattern:
        raise ValueError(f"empty waitlog regex in {step!r}")
    try:
        timeout = float(seconds)
    except ValueError:
        timeout = 0
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"invalid waitlog timeout in {step!r}: expected positive finite seconds "
                         r"(use \x3a for a regex colon without a timeout)")
    try:
        return re.compile(pattern), timeout
    except re.error as err:
        raise ValueError(f"invalid waitlog regex {pattern!r}: {err}") from err


def wait_for_log(path, offset, pattern, timeout):
    """Return the byte offset after the first matching complete line."""
    deadline = time.monotonic() + timeout
    try:
        with path.open("rb") as log:
            log.seek(offset)
            while (remaining := deadline - time.monotonic()) > 0:
                line = log.readline()
                if line.endswith(b"\n"):
                    if pattern.search(line.rstrip(b"\r\n").decode("utf-8", errors="replace")):
                        return log.tell()
                    continue
                # Retry an unfinished line when the game has written more of it.
                if line:
                    log.seek(-len(line), os.SEEK_CUR)
                time.sleep(min(WAITLOG_POLL, remaining))
    except OSError as err:
        raise ValueError(f"waitlog could not read {path} for {pattern.pattern!r}: {err.strerror}") from err
    raise ValueError(f"waitlog timed out after {timeout:g} s waiting for {pattern.pattern!r} in {path}")


def capture(path, selection):
    """One screenshot, bounded: `import` on a window that is gone waits for ever."""
    limit = os.environ.get("WALK_CAPTURE_TIMEOUT", "30")
    command = ["timeout", "-k", "2", limit, x11("capture.sh"), *selection, path]
    child = None
    cancelled = None

    def kill_capture_group():
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def cancel(signum, _frame):
        nonlocal cancelled
        cancelled = signum
        # A signal during Popen is handled once the group exists.
        if child is not None:
            kill_capture_group()

    handlers = {sig: signal.signal(sig, cancel) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        # Keep timeout and the capture tools together, including during cancellation.
        child = subprocess.Popen(command, start_new_session=True)
        if cancelled is not None:
            kill_capture_group()
        # Keep the group leader's PID reserved until cleanup can signal the group.
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    finally:
        if child is not None:
            # timeout may have exited after its direct child, leaving grandchildren.
            kill_capture_group()
            status = child.wait()
            child = None
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    if cancelled is not None:
        raise SystemExit(128 + cancelled)
    if status == 124:
        raise ValueError(f"screenshot {path} did not finish in {limit} s: is the game window gone "
                         "(did an input step quit the game)?")
    if status:
        raise subprocess.CalledProcessError(status, command)
    if not path.stat().st_size:
        raise ValueError(f"empty checkpoint: {path}")
    if record := os.environ.get("PWQ_WALK_CAPTURE_RECORD"):
        # A previous screenshot can exist on disk even when this invocation failed.
        try:
            Path(record).write_text(str(path.relative_to(Path.cwd())))
        except (OSError, ValueError):
            pass  # Evidence collection must leave the capture result intact.


def play(steps, waits, out, tag, window=None):
    center = f"center-id:{window}" if window else "center:roadside"
    selection = ["-id", window] if window else ["-t", "roadside"]
    batch = [center]
    log_offset = 0
    for step in steps:
        if not step.startswith("shot:") and step not in waits:
            if window and step.lower().startswith("resize:roadside:"):
                step = f"resize-id:{window}:" + step.split(":", 2)[2]
            batch.append(center if step.lower() == "center:roadside" else step)
            continue
        if batch:
            subprocess.run([sys.executable, x11("xinput.py"), *batch], check=True)
            batch.clear()  # Keep the existing focus across screenshots and waits.
        if step in waits:
            log_offset = wait_for_log(out / "game.log", log_offset, *waits[step])
        else:
            capture(out / f"{tag}-{step[5:]}.png", selection)
    if batch:
        subprocess.run([sys.executable, x11("xinput.py"), *batch], check=True)


def main(mode, raw, *args):
    if mode == "capture":  # walk.sh's trailing shots: raw is the PNG, args the window ID
        capture(Path(raw), ["-id", *args])
        return
    steps = raw.split()
    names = checkpoints(steps)
    waits = {step: parse_waitlog(step) for step in steps if step.startswith("waitlog:")}
    if mode == "names":
        for name in names:
            print(name)
    elif mode == "run":
        out, tag, *window = args
        play(steps, waits, Path(out), tag, *window)
    else:
        sys.exit("expected names, run or capture")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as err:
        sys.exit(str(err))
