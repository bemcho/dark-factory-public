"""One overwrite-only supervisor mailbox per running flow."""
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from dark_factory import channel, credit_wait
from dark_factory.work_queue import durable_json

INTERVAL = 5
PENDING_PHASES = {"ready", "review", "repair"}


def channel_address(group, manifest):
    lane = manifest.get("lane")
    return (group.removesuffix(f"-{lane}"), lane) if lane else (group, group)


def idle_refill_id(state, manifest, counts, blocked_jobs, issue):
    """Report a delivered refill still waiting for eligible assignments."""
    if issue or state.get("main_sync") or state.get("stage_owner"):
        return None
    if manifest.get("refill_at") is None or not os.environ.get("DF_REFILL_HOOK"):
        return None
    request = state.get("refill", {})
    if request.get("status") != "delivered" or request.get("ready") != 0 or request.get("replenished"):
        return None
    if any(n for phase, n in counts.items() if phase not in {"verified", "blocked", "ready"}):
        return None
    if any(job.get("uncertain_dispatch") or "in_flight" in job for job in blocked_jobs.values()):
        return None
    jobs = state["jobs"]
    held = sum(bool(job.get("blocked")) and jobs.get(job["name"], {}).get("phase") == "ready"
               for job in manifest["jobs"])
    if counts["ready"] != held:
        return None
    return request.get("id")


def snapshot(state, manifest, blocked_jobs, issue="", *, capacity_stalls=()):
    jobs = state["jobs"]
    manifest_names = {job["name"] for job in manifest["jobs"]}
    counts = Counter(job["phase"] for name, job in jobs.items()
                     if job["phase"] != "blocked"
                     and (job["phase"] not in PENDING_PHASES or name in manifest_names))
    # The first heartbeat can precede the scheduler's initialization of fresh jobs.
    missing = manifest_names - jobs.keys()
    if missing:
        counts["ready"] += len(missing)
    if blocked_jobs:
        counts["blocked"] = len(blocked_jobs)
    pending = sum(counts[phase] for phase in PENDING_PHASES)
    summary = (f"DF {state['group'][:40]} | {counts['working']} work · {counts['reviewing']} review"
               f" · {pending} pending"
               f" · {counts['checking']} check · {counts['stage']} staged · {counts['verify']} awaiting verification"
               f" · {counts['verifying']} verifying"
               f" · {counts['blocked']} blocked · {counts['verified']} verified")
    scheduler = state.get("scheduler", {})
    waits = {name: wait for name, wait in scheduler.get("waiting_jobs", {}).items()
             if name in manifest_names and jobs.get(name, {}).get("phase") == wait["phase"]}
    lane_wait = scheduler.get("lane_wait", "")
    if lane_wait:
        summary += f" | {lane_wait}"
    if waits:
        name, wait = next(iter(waits.items()))
        remaining = f" (+{len(waits) - 1} more)" if len(waits) > 1 else ""
        reason = wait["reason"]
        if note := wait.get("hold_note"):
            reason += f" · {note}"
        summary += f" | {name}: {reason}{remaining}"
    blockers = Counter()
    owner = state.get("stage_owner")
    for job in blocked_jobs.values():
        reason = job.get("reason", "")
        if owner and state.get("stage_batch"):
            reason = reason.removeprefix(f"{owner}: ")
        if reason.startswith(("pwq failed", "pwq interrupted")):
            blockers["queue"] += 1
            continue
        blockers["draft" if reason.startswith("worktree is not clean:") else
                 "verdict" if "structured PASS" in reason else
                 "limit" if "limit reached" in reason else "other"] += 1
    if blockers:
        summary += " | " + " ".join(f"{n} {key}" for key, n in sorted(blockers.items()))
    if capacity_stalls:
        summary += f" | {len(capacity_stalls)} Codex capacity stalled"
    if state.get("stage_owner"):
        summary += " | " + state["stage_owner"][:40]
    main_sync = state.get("main_sync")
    if main_sync:
        summary += f" | main sync waiting on {state['target']}: {main_sync['reason']}"
    if issue:
        summary += " | " + issue
    refill_id = idle_refill_id(state, manifest, counts, blocked_jobs, issue)
    if refill_id:
        summary += " | refill delivered, awaiting assignments"
    try:
        unread = channel.unread_count(*channel_address(state["group"], manifest))
    except channel.ChannelError:
        unread = 0
    try:
        credits = credit_wait.status(*channel_address(state["group"], manifest), timeout=0)
    except channel.ChannelError:
        credits = []
    for row in credits[:3]:
        label = "reset estimate" if row["estimate"] else "reported reset"
        when = time.strftime("%d/%m %H:%M %Z", time.localtime(row["reset"]))
        suffix = " awaiting acknowledgement" if row["notice"] else ""
        summary += f" | {row['scope']} credit {label} {when}{suffix}"
    if unread:
        summary += f" | {unread} unread"
    return dict(event="heartbeat", group=state["group"], cap=manifest["cap"],
                manifest_job_ids=sorted(manifest_names), upstream=scheduler.get("upstream", {}),
                counts=dict(counts), blockers=dict(blockers), capacity_stalled_jobs=list(capacity_stalls),
                main_sync=main_sync, credit_waits=credits, waiting_jobs=waits, lane_wait=lane_wait,
                idle_refill_id=refill_id, summary=summary)


def mailbox_identity(path, written=None):
    """Detect removal, replacement and in-place edits without opening a foreign file."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    # Rename can change ctime. Check the stable fields against our private
    # file first, then use ctime to catch later edits, even with restored mtime.
    if written is not None and (not os.path.samestat(info, written)
                                or info.st_size != written.st_size
                                or info.st_mtime_ns != written.st_mtime_ns):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


def deliver(path, event, hook):
    written = durable_json(path, event, capture_stat=True)
    identity = mailbox_identity(path, written)
    if hook:
        if not Path(hook).is_absolute():
            raise ValueError("DF_HEARTBEAT_HOOK must be absolute")
        subprocess.run([hook], input=json.dumps(event), text=True, timeout=2, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return identity


@contextmanager
def publisher(path, event):
    stop = threading.Event()
    wake = threading.Event()
    latest = (time.monotonic(), event)
    hook = os.environ.get("DF_HEARTBEAT_HOOK")

    def update(event):
        nonlocal latest
        latest = (time.monotonic(), event)
        wake.set()

    def publish():
        failed = False
        deadline = 0
        published = None
        while True:
            wake.clear()
            if stop.is_set():
                return
            start = time.monotonic()
            updated, event = latest
            periodic = start >= deadline
            if periodic:
                deadline = start + INTERVAL
            beat = event | {"timestamp": int(time.time())}
            slow = start - updated > 3 * INTERVAL
            if slow:
                beat["summary"] += " | slow scheduler"
                beat["idle_refill_id"] = None
                beat["blocked_stage_id"] = None
            try:
                # A scheduler event checks the last atomic write even if the
                # state is unchanged. Never read a replaced mailbox or symlink.
                if periodic or published is None or published != (event, slow, mailbox_identity(path)):
                    identity = deliver(path, beat, hook if periodic else None)
                    published = (event, slow, identity) if identity else None
                    failed = False
            except (OSError, ValueError, subprocess.SubprocessError):
                if not failed:
                    print("df-flow: supervisor heartbeat delivery failed", file=sys.stderr, flush=True)
                failed = True
                published = None
            wake.wait(max(0, deadline - time.monotonic()))

    thread = threading.Thread(target=publish, daemon=True)
    thread.start()
    try:
        yield update
    finally:
        stop.set()
        wake.set()
        thread.join(timeout=3)


def follow(path, watch, stopping):
    while not stopping():
        try:
            event = json.loads(path.read_text())
            stale = abs(time.time() - event["timestamp"]) > 3 * INTERVAL
            print(event["summary"] + (" | stale" if stale else ""), flush=True)
        except (OSError, ValueError, TypeError, KeyError):
            print("DF heartbeat unavailable", flush=True)
            stale = True
        if not watch:
            return int(stale)
        time.sleep(INTERVAL)
    return 0
