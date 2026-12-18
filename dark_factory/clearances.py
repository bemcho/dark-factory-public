"""Track scheduling notices independently of acknowledgements and job approvals."""
import re
import time
from uuid import uuid4

from . import channel

_SCHEMA = """CREATE TABLE IF NOT EXISTS clearances (
    id TEXT PRIMARY KEY REFERENCES messages(id), lane TEXT NOT NULL, job TEXT NOT NULL,
    status TEXT NOT NULL, note TEXT NOT NULL, issued REAL NOT NULL
) WITHOUT ROWID"""
_QUERY = """SELECT c.*, m.created, EXISTS(
    SELECT 1 FROM acknowledgements a WHERE a.message=m.seq AND a.lane=c.lane
) AS acknowledged FROM clearances c JOIN messages m ON m.id=c.id"""


def issue(project, sender, lane, job, key, note):
    if sender != channel.PROJECT_OWNER or lane == sender:
        raise channel.ChannelError("the project lead schedules a different lane")
    channel.validate_lane(lane)
    channel._name(job, "job")
    channel._name(key, "clearance key")
    channel.validate_text(note)
    ident = channel._notice_id(project, sender, lane, "clearance/" + key)
    text = (f"Scheduling clearance for {job}. Recheck scope and leases before dispatch. "
            f"No change to approvals or holds. If blocked, report with clearance-close {ident} REASON.\n{note}")
    channel.validate_text(text)
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        old = db.execute(_QUERY + " WHERE c.id=?", (ident,)).fetchone()
        if old:
            if old["job"] != job or db.execute("SELECT text FROM messages WHERE id=?", (ident,)).fetchone()[0] != text:
                raise channel.ChannelError("clearance key already used with different details")
            return dict(old)
        if db.execute("SELECT 1 FROM clearances WHERE lane=? AND job=? AND status='pending'", (lane, job)).fetchone():
            raise channel.ChannelError("clearance already pending for this job")
        issued = time.time()
        db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
                   (ident, sender, lane, text, int(issued)))
        db.execute("INSERT INTO clearances VALUES(?,?,?,'pending','',?)", (ident, lane, job, issued))
        return dict(db.execute(_QUERY + " WHERE c.id=?", (ident,)).fetchone())


def listing(project, include_closed=False, *, timeout=5):
    with channel._connection(project, timeout=timeout) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clearances'").fetchone():
            return []
        where = "" if include_closed else " WHERE c.status='pending'"
        return [dict(row) for row in db.execute(_QUERY + where + " ORDER BY m.seq")]


def finish(project, ident, note, *, actor=None):
    """Only supervision records execution. An operator can report a stop instead."""
    channel.validate_text(note)
    if not isinstance(ident, str) or not channel._ID.fullmatch(ident):
        raise channel.ChannelError("invalid clearance ID")
    with channel._connection(project, write=True) as db:
        row = db.execute(_QUERY + " WHERE c.id=?", (ident,)).fetchone() if db else None
        if not row or actor not in (None, row["lane"], channel.PROJECT_OWNER):
            raise channel.ChannelError("unknown clearance or unrelated lane")
        status = "started" if actor is None else "closed"
        if row["status"] != "pending":
            if actor is None or (row["status"], row["note"]) == (status, note):
                return dict(row)
            raise channel.ChannelError("clearance already resolved")
        if actor is not None:
            to = channel.PROJECT_OWNER if actor == row["lane"] else row["lane"]
            text = f"Scheduling clearance {ident} closed for {row['job']}. {note}"
            channel.validate_text(text)
            db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
                       (uuid4().hex, actor, to, text, int(time.time())))
        db.execute("UPDATE clearances SET status=?, note=? WHERE id=?", (status, note, ident))
        return dict(db.execute(_QUERY + " WHERE c.id=?", (ident,)).fetchone())


def confirm_standalone(project, actor, ident, receipt, group, run, launch):
    """Record an already observed start. Never dispatch or change approval or leases."""
    from pathlib import Path
    from . import approvals
    from .registry import RunRegistry, read_run, run_identity

    if actor != channel.PROJECT_OWNER:
        raise channel.ChannelError("only the project lead can match a standalone start")
    channel._name(group, "group")
    if not channel._ID.fullmatch(launch):
        raise channel.ChannelError("invalid launch ID")
    try:
        row, = (r for r in listing(project) if r["id"] == ident)
        approval, = approvals.listing(project, ident=receipt)
        record, = (r for r in RunRegistry().records() if r["id"] == run)
        path = Path(record["path"])
        checks = {
            "approval.status": approval["status"] == "approved",
            "approval.lane": approval["lane"] == row["lane"],
            "approval.job": approval["job"] == row["job"],
            "approval.decided": approval["decided"] <= row["issued"],
            "run.id": run_identity(path) == run,
            "registry.project_group": record["project_group"]["id"] == group,
        }
        failed = [field for field, matches in checks.items() if not matches]
        if failed:
            raise channel.ChannelError("standalone mismatch: " + ", ".join(failed))
        journal = read_run(path)
        spec = journal["project"]
        task, = spec["tasks"]
        checks = {
            "project.id": spec["id"] == record["project_id"],
            "project.group": spec["project_group"]["id"] == group,
            "outcome.receipt": re.findall(r"\b[0-9a-f]{32}\b", spec["outcome"]) == [receipt],
            "task.id": task["id"] == row["job"],
            "inputs.base_commit vs approval.revision": spec["inputs"]["base_commit"] == approval["revision"],
            "delivery.expected_base vs approval.revision": task["delivery"]["expected_base"] == approval["revision"],
        }
        failed = [field for field, matches in checks.items() if not matches]
        if failed:
            raise channel.ChannelError("standalone mismatch: " + ", ".join(failed))
        if not _observed_start(journal["events"], task, launch, row["issued"], time.time()):
            raise channel.ChannelError("standalone mismatch: worker start or process evidence")
    except channel.ChannelError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
        raise channel.ChannelError("pending clearance, approval or standalone start evidence mismatch") from error
    return finish(project, ident, f"Standalone {group} run {run} worker {launch} receipt {receipt}")


def _observed_start(events, task, launch, issued, now):
    from .state import launch_observation
    from .watch import parse_time

    attempt = started = None
    for event in events:
        if event.get("task_id") != task["id"]:
            continue
        stamp = parse_time(event["timestamp"]).timestamp()
        if event["type"] == "claim":
            if attempt or not issued < stamp <= now or event["workspace"] != task["workspace"]:
                return False
            attempt = event["attempt_id"]
            claimed = stamp
        if not attempt or event.get("attempt_id") != attempt or event["type"] != "progress":
            continue
        observation = launch_observation(event)
        if observation.get("role") == "worker":
            if (observation["id"] != launch or observation["phase"] != "start"
                    or observation["cwd"] != task["workspace"] or not claimed <= stamp <= now):
                return False
            started = stamp
            continue
        process = event.get("process")
        if (started is not None and started <= stamp <= now and isinstance(process, dict)
                and process.get("launch_id") == launch and type(process.get("pid")) is int
                and process["pid"] > 0):
            return True
    return False
