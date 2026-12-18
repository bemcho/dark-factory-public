"""Durable, local project messages for Dark Factory orchestrators."""

from contextlib import ExitStack, closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4


PROJECT_OWNER = "DF-orc-1"
MAX_TEXT_BYTES = 4096
MAX_READ = 100
MAX_STORE_BYTES = 16 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_ID = re.compile(r"[0-9a-f]{32}")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FIELDS = 'm.id, m.sender, m.recipient AS "to", m.text, m.created'
_UNREAD = """m.recipient IN (?, 'all') AND m.sender != ?
              AND NOT EXISTS (SELECT 1 FROM acknowledgements a
                              WHERE a.message = m.seq AND a.lane = ?)"""
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS messages (
        seq INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        sender TEXT NOT NULL,
        recipient TEXT NOT NULL,
        text TEXT NOT NULL,
        created INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient)",
    """CREATE TABLE IF NOT EXISTS acknowledgements (
        message INTEGER NOT NULL REFERENCES messages(seq),
        lane TEXT NOT NULL,
        PRIMARY KEY (message, lane)
    ) WITHOUT ROWID""",
)


class ChannelError(ValueError):
    """An invalid channel request or unavailable project store."""


def _name(value, label):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ChannelError(f"invalid {label} identifier")


def validate_lane(value):
    _name(value, "lane")
    if value == "all":
        raise ChannelError("'all' is reserved for broadcasts")


def _state_home():
    home = Path(os.environ.get("XDG_STATE_HOME", ""))
    return home if home.is_absolute() else Path.home() / ".local/state"


@contextmanager
def _directory(path, *, parent=None, create=False, private=False):
    if create:
        try:
            os.mkdir(path, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            if parent is not None:
                os.fsync(parent)
    fd = os.open(path, _DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
            raise ChannelError("unsafe channel directory ownership or permissions")
        yield fd
    finally:
        os.close(fd)


def _store_file(directory, name, *, create=False, limit=MAX_STORE_BYTES):
    if create:
        try:
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
        except FileExistsError:
            pass
        else:
            os.close(fd)
            os.fsync(directory)
    try:
        # SQLite can unlink the rollback journal while stat resolves its name.
        # Revalidate any replacement before opening the database.
        for _ in range(3):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if info.st_nlink != 0 or not name.endswith("-journal"):
                break
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        labels = {"-journal": "rollback journal", "-wal": "WAL", "-shm": "shared memory"}
        label = next((value for suffix, value in labels.items() if name.endswith(suffix)), "database")
        raise ChannelError(f"channel files must be private regular files owned by the current user ({label})")
    if info.st_size > limit:
        raise ChannelError("channel file exceeds the store size limit")
    return info


def _channels_directory(stack, *, create=False):
    home = _state_home()
    if create:
        home.parent.mkdir(parents=True, exist_ok=True)
    state = stack.enter_context(_directory(home, create=create))
    factory = stack.enter_context(_directory("dark-factory", parent=state, create=create))
    return stack.enter_context(_directory("channels", parent=factory, create=create, private=True))


def projects():
    """Discover local channel IDs without creating state or following symlinks."""
    try:
        with ExitStack() as stack:
            directory = _channels_directory(stack)
            return sorted(name[:-8] for name in os.listdir(directory)
                          if name.endswith(".sqlite3") and _NAME.fullmatch(name[:-8]))
    except FileNotFoundError:
        return []
    except OSError as error:
        raise ChannelError("cannot list project channels") from error


@contextmanager
def _connection(project, *, write=False, create=False, timeout=5, row_limit=2 * MAX_TEXT_BYTES):
    _name(project, "project")
    try:
        with ExitStack() as stack:
            try:
                directory = _channels_directory(stack, create=create)
            except FileNotFoundError:
                if create:
                    raise
                yield None
                return

            name = f"{project}.sqlite3"
            info = _store_file(directory, name, create=create)
            if info is None or (not create and info.st_size == 0):
                yield None
                return
            _store_file(directory, name + "-journal", limit=2 * MAX_STORE_BYTES)
            for suffix in ("-wal", "-shm"):
                if _store_file(directory, name + suffix) is not None:
                    raise ChannelError("channel store must use SQLite rollback journaling")
            # Keep SQLite and its journal anchored in the validated Linux directory.
            mode = "rw" if write else "ro"
            uri = f"file:/proc/self/fd/{directory}/{name}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, row_limit)
                db.execute("PRAGMA trusted_schema = OFF")
                if write:
                    db.execute("PRAGMA synchronous = EXTRA")
                    db.execute("PRAGMA foreign_keys = ON")
                    page_size = db.execute("PRAGMA page_size").fetchone()[0]
                    db.execute(f"PRAGMA max_page_count = {MAX_STORE_BYTES // page_size}")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                db.commit()
    except (OSError, sqlite3.Error) as error:
        raise ChannelError(f"cannot access project channel: {error}") from error


def _message(db, row):
    message = dict(row)
    message["acked_by"] = [ack[0] for ack in db.execute(
        "SELECT lane FROM acknowledgements WHERE message = ? ORDER BY lane", (message.pop("seq"),))]
    return message


def validate_text(text):
    if not isinstance(text, str) or len(text) > MAX_TEXT_BYTES or not text.strip():
        raise ChannelError(f"message must contain nonblank text of at most {MAX_TEXT_BYTES} UTF-8 bytes")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ChannelError("message must be valid UTF-8 text") from error
    if size > MAX_TEXT_BYTES or "\x00" in text:
        raise ChannelError(f"message must use at most {MAX_TEXT_BYTES} UTF-8 bytes and contain no NUL")


def _notice_id(project, sender, to, once):
    key = "\0".join((project, sender, to, once)).encode()
    return hashlib.sha256(key).hexdigest()[:32]


def prior_notice(project, sender, to, once):
    """Find a durable delivery even after acknowledgement or a template change."""
    ident = _notice_id(project, sender, to, once)
    with _connection(project) as db:
        if db is None:
            return None
        row = db.execute(f"SELECT m.seq, {_FIELDS} FROM messages m WHERE m.id = ?", (ident,)).fetchone()
        return _message(db, row) if row else None


def send(project, sender, to, text, *, once=None):
    """Persist a message and return its record."""
    validate_lane(sender)
    if to != "all":
        validate_lane(to)
    validate_text(text)
    with _connection(project, write=True, create=True) as db:
        for statement in _SCHEMA:
            db.execute(statement)
        ident = uuid4().hex
        if once is not None:
            _name(once, "notice key")
            ident = _notice_id(project, sender, to, once)
            row = db.execute(f"SELECT m.seq, {_FIELDS} FROM messages m WHERE m.id = ?", (ident,)).fetchone()
            if row:
                if row["text"] != text:
                    raise ChannelError("notice key already used with different text")
                return _message(db, row)
        message = dict(id=ident, sender=sender, to=to, text=text,
                       created=int(time.time()), acked_by=[])
        db.execute("""INSERT INTO messages (id, sender, recipient, text, created)
                      VALUES (:id, :sender, :to, :text, :created)""", message)
    return message


def _limit(limit):
    if type(limit) is not int or not 0 <= limit <= MAX_READ:
        raise ChannelError(f"limit must be an integer from 0 to {MAX_READ}")


def recent(project, limit=20) -> list[dict]:
    """Return up to limit recent project messages, oldest first."""
    _limit(limit)
    with _connection(project) as db:
        if db is None:
            return []
        rows = db.execute(f"SELECT m.seq, {_FIELDS} FROM messages m ORDER BY m.seq DESC LIMIT ?", (limit,))
        return [_message(db, row) for row in reversed(rows.fetchall())]


def inbox(project, lane, limit=20, *, notice=None):
    """Return the oldest unread messages addressed to this lane."""
    validate_lane(lane)
    _limit(limit)
    if notice is not None and not _ID.fullmatch(notice):
        raise ChannelError("invalid notice ID")
    with _connection(project) as db:
        if db is None:
            return []
        if notice is not None:
            rows = db.execute(f"""SELECT m.seq, {_FIELDS} FROM messages m WHERE {_UNREAD}
                                  AND m.seq <= (SELECT seq FROM messages WHERE id = ?)
                                  ORDER BY m.seq DESC LIMIT ?""", (lane, lane, lane, notice, limit))
            return [_message(db, row) for row in reversed(rows.fetchall())]
        rows = db.execute(f"""SELECT m.seq, {_FIELDS} FROM messages m WHERE {_UNREAD}
                              ORDER BY m.seq LIMIT ?""", (lane, lane, lane, limit))
        return [_message(db, row) for row in rows]


def unread_count(project, lane):
    """Count unread messages without waiting for a writer's lock."""
    validate_lane(lane)
    with _connection(project, timeout=0) as db:
        if db is None:
            return 0
        return db.execute(f"SELECT count(*) FROM messages m WHERE {_UNREAD}", (lane, lane, lane)).fetchone()[0]


def ack(project, lane, message_id):
    """Acknowledge an addressed message or broadcast and return its record."""
    validate_lane(lane)
    if not isinstance(message_id, str) or not _ID.fullmatch(message_id):
        raise ChannelError("invalid message ID")
    with _connection(project, write=True) as db:
        row = None if db is None else db.execute(
            f"SELECT m.seq, {_FIELDS} FROM messages m WHERE m.id = ?", (message_id,)).fetchone()
        if row is None:
            raise ChannelError("unknown message ID")
        if row["sender"] == lane or row["to"] not in (lane, "all"):
            raise ChannelError("only a receiving lane may acknowledge this message")
        db.execute("INSERT OR IGNORE INTO acknowledgements (message, lane) VALUES (?, ?)", (row["seq"], lane))
        return _message(db, row)
