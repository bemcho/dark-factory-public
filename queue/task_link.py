"""Bind a native queue job to a Dark Factory attempt and retain its result."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time

from completion import save_result

# Load the factory and run locator from the queue's installation, never the
# submitting checkout. A phase's project commands run only in the lane.
FACTORY = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(FACTORY), str(FACTORY / "integrations/roadside")]
import df_common as df
from dark_factory.registry import read_run
from dark_factory.state import RunStore, require
from dark_factory.work_queue import TERMINAL, pin_task


def bind(name, number):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name), "Invalid Dark Factory task name")
    require(re.fullmatch(r"[1-9][0-9]*", number), "Dark Factory attempt must be a positive integer")
    attempt = f"{name}-attempt-{number}"
    folder = df.run_folder(name)
    run_dir = (folder / "run").resolve()
    require(run_dir == df.DOCS.resolve() / folder.name / "run",
            "Dark Factory run must be a regular run directory under DF_DOCS")
    return {"run_dir": str(run_dir), "task_id": name, "attempt_id": attempt}


def event_for(data, outcome):
    job = data["id"]
    detail = f"PWQ {data['kind']} {job} at {data['revision']}: {outcome}"
    if data.get("error"):
        detail += f" ({data['error']})"
    link = data["task_link"]
    return {"type": "queue_job", "task_id": link["task_id"], "attempt_id": link["attempt_id"],
            "job_id": job, "phase": data["kind"], "revision": data["revision"],
            "checkout": data["checkout"], "log": data["log"], "outcome": outcome, "message": detail,
            **{key: data[key] for key in ("exit_code", "error") if key in data}}


@contextmanager
def submission_lock(link, checkout, revision, common):
    store = RunStore(Path(link["run_dir"]))
    require(store.journal.is_file(), "Run journal is unavailable")
    with store._locked():
        state = read_run(store.root)
        pinned = pin_task(state, link["task_id"], link["attempt_id"])
        require(pinned == (str(checkout), revision, common),
                "Submit from the claimed Dark Factory task worktree at its current revision")

        def submitted(data):
            store._commit(state, event_for(data, "submitted"))

        yield submitted


def finish(job, state, error, **details):
    """Use the driver's result when present, otherwise retain why the unit stopped."""
    record = job / "job.json"
    with (job / "task-result.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = json.loads(record.read_text())
        link = data["task_link"]
        unfinished = data["state"] not in TERMINAL
        if unfinished:
            data.update(state=state, ended=time.time(), error=error, **details)
        if unfinished or data.get("playtest_active") is True:
            if "playtest_active" in data:
                data["playtest_active"] = False
            save_result(record, data)
        store = RunStore(Path(link["run_dir"]))
        task = read_run(store.root)["tasks"].get(link["task_id"], {})
        attempt = next((a for a in task.get("attempts", []) if a["attempt_id"] == link["attempt_id"]), {})
        previous = attempt.get("queue_jobs", {}).get(data["id"])
        require(previous is not None, f"Dark Factory submission missing for PWQ job {data['id']}")
        if previous["outcome"] == "submitted":
            store.append(event_for(data, data["state"]))
        return data


def service_stopped(job):
    result = os.environ.get("SERVICE_RESULT", "unknown")
    status = os.environ.get("EXIT_STATUS", "")
    exit_code = int(status) if os.environ.get("EXIT_CODE") == "exited" and status.isascii() and status.isdecimal() else 0
    reason = ", ".join(filter(None, (result, status)))
    error = f"queue service stopped before recording a result ({reason})"
    failed = exit_code or result in ("exit-code", "resources", "protocol")
    details = {"exit_code": exit_code} if exit_code else {}
    finish(job, "failed" if failed else "interrupted", error, **details)
