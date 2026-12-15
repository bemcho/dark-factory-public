"""Private process and file handling for df-launch's transient user service."""
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

ENV_FILE = "DF_LAUNCH_ENV_FILE"


def save(path, data):
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_text())


def lock_attempt(run, attempt):
    lock = (run / "handoffs" / f".launch-{attempt}.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        lock.close()
        raise
    return lock


def manager_environment():
    env = dict(os.environ)
    runtime = Path("/run/user") / str(os.getuid())
    if (runtime / "bus").is_socket():
        env.setdefault("XDG_RUNTIME_DIR", str(runtime))
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    return env


def stage_environment(env, reports):
    """Keep the caller's credentials in its private runtime directory."""
    runtime = Path(env.get("XDG_RUNTIME_DIR", ""))
    if not runtime.is_absolute() or runtime.resolve().is_relative_to(reports.resolve()):
        raise OSError("a private XDG_RUNTIME_DIR outside the reports directory is required")
    info = runtime.stat()
    if not runtime.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError(f"XDG_RUNTIME_DIR is not private: {runtime}")
    with NamedTemporaryFile("w", dir=runtime, prefix="df-launch-", delete=False) as handle:
        path = Path(handle.name)
        try:
            json.dump(env, handle)
            handle.close()
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path


def submit(out, unit, script, env):
    entry = [sys.executable, "-IB", str(script)]
    # ExecStopPost is parsed as a systemd command, with ':' disabling variable expansion.
    stop = ":" + " ".join(json.dumps(arg, ensure_ascii=False) for arg in [*entry, "--service-exit", str(out)])
    command = ["systemd-run", "--user", "--quiet", "--wait", "--collect", "--service-type=exec",
               "--expand-environment=no", "--unit", unit, "--property=KillMode=mixed",
               "--property=StandardInput=null", "--property=TimeoutStopSec=15s", f"--property=ExecStopPost={stop}",
               f"--setenv={ENV_FILE}", *entry, "--service-run", str(out)]
    with (out / "systemd.log").open("ab") as log:
        client = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=subprocess.STDOUT, start_new_session=True)
    return client.wait()
