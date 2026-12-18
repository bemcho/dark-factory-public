"""Questions for the local operator. Replies are informational, never scope decisions."""
import json
import time
from uuid import uuid4

from . import approvals, channel

_SCHEMA = """CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY, sender TEXT NOT NULL, question TEXT NOT NULL, issued REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', decided REAL, note TEXT NOT NULL DEFAULT '',
    source TEXT, choices TEXT
) WITHOUT ROWID"""


def _choices(options, multiple, recommended):
    if not options and not multiple and not recommended:
        return None
    if not options or len(options) < 2:
        raise channel.ChannelError("provide at least two options")
    for option in options:
        approvals._literal(option, 2000)
        if option.strip() != option or "\n" in option:
            raise channel.ChannelError("each option must be one trimmed line")
    if len(set(options)) != len(options):
        raise channel.ChannelError("options must be distinct")
    if not multiple and len(recommended) > 1:
        raise channel.ChannelError("only one recommendation for a single choice")
    _picked(options, recommended)
    encoded = json.dumps(dict(options=options, multiple=multiple, recommended=sorted(recommended)),
                         ensure_ascii=False)
    approvals._literal(encoded, 2000)
    return encoded


def _picked(options, numbers):
    if len(set(numbers)) != len(numbers) or any(type(n) is not int or not 1 <= n <= len(options) for n in numbers):
        raise channel.ChannelError("select distinct option numbers starting at 1")
    return "\n".join(options[n - 1] for n in sorted(numbers))


def _record(project, row):
    record = dict(row)
    choices = record.pop("choices", None)
    if choices:
        record.update(json.loads(choices))
    return {**record, "project": project}


def ask(project, sender, key, question, *, options=(), multiple=False, recommended=()):
    channel.validate_lane(sender)
    channel._name(key, "question key")
    approvals._literal(question, 2000)
    choices = _choices(options, multiple, recommended)
    ident = channel._notice_id(project, sender, "owner", "question/" + key)
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        if "choices" not in {col["name"] for col in db.execute("PRAGMA table_info(questions)")}:
            db.execute("ALTER TABLE questions ADD COLUMN choices TEXT")
        db.execute("INSERT OR IGNORE INTO questions(id,sender,question,issued,choices) VALUES(?,?,?,?,?)",
                   (ident, sender, question, time.time(), choices))
        row = db.execute("SELECT * FROM questions WHERE id=?", (ident,)).fetchone()
        if row["question"] != question or row["choices"] != choices:
            raise channel.ChannelError("question key already used with different text or choices")
        return _record(project, row)


def listing(project, include_closed=False, *, ident=None, timeout=5):
    with channel._connection(project, timeout=timeout) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone():
            return []
        query, args = "SELECT * FROM questions", ()
        if ident is not None:
            query += " WHERE id=?"
            args = (ident,)
        elif not include_closed:
            query += " WHERE status='pending'"
        return [_record(project, row) for row in db.execute(query + " ORDER BY issued", args)]


def finish(project, ident, status, note, *, actor=None, expected=None, picks=()):
    """The first CLI or dashboard reply wins, atomically with the lane's notification."""
    if status not in ("answered", "withdrawn") or (actor is None and (not expected or status != "answered")):
        raise channel.ChannelError("invalid question response")
    with channel._connection(project, write=True) as db:
        row = db.execute("SELECT * FROM questions WHERE id=?", (ident,)).fetchone() if db else None
        if not row or row["status"] != "pending":
            raise approvals.Conflict("Question already closed or missing.")
        record = _record(project, row)
        if actor is None and record != expected:
            raise approvals.Conflict("Question changed. Read the updated question.")
        if actor is not None and actor not in ("owner", row["sender"], channel.PROJECT_OWNER):
            raise channel.ChannelError("unrelated lane")
        options = record.get("options", [])
        if picks:
            if note or status != "answered" or not options:
                raise channel.ChannelError("use --pick alone on a choice question")
            note = _picked(options, picks)
        approvals._literal(note, 2000)
        if options and status == "answered":
            labels = note.split("\n")
            if len(labels) > 1 and not record["multiple"]:
                raise channel.ChannelError("choose only one option")
            if len(set(labels)) != len(labels) or not set(labels).issubset(options):
                raise channel.ChannelError("choose distinct listed options")
        now = time.time()
        source = "cli/" + actor if actor else "dashboard"
        db.execute("UPDATE questions SET status=?, note=?, decided=?, source=? WHERE id=?",
                   (status, note, now, source, ident))
        if status == "answered":
            message = f"Reply to question {ident} via {source} (information only, no approval):\n{note}"
            channel.validate_text(message)
            db.execute("INSERT INTO messages(id,sender,recipient,text,created) VALUES(?,?,?,?,?)",
                       (uuid4().hex, "df-questions", row["sender"], message, int(now)))
        return {**record, "status": status, "note": note, "decided": now, "source": source}
