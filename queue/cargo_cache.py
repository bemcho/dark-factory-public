"""Use one persistent dependency cache for the built-in Cargo drivers."""
import fcntl
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import tomllib


WRAPPER = Path(__file__).resolve().parents[1] / "integrations/roadside/sccache-deps"
WRAPPER_ENV = ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER",
               "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER")
ENV_NAMES = (*WRAPPER_ENV, "PWQ_SCCACHE", "CARGO_HOME", "CARGO_INCREMENTAL",
             "CARGO_BUILD_INCREMENTAL")
UNIT = "roadside-sccache"
PORT = 4226
RUNTIME_DIR = Path("/run/user") / str(os.getuid())
SERVER_ENV = ("SCCACHE_SERVER_UDS", "SCCACHE_STARTUP_NOTIFY", "SCCACHE_CLIENT_SIDE")
COUNTERS = re.compile(r"^(Compile requests|Cache hits|Cache misses) +([0-9]+)$", re.MULTILINE)


def has_explicit_wrapper(tree, env):
    if any(name in env for name in WRAPPER_ENV):
        return True
    cargo_home = tree / (env.get("CARGO_HOME") or str(Path(env.get("HOME") or Path.home()) / ".cargo"))
    directories = (parent / ".cargo" for parent in (tree, *tree.parents))
    for directory in (*directories, cargo_home):
        # Cargo gives its extensionless config priority when both exist.
        for name in ("config", "config.toml"):
            try:
                with (directory / name).open("rb") as stream:
                    config = tomllib.load(stream)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return True  # Leave Cargo to report its own configuration errors.
            build = config.get("build", {})
            if not isinstance(build, dict) or {"rustc-wrapper", "rustc-workspace-wrapper"} & build.keys():
                return True
            if "include" in config:  # An included config may set a wrapper.
                return True
            break
    return False


def run(*args, env=None):
    try:
        return subprocess.run(args, env=env, capture_output=True, text=True, errors="replace", timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None


def listening():
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=0.2):
            return True
    except OSError:
        return False


def stats(env):
    if listening():
        result = run(env["PWQ_SCCACHE_BIN"], "--show-stats", env=env)
        if result is not None and result.returncode == 0 and listening():
            return dict(COUNTERS.findall(result.stdout))
    return {}


def start_server(env):
    # All lanes for this user share the same lock, independently of queue state.
    try:
        with (RUNTIME_DIR / "pwq-sccache.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if listening():
                return stats(env)
            result = run("systemd-run", "--user", "--quiet", "--collect", "--unit", UNIT,
                         "--service-type=exec", "-p", "Restart=on-failure",
                         "-p", "UnsetEnvironment=" + " ".join(SERVER_ENV),
                         "--setenv=SCCACHE_START_SERVER=1", "--setenv=SCCACHE_NO_DAEMON=1",
                         "--setenv=SCCACHE_IDLE_TIMEOUT=0", f"--setenv=SCCACHE_SERVER_PORT={PORT}",
                         f"--setenv=SCCACHE_CACHE_SIZE={os.getenv('ROADSIDE_QUEUE_SCCACHE_SIZE', '30G')}",
                         env["PWQ_SCCACHE_BIN"])
            if result is not None and result.returncode == 0:
                deadline = time.monotonic() + 3
                while not listening() and time.monotonic() < deadline:
                    time.sleep(0.1)
            return stats(env)
    except OSError:
        return {}


def configure(tree, env):
    if (not (tree / "Cargo.toml").is_file() or env.get("PWQ_SCCACHE") == "0"
            or has_explicit_wrapper(tree, env)):
        return
    path = os.pathsep.join(str(tree / entry) for entry in env.get("PATH", os.defpath).split(os.pathsep))
    binary = shutil.which("sccache", path=path)
    if not binary or not shutil.which(str(WRAPPER)):
        print("sccache: dependency cache unavailable (missing sccache or wrapper)", flush=True)
        return
    client = dict(env)
    for key in (*SERVER_ENV, "SCCACHE_START_SERVER"):
        client.pop(key, None)
    client.update(PWQ_SCCACHE_BIN=binary, SCCACHE_SERVER_PORT=str(PORT))
    baseline = stats(client) if listening() else start_server(client)
    if not baseline:
        print("sccache: shared server unavailable, compiling locally", flush=True)
        return
    for key in (*SERVER_ENV, "SCCACHE_START_SERVER"):
        env.pop(key, None)
    env.update(client, CARGO_BUILD_RUSTC_WRAPPER=str(WRAPPER))
    return baseline


def report(env, baseline=None):
    if env.get("CARGO_BUILD_RUSTC_WRAPPER") != str(WRAPPER) or "PWQ_SCCACHE_BIN" not in env:
        return
    counters = stats(env)
    if counters.keys() >= {"Compile requests", "Cache hits", "Cache misses"}:
        keys = ("Compile requests", "Cache hits", "Cache misses")
        if baseline and all(key in baseline for key in keys):
            delta = [int(counters[key]) - int(baseline[key]) for key in keys]
            if min(delta) >= 0:
                requests, hits, misses = delta
                print(f"sccache: during job (all clients) requests={requests} hits={hits} misses={misses}",
                      flush=True)
            else:
                print("sccache: counters reset during job, activity unavailable", flush=True)
        print("sccache: shared totals (all clients) "
              f"requests={counters['Compile requests']} hits={counters['Cache hits']} "
              f"misses={counters['Cache misses']}", flush=True)
    else:
        print("sccache: shared totals unavailable", flush=True)
