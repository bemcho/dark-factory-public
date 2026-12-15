"""Durable credit reset reminders, independent of the affected agent."""
from datetime import datetime, timezone
import time
from uuid import uuid4

from . import channel

SHORT_WAIT = 30 * 60
ACK_GRACE = 10 * 60
SENDER = "df-credit"
_SCHEMA = """CREATE TABLE IF NOT EXISTS credit_wait (
        id TEXT PRIMARY KEY, lane TEXT NOT NULL, scope TEXT NOT NULL, reset INTEGER NOT NULL,
        backup TEXT, estimate INTEGER NOT NULL, contacted INTEGER NOT NULL,
        notice TEXT, sent INTEGER, UNIQUE(lane, scope)
    )"""


def _notice(db, recipient, text, now):
    ident = uuid4().hex
    db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
               (ident, SENDER, recipient, text, now))
    return ident


def _backup(db, row, reason, now):
    _notice(db, row["backup"],
            f'{row["lane"]}/{row["scope"]} • {reason}. Check the flow and contact the owner. '
            'Coordinate cover only after confirming the writer has stopped and ownership '
            'has been released. This request grants no assignment or approval.', now)


def schedule(project, lane, scope, until, backup=None, estimate=False, *, replace_estimate=False):
    channel.validate_lane(lane)
    channel._name(scope, "scope")
    if backup is not None:
        channel.validate_lane(backup)
    if lane == SENDER or backup in (lane, SENDER):
        raise channel.ChannelError("use distinct owner and backup lanes, excluding df-credit")
    try:
        date = datetime.fromisoformat(until)
        if date.tzinfo is None or date.microsecond:
            raise ValueError
        reset = int(date.timestamp())
    except (ValueError, OverflowError, OSError) as exc:
        raise channel.ChannelError("use ISO 8601 with UTC offset and whole seconds") from exc
    now = int(time.time())
    if reset <= now:
        raise channel.ChannelError("reset must be in the future")
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        old = db.execute("SELECT * FROM credit_wait WHERE lane=? AND scope=?", (lane, scope)).fetchone()
        if old and replace_estimate:
            if not old["estimate"] or old["notice"]:
                return dict(old)
            db.execute("DELETE FROM credit_wait WHERE id=?", (old["id"],))
            old = None
        if old:
            if (old["reset"], old["backup"], old["estimate"]) == (reset, backup, estimate):
                return dict(old)
            raise channel.ChannelError("existing credit wait must be cleared by ID first")
        ident = uuid4().hex
        cover = bool(backup and not estimate and reset - now > SHORT_WAIT)
        db.execute("""INSERT INTO credit_wait(id,lane,scope,reset,backup,estimate,contacted)
                      VALUES(?,?,?,?,?,?,?)""", (ident, lane, scope, reset, backup, estimate, cover))
        row = db.execute("SELECT * FROM credit_wait WHERE id=?", (ident,)).fetchone()
        if cover:
            _backup(db, row, f"reported credit limit until {date.isoformat()}", now)
        return dict(row)


def clear(project, lane, ident):
    channel.validate_lane(lane)
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        if not db.execute("DELETE FROM credit_wait WHERE lane=? AND id=?", (lane, ident)).rowcount:
            raise channel.ChannelError("unknown credit wait for lane")
    return {"id": ident}


def status(project, lane, *, timeout=5):
    channel.validate_lane(lane)
    with channel._connection(project, timeout=timeout) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='credit_wait'").fetchone():
            return []
        return [dict(row) for row in db.execute(
            "SELECT * FROM credit_wait WHERE lane=? ORDER BY reset", (lane,))]


def process(project):
    """Any project relay can deliver. Commit the notice and its receipt together."""
    with channel._connection(project, write=True) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='credit_wait'").fetchone():
            return 300
        now = int(time.time())
        for row in db.execute("SELECT * FROM credit_wait WHERE reset<=?", (now,)).fetchall():
            if not row["notice"]:
                when = datetime.fromtimestamp(row["reset"], timezone.utc).isoformat()
                label = "Estimated" if row["estimate"] else "Reported"
                notice = _notice(db, row["lane"],
                    f'{row["scope"]} • {label} credit reset at {when}. Check provider availability, '
                    'current ownership and heartbeat before resuming. Acknowledge this notice. '
                    'Do not duplicate a live or reassigned job.', now)
                db.execute("UPDATE credit_wait SET notice=?,sent=? WHERE id=?", (notice, now, row["id"]))
            elif db.execute("""SELECT 1 FROM acknowledgements a JOIN messages m ON m.seq=a.message
                               WHERE m.id=? AND a.lane=?""", (row["notice"], row["lane"])).fetchone():
                db.execute("DELETE FROM credit_wait WHERE id=?", (row["id"],))
            elif row["backup"] and not row["contacted"] and now >= row["sent"] + ACK_GRACE:
                _backup(db, row, "credit reset check unacknowledged for 10 minutes", now)
                db.execute("UPDATE credit_wait SET contacted=1 WHERE id=?", (row["id"],))
        deadline = db.execute("""SELECT min(CASE WHEN notice IS NULL THEN reset
                WHEN backup IS NOT NULL AND contacted=0 THEN sent+? END) FROM credit_wait""",
                (ACK_GRACE,)).fetchone()[0]
        return 300 if deadline is None else min(300, max(0, deadline - time.time()))


def watch_claude(project, lane, transcript, backup=None, scope="supervisor"):
    """Read only the bound Claude session. Never replay prior sessions or tool output."""
    import json
    from pathlib import Path
    import select
    from .file_events import changes

    path = Path(transcript)
    if not path.is_absolute() or path.suffix != ".jsonl" or not path.is_file():
        raise channel.ChannelError("expected an absolute Claude session JSONL path")
    channel.validate_lane(lane)
    if backup is not None:
        channel.validate_lane(backup)
    channel._name(scope, "scope")
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
    store = channel._state_home() / "dark-factory" / "channels" / f"{project}.sqlite3"
    offset = 0
    inode = None
    while True:
        with changes([path, store]) as fd, path.open("rb") as stream:
            stat = path.stat()
            if stat.st_ino != inode or stat.st_size < offset:
                offset = 0
                inode = stat.st_ino
            stream.seek(offset)
            latest = None
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if (isinstance(event, dict) and event.get("sessionId") == path.stem
                        and event.get("type") == "assistant"):
                    latest = event
            if latest:
                observe_claude(project, lane, scope, latest, backup)
            timeout = process(project)
            select.select([fd], [], [], timeout)


def observe_claude(project, lane, scope, event, backup):
    """Only explicit usage rejection can replace an estimate. Never infer from silence."""
    limits = event.get("quotaLimits")
    if (event.get("type") != "assistant" or event.get("isApiErrorMessage") is not True
            or event.get("apiError") != "usage_limit_reached" or event.get("apiErrorStatus") != 429
            or not isinstance(limits, dict) or limits.get("status") != "rejected"):
        return
    reset = limits.get("resetsAt")
    if type(reset) is not int or not time.time() < reset < 253402300800:
        return
    schedule(project, lane, scope, datetime.fromtimestamp(reset, timezone.utc).isoformat(),
             backup, replace_estimate=True)
