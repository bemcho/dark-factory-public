"""History, slot and host-memory admission for managed build lanes."""
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time
import uuid

from queue_lanes import lane_homes

# Bump when worker admission behavior changes, including the rules in pwq.
POLICY_VERSION = 1
SHORT_S = 120
HISTORY_S = 7 * 86400
GIB = 2**30
BUILD_SLOTS = 2
HOST_RUNTIME = Path("/run/user") / str(os.getuid())


def build_signature(driver, data):
    chain = list(driver.phase_chain(data, data["kind"]))
    if any(name == "verify" for name, _ in chain):
        return None
    inputs = (chain, data["args"], data["env"])
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def build_jobs():
    return max(1, int(os.getenv("ROADSIDE_QUEUE_JOBS", "6")))


def read_record(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# Hold only the fields used for terminal history. Live receipts and locks
# must always be re-read, even within a single admission decision.
_history = ContextVar("admission_history", default=None)
HISTORY_KEYS = ("state", "exit_code", "cold_cache", "execution_home", "cache_state", "common",
                "driver", "kind", "build_signature", "build_jobs", "started", "revision",
                "serial_measurement", "ended", "run_s", "peak_bytes")


def read_job(path):
    history = _history.get()
    if history is not None and path in history:
        return history[path]
    record = read_record(path)
    if history is not None and record and record.get("state") in ("passed", "failed", "interrupted"):
        history[path] = {key: record[key] for key in HISTORY_KEYS if key in record}
    return record


def wait_for_release(admission, host, timeout=3):
    """Wake on the final writable close of a lane reservation. Always re-run admission."""
    fd = -1
    try:
        libc = ctypes.CDLL(None)
        fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if fd >= 0:
            watched = False
            for scope in (admission, host):
                if scope is None:
                    continue
                for path in scope.directory.glob("lane-*"):
                    if locked(path):
                        # IN_CLOSE_WRITE excludes the scheduler's own read-only lock probes.
                        if libc.inotify_add_watch(fd, os.fsencode(path), 0x00000008) >= 0:
                            watched = True
                            if not locked(path):
                                return
            if watched:
                poll = select.poll()
                poll.register(fd, select.POLLIN)
                poll.poll(int(timeout * 1000))
                return
    except (AttributeError, OSError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)
    time.sleep(timeout)


def cache_state(cache, target, *, record=False):
    """Identify a cache generation and its Cargo target, if one exists."""
    marker = cache / ".pwq-generation"
    try:
        if marker.is_symlink():
            return None
        if record:
            try:
                with marker.open("x") as file:
                    file.write(uuid.uuid4().hex)
            except FileExistsError:
                pass
        generation = marker.read_text()
        try:
            info = target.stat()
            target_id = [info.st_dev, info.st_ino]
        except FileNotFoundError:
            target_id = None
    except OSError:
        return None
    return [generation, target_id] if generation else None


def legacy_bootstrap(path, sample, home):
    """Require a fresh Git checkout and all private build paths born during this run."""
    started, ended = sample.get("started"), sample["ended"]
    revision = sample.get("revision")
    duration = sample.get("run_s")
    if (type(started) not in (int, float) or type(duration) not in (int, float)
            or not 0 < duration or not abs(ended - started - duration) < .001
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40,64}", revision)):
        return False
    key = hashlib.sha256(os.fsencode(sample["common"])).hexdigest()[:16]
    tree, cache = home / "snapshots" / key, home / "cache" / key
    paths = (tree, cache, tree / "target", cache / ".pwq-generation")
    log = path.parent / "run.log"
    if log.is_symlink() or not log.is_file() or any(p.is_symlink() for p in paths):
        return False
    try:
        with log.open("rb") as stream:
            match = re.fullmatch(rb"Preparing worktree \(detached HEAD ([a-f0-9]{7,64})\)\n", stream.readline(256))
            if not match or not revision.startswith(match[1].decode()):
                return False
        # GNU stat exposes sub-second birth times on Linux. Missing evidence stays disqualifying.
        births = subprocess.check_output(
            ["/usr/bin/stat", "--format=%w", "--", *paths], text=True,
            stderr=subprocess.DEVNULL, timeout=1).splitlines()
        return len(births) == len(paths) and all(
            started < datetime.fromisoformat(value).timestamp() <= ended for value in births)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def phase_key(data):
    return data.get("kind"), data.get("build_signature"), data.get("build_jobs")


def matching_history(data, home, cache, now, *, same_phase=True):
    phase = phase_key(data)
    for receipt_home in lane_homes(home).values():
        for path in receipt_home.glob("*/job.json"):
            sample = read_job(path)
            if not sample or sample.get("execution_home", str(receipt_home)) != str(home):
                continue
            if sample.get("cache_state") != cache and sample.get("serial_measurement") != cache:
                continue
            if sample.get("common") != data["common"] or sample.get("driver") != data["driver"]:
                continue
            if same_phase and phase_key(sample) != phase:
                continue
            ended = sample.get("ended")
            if type(ended) not in (int, float) or not now - HISTORY_S <= ended <= now:
                continue
            yield path, sample


def bootstrap(path, sample, home):
    if "cold_cache" in sample:
        return sample["cold_cache"] is True
    return legacy_bootstrap(path, sample, home)


def needs_measurement(data, home, cache, now):
    """Sample a populated spare once per phase and cache generation."""
    if not cache or not cache[1]:
        return False
    phase = phase_key(data)
    populated = False
    for path, sample in matching_history(data, home, cache, now, same_phase=False):
        passed = sample.get("state") == "passed" and sample.get("exit_code") == 0
        if passed and sample.get("cache_state") == cache:
            populated = True
        if phase_key(sample) == phase and (
                sample.get("serial_measurement") or not passed or not bootstrap(path, sample, home)):
            return False
    return populated


def estimate(data, home, cache, now):
    return estimate_with_reason(data, home, cache, now)[0]


def estimate_with_reason(data, home, cache, now):
    measured, reason = measured_estimate(data, home, cache, now)
    if measured is None:
        return None, reason
    return measured.peak_bytes, None


@dataclass(frozen=True)
class BuildEstimate:
    peak_bytes: int
    longest_s: float


def measured_estimate(data, home, cache, now):
    """Use recent history from this lane's current cache generation."""
    if "build_signature" not in data or data.get("single") or cache is None:
        return None, "no qualifying warm build history"
    peaks, longest = [], 0
    for path, sample in matching_history(data, home, cache, now):
        if (sample.get("state") != "passed" or sample.get("exit_code") != 0
                or sample.get("cache_state") != cache or sample.get("cold_cache") is True):
            continue
        duration, peak = sample.get("run_s"), sample.get("peak_bytes")
        if type(duration) not in (int, float) or not 0 <= duration < SHORT_S:
            if cache[1] and bootstrap(path, sample, home):
                continue
            if type(duration) not in (int, float) or not 0 <= duration < float("inf"):
                return None, "matching run lacks a valid duration"
        if type(peak) is not int or peak <= 0:
            return None, "matching run lacks a valid memory peak"
        peaks.append(peak)
        longest = max(longest, duration)
    if peaks:
        floor = data["build_mem_gb"]
        # A floor larger than the host can never fit. Keep conversion in integer arithmetic.
        numerator, denominator = floor.as_integer_ratio()
        peak = max(peaks)
        if longest >= SHORT_S:
            # Reserve extra headroom for each long job, in either admission order.
            peak = (11 * peak + 9) // 10
        return BuildEstimate(max(peak, (numerator * GIB + denominator - 1) // denominator), longest), None
    return None, "no qualifying warm build history"


def memory_budget():
    """Bytes available for reservations after keeping at least 10% of host RAM free."""
    try:
        fields = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                amount, unit = value.split()
                if unit != "kB":
                    return None
                fields[key] = int(amount) * 1024
        total, available = fields["MemTotal"], fields["MemAvailable"]
    except (OSError, ValueError, KeyError):
        return None
    if not 0 < available <= total:
        return None
    return available - (total + 9) // 10


def overlap_blocker(peak, active, now, foreign_ram_gb=0):
    if len(active) >= BUILD_SLOTS:
        return f"parallel build limit reached ({BUILD_SLOTS})"
    if peak is None:
        return "no qualifying warm build history"
    # MemAvailable already reflects resident pages. Keep the full reservation:
    # memory.current also counts reclaimable cache, so it isn't a safe credit.
    reserved = peak
    for job in active:
        if not job or not job.get("managed"):
            return "active job has no managed reservation"
        amount, started = job.get("bytes"), job.get("started")
        if type(amount) is not int or amount <= 0 or type(started) not in (int, float):
            return "active job lacks a valid memory or timing estimate"
        window = job.get("overlap_window_s", SHORT_S)
        if type(window) not in (int, float) or not 0 < window < float("inf"):
            return "active job lacks a valid overlap window"
        if not 0 <= now - started < window:
            return ("active job exceeded its measured overlap window" if "overlap_window_s" in job
                    else "active job outside short build window")
        reserved += amount
    budget = memory_budget()
    if budget is None:
        return "memory budget unavailable"
    if not reserved + foreign_ram_gb * GIB < budget:
        return "insufficient memory for overlapping builds"
    return None


def fits(peak, active, now, foreign_ram_gb=0):
    return overlap_blocker(peak, active, now, foreign_ram_gb) is None


def try_lock(file):
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def locked(path):
    try:
        with path.open() as file:
            return not try_lock(file)
    except FileNotFoundError:
        return False
    except OSError:
        return True


class Admission:
    """One short decision lock and one lifetime lock per occupied lane."""

    def __init__(self, home):
        self.parent = home.parent
        self.directory = self.parent / f".pwq-admission-{os.getuid()}"

    @contextmanager
    def lock(self):
        # A readable, read-only parent still supplies a common decision lock.
        if not self.parent.is_dir():
            self.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(self.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            token = _history.set({})
            try:
                yield directory
            finally:
                _history.reset(token)
        finally:
            os.close(directory)

    def available(self):
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        except OSError:
            return False
        return os.access(self.directory, os.R_OK | os.W_OK | os.X_OK)

    def active(self, homes, *, exclude=None, host=None):
        active = []
        recorded = set()
        if host is not None:
            for job in host.active(()):
                if job is not None:
                    home = Path(job["home"])
                    recorded.add(job["home"])
                    # The inherited host lock keeps a slot if its worker dies.
                    # With no local reservation, the child's demand is unknown.
                    if not locked(Admission(home).reservation_path(home)):
                        job = None
                active.append(job)
        try:
            for path in self.directory.glob("lane-*"):
                if locked(path):
                    job = read_record(path)
                    if job and isinstance(job.get("home"), str) and type(job.get("managed")) is bool:
                        if job["home"] not in recorded:
                            active.append(job)
                            recorded.add(job["home"])
                    else:
                        active.append(None)
        except (NotADirectoryError, PermissionError):
            pass
        # A worker or snapshot reader may survive without a reservation (e.g. after
        # a worker dies with inherited lane FDs). Its remaining memory is unknown.
        for home in homes:
            if home != exclude and str(home) not in recorded and locked(home / "lane.lock"):
                active.append(None)
        return active

    def reservation_path(self, home):
        key = hashlib.sha256(os.fsencode(home)).hexdigest()
        return self.directory / f"lane-{key}"

    def reserve(self, home, managed, peak, now, *, overlap_window_s=SHORT_S):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        file = self.reservation_path(home).open("a+")
        try:
            if not try_lock(file):
                raise ValueError(f"queue reservation already held for {home}")
            file.seek(0)
            file.truncate()
            record = dict(home=str(home), managed=managed, bytes=peak, started=now)
            if overlap_window_s != SHORT_S:
                record["overlap_window_s"] = overlap_window_s
            json.dump(record, file)
            file.flush()
        except BaseException:
            file.close()
            raise
        return file


class HostAdmission(Admission):
    """Share managed reservations across all queue parents for this user."""

    def __init__(self):
        self.directory = HOST_RUNTIME / "dark-factory-build-admission"

    @contextmanager
    def lock(self):
        if not self.available():
            raise ValueError(f"managed build admission requires access to {self.directory}")
        with (self.directory / "decision.lock").open("a") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield


def service_peak_bytes(unit):
    """Read the whole service's cgroup peak while the transient unit still exists."""
    try:
        group = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                     if line.startswith("0::"))
        path = Path(group)
        if not path.is_absolute() or path.name != unit or ".." in path.parts:
            return None
        peak = int((Path("/sys/fs/cgroup") / path.relative_to("/") / "memory.peak").read_text())
        return peak if peak > 0 else None
    except (OSError, ValueError, StopIteration):
        return None
