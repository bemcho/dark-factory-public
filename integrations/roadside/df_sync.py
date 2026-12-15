"""Synchronize flow claims and terminal status into an opted-in backlog."""
import fcntl
import os
from pathlib import Path
import re
import subprocess
import tempfile


ID_TOKEN = re.compile(r"\*\*([A-Za-z][A-Za-z0-9._-]*)\b")
TASK_CLAIM = re.compile(r"\*\*\[task/[^\]]+\]\*\*")
STATUS = re.compile(r"<!-- df-flow: (?:blocked|verified)(?: .*?)? -->")


def _git(path, *args):
    result = subprocess.run(["git", "-C", str(path), *args], check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


def _linked_checkout(path):
    root = Path(path).resolve(strict=True)
    top = Path(_git(root, "rev-parse", "--show-toplevel")).resolve()
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir")).resolve()
    common_dir = Path(_git(root, "rev-parse", "--git-common-dir"))
    if not common_dir.is_absolute():
        common_dir = (root / common_dir).resolve()
    if top != root or git_dir == common_dir:
        raise ValueError(f"integration must be a linked Git checkout: {root}")
    return root, git_dir


def _atomic_replace(path, old, new):
    """Replace bytes atomically, refusing to clobber a concurrent edit."""
    if path.read_bytes() != old:
        raise RuntimeError(f"backlog changed while syncing: {path}")
    mode = path.stat().st_mode
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(new)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if path.read_bytes() != old:
            raise RuntimeError(f"backlog changed while syncing: {path}")
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _row_id(line):
    match = ID_TOKEN.search(line)
    return match.group(1) if match else None


def _update_line(line, job, record):
    task_id = job["id"]
    if _row_id(line) != task_id or not line.startswith("- ["):
        return line

    name = job["name"]
    branch = job.get("branch", f"task/{name}")
    if not isinstance(branch, str) or not branch or any(c.isspace() for c in branch):
        raise ValueError(f"{task_id}: invalid branch claim")
    claim = f"**[{branch}]**"
    existing = TASK_CLAIM.search(line)
    if existing:
        line = line[:existing.start()] + claim + line[existing.end():]
    else:
        # Insert beside the stable ID, without disturbing other owner labels.
        id_match = ID_TOKEN.search(line)
        line = line[:id_match.start()] + claim + " " + line[id_match.start():]

    phase = record.get("phase")
    status = ""
    if phase == "blocked":
        reason = str(record.get("reason", "")).replace("--", "—").replace("<", "‹").replace(">", "›")
        status = f"<!-- df-flow: blocked {reason} -->" if reason else "<!-- df-flow: blocked -->"
    elif phase == "verified":
        revision = record.get("revision", "")
        status = f"<!-- df-flow: verified {revision} -->" if revision else "<!-- df-flow: verified -->"
    line = STATUS.sub("", line)
    base = line.rstrip(" \t")
    return base + line[len(base):] + status


def sync(manifest, state):
    """Synchronize opted-in todo-new rows after the scheduler saves state.

    A manifest without ``todo`` opts out. Jobs map stable backlog IDs through
    ``id``; their branch defaults to ``task/<name>``. Only exact checklist rows
    and this helper's own terminal status comment are changed.
    """
    if "todo" not in manifest:
        return 0
    integration, git_dir = _linked_checkout(manifest["integration"])
    todo = Path(manifest["todo"])
    if not todo.is_absolute():
        raise ValueError("todo path must be absolute")
    if todo.is_symlink():
        raise ValueError("todo must be a regular file inside the linked integration checkout")
    todo = todo.resolve(strict=True)
    if not todo.is_relative_to(integration) or todo.is_symlink() or not todo.is_file():
        raise ValueError("todo must be a regular file inside the linked integration checkout")

    jobs = manifest.get("jobs")
    records = state.get("jobs")
    if not isinstance(jobs, list) or not isinstance(records, dict):
        raise ValueError("flow manifest jobs and state jobs are required")
    by_id = {}
    for job in jobs:
        if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"]:
            raise ValueError("each flow job requires a backlog id")
        if job["id"] in by_id:
            raise ValueError(f"duplicate backlog id {job['id']!r}")
        by_id[job["id"]] = job

    lock_path = git_dir / "df-backlog-sync.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if todo.is_symlink() or not todo.is_file():
            raise ValueError("todo must remain a regular file")
        raw = todo.read_bytes()
        text = raw.decode("utf-8")
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()
        matches = {task_id: [] for task_id in by_id}
        for index, line in enumerate(lines):
            task_id = _row_id(line) if line.startswith("- [") else None
            if task_id in matches:
                matches[task_id].append(index)
        changed = 0
        for task_id, job in by_id.items():
            indexes = matches[task_id]
            if len(indexes) > 1:
                raise ValueError(f"backlog id {task_id!r} appears more than once")
            if not indexes or job["name"] not in records:
                continue
            record = records[job["name"]]
            if not isinstance(record, dict):
                raise ValueError(f"invalid flow state for {job['name']!r}")
            index = indexes[0]
            updated = _update_line(lines[index], job, record)
            if updated != lines[index]:
                lines[index] = updated
                changed += 1
        if changed:
            ending = newline if text.endswith(("\n", "\r")) else ""
            _atomic_replace(todo, raw, (newline.join(lines) + ending).encode("utf-8"))
        return changed
