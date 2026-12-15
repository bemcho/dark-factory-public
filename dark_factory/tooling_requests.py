"""Project-local tooling requests and their channel notifications."""
import hashlib
import time
from uuid import uuid4

from . import channel

OWNER = "df-maintenance"
KINDS = ("fix", "test", "extend", "investigate")
STATES = ("working", "blocked", "done", "declined")
_SCHEMA = """CREATE TABLE IF NOT EXISTS tooling_requests (
    id TEXT PRIMARY KEY, lane TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
    blocking INTEGER NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL,
    created INTEGER NOT NULL, updated INTEGER NOT NULL
) WITHOUT ROWID"""


def _notice(db, ident, sender, to, text, now):
    channel.validate_text(text)
    db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
               (ident, sender, to, text, now))


def _get(db, ident):
    row = db.execute("SELECT * FROM tooling_requests WHERE id=?", (ident,)).fetchone()
    return dict(row) if row else None


def submit(project, lane, kind, text, *, key=None, blocking=False):
    channel.validate_lane(lane)
    if lane == OWNER or kind not in KINDS:
        raise channel.ChannelError("use a requesting lane and a valid request kind")
    channel.validate_text(text)
    if key is not None:
        channel._name(key, "request key")
    identity = ["key", key] if key else ["content", kind, str(int(blocking)), text]
    raw = "\0".join(["df-request", project, lane, *identity]).encode()
    ident = hashlib.sha256(raw).hexdigest()[:32]
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        old = _get(db, ident)
        if old:
            if (old["kind"], old["text"], old["blocking"]) != (kind, text, blocking):
                raise channel.ChannelError("request key already used with different details")
            return old
        now = int(time.time())
        db.execute("""INSERT INTO tooling_requests(id,lane,kind,text,blocking,status,note,created,updated)
                      VALUES(?,?,?,?,?,'open','',?,?)""", (ident, lane, kind, text, blocking, now, now))
        priority = " • blocking" if blocking else ""
        message = f"DF request {ident} • {kind}{priority}\n{text}"
        _notice(db, ident, lane, OWNER, message, now)
        if blocking and lane != channel.PROJECT_OWNER:
            _notice(db, uuid4().hex, lane, channel.PROJECT_OWNER, message, now)
        return _get(db, ident)


def listing(project, lane, include_closed=False):
    channel.validate_lane(lane)
    with channel._connection(project) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tooling_requests'").fetchone():
            return []
        rows = db.execute("""SELECT * FROM tooling_requests
                             WHERE ? OR status NOT IN ('done','declined')
                             ORDER BY blocking DESC, created, id""", (include_closed,))
        return [dict(row) for row in rows]


def update(project, lane, ident, status, note):
    if lane != OWNER or status not in STATES or not channel._ID.fullmatch(ident):
        raise channel.ChannelError("expected df-maintenance, a request ID and a valid status")
    channel.validate_text(note)
    with channel._connection(project, write=True, create=True) as db:
        db.execute(_SCHEMA)
        row = _get(db, ident)
        if not row:
            raise channel.ChannelError("unknown request")
        if (row["status"], row["note"]) == (status, note):
            return row
        if row["status"] in ("done", "declined"):
            raise channel.ChannelError("request already closed")
        now = int(time.time())
        db.execute("UPDATE tooling_requests SET status=?, note=?, updated=? WHERE id=?",
                   (status, note, now, ident))
        message = f"DF request {ident} • {status}\n{note}"
        _notice(db, uuid4().hex, OWNER, row["lane"], message, now)
        if status == "blocked" and row["lane"] != channel.PROJECT_OWNER:
            _notice(db, uuid4().hex, OWNER, channel.PROJECT_OWNER, message, now)
        return _get(db, ident)
