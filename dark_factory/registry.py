"""Durable, local operator-owned registry of Factory run directories."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time

from .binary_lanes import AGENT_PROJECT
from .state import RunStore, nonempty
from .task_queue import live_jobs, pending_jobs, queue_units
from .watch import attempt_health
from .work_summary import task_summary
from .work_queue import local_json


RUN_ID = re.compile(r"[0-9a-f]{64}")
HEARTBEAT_MAX_AGE = 15
FLOW_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
TERMINAL = {"delivered", "completed", "cancelled"}
MANAGED_PHASES = {"ready", "working", "repair", "check", "checking", "review", "reviewing",
                  "stage", "verify", "verifying"}
RUN_STATE_ORDER = ("active", "waiting", "managed", "outside", "history", "unavailable")
ROADSIDE_PROJECT = "roadside"


def project_lanes(rows):
    """Fold confirmed lane runs into their project without changing controller identities."""
    from .current_jobs import repository_common

    common = lru_cache(maxsize=None)(repository_common)
    groups = {row["project_group"]["id"]: row["project_group"] for row in rows}

    @lru_cache(maxsize=None)
    def repositories(group):
        return {common(Path(task["git"]["destination"])) for row in rows
                if row["project_group"]["id"] == group for task in row["tasks"] if task.get("git")} - {None}

    for row in rows:
        group = row["project_group"]["id"]
        lane = AGENT_PROJECT.fullmatch(group)
        if lane and lane[1] in groups and row["tasks"] and all(
                (task.get("git") or {}).get("target_branch") == "integration" + lane[2]
                and common(Path(task["git"]["destination"])) in repositories(lane[1])
                for task in row["tasks"]):
            yield dict(row, project_group=groups[lane[1]], flow_group=group)
        else:
            yield row


def review_root():
    return Path.home() / ".local/share/dark-factory/projects"


def project_group(path, ident, name, declared=None):
    if declared:
        return declared
    root = review_root().resolve()
    if path.is_relative_to(root):
        relative = path.relative_to(root).parts
        if len(relative) >= 4 and relative[1] == "reviews":
            group = relative[0]
            label = "Roadside Picnic" if group == ROADSIDE_PROJECT else group.replace("-", " ").title()
            return {"id": group, "name": label}
    return {"id": ident if nonempty(ident) else "unavailable",
            "name": name if nonempty(name) else "Current run"}


def run_identity(path):
    return hashlib.sha256(os.fsencode(Path(path).resolve())).hexdigest()


def ephemeral(path):
    path = Path(path).resolve()
    roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp"), Path("/var/tmp"), Path("/dev/shm")}
    return any(path == root or root in path.parents for root in roots)


class RunJournalMissing(ValueError):
    """A journal path has yet to contain an events file."""


def read_run(path):
    """Journal publication is atomic, so catalog reads need not create a lock."""
    path = Path(path)
    journal = path / "events.json"
    if path.resolve() != path or journal.resolve() != journal:
        raise ValueError("Run journal is unavailable")
    try:
        mode = journal.lstat().st_mode
    except FileNotFoundError as error:
        raise RunJournalMissing("Run journal is unavailable") from error
    if not stat.S_ISREG(mode):
        raise ValueError("Run journal is unavailable")
    state = RunStore(path)._load()
    if state["project"] is None:
        raise ValueError("Run is not initialized")
    return state


def recorded_task_scope(record):
    """Return the persisted repository and declared paths for a run, if complete."""
    fields = {"paths", "git_destinations", "git_common_dirs"}
    scope = record.get("task_scope")
    if not isinstance(scope, dict) or scope.keys() != fields:
        return None
    paths = {}
    for key, values in scope.items():
        if not isinstance(values, list) or not all(
                isinstance(value, str) and value.isprintable() and Path(value).is_absolute()
                and str(Path(value)) == value and ".." not in Path(value).parts for value in values):
            return None
        paths[key] = tuple(Path(value) for value in values)
    if (not paths["paths"] or not set(paths["git_destinations"]) <= set(paths["paths"])
            or bool(paths["git_destinations"]) != bool(paths["git_common_dirs"])):
        return None
    return paths


def registration_task_scope(state, cache=None):
    """Capture task ownership while the immutable task specifications are readable."""
    from .current_jobs import repository_common

    paths, destinations = set(), set()
    known_repos = {} if cache is None else cache
    for task in state["tasks"].values():
        spec = task["spec"]
        delivery = spec["delivery"]
        paths.update(map(Path, (spec["workspace"], delivery["source"], delivery["destination"])))
        if delivery["adapter"] == "git":
            destinations.add(Path(delivery["destination"]))
    try:
        if not paths or any(not str(path).isprintable() or path.resolve() != path for path in paths):
            return None
        for repo in destinations - known_repos.keys():
            known_repos[repo] = repository_common(repo)
        common_dirs = {known_repos[repo] for repo in destinations}
    except (OSError, RuntimeError, ValueError):
        return None
    if None in common_dirs:
        return None
    return {"paths": sorted(map(str, paths)), "git_destinations": sorted(map(str, destinations)),
            "git_common_dirs": sorted(common_dirs)}


class RunRegistry:
    def __init__(self, root=None):
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        self.root = Path(root or state / "dark-factory").resolve()
        self.path = self.root / "runs.json"
        self.forgotten_path = self.root / "unregistered.json"
        self._warned_forgotten = False

    @contextmanager
    def locked(self):
        # A fresh XDG state home must also be safe for private channel notices.
        self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / "registry.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def records(self):
        if not self.path.is_file():
            return []
        records = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("Invalid Factory run registry")
        return records

    def forgotten(self):
        """Ids an operator unregistered: backfill skips them, any register that re-adds one clears it.

        A corrupt record reads as empty (with a warning), so it cannot break every register."""
        if not self.forgotten_path.is_file():
            return []
        try:
            ids = json.loads(self.forgotten_path.read_text(encoding="utf-8"))
            if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                raise ValueError("not a list of ids")
        except ValueError as error:
            if not self._warned_forgotten:
                print(f"warning: ignoring invalid {self.forgotten_path}: {error}", file=sys.stderr)
                self._warned_forgotten = True
            return []
        self._warned_forgotten = False
        return ids

    def write(self, records, path=None):
        path = path or self.path
        with tempfile.NamedTemporaryFile(mode="w", dir=self.root, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                json.dump(records, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, path)
                descriptor = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                temporary.unlink(missing_ok=True)

    def register(self, path, *, automatic=False, honor_unregistered=False):
        """Add a run to the catalog. Re-adding an unregistered run clears its record,
        unless `honor_unregistered` (backfill) asks to leave such a run out."""
        path = Path(path).resolve()
        if automatic and ephemeral(path):
            return None
        state = read_run(path)
        ident = run_identity(path)
        project = state["project"]
        with self.locked():
            records = self.records()
            forgotten = self.forgotten()
            if ident in forgotten:
                if honor_unregistered:
                    return None
                self.write([i for i in forgotten if i != ident], self.forgotten_path)
            record = next((record for record in records if record.get("id") == ident), None)
            if record is None:
                record = {"id": ident, "path": str(path), "name": project["name"],
                          "project_id": project["id"], "revision": project["revision"],
                          "project_group": project_group(path, project["id"], project["name"],
                                                         project.get("project_group")),
                          "registered_at": datetime.now(timezone.utc).isoformat()}
                records.append(record)
                if scope := registration_task_scope(state):
                    record["task_scope"] = scope
                self.write(records)
            elif recorded_task_scope(record) is None and (scope := registration_task_scope(state)):
                record["task_scope"] = scope
                self.write(records)
        return ident

    def unregister(self, run):
        """Drop one catalog entry, named by run id or run path. The run folder is untouched."""
        ident = run if isinstance(run, str) and RUN_ID.fullmatch(run) else run_identity(run)
        with self.locked():
            records = self.records()
            kept = [record for record in records if record.get("id") != ident]
            if len(kept) == len(records):
                raise ValueError(f"Run is not in the catalog: {run}")
            self.write(sorted({*self.forgotten(), ident}), self.forgotten_path)
            self.write(kept)
        return ident

    def backfill(self, root=None):
        """Discover the established user review layout without following symlinks."""
        root = Path(root or review_root()).resolve()
        if not root.is_dir():
            return
        # Real runs use project/reviews/review-name/run[-revisionN]. Allow
        # a few nested pilot layouts, not unbounded scans of artifact trees.
        for project in root.iterdir():
            reviews = project / "reviews"
            if project.is_symlink() or reviews.is_symlink() or not reviews.is_dir():
                continue
            for folder, directories, files in os.walk(reviews, followlinks=False):
                current = Path(folder)
                depth = len(current.relative_to(reviews).parts)
                directories[:] = [name for name in directories
                                  if depth < 5 and not name.startswith(".")
                                  and not (current / name).is_symlink()
                                  and name not in {"target", "node_modules", "assets", "media", "__pycache__"}]
                if current.name.startswith("run") and "events.json" in files:
                    try:
                        self.register(current, honor_unregistered=True)
                    except (OSError, ValueError, KeyError, TypeError):
                        # A malformed legacy fixture does not hide valid runs.
                        continue
                    directories.clear()


def retry_guidance(job):
    """Bounded operator guidance without copying arbitrary worker or review text."""
    if not isinstance(job, dict) or job.get("phase") != "blocked":
        return ""
    reason = job.get("reason")
    if reason == "review requested repair; retry limit reached":
        action = ("Review requested changes. For code, request a scoped successor, file clearance, "
                  "a new check and independent review. Evidence-only disputes require approval for re-review.")
    elif reason in ("attempt limit reached", "worker retry limit reached",
                    "worker capacity unavailable; retry limit reached"):
        action = "Inspect worker exit and capacity with the lead. Preserve the candidate and attempt history."
    else:
        return ""
    attempt, revision = job.get("attempt"), job.get("revision")
    count = f" on attempt {attempt}" if type(attempt) is int and 1 <= attempt <= 4 else ""
    pin = f" at {revision[:10]}" if isinstance(revision, str) and re.fullmatch("[0-9a-f]{40}", revision) else ""
    return f"Retry limit reached{count}{pin}. {action}"


def current_heartbeat(beat, group):
    now = time.time()
    if (isinstance(beat, dict) and beat.get("group") == group
            and beat.get("event") == "heartbeat" and type(beat.get("timestamp")) is int
            and now - HEARTBEAT_MAX_AGE <= beat["timestamp"] <= now):
        return beat
    return None


def heartbeat_job_ids(beat):
    ids = beat.get("manifest_job_ids") if beat is not None else None
    if (isinstance(ids, list) and all(isinstance(name, str) and FLOW_JOB_ID.fullmatch(name) for name in ids)
            and len(ids) == len(set(ids))):
        return frozenset(ids)
    return None


def confirmed_withdrawals(state):
    """Hide a cancelled review only while its terminal evidence still matches."""
    jobs, leases, batch = state.get("jobs"), state.get("leases", {}), state.get("stage_batch", {})
    if not all(isinstance(item, dict) for item in (jobs, leases, batch)):
        return set()
    members = batch.get("members", [])
    if not isinstance(members, list):
        return set()
    result = set()
    for name, row in jobs.items():
        if not isinstance(row, dict) or not isinstance(record := row.get("withdrawal"), dict):
            continue
        if (name in leases or name in members or name == state.get("stage_owner")
                or row.get("uncertain_dispatch") or "in_flight" in row
                or row.get("phase") != "blocked" or row.get("reason") != "owner withdrew reviewed candidate"):
            continue
        attempt = row.get("attempt")
        if (type(attempt) is not int or not 1 <= attempt <= 4
                or row.get("run_name") != (name if attempt == 1 else f"{name}-retry-{attempt}")
                or not all(nonempty(record.get(k)) for k in ("group", "revision", "check", "reason",
                                                             "review_launch", "journal"))
                or not isinstance(record.get("lease"), dict) or not record["lease"]
                or type(record.get("time")) is not int):
            continue
        pins = dict(group=state.get("group"), job=name, attempt=attempt, revision=row.get("revision"),
                    check=row.get("job_id"), time=row.get("updated"))
        if all(record.get(key) == value for key, value in pins.items()):
            result.add(name)
    return result


def confirmed_successors(state, links, names):
    """Archive only released failures with an explicitly linked, started replacement."""
    if not isinstance(links, dict) or not names:
        return {}
    jobs = state.get("jobs")
    leases = state.get("leases", {})
    batch = state.get("stage_batch", {})
    if not all(isinstance(item, dict) for item in (jobs, leases, batch)):
        return {}
    if not isinstance(batch.get("members", []), list):
        return {}
    result = {}
    for old, new in links.items():
        if (not isinstance(new, str) or old not in names or new not in names or new in links
                or old in leases or old == state.get("stage_owner")
                or old in batch.get("members", ())):
            continue
        prior, current = jobs.get(old), jobs.get(new)
        if not isinstance(prior, dict) or not isinstance(current, dict):
            continue
        if (prior.get("phase") != "blocked" or prior.get("uncertain_dispatch") or prior.get("in_flight")
                or prior.get("reason") not in ("worker exited without a new commit",
                                               "review requested repair; retry limit reached", "attempt limit reached")
                or current.get("uncertain_dispatch") or current.get("phase") not in
                ("working", "check", "checking", "review", "reviewing", "stage", "verify", "verifying",
                 "verified", "blocked", "repair")):
            continue
        attempt = current.get("attempt")
        if (type(attempt) is int and 1 <= attempt <= 4
                and current.get("run_name") == (new if attempt == 1 else f"{new}-retry-{attempt}")):
            result[old] = new
    return result


def retired_flow(folder, state, heartbeat, *, allow_fresh=False):
    """Only an explicitly retired, drained controller can leave the live dashboard."""
    if not heartbeat or heartbeat.get("group") != folder.name or heartbeat.get("event") != "heartbeat":
        return False
    stamp = heartbeat.get("timestamp")
    if type(stamp) is not int or not 0 < stamp <= time.time():
        return False
    if not allow_fresh and current_heartbeat(heartbeat, folder.name):
        return False
    marker = local_json(folder / "retired.json")
    if marker != {"group": folder.name, "last_heartbeat": stamp}:
        return False
    ids = heartbeat_job_ids(heartbeat)
    jobs = state.get("jobs")
    if (ids is None or heartbeat.get("blockers") or heartbeat.get("blocked_stage_id")
            or state.get("group") != folder.name or not isinstance(jobs, dict)
            or state.get("leases") or state.get("stage_owner") or state.get("stage_batch")):
        return False
    for job in jobs.values():
        if (not isinstance(job, dict) or job.get("phase") not in ("verified", "blocked", "ready")
                or job.get("in_flight") or job.get("uncertain_dispatch")):
            return False
    return all(jobs.get(name, {}).get("phase") == "verified" for name in ids)


def known_destination(value):
    return nonempty(value) and value.isprintable() and Path(value).is_absolute()


def flow_context(row, flow):
    """Classify stopped single-task runs without changing the delivery journal."""
    if row["state"] != "waiting" or len(row["tasks"]) != 1:
        return row
    task = row["tasks"][0]
    name = task.get("id")
    jobs = flow.get("jobs")
    integration = flow.get("integration")
    if (not isinstance(name, str) or not FLOW_JOB_ID.fullmatch(name)
            or not isinstance(jobs, dict) or not known_destination(integration)):
        return row
    destination = (task.get("git") or {}).get("destination")
    if not known_destination(destination):
        return row | {"note": "Unknown Git destination · inspect run evidence"}

    manifest_ids = flow.get("manifest_job_ids")
    base = re.sub(r"-retry-[0-9]+$", "", name)
    if not FLOW_JOB_ID.fullmatch(base):
        return row
    if name != base and (name in jobs or name in (manifest_ids or ())):
        if base in jobs or base in (manifest_ids or ()):
            return row  # Both a literal job name and a retry are possible.
        base = name
    job = jobs.get(base, {})
    if not isinstance(job, dict):
        return row
    protected = job.get("uncertain_dispatch") or base == flow.get("stage_owner")
    outside = manifest_ids is not None and base not in manifest_ids and not protected
    if Path(destination) != Path(integration):
        if outside:
            return row | {"state": "outside", "note": "Different Git destination · outside current flow"}
        return row | {"note": "Different Git destination · inspect run evidence"}
    outside_note = "Outside current manifest · inspect run evidence"
    if base not in jobs:
        return row | {"state": "outside", "note": outside_note} if outside else row
    current = job.get("run_name")
    attempt = job.get("attempt")
    if type(attempt) is not int or not 1 <= attempt <= 4:
        return row
    if job.get("retry_reserved") is True and attempt > 1:
        # Capacity failover reserves the next attempt before changing run_name.
        attempt -= 1
    runs = [base] + [f"{base}-retry-{n}" for n in range(2, attempt + 1)]
    if current != runs[-1] or name not in runs:
        return row
    if name != current:
        return row | {"state": "history", "note": f"Superseded by {current}"}
    phase = job.get("phase")
    if phase == "verified":
        return row | {"state": "history", "note": "Verified on integration · delivery tracked separately"}
    if phase == "blocked":
        if base in flow.get("withdrawn", ()):
            return row | {"state": "history", "note": "Withdrawn before staging · review retained"}
        if successor := flow.get("superseded_by", {}).get(base):
            return row | {"state": "history", "note": f"Superseded by {successor}"}
        if flow.get("retired") and not protected:
            return row | {"state": "outside", "note": "Retired lane · inspect run evidence"}
        if outside:
            return row | {"state": "outside", "note": outside_note}
        reason = str(job.get("reason", ""))
        if reason.startswith("worktree is not clean:"):
            note = "Uncommitted draft · inspect the worktree"
        elif "limit reached" in reason:
            note = retry_guidance(job) or "Retry limit reached · review the last attempt"
        elif reason.startswith("review completed without a structured"):
            note = "Missing verdict · check the review report"
        elif reason.startswith("worker exited without a new commit"):
            note = "No new commit · compare the branch with integration"
        else:
            note = "Inspect flow evidence"
        return row | {"note": "Blocked · " + note}
    if isinstance(phase, str) and phase in MANAGED_PHASES:
        if not flow.get("controller_live"):
            return row | {"note": "Check controller heartbeat · last phase " + phase}
        return row | {"state": "managed", "note": f"Managed by flow · {phase}"}
    return row


class RunCatalog:
    def __init__(self, registry, default):
        self.registry = registry
        self.default = Path(default).resolve()
        self.default_id = run_identity(self.default)
        self.cache = {}
        self.lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._poll_snapshot = None

    def poll_snapshot(self):
        """Share a short-lived read-only view across dashboard GET requests."""
        with self._poll_lock:
            try:
                info = self.registry.path.stat()
                version = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            except OSError:
                self._poll_snapshot = None
                return self.describe()
            if self._poll_snapshot is not None:
                saved, expires, snapshot = self._poll_snapshot
                if saved == version and time.monotonic() < expires:
                    return snapshot
            snapshot = self.describe()
            self._poll_snapshot = (version, time.monotonic() + 1, snapshot)
            return snapshot

    def records(self):
        records = self.registry.records()
        if not any(record.get("id") == self.default_id for record in records):
            records.append({"id": self.default_id, "path": str(self.default),
                            "name": "Current run", "project_id": "", "revision": ""})
        return records

    def resolve(self, ident):
        if not isinstance(ident, str) or not RUN_ID.fullmatch(ident):
            return None
        return self.resolve_many([ident]).get(ident)

    def resolve_many(self, identifiers):
        """Check a request's run identities against one current registry read."""
        pending = {key for key in identifiers if isinstance(key, str) and RUN_ID.fullmatch(key)}
        paths = {}
        if self.default_id in pending:
            paths[self.default_id] = self.default
            pending.remove(self.default_id)
        if not pending:
            return paths
        try:
            records = self.registry.records()
        except (OSError, ValueError):
            return paths
        for record in records:
            ident = record.get("id") if isinstance(record, dict) else None
            if not isinstance(ident, str) or ident not in pending:
                continue
            try:
                path = Path(record["path"])
                if path.is_absolute() and path.resolve() == path and run_identity(path) == ident:
                    paths[ident] = path
                    pending.remove(ident)
                    if not pending:
                        break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return paths

    @staticmethod
    def with_heartbeats(path, row, state):
        if state is None:
            return row
        stalled, health = attempt_health(RunStore(path), state)
        if not health:
            return row
        alerts = {entry["task_id"]: entry["reason"] for entry in stalled}
        tasks = []
        for task in row["tasks"]:
            task_id = task["id"]
            if task_id in health:
                task = task | health[task_id]
            if task_id in alerts:
                task = task | {"stall_reason": alerts[task_id]}
            tasks.append(task)
        return row | {"tasks": tasks}

    def with_live_state(self, path, row, state, submissions, get_units):
        row = self.with_heartbeats(path, row, state)
        jobs = live_jobs(path, submissions, get_units)
        if jobs:
            row = row | {"tasks": [task | {"queue_jobs": jobs[task["id"]]} if task["id"] in jobs else task
                                   for task in row["tasks"]]}
        if row["state"] == "active" and not jobs and all(
                task["status"] in TERMINAL or task["status"] == "blocked" or task.get("awaiting_supervisor")
                or task.get("heartbeat") == "stopped"
                for task in row["tasks"]):
            return row | {"state": "waiting"}
        return row

    def describe_run(self, record, get_units=None):
        ident = record["id"]
        row = {key: record.get(key, "") for key in ("id", "name", "project_id", "revision", "registered_at")}
        row["url"] = f"/runs/{ident}/"
        row["default"] = ident == self.default_id
        try:
            path = Path(record["path"])
            if path.resolve() != path or run_identity(path) != ident:
                raise ValueError("Run path changed")
            journal = path / "events.json"
            if journal.resolve() != journal:
                raise ValueError("Run journal is not canonical")
            metadata = journal.stat()
            signature = (metadata.st_ino, metadata.st_mtime_ns, metadata.st_size)
            cached = self.cache.get(ident)
            if cached and cached[0] == signature:
                return self.with_live_state(path, *cached[1:], get_units)
            state = read_run(path)
            project = state["project"]
            group = project_group(path, project["id"], project["name"], project.get("project_group"))
            deliveries = {e["task_id"]: e["timestamp"] for e in state["events"]
                          if e["type"] == "finish_delivery"}
            tasks = []
            for task in state["tasks"].values():
                attempt = task["attempts"][-1] if task["attempts"] else {}
                task_id = task["spec"]["id"]
                name = task["spec"].get("name") or task_id
                if name == task_id and len(state["tasks"]) == 1:
                    name = project["name"]
                tasks.append({"id": task_id, "name": name,
                              "status": task["status"], "worker": attempt.get("worker"),
                              "agent_id": task.get("agent_id"),
                              "model": attempt.get("model"),
                              "reasoning_effort": attempt.get("reasoning_effort"),
                              "contributors": attempt.get("contributors", {}),
                              "attempt_id": task.get("current_attempt"),
                              **task_summary(task, deliveries.get(task["spec"]["id"]))})
            row.update(name=project["name"], project_id=project["id"], revision=project["revision"],
                       project_group=group,
                       roadside_queue=group["id"] == ROADSIDE_PROJECT,
                       state="history" if all(task["status"] in TERMINAL for task in tasks) else "active",
                       tasks=tasks, delivered=sum(task["status"] == "delivered" for task in tasks),
                       latest_event=state["events"][-1]["timestamp"])
            running = any(task["status"] == "running" and task.get("writer_pending")
                          for task in state["tasks"].values())
            heartbeat_state = state if running else None
            submissions = pending_jobs(state["tasks"])
            self.cache[ident] = (signature, row, heartbeat_state, submissions)
            return self.with_live_state(path, row, heartbeat_state, submissions, get_units)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.cache.pop(ident, None)
            path = record.get("path")
            group = project_group(Path(path) if isinstance(path, str) else Path(),
                                  row["project_id"], row["name"],
                                  record.get("project_group"))
            return row | {"state": "unavailable", "tasks": [], "delivered": 0, "project_group": group,
                          "roadside_queue": group["id"] == ROADSIDE_PROJECT,
                          "note": "Run journal unavailable or unreadable"}

    def describe(self):
        with self.lock:
            error = None
            try:
                records = self.records()
            except (OSError, ValueError, TypeError, AttributeError):
                records = [{"id": self.default_id, "path": str(self.default),
                            "name": "Current run", "project_id": "", "revision": ""}]
                error = "Run registry unavailable"
            get_units = lru_cache(maxsize=1)(queue_units)
            rows = [self.describe_run(record, get_units) for record in records
                    if isinstance(record, dict) and isinstance(record.get("id"), str)
                    and RUN_ID.fullmatch(record["id"])]
            @lru_cache(maxsize=None)
            def flow(group):
                if not group or group in {".", ".."} or Path(group).name != group:
                    return {}
                try:
                    path = self.registry.root / "flows" / group / "state.json"
                    snapshot = local_json(path.with_name("heartbeat.json"))
                    beat = current_heartbeat(snapshot, group)
                    data = json.loads(path.read_text())
                    if isinstance(data, dict) and data.get("group") == group:
                        ids = heartbeat_job_ids(beat)
                        live = beat is not None and ("manifest_job_ids" not in beat or ids is not None)
                        return data | {"controller_live": live, "manifest_job_ids": ids,
                                       "withdrawn": confirmed_withdrawals(data),
                                       "superseded_by": confirmed_successors(data, (beat or {}).get("superseded_by"), ids),
                                       "retired": not beat and retired_flow(path.parent, data, snapshot)}
                    return {}
                except (OSError, ValueError, AttributeError):
                    return {}

            rows = [flow_context(row, flow(row["project_group"]["id"])) if row["state"] == "waiting"
                    else row for row in rows]
            rows.sort(key=lambda row: row.get("latest_event", ""), reverse=True)
            rows.sort(key=lambda row: not row.get("note", "").startswith("Blocked ·"))
            rows.sort(key=lambda row: RUN_STATE_ORDER.index(row["state"]))
            return {"runs": list(project_lanes(rows)), "default": self.default_id, "error": error}
