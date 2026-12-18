"""Wake an explicitly bound supervisor for new, unread channel traffic."""

from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
import re
from pathlib import Path
import select
import socket
import sqlite3
import subprocess
import sys
import time

from . import channel, credit_wait, tooling_requests


def _address(project, lane):
    """Linux abstract sockets release the lane automatically on process exit."""
    path = channel._state_home() / "dark-factory" / "channels" / f"{project}.sqlite3"
    key = f"{os.getuid()}:{path.resolve()}:{lane}"
    return b"\0df-channel-" + hashlib.sha256(os.fsencode(key)).hexdigest().encode()


def status(project, lane):
    """Read the delivery cursor without subscribing, claiming or acknowledging."""
    channel.validate_lane(lane)
    result = dict(project=project, lane=lane, bound=False, through=None, pending=None)
    with channel._connection(project) as db:
        if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay'").fetchone():
            return result
        row = db.execute("SELECT through, pending FROM relay WHERE lane = ?", (lane,)).fetchone()
        if row is None:
            return result
        result["through"] = row["through"]
        pending = row["pending"]
        if pending and not db.execute("""SELECT 1 FROM acknowledgements a JOIN messages m
                ON m.seq = a.message WHERE a.lane = ? AND m.id = ?""", (lane, pending)).fetchone():
            if not isinstance(pending, str) or not channel._ID.fullmatch(pending):
                raise channel.ChannelError("invalid pending notice")
            result["pending"] = pending
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(_address(project, lane))
            result["bound"] = True
        except ConnectionRefusedError:
            pass
    return result


def stage_notice(project, lane, pins, since):
    """Find the latest pinned coordinator notice covered by an ack or settled cursor."""
    with channel._connection(project) as db:
        if db is None:
            return None
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        relay = None
        if "relay" in tables:
            relay = db.execute("SELECT through, pending FROM relay WHERE lane=?", (lane,)).fetchone()
        # Structured clearances have their own launch tracking and reminders.
        direct = "AND NOT EXISTS (SELECT 1 FROM clearances c WHERE c.id=m.id)" if "clearances" in tables else ""
        rows = db.execute(f"""SELECT m.id, m.seq, m.text, m.created, m.sender,
            EXISTS (SELECT 1 FROM acknowledgements a WHERE a.message=m.seq AND a.lane=m.recipient)
            FROM messages m WHERE m.sender GLOB 'DF-orc-[0-9]*' AND m.recipient=? AND m.created>=? {direct}
            ORDER BY m.seq DESC""", (lane, since))
        for ident, seq, text, created, sender, acknowledged in rows:
            if not re.fullmatch(r"DF-orc-[1-9][0-9]*", sender):
                continue
            if pins.isdisjoint(re.findall(r"\b[0-9a-f]{32}\b", text)):
                continue
            if acknowledged or (relay and not relay["pending"] and seq <= relay["through"]):
                return dict(id=ident, created=created, acknowledged=bool(acknowledged))
            break
    return None


LEAD_QUESTION = "Which dedicated session should serve as DF-orc-1?"


def select_lead(project, candidates):
    """Use only the trusted startup roster. A live or previously designated lead takes priority."""
    owner = status(project, channel.PROJECT_OWNER)
    if owner["bound"]:
        return {"action": "keep", "selected": channel.PROJECT_OWNER}
    if owner["through"] is not None:
        return {"action": "restore", "selected": None,
                "question": "Can the designated DF-orc-1 reconnect? " + LEAD_QUESTION}

    ranks = {}
    for entry in candidates:
        lane, _, rank = entry.partition("=")
        channel.validate_lane(lane)
        if (lane in ranks or lane in (channel.PROJECT_OWNER, tooling_requests.OWNER, "df-project", "df-merge")
                or not rank.isascii() or not rank.isdecimal() or len(rank) > 9 or int(rank) < 1):
            raise channel.ChannelError("use distinct supervisor lanes with positive ranks (LANE=RANK)")
        ranks[lane] = int(rank)
    available = {lane: rank for lane, rank in ranks.items()
                 if status(project, lane)["bound"] and not any(
                     wait["scope"] == "supervisor" for wait in credit_wait.status(project, lane))}
    highest = max(available.values(), default=None)
    leaders = [lane for lane, rank in available.items() if rank == highest]
    if len(leaders) != 1:
        return {"action": "ask", "selected": None, "question": LEAD_QUESTION}
    return {"action": "bind", "selected": leaders[0]}


def subscribe(project, lane, *, requests_only=False):
    """Start at the tail, or recover existing tooling requests. Restarts keep the cursor."""
    channel.validate_lane(lane)
    with channel._connection(project, write=True, create=True) as db:
        for statement in channel._SCHEMA:
            db.execute(statement)
        if requests_only:
            if lane != tooling_requests.OWNER:
                raise channel.ChannelError("--requests-only requires df-maintenance")
            db.execute(tooling_requests._SCHEMA)
        db.execute("""CREATE TABLE IF NOT EXISTS relay (
            lane TEXT PRIMARY KEY, through INTEGER NOT NULL, pending TEXT
        ) WITHOUT ROWID""")
        if lane == channel.PROJECT_OWNER:
            # Recover direct escalations sent before the first lead was designated.
            db.execute(f"""INSERT OR IGNORE INTO relay (lane, through)
                           SELECT ?, coalesce(min(m.seq)-1, (SELECT coalesce(max(seq), 0) FROM messages))
                           FROM messages m WHERE m.recipient = ? AND {channel._UNREAD}""", (lane,) * 5)
            return
        db.execute("""INSERT OR IGNORE INTO relay (lane, through)
                      SELECT ?, coalesce(max(seq), 0) FROM messages WHERE ?""", (lane, not requests_only))


def claim(project, lane, *, requests_only=False):
    """Record intent before invoking a hook. Never replay a possibly accepted turn."""
    with channel._connection(project, write=True) as db:
        if db is None:
            raise channel.ChannelError("channel store disappeared")
        through, pending = db.execute("SELECT through, pending FROM relay WHERE lane = ?", (lane,)).fetchone()
        if pending:
            if not db.execute("""SELECT 1 FROM acknowledgements a JOIN messages m ON m.seq = a.message
                                 WHERE a.lane = ? AND m.id = ?""", (lane, pending)).fetchone():
                return None
            db.execute("UPDATE relay SET pending = NULL WHERE lane = ?", (lane,))
        only = "AND m.id IN (SELECT id FROM tooling_requests)" if requests_only else ""
        seq, count = db.execute(f"""SELECT max(seq), count(*) FROM (
                                    SELECT m.seq FROM messages m WHERE m.seq > ? AND {channel._UNREAD} {only}
                                    ORDER BY m.seq LIMIT {channel.MAX_READ})""",
                                (through, lane, lane, lane)).fetchone()
        if not count:
            return None
        ident = db.execute("SELECT id FROM messages WHERE seq = ?", (seq,)).fetchone()[0]
        db.execute("UPDATE relay SET through = ?, pending = ? WHERE lane = ?", (seq, ident, lane))
        kind = "tooling-request" if requests_only else "channel"
        return through, dict(event=kind, project=project, lane=lane, id=ident, count=count)


def _retry_busy(operation, *args, **kwargs):
    """Retry a single database transaction while retaining the lane socket."""
    delay = 0.25
    while True:
        try:
            return operation(*args, **kwargs)
        except channel.ChannelError as error:
            cause = error.__cause__
            if not isinstance(cause, sqlite3.OperationalError) or (
                    getattr(cause, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if delay == 0.25:
                print(f"Relay retrying {operation.__name__}: {error}", file=sys.stderr, flush=True)
        time.sleep(delay)
        delay = min(5, delay * 2)


def _finish(project, lane, ident, rewind):
    # A busy commit must never cause another hook invocation.
    with channel._connection(project, write=True) as db:
        db.execute("""UPDATE relay SET pending = NULL, through = coalesce(?, through)
                      WHERE lane = ? AND pending = ?""", (rewind, lane, ident))


def deliver(project, lane, hook, env, *, requests_only=False):
    batch = _retry_busy(claim, project, lane, requests_only=requests_only)
    if batch is None:
        return
    through, event = batch
    try:
        result = subprocess.run([hook], input=json.dumps(event), text=True, env=env, timeout=10)
        code = result.returncode
    except OSError:
        code = 75  # exec failed before delivery
    except subprocess.TimeoutExpired:
        code = 2
    if code in (0, 75):
        _retry_busy(_finish, project, lane, event["id"], through if code == 75 else None)
    else:
        print(f"Delivery uncertain for {event['id']}. Inspect the inbox and acknowledge after handling.",
              file=sys.stderr, flush=True)
    if code == 0:
        print(f"Hook accepted {event['count']} message(s) through {event['id']}", file=sys.stderr, flush=True)
    return code


@contextmanager
def watch(project):
    path = channel._state_home() / "dark-factory" / "channels" / f"{project}.sqlite3"
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        raise channel.ChannelError("cannot create channel watch")
    try:
        # Watch writes, not writable opens. Empty checks must never wake other relays.
        if libc.inotify_add_watch(fd, os.fsencode(path), 0x00000002) < 0:  # IN_MODIFY
            raise channel.ChannelError("cannot watch channel database")
        yield fd
    finally:
        os.close(fd)


def wait_for_change(fd, timeout=300):
    if select.select([fd], [], [], timeout)[0]:
        os.read(fd, 65536)


def wait_inbox(project, lane, limit):
    channel.validate_lane(lane)
    channel._limit(limit)
    if not limit:
        raise channel.ChannelError("waiting requires a positive limit")
    with channel._connection(project, write=True, create=True) as db:
        for statement in channel._SCHEMA:
            db.execute(statement)
    with watch(project) as fd:
        while not (messages := channel.inbox(project, lane, limit)):
            wait_for_change(fd)
        return messages


def run(project, lane, hook, env, *, requests_only=False):
    if not Path(hook).is_absolute() or not Path(hook).is_file() or not os.access(hook, os.X_OK):
        raise channel.ChannelError("relay requires an absolute executable hook")
    channel.validate_lane(lane)
    channel._name(project, "project")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as owner:
        try:
            owner.bind(_address(project, lane))
        except OSError as error:
            raise channel.ChannelError(f"cannot bind relay for {project}/{lane}: {error}") from error
        _retry_busy(subscribe, project, lane, requests_only=requests_only)
        with watch(project) as fd:
            listen(project, lane, hook, env, fd, requests_only=requests_only)


def listen(project, lane, hook, env, fd, *, requests_only=False):
    print(f"Listening for {project}/{lane}", flush=True)
    while True:
        timeout = _retry_busy(credit_wait.process, project)
        code = deliver(project, lane, hook, env, requests_only=requests_only)
        if code == 75:
            time.sleep(30)  # Only an explicitly rejected delivery can retry.
            continue
        wait_for_change(fd, timeout)
