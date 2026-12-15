"""Which running attempts have stopped: the worker died, hung, finished unheard, or the journal has gone quiet.

The factory launches nothing, so a worker that never started or died looks exactly like one that is working:
the task stays `running` and nothing says otherwise. This module reads what the journal and a heartbeat say.

**Heartbeat.** A local worker's launcher (`integrations/roadside/df-launch`) calls `heartbeat` every `BEAT_EVERY`
seconds; that writes `<run>/heartbeats/<attempt>.json`. It is a file beside the journal, so beats do not grow it.
`activity_at` is when the worker last produced anything (its log or session file changed). A terminal startup
failure includes `startup_error` and only includes a PID if a process was spawned. From the beat an attempt is:

- `exited`   the worker ended (`exit_code`): check its report or startup error. The task is still `running`.
             A later progress note or the launch's report receipt acknowledges it.
- `gone`     the worker's pid no longer exists and nothing recorded why
- `silent`   the beats stopped (the launcher or the machine is gone) for `BEAT_LATE` seconds
- `finished-lingering` Claude emitted a result but the process is still alive after the idle threshold
- `hung`     the pid lives but nothing was produced for `hung_after` seconds
- `quiet`    no heartbeat on record and no journal event for `stale_after` seconds

A claim or progress event may also carry `"process": {"pid": N, ...}`, which gives `gone` without a heartbeat.
Everything here is read-only: it records nothing and kills nothing.
"""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_STALE_AFTER = 20 * 60
BEAT_EVERY = 3  # a beat is one small file write, so every 3 s is cheap
BEAT_LATE = 10 * BEAT_EVERY  # ten missed beats (30 s): the launcher or the machine is gone
# Measured 2026-12-09 over 375 Claude (stream-json) launches: while a run works, the longest gap between two events
# was 284 s (median per launch 34 s, p90 83 s), so 15 minutes leaves three times the margin. The one gap above
# 15 minutes (1271 s) came after the final `result` event, with the process still waiting on a background task.
HUNG_AFTER = 15 * 60


def process_alive(pid):
    """Whether a local process exists (a process of another user counts as alive)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def parse_time(stamp):
    return datetime.fromisoformat(stamp).astimezone(timezone.utc)


def heartbeat_file(store, attempt_id):
    return store.root / "heartbeats" / f"{attempt_id}.json"


def read_heartbeat(store, attempt_id):
    root = store.root.resolve() / "heartbeats"
    path = root / f"{attempt_id}.json"
    try:
        if path.parent != root or path.resolve() != path or not path.is_file():
            return None
        beat = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None
    return beat if isinstance(beat, dict) else None


def write_heartbeat(store, attempt_id, **fields):
    """Atomically write the attempt's heartbeat; `beat` is now, fields not given keep their last value.

    A different launch or PID starts a fresh record, as does a startup failure without a PID.
    This keeps the earlier process's activity and exit code out of the new record.
    """
    path = heartbeat_file(store, attempt_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    last = read_heartbeat(store, attempt_id) or {}
    new_launch = "launch_id" in fields and fields["launch_id"] != last.get("launch_id")
    new_pid = "pid" in fields and fields["pid"] != last.get("pid")
    failed_spawn = fields.get("startup_error") and fields.get("pid") is None
    if new_launch or new_pid or failed_spawn:
        last = {}
    beat = last | {k: v for k, v in fields.items() if v is not None}
    beat["beat"] = datetime.now(timezone.utc).isoformat()  # full precision: compared with journal times
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
        json.dump(beat, handle)
    os.replace(handle.name, path)
    return beat


def seconds_since(stamp, now):
    return (now - parse_time(stamp)).total_seconds()


def exit_acknowledged(beat, events):
    """A supervisor note or a successful report receipt for this worker acknowledges its exit."""
    if not beat or beat.get("exit_code") is None or "beat" not in beat:
        return False
    ended = parse_time(beat["beat"])
    for event in reversed(events):
        if event["type"] != "progress" or event.get("backfill") or parse_time(event["timestamp"]) <= ended:
            continue
        if isinstance(launch := event.get("launch"), dict):
            if (launch.get("phase") == "end" and launch.get("exit_code") == 0 and launch.get("completion") == "reported"
                    and launch.get("report") and ("launch_id" not in beat or launch.get("id") == beat["launch_id"])):
                return True
        else:
            process = event.get("process")
            if not isinstance(process, dict) or not process.get("launch_id"):
                return True
    return False


def judge(beat, pid, since, now, stale_after, hung_after, *, acknowledged=False):
    """(kind, reason) for an attempt that has stopped, else None."""
    if beat and beat.get("exit_code") is not None:
        if acknowledged:
            return None
        startup_error = beat.get("startup_error")
        if isinstance(startup_error, str) and startup_error:
            return "exited", startup_error
        if beat.get("completion") == "missing-report":
            return "exited", f"worker exited with code {beat['exit_code']} without a nonempty result report"
        return "exited", f"worker exited with code {beat['exit_code']}: collect its report"
    if type(pid) is int and pid > 0 and not process_alive(pid):
        return "gone", f"worker process {pid} is gone"
    if beat and "beat" in beat and seconds_since(beat["beat"], now) >= BEAT_LATE:
        return "silent", f"no heartbeat since {beat['beat']}"
    if beat and beat.get("activity_at") and seconds_since(beat["activity_at"], now) >= hung_after:
        if beat.get("runtime") == "claude" and beat.get("result_seen") is True:
            return "finished-lingering", "Claude emitted a result but the worker is still alive"
        return "hung", f"worker alive but nothing produced since {beat['activity_at']}"
    if not beat and (now - since).total_seconds() >= stale_after:
        return "quiet", f"no journal event since {since.isoformat(timespec='seconds')}"
    return None


def attempt_health(store, state, now=None, stale_after=DEFAULT_STALE_AFTER, hung_after=HUNG_AFTER):
    """Return stalled records and heartbeat fields for each monitored task's current attempt."""
    now = now or datetime.now(timezone.utc)
    found = []
    health = {}
    for task_id, task in state["tasks"].items():
        attempt_id = task.get("current_attempt")
        if task["status"] != "running" or not task.get("writer_pending") or not attempt_id:
            continue
        mine = [event for event in state["events"]
                if event.get("task_id") == task_id and event.get("attempt_id") == attempt_id
                and event["type"] != "queue_job"]
        if not mine:
            continue
        since = max(parse_time(event["timestamp"]) for event in mine)
        process = next((event["process"] for event in reversed(mine) if isinstance(event.get("process"), dict)), None)
        beat = read_heartbeat(store, attempt_id)
        if beat and beat.get("task_id", task_id) != task_id:
            beat = None
        recorded_pid = (process or {}).get("pid")
        try:
            # A failed spawn cannot use a PID from an earlier launch on this attempt.
            pid = (beat or {}).get("pid")
            if not pid and not (beat or {}).get("startup_error"):
                pid = recorded_pid
            verdict = judge(beat, pid, since, now, stale_after, hung_after,
                            acknowledged=exit_acknowledged(beat, mine))
            if verdict is None and beat:
                if beat.get("exit_code") is not None:
                    health[task_id] = {"heartbeat": "stopped", "awaiting_supervisor": True}
                elif "beat" in beat and -BEAT_EVERY <= seconds_since(beat["beat"], now) < BEAT_LATE:
                    health[task_id] = {"heartbeat": "healthy"}
        except (ValueError, TypeError, OverflowError):
            pid = recorded_pid
            verdict = judge(None, pid, since, now, stale_after, hung_after)
        if verdict is None:
            continue
        health[task_id] = {"heartbeat": "stopped" if verdict[0] in {"exited", "gone"} else "unhealthy"}
        attempt = next((a for a in task["attempts"] if a["attempt_id"] == attempt_id), {})
        found.append({"task_id": task_id, "attempt_id": attempt_id, "worker": attempt.get("worker"),
                      "kind": verdict[0], "since": since.isoformat(timespec="seconds"), "pid": pid,
                      "reason": verdict[1]})
    return sorted(found, key=lambda record: record["since"]), health


def stalled_attempts(store, now=None, stale_after=DEFAULT_STALE_AFTER, hung_after=HUNG_AFTER):
    """One record per running attempt that has stopped, oldest first."""
    stalled, _ = attempt_health(store, store.snapshot(), now, stale_after, hung_after)
    return stalled


def with_attention(store, snapshot, stale_after=DEFAULT_STALE_AFTER):
    """Add stalled attempts and current worker heartbeat indicators to a status snapshot."""
    try:
        stalled, health = attempt_health(store, snapshot, stale_after=stale_after)
    except (OSError, ValueError, KeyError, TypeError):
        return snapshot
    if stalled:
        snapshot["attention"] = stalled
    for task_id, fields in health.items():
        snapshot["tasks"][task_id].update(fields)
    return snapshot


def watch_runs(run_dir, stale_after=DEFAULT_STALE_AFTER):
    """The stalled attempts of one run (`run_dir`), or of every registered run when it is None.

    Each record names its run: {"run", ...}. A registered run that cannot be read is skipped.
    """
    from .registry import RunRegistry
    from .state import RunStore

    runs = [Path(run_dir)] if run_dir else [Path(record["path"]) for record in RunRegistry().records()]
    found = []
    for path in runs:
        try:
            found += [{"run": str(path)} | record for record in stalled_attempts(RunStore(path), stale_after=stale_after)]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found
