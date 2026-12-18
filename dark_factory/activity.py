"""Short-lived reports about work tracked outside registered runs."""
import time

from . import channel


STATUSES = ("working", "planned", "waiting", "blocked", "done")
DEFAULT_TTL_MINUTES = 60
MAX_TTL_MINUTES = 480
_SCHEMA = """CREATE TABLE IF NOT EXISTS activity (
    lane TEXT NOT NULL, owner TEXT NOT NULL, task TEXT NOT NULL,
    status TEXT NOT NULL, note TEXT NOT NULL,
    updated INTEGER NOT NULL, expires INTEGER NOT NULL,
    PRIMARY KEY (lane, owner, task)
) WITHOUT ROWID"""


def _validate_key(lane, owner, task):
    channel.validate_lane(lane)
    channel._name(owner, "owner")
    channel._name(task, "task")


def _has_table(db):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='activity'").fetchone() is not None


def report(project, lane, owner, task, status, note, *, ttl_minutes=DEFAULT_TTL_MINUTES):
    """Create or refresh only the calling lane's report for this owner and task."""
    _validate_key(lane, owner, task)
    if status not in STATUSES:
        raise channel.ChannelError("invalid activity status")
    if type(ttl_minutes) is not int or not 1 <= ttl_minutes <= MAX_TTL_MINUTES:
        raise channel.ChannelError(f"activity lifetime must be an integer from 1 to {MAX_TTL_MINUTES} minutes")
    channel.validate_text(note)
    if not note.isprintable():
        raise channel.ChannelError("activity note must be a single printable line")
    with channel._connection(project, write=True, create=True) as db:
        for statement in (*channel._SCHEMA, _SCHEMA):
            db.execute(statement)
        now = int(time.time())
        row = dict(project=project, lane=lane, owner=owner, task=task, status=status,
                   note=note, updated=now, expires=now + 60 * ttl_minutes)
        db.execute("DELETE FROM activity WHERE expires <= ?", (now,))
        db.execute("""INSERT INTO activity (lane, owner, task, status, note, updated, expires)
                      VALUES (:lane, :owner, :task, :status, :note, :updated, :expires)
                      ON CONFLICT(lane, owner, task) DO UPDATE SET status=excluded.status,
                      note=excluded.note, updated=excluded.updated, expires=excluded.expires""", row)
    return row


def clear(project, lane, owner, task):
    """Remove a report belonging to the caller, including a retained expired row."""
    _validate_key(lane, owner, task)
    with channel._connection(project, write=True) as db:
        if not _has_table(db):
            return False
        return db.execute("DELETE FROM activity WHERE lane=? AND owner=? AND task=?",
                          (lane, owner, task)).rowcount == 1


def snapshot():
    """Discover current reports for the local dashboard without reading messages."""
    try:
        projects = channel.projects()
    except channel.ChannelError:
        return []
    now = int(time.time())
    rows = []
    for project in projects:
        try:
            # A busy or unavailable channel must not delay the rest of the dashboard.
            with channel._connection(project, timeout=0) as db:
                if _has_table(db):
                    rows.extend(dict(row, project=project) for row in db.execute(
                        """SELECT lane, owner, task, status, note, updated, expires
                           FROM activity WHERE expires > ? ORDER BY owner, task, lane""", (now,)).fetchall())
        except channel.ChannelError:
            continue
    return rows
