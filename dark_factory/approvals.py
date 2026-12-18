"""Owner scope requests and durable decisions in the project channel."""
import json
import re
import time
from uuid import uuid4

from . import channel

MAX_PATH_BYTES = 16 * 1024


def _connection(project, **kwargs):
    # Reserve room for the scope, decision note and identifiers alongside the paths.
    return channel._connection(project, row_limit=MAX_PATH_BYTES + 4096, **kwargs)


_SCHEMA = """CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, sender TEXT NOT NULL, lane TEXT NOT NULL, job TEXT NOT NULL,
    revision TEXT NOT NULL, paths TEXT NOT NULL, scope TEXT NOT NULL, issued REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', decided REAL, note TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID"""


def _record(project, row):
    return {**dict(row), "project": project, "paths": json.loads(row["paths"])}


def _literal(text, limit):
    channel.validate_text(text)
    if len(text.encode()) > limit or any(not c.isprintable() and c != "\n" for c in text):
        raise channel.ChannelError(f"expected printable text up to {limit} bytes")


def request(project, sender, lane, job, key, revision, paths, scope):
    channel.validate_lane(sender)
    channel.validate_lane(lane)
    channel._name(job, "job")
    channel._name(key, "approval key")
    if sender not in (lane, channel.PROJECT_OWNER, "df-maintenance"):
        raise channel.ChannelError("request scope for your own lane")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise channel.ChannelError("full Git revision required")
    _literal(scope, 1500)
    if not paths or any(not path.isprintable() or path.strip() != path or
                        any(part in ("", ".", "..") for part in path.split("/"))
                        or any(c in path for c in "\\*?[]") for path in paths):
        raise channel.ChannelError("list exact repository-relative paths")
    encoded = json.dumps(sorted(set(paths)), ensure_ascii=False)
    if len(encoded.encode()) > MAX_PATH_BYTES:
        raise channel.ChannelError(f"encoded approval paths exceed {MAX_PATH_BYTES} UTF-8 bytes")
    ident = channel._notice_id(project, sender, lane, "approval/" + key)
    with _connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        old = db.execute("SELECT * FROM approvals WHERE id=?", (ident,)).fetchone()
        if old:
            if (old["job"], old["revision"], old["paths"], old["scope"]) != (job, revision, encoded, scope):
                raise channel.ChannelError("approval key already used with different details")
            return _record(project, old)
        if db.execute("SELECT 1 FROM approvals WHERE job=? AND status='pending'", (job,)).fetchone():
            raise channel.ChannelError("approval already pending for this job")
        db.execute("""INSERT INTO approvals(id,sender,lane,job,revision,paths,scope,issued)
                      VALUES(?,?,?,?,?,?,?,?)""",
                   (ident, sender, lane, job, revision, encoded, scope, time.time()))
        return _record(project, db.execute("SELECT * FROM approvals WHERE id=?", (ident,)).fetchone())


def listing(project, include_closed=False, *, ident=None, timeout=5):
    with _connection(project, timeout=timeout) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='approvals'").fetchone():
            return []
        query = "SELECT * FROM approvals"
        if ident is not None:
            return [_record(project, row) for row in db.execute(query + " WHERE id=?", (ident,))]
        if not include_closed:
            query += " WHERE status='pending'"
        return [_record(project, row) for row in db.execute(query + " ORDER BY issued")]


class Conflict(channel.ChannelError):
    """The displayed request is no longer actionable."""


def finish(project, ident, status, note, *, actor=None, expected=None):
    """Resolve the displayed record once, together with both channel notices."""
    if note:
        _literal(note, 500)
    if actor is None:
        if status not in ("approved", "declined") or expected is None:
            raise channel.ChannelError("dashboard decision required")
    elif status != "withdrawn":
        raise channel.ChannelError("agents can only withdraw requests")
    with _connection(project, write=True) as db:
        row = db.execute("SELECT * FROM approvals WHERE id=?", (ident,)).fetchone() if db else None
        if not row or row["status"] != "pending":
            raise Conflict("Request already closed or missing. Refresh the inbox.")
        if actor is not None and actor not in (row["sender"], row["lane"], channel.PROJECT_OWNER):
            raise channel.ChannelError("unrelated lane")
        if actor is None and _record(project, row) != expected:
            raise Conflict("Scope changed. Review the current request.")
        now = time.time()
        db.execute("UPDATE approvals SET status=?, note=?, decided=? WHERE id=?", (status, note, now, ident))
        result = _record(project, db.execute("SELECT * FROM approvals WHERE id=?", (ident,)).fetchone())
        if actor is None:
            header = (f"Owner {status} {project} / {row['lane']} / {row['job']} at {row['revision']}. "
                       f"Verify receipt with df-channel --project {project} --lane YOUR_LANE approvals --id {ident}. "
                       "Only an approved receipt grants the listed scope once. Recheck pin, ownership, leases "
                       "and scheduling with the lead. Keep holds, checks and independent review intact.\n")
            details = f"\nScope: {row['scope']}\nOwner note: {note or '—'}"
            message = header + f"Files: {', '.join(result['paths'])}" + details
            if len(message.encode()) > channel.MAX_TEXT_BYTES:
                message = header + f"Files: {len(result['paths'])} exact paths (see receipt)" + details
            channel.validate_text(message)
            for recipient in {row["lane"], channel.PROJECT_OWNER}:
                db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
                           (uuid4().hex, "df-dashboard", recipient, message, int(now)))
        return result
