"""One advisory verification reservation per project."""
from contextlib import ExitStack, contextmanager
from datetime import datetime
import fcntl
import hashlib
from pathlib import Path
import subprocess
import time

from . import channel
from .__main__ import read_object
from .current_jobs import live_units, valid_pin
from .queue_lanes import current_home, lane_homes
from .work_queue import JOB_ID, STATES, TERMINAL, durable_json, local_json


OWNER = "df-project"
QUIET_KINDS = {"verify", "walk"}


def state_path(root, project):
    channel._name(project, "project")
    return root / "supervisors" / "handoffs" / f"{project}.json"


def read(path):
    try:
        return read_object(path)
    except FileNotFoundError:
        return None


@contextmanager
def locked(path):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def expiry_timestamp(until):
    try:
        date = datetime.fromisoformat(until)
        if date.utcoffset() is None or date.microsecond:
            raise ValueError
        return int(date.timestamp())
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("use ISO 8601 with UTC offset and whole seconds for --until") from exc


def queue_unit(ident):
    return f"roadside-queue-{ident}.service"


def notice_key(reservation):
    fields = ("receipt", "source", "expires", "record", "common", "revision")
    pin = "\0".join(str(reservation[field]) for field in fields)
    return "verify-handoff-" + hashlib.sha256(pin.encode()).hexdigest()


def receipt_pin(path, ident, group):
    data = local_json(path)
    if (not data or data.get("id") != ident or data.get("job") != str(path.parent)
            or data.get("unit") != queue_unit(ident) or data.get("kind") != "verify"
            or data.get("driver") != "commands" or data.get("resource_group") != group
            or not valid_pin(data) or not Path(data["common"]).is_absolute() or not data["common"].isprintable()
            or not isinstance(data.get("state"), str) or data["state"] not in STATES):
        return None, None
    return {key: data[key] for key in ("common", "revision", "resource_group")}, data["state"]


def arm(root, project, ident, source, owner, until):
    path = state_path(root, project)
    channel.validate_lane(source)
    channel.validate_lane(owner)
    if source == owner or source in {OWNER, channel.PROJECT_OWNER, "df-maintenance", "df-merge"} or owner in {
            OWNER, "df-maintenance", "df-merge"}:
        raise ValueError("select a source lane and a distinct project lane or orchestrator as next owner")
    if not JOB_ID.fullmatch(ident):
        raise ValueError("provide the full 32-character pwq receipt ID")
    queue = current_home()
    request = dict(receipt=ident, source=source, next_owner=owner,
                   expires=expiry_timestamp(until), queue_home=str(queue))
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    path.parent.parent.mkdir(mode=0o700, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with locked(path):
        old = read(path)
        if old is not None:
            if all(old[key] == value for key, value in request.items()):
                return old
            if old["status"] == "pending":
                raise ValueError("a verification handoff is already pending for this project")
        if request["expires"] <= time.time():
            raise ValueError("handoff expiry must be in the future")
        receipts = [home / ident / "job.json" for home in lane_homes(queue).values()]
        matches = [record for record in receipts if record.exists()]
        if len(matches) != 1:
            raise ValueError("expected exactly one receipt across the configured pwq lanes")
        record = matches[0]
        pin, _ = receipt_pin(record, ident, f"{project}-{source}")
        if pin is None:
            raise ValueError("expected a native verify receipt pinned to the source project lane")
        reservation = dict(request, **pin, record=str(record), status="pending")
        prior = channel.prior_notice(project, OWNER, owner, notice_key(reservation))
        if prior:
            return dict(reservation, status="notified", notice=prior["id"])
        durable_json(path, reservation)
        return reservation


def quiet_queue(homes):
    """Return idle, busy with a receipt to watch, or unknown."""
    try:
        with ExitStack() as stack:
            # A submission publishes its receipt before starting its unit.
            for home in homes:
                try:
                    lock = stack.enter_context((home / "submit.lock").open("rb"))
                except FileNotFoundError:
                    continue
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            units = live_units()
            for unit in sorted(units):
                ident = unit.removeprefix("roadside-queue-").removesuffix(".service")
                if not JOB_ID.fullmatch(ident) or unit != queue_unit(ident):
                    continue
                found = False
                for home in homes:
                    record = home / ident / "job.json"
                    if not record.exists():
                        continue
                    found = True
                    receipt = local_json(record)
                    if (not receipt or receipt.get("id") != ident or receipt.get("unit") != unit
                            or not isinstance(receipt.get("kind"), str)
                            or not isinstance(receipt.get("state"), str) or receipt["state"] not in STATES):
                        return "queue receipt unavailable", record.parent
                    if receipt["kind"] in QUIET_KINDS and receipt["state"] not in TERMINAL:
                        return f"waiting for {receipt['kind']} {ident}", record.parent
                if not found:
                    return "queue receipt unavailable", None
    except (OSError, subprocess.SubprocessError):
        return "live queue status unavailable", None
    return None, None


def evaluate(project, reservation, now):
    if now >= reservation["expires"]:
        return "expired", None, None
    record = Path(reservation["record"])
    pin, state = receipt_pin(record, reservation["receipt"], f"{project}-{reservation['source']}")
    watch = record.parent if record.parent.is_dir() else None
    if pin != {key: reservation[key] for key in ("common", "revision", "resource_group")}:
        return None, "pinned verification receipt unavailable or changed", watch
    if state in ("interrupted", "failed"):
        return state, None, None
    if state != "passed":
        return None, "waiting for the pinned verification", watch
    wait, watch = quiet_queue(tuple(lane_homes(Path(reservation["queue_home"])).values()))
    return (None if wait else "complete"), wait, watch


def notify(project, reservation, result, key):
    labels = {
        "complete": "passed and the verification queue is quiet",
        "failed": "failed",
        "interrupted": "was interrupted",
        "expired": "did not reach a confirmed quiet handoff before expiry",
    }
    data = (f"Verification {reservation['receipt']} from {reservation['source']} "
            f"at {reservation['revision']} {labels[result]}.")
    action = ("Recheck the queue and proceed with the next authorized step when clear."
              if result == "complete" else
              "Review the pinned receipt and coordinate the next authorized step.")
    return channel.send(project, OWNER, reservation["next_owner"],
                        f"{data} {action} Preserve existing holds and approvals.", once=key)


def process(root, project):
    """Recheck the queue and recover a notice interrupted after channel delivery."""
    path = state_path(root, project)
    if not path.is_file():
        return None, None
    with locked(path):
        reservation = read(path)
        if reservation is None:
            return None, None
        if reservation["status"] != "pending":
            if reservation["status"] not in ("complete", "failed", "interrupted", "expired"):
                raise ValueError(f"invalid verification handoff status in {path}")
            return reservation, None
        key = notice_key(reservation)
        result = reservation.get("sending")
        try:
            prior = channel.prior_notice(project, OWNER, reservation["next_owner"], key) if result else None
        except channel.ChannelError:
            return dict(reservation, waiting="project channel unavailable"), None
        if not prior:
            result, reason, watch = evaluate(project, reservation, time.time())
            if time.time() >= reservation["expires"]:
                result = "expired"
            elif not result:
                return dict(reservation, waiting=reason), watch
            if result != reservation.get("sending"):
                reservation["sending"] = result
                durable_json(path, reservation)
            try:
                prior = notify(project, reservation, result, key)
            except channel.ChannelError:
                return dict(reservation, waiting="project channel unavailable"), None
        del reservation["sending"]
        reservation.update(status=result, notice=prior["id"])
        durable_json(path, reservation)
        return reservation, None
