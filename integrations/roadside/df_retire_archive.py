"""Operator-selected historical checkout pins and private recovery records."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import tempfile

from dark_factory.state import GIT_COMMIT_ID, require
from dark_factory.work_queue import durable_json, sync_directory
from df_retire_extras import preserve_extras


@dataclass(frozen=True)
class Inventory:
    pins: dict
    empty_dirs: dict
    cutoff: str
    stamp: int


def inventory_for(repo, path):
    require(path.is_absolute() and path.resolve() == path, "expected canonical inventory path")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "inventory must be a private, owned regular file")
    rows = json.loads(path.read_text())
    require(isinstance(rows, list) and rows, "expected a nonempty inventory list")
    pins, empty_dirs = {}, {}
    for row in rows:
        if row["repo"] != str(repo):
            continue
        location = Path(row["path"])
        require(location.is_absolute() and location not in pins and row["ref"].startswith("refs/heads/task/")
                and GIT_COMMIT_ID.fullmatch(row["sha"]), "invalid or duplicate task inventory pin")
        pins[location] = row["ref"], row["sha"]
        names = row.get("empty_dirs", [])
        require(isinstance(names, list) and all(isinstance(item, str) and item and item != "."
                and not Path(item).is_absolute() and ".." not in Path(item).parts
                and Path(item).as_posix() == item and ".git" not in Path(item).parts for item in names),
                "unsafe empty directory pin")
        empty_dirs[location] = tuple(names)
    require(pins, "inventory has no entries for this repository")
    cutoff = datetime.fromtimestamp(info.st_mtime_ns // 10**9, timezone.utc).replace(
        microsecond=info.st_mtime_ns % 10**9 // 1000)
    return Inventory(pins, empty_dirs, cutoff.isoformat(), info.st_mtime_ns)


def prepare_record(root, repo, entry, main, owners, extras, empty_dirs):
    parent = root / "retired-worktrees"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    require(parent.resolve() == parent and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "expected a private retirement directory")
    folder = Path(tempfile.mkdtemp(dir=parent, prefix="task-"))
    sync_directory(parent)
    if extras:
        preserve_extras(entry.path, extras, folder / "settings")
    record = dict(repo=str(repo), path=str(entry.path), ref=entry.ref, sha=entry.tip, main=main,
                  assignments=owners, empty_dirs=empty_dirs, settings=list(extras.config_paths) if extras else [],
                  status="prepared")
    receipt = folder / "retirement.json"
    durable_json(receipt, record)
    return receipt, record
