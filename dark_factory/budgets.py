"""Per-user, cross-project leases for host resources."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from sys import float_info
import tempfile
import time
from uuid import UUID


RESOURCES = ("cpu", "ram_gb", "vram_gb", "disk_gb", "gpu_percent")
DEFAULT_TTL = 900
MAX_TTL = 86400
_SECOND = 10**9
_GIB = 1024**3
_TOKEN = re.compile(r"[0-9a-f]{64}")


class BudgetError(ValueError):
    """An invalid request, unavailable capacity, or unreadable ledger."""


def _state_dir():
    home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not home.is_absolute():
        home = Path.home() / ".local/state"
    return home / "dark-factory" / "budgets"


def _check_private(info, kind):
    if (stat.S_IFMT(info.st_mode) != kind or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise BudgetError("budget state must be private and owned by the current user")


@contextmanager
def _private_file(path, flags=os.O_RDONLY):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_private(os.fstat(fd), stat.S_IFREG)
        with os.fdopen(fd, encoding="utf-8", closefd=False) as handle:
            yield handle
    finally:
        os.close(fd)


@contextmanager
def _locked(*, write=False, nonblocking=False):
    root = _state_dir()
    path = root / "ledger.json"
    try:
        if write:
            root.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            root.parent.mkdir(mode=0o700, exist_ok=True)
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            try:
                path.lstat()
            except FileNotFoundError:
                yield None
                return
        for parent in (root.parent.parent, root.parent):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise BudgetError("budget state parent must be owned and writable only by this user")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _check_private(os.fstat(directory), stat.S_IFDIR)
            # Resolve both files through the same pinned Linux directory.
            pinned = Path(f"/proc/self/fd/{directory}")
            flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY
            with _private_file(pinned / "ledger.lock", flags) as lock:
                mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
                try:
                    fcntl.flock(lock, mode | (fcntl.LOCK_NB if nonblocking else 0))
                except BlockingIOError as error:
                    raise LedgerBusy("resource ledger busy") from error
                yield pinned / "ledger.json"
        finally:
            os.close(directory)
    except OSError as error:
        raise BudgetError(f"cannot access budget ledger: {error}") from error


def _write(path, boot, records):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "boot_id": boot, "reservations": records}, handle, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # Leases expire at reboot. Publication is the final fallible operation
        # so a directory sync failure cannot hide an already-issued token.
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _group_valid(group):
    return isinstance(group, str) and bool(group.strip())


def _validate_resources(resources):
    if not isinstance(resources, dict) or not resources or resources.keys() - set(RESOURCES):
        raise BudgetError("specify at least one supported resource")
    for key, amount in resources.items():
        if type(amount) not in (int, float) or not 0 < amount <= float_info.max:
            raise BudgetError(f"{key} must be a positive finite number")
    if resources.get("gpu_percent", 0) > 100:
        raise BudgetError("gpu_percent must be at most 100")


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _read(path):
    try:
        with _private_file(path) as handle:
            state = json.load(handle, object_pairs_hook=_unique_object)
        boot = state["boot_id"]
        records = state["reservations"]
        if type(state["version"]) is not int or state["version"] != 1 or str(UUID(boot)) != boot:
            raise ValueError("invalid ledger header")
        for digest, record in records.items():
            resources = record["resources"]
            _validate_resources(resources)
            expiry, device = record["expires_ns"], record["disk_device"]
            if (not _TOKEN.fullmatch(digest) or not _group_valid(record["group"])
                    or type(expiry) is not int or expiry <= 0
                    or ("disk_gb" in resources and (type(device) is not int or device < 0))
                    or ("disk_gb" not in resources and device is not None)):
                raise ValueError("invalid reservation")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise BudgetError(f"cannot read budget ledger: {error}") from error
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as error:
        raise BudgetError("corrupt budget ledger") from error
    return boot, records


def _boot_id():
    try:
        return str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()))
    except (OSError, ValueError) as error:
        raise BudgetError("boot ID unavailable") from error


def _now():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


def _active(state, boot, now):
    if state is None or state[0] != boot:
        return {}
    if any(record["expires_ns"] > now + MAX_TTL * _SECOND for record in state[1].values()):
        raise BudgetError("corrupt budget ledger expiry")
    return {digest: record for digest, record in state[1].items() if record["expires_ns"] > now}


def _memory_headroom(free, total):
    if 0 <= free <= total and total > 0:
        return max(0, free - total / 10)
    return None


def _ram_capacity():
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            label, _, value = line.partition(":")
            if label in {"MemTotal", "MemAvailable"}:
                amount, unit = value.split()
                if unit != "kB":
                    return None
                values[label] = int(amount) / 1024**2
        return _memory_headroom(values["MemAvailable"], values["MemTotal"])
    except (OSError, ValueError, KeyError, OverflowError):
        return None


def _gpu_capacity(requested):
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.free,utilization.gpu", "--format=csv,noheader,nounits"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="ascii", errors="replace",
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    rows = [line.split(",") for line in result.stdout.splitlines()]
    if not rows or any(len(row) != 3 for row in rows):
        return {}
    capacity = {}
    if "vram_gb" in requested:
        try:
            vram = [_memory_headroom(int(free) / 1024, int(total) / 1024) for total, free, _ in rows]
            if None not in vram:
                capacity["vram_gb"] = min(vram)
        except (ValueError, OverflowError):
            pass
    if "gpu_percent" in requested:
        try:
            loads = [int(load) for _, _, load in rows]
            if all(0 <= load <= 100 for load in loads):
                capacity["gpu_percent"] = max(0, 90 - max(loads))
        except ValueError:
            pass
    return capacity


def _disk(cwd, *, measure=False):
    try:
        fd = os.open(cwd, os.O_RDONLY | os.O_DIRECTORY)
        try:
            device = os.fstat(fd).st_dev
            if measure:
                usage = os.fstatvfs(fd)
                return device, usage.f_bavail * usage.f_frsize / _GIB
            return device, None
        finally:
            os.close(fd)
    except OSError as error:
        raise BudgetError("disk_gb telemetry unavailable for working directory") from error


def _totals(records, device):
    totals = dict.fromkeys(RESOURCES, 0)
    for record in records:
        for key, amount in record["resources"].items():
            if key != "disk_gb" or record["disk_device"] == device:
                totals[key] += amount
    return totals


def _summary(record, now):
    return {"group": record["group"], "resources": record["resources"], "disk_device": record["disk_device"],
            "remaining_seconds": (record["expires_ns"] - now) / _SECOND}


def _validate_ttl(ttl):
    if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
        raise BudgetError(f"ttl must be an integer from 1 to {MAX_TTL} seconds")


def reserve(group, cwd, resources, *, ttl=DEFAULT_TTL):
    """Admit a lease and return its public details and private token."""
    if not _group_valid(group):
        raise BudgetError("group must be non-empty")
    _validate_resources(resources)
    _validate_ttl(ttl)
    with _locked(write=True) as path:
        state = _read(path)
        boot = _boot_id()
        device = None
        capacity = {}
        if "cpu" in resources:
            capacity["cpu"] = os.cpu_count()
        if "ram_gb" in resources:
            capacity["ram_gb"] = _ram_capacity()
        if "disk_gb" in resources:
            device, capacity["disk_gb"] = _disk(cwd, measure=True)
        if resources.keys() & {"vram_gb", "gpu_percent"}:
            capacity.update(_gpu_capacity(resources))

        now = _now()
        records = _active(state, boot, now)
        used = _totals(records.values(), device)
        for key, amount in resources.items():
            limit = capacity.get(key)
            if limit is None:
                raise BudgetError(f"{key} telemetry unavailable")
            if used[key] + amount > limit:
                raise BudgetError(f"insufficient {key} capacity ({used[key]:g} reserved + {amount:g} requested > {limit:g})")

        token = secrets.token_hex(32)
        digest = _digest(token)
        while digest in records:
            token = secrets.token_hex(32)
            digest = _digest(token)
        record = {"group": group, "resources": resources, "disk_device": device, "expires_ns": now + ttl * _SECOND}
        records[digest] = record
        _write(path, boot, records)
        return {**_summary(record, now), "token": token}


def _digest(token):
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise BudgetError("unknown or expired reservation token")
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _change(token, ttl):
    digest = _digest(token)
    with _locked(write=True) as path:
        state = _read(path)
        boot, now = _boot_id(), _now()
        records = _active(state, boot, now)
        record = records.pop(digest, None)
        if record is None:
            raise BudgetError("unknown or expired reservation token")
        if ttl is not None:
            record["expires_ns"] = now + ttl * _SECOND
            records[digest] = record
        _write(path, boot, records)
    return _summary(record, now)


def renew(token, *, ttl=DEFAULT_TTL):
    """Reset an active lease's remaining lifetime without changing its resources."""
    _validate_ttl(ttl)
    return _change(token, ttl)


def release(token):
    """Release an active lease."""
    return _change(token, None)


def _snapshot():
    with _locked() as path:
        if path is None:
            return {}, 0
        state = _read(path)
        boot, now = _boot_id(), _now()
        return _active(state, boot, now), now


def list_reservations():
    records, now = _snapshot()
    return [_summary(record, now) for record in records.values()]


class LedgerBusy(BudgetError):
    """Retry after releasing any other admission locks."""


@contextmanager
def admission_holds(group, cwd):
    """Keep publication out of a short final claim, including the first lease."""
    with _locked(write=True, nonblocking=True) as path:
        records = _active(_read(path), _boot_id(), _now())
        yield _foreign_totals(records, group, cwd)


def foreign_reservations(group, cwd):
    """Sum active leases outside group (all groups for None), with disk scoped to cwd."""
    records, _ = _snapshot()
    return _foreign_totals(records, group, cwd)


def _foreign_totals(records, group, cwd):
    foreign = [record for record in records.values() if group is None or record["group"] != group]
    if not foreign:
        return {}
    device = None
    if any("disk_gb" in record["resources"] for record in foreign):
        device, _ = _disk(cwd)
    return _totals(foreign, device)


def reservations_by_group(cwd):
    """Read all groups once so renewal or expiry cannot skew overlap accounting."""
    records, _ = _snapshot()
    device = None
    if any("disk_gb" in row["resources"] for row in records.values()):
        device, _ = _disk(cwd)
    groups = {}
    for row in records.values():
        groups.setdefault(row["group"], []).append(row)
    return {group: _totals(rows, device) for group, rows in groups.items()}
