"""Report queue transitions and deliver a terminal receipt outside the build lane."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from dark_factory.file_events import wake_on_change
from dark_factory.work_queue import durable_json, sync_directory
from lane_support import save


REQUEST = "completion-request.json"
RECEIPT = "completion.json"


def configured_hook():
    hook = os.environ.get("PWQ_COMPLETION_HOOK")
    if hook and not (Path(hook).is_absolute() and Path(hook).is_file() and os.access(hook, os.X_OK)):
        raise ValueError("PWQ_COMPLETION_HOOK must be an absolute executable path")
    return hook


def register(job, hook):
    durable_json(job / REQUEST, {"hook": hook})
    # Persist the job directory entry as well as the request inside it.
    sync_directory(job.parent)


def requested_hook(job):
    try:
        request = json.loads((job / REQUEST).read_text())
    except FileNotFoundError:
        return None
    hook = request.get("hook") if isinstance(request, dict) else None
    if not isinstance(hook, str) or not Path(hook).is_absolute():
        raise ValueError(f"{job / REQUEST} has no absolute handler path")
    return hook


def delivered(job):
    try:
        receipt = json.loads((job / RECEIPT).read_text())
    except (FileNotFoundError, ValueError):
        return False
    return (isinstance(receipt, dict) and receipt.get("delivery") == "delivered"
            and receipt.get("id") == job.name)


def blocks_prune(job):
    return (job / REQUEST).exists() and not delivered(job)


def save_result(record, data):
    write = durable_json if (record.parent / REQUEST).is_file() else save
    write(record, data)


def event_for(data):
    return {"event": "pwq-completed", **{k: data[k] for k in (
        "id", "kind", "revision", "state", "exit_code", "resource_group", "ended") if k in data}}


def notify(job, hook, data):
    """Claim the attempt before calling external code, including on ambiguous failure."""
    event = event_for(data)
    receipt = job / RECEIPT
    try:
        with receipt.open("x") as stream:
            json.dump(dict(event, delivery="uncertain"), stream)
    except FileExistsError:
        return
    deliver(receipt, hook, event, save)


def deliver(receipt, hook, event, write):
    try:
        code = subprocess.run([hook], input=json.dumps(event) + "\n", text=True, timeout=5,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"{event['id']}: completion hook delivery uncertain: {error}", file=sys.stderr)
        return False
    write(receipt, dict(event, delivery="delivered" if code == 0 else "failed", returncode=code))
    if code:
        print(f"{event['id']}: completion hook exited {code}", file=sys.stderr)
    return code == 0


def retry(job, hook, result):
    """Serialize delivery with the stop hook; retry ambiguous attempts by job ID."""
    try:
        directory = os.open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if requested_hook(job) != hook or delivered(job):
            return True
        data = result()
        if data is None:  # Systemd may still have the unit, including its stop hook.
            return True
        receipt = job / RECEIPT
        event = event_for(data)
        durable_json(receipt, dict(event, delivery="uncertain"))
        return deliver(receipt, hook, event, durable_json)
    finally:
        os.close(directory)


def await_receipt(wake, deadline):
    # A worker can disappear without updating its receipt. Recheck systemd too.
    remaining = deadline - time.monotonic() if deadline is not None else 15
    if remaining <= 0:
        return False
    wake(min(15, remaining))
    return True


def wait(job, status, terminal, deadline):
    while True:
        with wake_on_change([job / "job.json"]) as wake:
            data = status(job)
            if data["state"] in terminal or not await_receipt(wake, deadline):
                return data


def watch(jobs, status, terminal, timeout):
    pending = dict.fromkeys(jobs)
    deadline = time.monotonic() + timeout if timeout else None
    failed = False
    while pending:
        with wake_on_change(Path(job) / "job.json" for job in pending) as wake:
            for job in list(pending):
                data = status(job)
                state = data["state"]
                observed = (state, data.get("wait_reason"), data.get("admission_wait"),
                            data.get("playtest_active"), data.get("effective_walk_slots"),
                            data.get("admission_policy_version"))
                if observed != pending[job]:
                    print(json.dumps(data), flush=True)
                    pending[job] = observed
                if state in terminal:
                    failed |= state != "passed"
                    del pending[job]
            if pending and not await_receipt(wake, deadline):
                return 2
    return int(failed)
