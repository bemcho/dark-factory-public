"""Look for local consumers outside DF's registered launches before retiring a checkout."""
import json
import os
from pathlib import Path

from dark_factory.queue_lanes import current_home, lane_homes


def in_use(path):
    """Check observable processes of this user, including shells parked in a checkout."""
    needle = os.fsencode(path)
    prefix = needle + b"/"
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            for link in (proc / "cwd", proc / "exe", *(proc / "fd").iterdir()):
                try:
                    target = os.readlink(os.fsencode(link))
                except (FileNotFoundError, PermissionError):
                    continue
                if target == needle or target.startswith(prefix):
                    return proc.name
            args = (proc / "cmdline").read_bytes()
            if prefix in args or needle + b"\0" in args or prefix in (proc / "maps").read_bytes():
                return proc.name
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # A process can exit or become inaccessible while procfs is being read.
            continue
    return None


class QueueActivity:
    """Cache terminal receipts by inode and timestamps. Recheck new submissions under lock."""

    def __init__(self):
        self.finished = set()
        self.preview = None

    def references(self, stack, lock, *, refresh):
        if not refresh and self.preview is not None:
            return self.preview
        homes = lane_homes(current_home())
        if refresh:
            for home in homes.values():
                if home.exists():
                    lock(stack, home / "submit.lock", shared=True, optional=True)
        active = []
        for home in homes.values():
            for receipt in home.glob("*/job.json"):
                info = receipt.stat()
                key = (receipt, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
                if key in self.finished:
                    continue
                job = json.loads(receipt.read_text())
                if job["state"] in {"passed", "failed", "interrupted", "cancelled"}:
                    self.finished.add(key)
                    continue
                checkout = Path(job["checkout"])
                if not checkout.is_absolute():
                    raise ValueError(f"invalid queue checkout at {receipt}")
                active.append((checkout.resolve(), job.get("common"), job.get("checkout_branch")))
        if homes != lane_homes(current_home()):
            raise ValueError("queue lanes changed during retirement")
        self.preview = active
        return active
