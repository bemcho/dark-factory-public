"""Shared lane primitives for drivers."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import shutil
import subprocess
import sys
import time

# A job holds the lane, so it first waits for this much free RAM (GiB): the
# other processes share the machine. 0 turns the wait off.
MIN_MEM_GB = float(os.environ.get("ROADSIDE_QUEUE_MIN_MEM_GB", "8"))
MEM_WAIT_S = float(os.environ.get("ROADSIDE_QUEUE_MEM_WAIT_S", "2400"))
# A build also waits for this much free disk (GiB) where it writes its cache: a Cargo cache
# can grow by tens of GiB in one build. 0 turns the wait off.
MIN_DISK_GB = float(os.environ.get("ROADSIDE_QUEUE_MIN_DISK_GB", "40"))
DISK_WAIT_S = float(os.environ.get("ROADSIDE_QUEUE_DISK_WAIT_S", "2400"))
CPU_LIMIT_ENV = "PWQ_CPU_JOBS_LIMIT"

_LANE_FDS = ContextVar("lane_fds", default=())


@contextmanager
def keep_lane_for_children(lane, reservation=None):
    files = (lane,) if reservation is None else (lane, reservation)
    token = _LANE_FDS.set(tuple(file.fileno() for file in files))
    try:
        yield
    finally:
        _LANE_FDS.reset(token)


def lane_fds():
    """Pass to snapshot consumers so they keep the flock if their worker dies."""
    return _LANE_FDS.get()


def output(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def mem_available_gb():
    with open("/proc/meminfo") as meminfo:
        for line in meminfo:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    return 0.0


def wait_for_memory(need):
    """Hold the lane until `need` GiB of RAM is free (the log says why it waits)."""
    if need <= 0 or MIN_MEM_GB <= 0:
        return
    deadline = time.monotonic() + MEM_WAIT_S
    last = 0.0
    while (have := mem_available_gb()) < need:
        if time.monotonic() > deadline:
            raise ValueError(f"only {have:.1f} GiB RAM free after {MEM_WAIT_S:g} s; needed {need}")
        if time.monotonic() - last > 60:
            print(f"waiting for {need} GiB free RAM (have {have:.1f})", file=sys.stderr, flush=True)
            last = time.monotonic()
        time.sleep(5)


def wait_for_disk(path):
    """Hold the lane until the disk holding `path` has MIN_DISK_GB free (the log says why it waits)."""
    if MIN_DISK_GB <= 0:
        return
    deadline = time.monotonic() + DISK_WAIT_S
    last = 0.0
    while (have := shutil.disk_usage(path).free / 2**30) < MIN_DISK_GB:
        if time.monotonic() > deadline:
            raise ValueError(f"only {have:.1f} GiB disk free after {DISK_WAIT_S:g} s; needed {MIN_DISK_GB:g}"
                             f" (free space or run `pwq prune --drop-cache KEY` to drop a project's cache and build target)")
        if time.monotonic() - last > 60:
            print(f"waiting for {MIN_DISK_GB:g} GiB free disk (have {have:.1f})", file=sys.stderr, flush=True)
            last = time.monotonic()
        time.sleep(5)
