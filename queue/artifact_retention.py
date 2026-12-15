"""Reclaim superseded, queue-owned executable copies from completed jobs."""
from contextlib import contextmanager
import fcntl
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from build_admission import Admission, HostAdmission, locked, read_record
from queue_lanes import lane_homes

KEEP_DAYS = 0
PRUNE_PROTECTION_SECONDS = 86400
AGENT_BRANCH = re.compile(r"integration-agent[1-9][0-9]*")
JOB_ID = re.compile(r"[0-9a-f]{32}")
GIT_REVISION = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
BUILD_KINDS = ("build", "verify", "walk")
TERMINAL_STATES = ("passed", "failed", "interrupted")
LOG_SUFFIXES = {".log", ".jsonl", ".json", ".txt", ".csv"}


def records(homes):
    for home in homes:
        for record in home.glob("*/job.json"):
            entry = record.parent
            if not JOB_ID.fullmatch(entry.name) or entry.is_symlink() or record.is_symlink():
                continue
            job = read_record(record)
            if not job or job.get("id") != entry.name:
                continue
            common, revision = job.get("common"), job.get("revision")
            if (isinstance(common, str) and Path(common).is_absolute()
                    and isinstance(revision, str) and GIT_REVISION.fullmatch(revision)):
                yield entry, job


def executable_copies(entry, job, *, include_evidence=False):
    driver = job.get("driver", "roadside")
    evidence = []
    if driver == "roadside":
        paths = ["roadside-picnic"] if job.get("binary_sha256") else []
        base = entry
    elif driver == "commands":
        phases = job.get("phases")
        build = phases.get("build") if isinstance(phases, dict) else None
        paths = build.get("keep") if isinstance(build, dict) else None
        base = entry / "out"
        if not include_evidence and isinstance(phases, dict):
            for phase, config in phases.items():
                keep = config.get("keep") if phase != "build" and isinstance(config, dict) else None
                if not isinstance(keep, list):
                    continue
                for pattern in keep:
                    if isinstance(pattern, str) and pattern and not Path(pattern).is_absolute():
                        pattern = pattern.rstrip("/")
                        if ".." not in Path(pattern).parts and pattern:
                            evidence.append(pattern + "/*" if pattern.endswith("**") else pattern)
    else:
        return
    if not isinstance(paths, list):
        return
    for name in paths:
        if not isinstance(name, str) or any(char in name for char in "*?["):
            continue
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() in LOG_SUFFIXES:
            continue
        path = base / relative
        try:
            if any(path in base.glob(pattern) for pattern in evidence):
                continue
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_mode & 0o111 and info.st_uid == os.getuid()
                    and path.resolve(strict=True) == path):
                yield path
        except (OSError, RuntimeError, ValueError):
            continue


def scope(job):
    checkout, branch = job.get("checkout"), job.get("checkout_branch")
    group, link = job.get("resource_group"), job.get("task_link")
    run = link.get("run_dir") if isinstance(link, dict) else None
    if (not isinstance(checkout, str) or not Path(checkout).is_absolute()
            or (branch is not None and (not isinstance(branch, str) or not branch))
            or (group is not None and not isinstance(group, str))
            or (link is not None and (not isinstance(run, str) or not Path(run).is_absolute()))):
        return None
    # Physical queues, individual checkouts and run IDs are transient.
    lane = branch if branch and AGENT_BRANCH.fullmatch(branch) else "shared"
    project = group or Path(job["common"]).parent.name
    if lane != "shared":
        project = project.removesuffix(lane.removeprefix("integration"))
    return job["common"], project, lane


def matches_receipt(path, job, entry):
    """Check a replacement once, only when it would displace another copy."""
    if job.get("driver") == "commands":
        if "executable_sha256" not in job:
            return True  # Historic receipts only recorded paths.
        digests = job["executable_sha256"]
        relative = str(path.relative_to(entry / "out"))
        expected = digests.get(relative) if isinstance(digests, dict) else None
    else:
        expected = job.get("binary_sha256")
    try:
        with path.open("rb") as binary:
            return hashlib.file_digest(binary, "sha256").hexdigest() == expected
    except OSError:
        return False


def pin_reason(entry, job, homes):
    """Return why a revision is protected, or None for a proven lost worker."""
    home = entry.parent
    unit = f"roadside-queue-{entry.name}.service"
    if (job.get("state") not in ("queued", "running") or job.get("unit") != unit
            or job.get("job") != str(entry) or job.get("task_link") is not None):
        return "linked or incomplete receipt"
    if job.get("playtest_active") or any(entry.glob("playtest-*")):
        return "playtest or scratch still present"
    execution = job.get("execution_home", str(home))
    target = next((path for path in homes if str(path) == execution), None)
    if target is None:
        return "unknown execution lane"
    # Submission holds submit.lock from before publishing the unique job ID
    # until systemd-run returns. Check after reading the receipt and before
    # asking systemd. Never hold up a submission while querying the user bus.
    submit = home / "submit.lock"
    if not submit.is_file() or submit.is_symlink() or locked(submit):
        return "submission in progress or lock unavailable"
    if (locked(target / "lane.lock") or locked(Admission(target).reservation_path(target))
            or locked(HostAdmission().reservation_path(target))):
        return "execution lane leased"
    try:
        state = subprocess.check_output(
            ["systemctl", "--user", "show", unit, "-p", "LoadState", "--value"],
            text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        return "unit lookup unavailable"
    if state != "not-found":
        return "unit loaded" if state == "loaded" else "unit state uncertain"
    if read_record(entry / "job.json") != job:
        return "receipt changed during lookup"
    return None


def inventory(homes, *, include_evidence=False, explain=False):
    artifacts, in_use, verified = [], set(), {}
    homes = tuple(homes)
    for entry, job in records(homes):
        state, ended = job.get("state"), job.get("ended")
        if state not in TERMINAL_STATES or job.get("playtest_active") is True:
            reason = pin_reason(entry, job, homes)
            if reason:
                in_use.add((job["common"], job["revision"]))
            if explain:
                decision = f"protected ({reason})" if reason else "stale pin ignored (unit absent)"
                print(f"pwq: {job['id']} revision {job['revision'][:12]} {decision}", file=sys.stderr)
            continue
        lane = scope(job)
        if (lane is None or job.get("kind") not in BUILD_KINDS
                or type(ended) not in (float, int) or not 0 <= ended < math.inf
                or job.get("driver", "roadside") not in ("commands", "roadside")):
            continue
        passed = state == "passed"
        if passed and (type(job.get("exit_code")) is not int or job["exit_code"] != 0):
            continue
        pin = (lane, job["revision"], job.get("resource_group"))
        if passed and job["kind"] in ("verify", "walk"):
            verified[pin] = max((ended, entry), verified.get(pin, (ended, entry)))
        for path in executable_copies(entry, job, include_evidence=include_evidence):
            artifacts.append((path, job, pin, entry))

    return artifacts, in_use, verified


def copy_rank(job, proof):
    return proof is not None and proof[0] >= job["ended"], job["ended"], job["id"]


def prune_protections(home, now, *, explain=False):
    """Select recent lane winners and the receipts needed to establish verification."""
    artifacts, in_use, verified = inventory(lane_homes(home).values(), include_evidence=True, explain=explain)
    cutoff = now - PRUNE_PROTECTION_SECONDS
    candidates, protected = {}, {}
    for path, job, pin, entry in artifacts:
        if (job["common"], job["revision"]) in in_use:
            protected.setdefault(entry, set()).add(path)
        if job["state"] == "passed":
            candidates.setdefault((pin[0], path.name), []).append((path, job, pin, entry))
    for copies in candidates.values():
        for path, job, pin, entry in sorted(
                copies, key=lambda copy: copy_rank(copy[1], verified.get(copy[2])), reverse=True):
            proof = verified.get(pin)
            ranked = copy_rank(job, proof)
            if not matches_receipt(path, job, entry):
                continue
            if (proof[0] if ranked[0] else job["ended"]) > cutoff:
                protected.setdefault(entry, set()).add(path)
                if ranked[0]:
                    protected.setdefault(proof[1], set())
            break
    return protected, in_use


def obsolete(homes, cutoff, *, explain=False):
    """Choose one verified executable per development lane across all queue homes."""
    artifacts, in_use, verified = inventory(homes, explain=explain)
    candidates, winners = [], {}
    for path, job, pin, entry in artifacts:
        lane, revision, _ = pin
        # A project may ship several executables. Never replace one with a different tool.
        key = (lane, path.name)
        if job["state"] == "passed":
            rank = copy_rank(job, verified.get(pin))
            if key not in winners or rank > winners[key][0]:
                winners[key] = rank, path, job, entry
        if job["ended"] <= cutoff and (job["common"], revision) not in in_use:
            candidates.append((key, path))
    checked = {}
    for key, path in candidates:
        if key not in winners or winners[key][1] == path:
            continue
        if key not in checked:
            checked[key] = matches_receipt(*winners[key][1:])
        if checked[key]:
            yield path


def running_executables():
    """Capture process executable identities for older unleased launch commands."""
    running = set()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            info = (proc / "exe").stat()
        except OSError:
            continue
        running.add((info.st_dev, info.st_ino))
    return running


@contextmanager
def claim_copy(path, running):
    """Hold an exclusive lease on an unchanged, idle executable."""
    fd = None
    info = None
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            opened = os.fstat(fd)
            inode = (opened.st_dev, opened.st_ino)
            current = path.lstat()
            if (inode not in running and stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1
                    and opened.st_uid == os.getuid() and opened.st_mode & 0o111
                    and inode == (current.st_dev, current.st_ino) and path.resolve(strict=True) == path):
                info = opened
        except (OSError, RuntimeError):
            pass
        yield info
    finally:
        if fd is not None:
            os.close(fd)


def remove_copy(path, running, dry_run):
    with claim_copy(path, running) as info:
        if info is None:
            return None
        try:
            if not dry_run:
                path.unlink()
        except OSError:
            return None
        return info.st_blocks * 512


def sweep(home, cutoff, dry_run):
    paths = list(obsolete(lane_homes(home).values(), cutoff, explain=dry_run))
    running = running_executables() if paths else set()
    sizes = [size for path in paths if (size := remove_copy(path, running, dry_run)) is not None]
    verb = "would reclaim" if dry_run else "reclaimed"
    return f"{verb} {len(sizes)} obsolete executable copies ({sum(sizes) / 2**30:.2f} GiB allocated)"


@contextmanager
def maintenance(home, dry_run):
    if dry_run:
        yield True
        return
    marker = home.parent / ".pwq-artifact-retention.lock"
    fd = os.open(marker, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("artifact maintenance lock must be an owned regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def reclaim(home, days=KEEP_DAYS, *, dry_run=False):
    """Serialize sweeps across sibling queue homes."""
    if not math.isfinite(days) or days < 0:
        raise ValueError("artifact retention days must be finite and nonnegative")
    cutoff = time.time() - days * 86400
    with maintenance(home, dry_run) as acquired:
        if not acquired:
            return "artifact maintenance already running"
        return sweep(home, cutoff, dry_run)
