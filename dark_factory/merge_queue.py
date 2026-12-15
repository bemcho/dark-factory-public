"""Advance one explicitly pinned Git delivery in FIFO order."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select

from . import channel
from .file_events import changes
from .promotion import GIT_OBJECT_ID, _git, _git_layout, reconcile_delivery, verify_delivery
from .registry import RunRegistry, read_run
from .state import RunStore


def validate(plan):
    if set(plan) != {"destination", "target_branch", "entries"}:
        raise ValueError("expected destination, target_branch and entries")
    if (not isinstance(plan["destination"], str) or not Path(plan["destination"]).is_absolute()
            or not isinstance(plan["target_branch"], str) or not plan["target_branch"]):
        raise ValueError("expected absolute destination and target branch")
    if not isinstance(plan["entries"], list) or not plan["entries"]:
        raise ValueError("expected a nonempty merge queue")
    seen = set()
    required = {"run", "task", "identity", "expected_base"}
    for entry in plan["entries"]:
        if (not isinstance(entry, dict) or set(entry) - {"verified_batches"} != required
                or not all(isinstance(entry[k], str) and entry[k] for k in required)
                or not Path(entry["run"]).is_absolute()
                or not all(GIT_OBJECT_ID.fullmatch(entry[key]) for key in ("identity", "expected_base"))):
            raise ValueError("each entry needs an absolute run, task and full identity and expected_base")
        if "verified_batches" in entry:
            batches = entry["verified_batches"]
            if not isinstance(batches, list) or not batches:
                raise ValueError("expected nonempty verified_batches")
            for batch in batches:
                if (not isinstance(batch, dict) or set(batch) != {"group", "job", "revision"}
                        or not all(isinstance(v, str) for v in batch.values())
                        or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", batch[k])
                                   for k in ("group", "job"))
                        or not GIT_OBJECT_ID.fullmatch(batch["revision"])):
                    raise ValueError("expected flow group, job and full verified revision")
        key = entry["run"], entry["task"]
        if key in seen:
            raise ValueError("duplicate merge queue entry")
        seen.add(key)


def check_batch(destination, identity, batch):
    """Check trusted flow evidence in addition to independent delivery approval."""
    group, name, revision = (batch[k] for k in ("group", "job", "revision"))
    path = RunRegistry().root / "flows" / group / "state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    job = state["jobs"][name]
    if (state["group"] != group or job["phase"] != "verified" or job["revision"] != revision
            or job.get("in_flight") or job.get("uncertain_dispatch") or name in state["leases"]
            or state.get("stage_owner") == name or name in state.get("stage_batch", {}).get("members", [])):
        raise ValueError(f"{group}/{name} lacks an idle verified batch at {revision}")
    ids = set()
    for phase, check in zip(("build", "test", "gate", "verify"), job["integration_checks"], strict=True):
        submission, result = check["submission"], check["result"]
        key = submission["id"]
        if (check["phase"] != phase or result["state"] != "passed"
                or submission["revision"] != revision or result["revision"] != revision
                or not re.fullmatch("[0-9a-f]{32}", key) or key in ids or result["id"] != key):
            raise ValueError(f"{group}/{name} invalid {phase} proof for {revision}")
        ids.add(key)
    try:
        _git(Path(destination), "--no-replace-objects", "merge-base", "--is-ancestor", revision, identity)
    except ValueError as exc:
        raise ValueError(f"cannot verify {group}/{name} revision {revision} in candidate") from exc


def advance(plan, apply, deliver, *, watch=False):
    """Use journals as the durable cursor. Never skip an unresolved head."""
    validate(plan)
    for index, entry in enumerate(plan["entries"]):
        head = dict(entry, index=index)
        try:
            root = Path(entry["run"])
            task = read_run(root)["tasks"][entry["task"]]
            status = task["status"]
            if status == "accepted" or (watch and status in {"review", "awaiting-approval"}):
                record = task["spec"]["delivery"] | {"identity": task["attempts"][-1]["candidate"]["identity"]}
            elif status in ("delivering", "blocked", "delivered") and "delivery_record" in task:
                record = task["delivery_record"]
            else:
                raise ValueError(f"task is {status}, waiting for an accepted and approved candidate")
            pins = {key: entry[key] for key in ("identity", "expected_base")}
            pins.update(adapter="git", destination=plan["destination"], target_branch=plan["target_branch"])
            if any(record.get(key) != value for key, value in pins.items()):
                raise ValueError("queue pins differ from approved Git delivery")
            if status in {"review", "awaiting-approval"}:
                return dict(head, status="waiting", reason=status)
            if status == "delivered":
                if not verify_delivery(record | task["receipt"]):
                    raise ValueError("previous delivery no longer verifies")
                continue
            result = reconcile_delivery(record)
            if result["status"] == "blocked" or (status == "blocked" and result["status"] != "delivered"):
                raise ValueError(result.get("reason") or "blocked delivery needs reconciliation")
            if result["status"] == "pending":
                for batch in entry.get("verified_batches", []):
                    check_batch(plan["destination"], entry["identity"], batch)
            if not apply:
                return dict(head, status="ready", operation="reconcile" if result["status"] == "delivered" else "merge")
            receipt = deliver(RunStore(root), entry["task"], expected=record)
            return dict(head, status="delivered", receipt=receipt)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError) as error:
            return dict(head, status="blocked", reason=str(error))
    return {"status": "drained", "count": len(plan["entries"])}


def escalate(plan, result, notify):
    project, lane = notify
    branch = plan["target_branch"]
    reason = " ".join(result["reason"].split())[:500]
    text = (f"Merge queue stopped on {branch[:128]}\n"
            f"Task {result['task'][:128]} · candidate {result['identity']}\n"
            f"Approved base {result['expected_base']}\n{reason}\n"
            "Inspect the pinned run and checkout before resuming. No later entries were attempted.")
    key = hashlib.sha256(json.dumps([plan["destination"], branch, result["run"], text]).encode()).hexdigest()
    return channel.send(project, "df-merge", lane, text, once=key)["id"]


def supervise(path, plan, notify, deliver):
    """Own one fixed plan until drained, changed or blocked. No automatic re-pinning."""
    validate(plan)
    if notify:
        project, lane = notify
        channel._name(project, "project")
        channel.validate_lane(lane)
        if lane == "df-merge":
            raise ValueError("notify a supervisor other than df-merge")
    with locked_plan(path, plan, deliver) as (check_plan, pinned_delivery):
        previous = None
        while True:
            # Only the current head can unblock the queue. Register before reading
            # again so an approval arriving while the controller arms cannot be lost.
            paths = [path]
            if previous:
                paths.append(Path(previous["run"]) / "events.json")
            with changes(paths) as fd:
                check_plan()
                result = advance(plan, True, pinned_delivery, watch=True)
                if result["status"] == "waiting" and result == previous:
                    select.select([fd], [], [])
                    continue
                if result["status"] == "blocked" and notify:
                    result["notice"] = escalate(plan, result, notify)
                print(json.dumps(result), flush=True)
                if result["status"] in {"drained", "blocked"}:
                    return int(result["status"] == "blocked")
                previous = result if result["status"] == "waiting" else None


@contextmanager
def locked_plan(path, plan, deliver):
    """Serialize both standalone and project controllers for the destination."""
    validate(plan)
    def check_plan():
        if json.loads(path.read_text(encoding="utf-8")) != plan:
            raise ValueError("merge plan changed; preview and restart with the authorized plan")

    def pinned_delivery(*args, **kwargs):
        check_plan()
        return deliver(*args, **kwargs)

    git_dir, _ = _git_layout(Path(plan["destination"]))
    with (git_dir / "factory-merge-queue.lock").open("a") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another merge controller owns this checkout") from None
        yield check_plan, pinned_delivery
