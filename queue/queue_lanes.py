"""Read-only discovery shared by the standalone queue and the monitor."""
import os
from pathlib import Path

CHECKS_ONLY_MARKER = ".pwq-checks-only"


def current_home():
    return Path(os.environ.get("ROADSIDE_QUEUE_HOME") or
                Path.home() / ".local/state/roadside-queue").expanduser().resolve()


def lane_homes(current):
    """Use the current state directory, keeping private test homes isolated."""
    default = current.with_name("roadside-queue")
    prefix = default.name + "-"
    homes = {"a": default}
    for path in sorted(current.parent.glob(prefix + "*")):
        if path.is_symlink() or not any((path / lock).is_file() for lock in ("lane.lock", "submit.lock")):
            continue
        name = path.name.removeprefix(prefix)
        homes[name if name and name != "a" else path.name] = path

    if current != default and current not in homes.values():
        if not current.name.startswith(prefix) and not default.exists() and len(homes) == 1:
            return {"a": current}
        name = current.name.removeprefix(prefix) or current.name
        while name in homes:
            name = prefix + name
        homes[name] = current
    return dict(sorted(homes.items()))


AGING_S = float(os.environ.get("ROADSIDE_QUEUE_AGING_S", "1800"))
PRIORITY_MAX_WAIT_S = 900


def rank(data, now):
    """Sort best first by change count initially, then oldest first after a bounded wait."""
    age = max(0.0, now - data["submitted"])
    if age >= PRIORITY_MAX_WAIT_S:
        return (True, 0, -data["submitted"])
    aged = int(age // AGING_S) if AGING_S > 0 else 0
    return (False, data.get("changes", 1) + aged, -data["submitted"])
