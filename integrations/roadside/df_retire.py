"""Conservative, local retirement of Dark Factory Git task checkouts."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import sys
import tempfile
import time

from dark_factory.current_jobs import repository_common
from dark_factory.promotion import verify_delivery
from dark_factory.registry import RunRegistry, recorded_task_scope, run_identity
from dark_factory.state import GIT_COMMIT_ID, RunStore, apply as apply_event, launch_observation, require
from dark_factory.task_queue import pending_jobs
from dark_factory.work_queue import durable_json
from df_retire_activity import QueueActivity, in_use
from df_retire_archive import inventory_for, prepare_record
from df_retire_equivalence import compare_to_main
from df_retire_extras import inspect_extras
from df_flow import load_state, json_object, read_manifest
from df_flow_reconcile import verified_evidence, verified_pins


MAIN = "refs/heads/main"
TASK_REF = "refs/heads/task/"
RECONCILE_LIMIT = 4
RECONCILE_TIMEOUT = 20
GIT_MARKERS = (
    "locked", "index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD",
    "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_START",
)
INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
                OverflowError, subprocess.SubprocessError)


class Skip(ValueError):
    """Evidence about an individual candidate is insufficient."""


class CatalogError(ValueError):
    """The registry cannot establish safe ownership for this repository."""


def git(repo, *args, allowed=(0,)):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false",
         "-c", "core.ignoreStat=false", "-c", "core.untrackedCache=false",
         "-c", "core.trustctime=true", "-c", "core.checkStat=default", *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
    )
    if result.returncode not in allowed:
        detail = os.fsdecode(result.stderr).strip()
        raise ValueError(f"Git {args[0]} failed: {detail or result.returncode}")
    return result


def line(repo, *args):
    return os.fsdecode(git(repo, *args).stdout.removesuffix(b"\n"))


def absolute(value):
    require(isinstance(value, (str, Path)) and str(value).isprintable()
            and Path(value).is_absolute(), f"expected an absolute path: {value!r}")
    return Path(value)


def metadata(path, kind, *, optional=False):
    """Reject symlinks in the path, including dangling links and linked parents."""
    require(path.is_absolute() and path.resolve() == path, f"noncanonical path: {str(path)!r}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    require(kind(info.st_mode), f"unexpected file type: {str(path)!r}")
    return info


def paths_overlap(left, right):
    """Compare path components without constructing every ancestor for each task pair."""
    size = min(len(left.parts), len(right.parts))
    return left.parts[:size] == right.parts[:size]


def overlaps(path, other):
    for location in (other, other.resolve()):
        if paths_overlap(path, location):
            return True
    return False


def lock(stack, path, *, directory=False, shared=False, optional=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    info = metadata(path, kind, optional=optional)
    if info is None:
        return
    flags = os.O_DIRECTORY if directory else os.O_NONBLOCK
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags)
    stack.callback(os.close, fd)
    opened = os.fstat(fd)
    require((opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino), f"lock path changed: {path}")
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise Skip(f"busy lock: {path}") from error
    return fd


def recheck_lock(path, fd):
    if fd is None:
        if os.path.lexists(path):
            raise Skip(f"lock path appeared during sweep: {path}")
    elif not os.path.samestat(path.lstat(), os.fstat(fd)):
        raise Skip(f"lock path changed during sweep: {path}")


def layout(repo):
    metadata(repo, stat.S_ISDIR)
    require(line(repo, "rev-parse", "--show-toplevel") == str(repo), "expected checkout root")
    paths = []
    for option in ("--git-dir", "--git-common-dir"):
        path = absolute(line(repo, "rev-parse", "--path-format=absolute", option))
        metadata(path, stat.S_ISDIR)
        paths.append(path)
    return tuple(paths)


@dataclass(frozen=True)
class Worktree:
    path: Path
    tip: str
    ref: str
    flags: frozenset
    primary: bool


def worktrees(repo):
    entries = []
    raw = os.fsdecode(git(repo, "worktree", "list", "--porcelain", "-z").stdout)
    for record in raw.removesuffix("\0\0").split("\0\0"):
        attrs = {}
        for field in record.split("\0"):
            key, _, value = field.partition(" ")
            require(key in {"worktree", "HEAD", "branch", "detached", "bare", "locked", "prunable"}
                    and key not in attrs, "invalid worktree listing")
            attrs[key] = value
        path = Path(attrs["worktree"])
        require(path.is_absolute(), "invalid Git worktree path")
        entries.append(Worktree(path, attrs.get("HEAD", ""), attrs.get("branch", ""),
                                frozenset(attrs) - {"worktree", "HEAD", "branch"}, not entries))
    require(len({entry.path for entry in entries}) == len(entries), "duplicate Git worktree paths")
    return entries


def precheck(entry, entries, repo, common, state_root):
    path = entry.path
    if entry.primary or path == repo:
        raise Skip("primary or named checkout")
    if entry.flags:
        raise Skip("Git worktree is " + ", ".join(sorted(entry.flags)))
    if not os.path.lexists(path):
        raise Skip("missing worktree")
    absolute(path)
    metadata(path, stat.S_ISDIR)
    if any(other != entry and (other.ref == entry.ref or overlaps(path, other.path))
           for other in entries):
        raise Skip("overlapping worktree or duplicate branch checkout")
    protected = (common, state_root, Path.cwd(), Path(__file__).resolve())
    if any(location.is_relative_to(path) for location in protected):
        raise Skip("contains repository metadata, Factory state or running command")


def read_json(path, *, optional=False):
    if metadata(path, stat.S_ISREG, optional=optional) is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=json_object)


def evidence_paths(event):
    if event.get("type") == "reconcile_assignment":
        proof = event["proof"]
        for value in (proof["candidate_check"], proof["review_reference"], *proof["integration_receipts"]):
            yield absolute(value)
    # Older review references contain one absolute path per line.
    for details in (event, event.get("launch", {}), event.get("review_round", {}),
                    *event.get("evidence", [])):
        for field in ("log", "report", "reference"):
            value = details.get(field)
            if isinstance(value, str):
                yield from (Path(line) for line in value.splitlines() if Path(line).is_absolute())


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class Evidence:
    def __init__(self, registry, *, common=None, inventory=(), cache=None):
        self.registry = registry
        self.common = common
        self.repo_paths = tuple(tree.path for tree in inventory)
        self.cache = {"catalog": None, "journals": {}, "warnings": set()} if cache is None else cache
        self.snapshot = None
        self.catalog_error = None
        self.remnants = set()
        self.isolated = {}

    def refresh(self, inventory):
        return Evidence(self.registry, common=self.common, inventory=inventory, cache=self.cache)

    def registered(self):
        try:
            info = metadata(self.registry.path, stat.S_ISREG, optional=True)
            if info is None:
                return {}
            stamp = signature(info)
            cached = self.cache["catalog"]
            if cached is not None and cached[0] == stamp:
                return cached[1]
            records = read_json(self.registry.path)
            require(isinstance(records, list), "invalid run registry")
            registered = {}
            for record in records:
                root = absolute(record["path"])
                require(record["id"] == run_identity(root), f"invalid registry identity: {root}")
                require(root not in registered, f"duplicate registered run: {root}")
                registered[root] = record
            self.cache["catalog"] = stamp, registered
            return registered
        except INPUT_ERRORS as error:
            raise CatalogError(str(error)) from error

    def outside_repository(self, root, record):
        scope = recorded_task_scope(record)
        if self.common is None or scope is None:
            return False
        paths = (root, *scope["paths"], *scope["git_common_dirs"])
        for path in paths:
            if path.resolve() != path or any(overlaps(path, repo) for repo in (*self.repo_paths, self.common)):
                return False
        common_dirs = {str(path) for path in scope["git_common_dirs"]}
        for destination in scope["git_destinations"]:
            if os.path.lexists(destination) and repository_common(destination) not in common_dirs:
                return False
        return True

    def warn_once(self, root, message):
        if root not in self.cache["warnings"]:
            self.cache["warnings"].add(root)
            print(f"df-retire: {message}", file=sys.stderr)

    def journal_tasks(self, journal, stamp):
        journals = self.cache["journals"]
        if journal in journals and journals[journal][0] == stamp:
            return journals[journal][1]
        events = read_json(journal)
        require(isinstance(events, list) and events and events[0].get("type") == "init",
                f"invalid run journal: {journal}")
        state = {"project": None, "tasks": {}, "events": []}
        event_paths = {}
        for seq, event in enumerate(events, 1):
            require(type(event.get("seq")) is int and event["seq"] == seq,
                    f"invalid journal sequence: {journal}")
            apply_event(state, event)
            state["events"].append(event)
            if "task_id" in event:
                event_paths.setdefault(event["task_id"], set()).update(evidence_paths(event))
        rows = []
        for task_id, task in state["tasks"].items():
            spec = task["spec"]
            delivery = spec["delivery"]
            refs = [spec["workspace"], delivery["source"], delivery["destination"]]
            refs.extend(attempt["workspace"] for attempt in task["attempts"])
            refs.extend(job["log"] for attempt in task["attempts"]
                        for job in attempt.get("queue_jobs", {}).values())
            paths = {absolute(ref) for ref in refs} | event_paths.get(task_id, set())
            rows.append((state, task_id, task, paths))
        journals[journal] = stamp, rows
        return rows

    def load_runs(self):
        registered = self.registered()
        self.remnants.clear()
        self.isolated.clear()
        resolved = {}
        for root, record in registered.items():
            journal = root / "events.json"
            try:
                info = metadata(journal, stat.S_ISREG, optional=True)
                if info is None and self.outside_repository(root, record):
                    self.isolated[root] = None
                    self.warn_once(root, f"skipping unavailable journal in a different project: {journal}")
                    continue
                if info is None:
                    # Retain empty lock directories and separately registered parents.
                    # Final removal still requires their journal lock.
                    require("task_scope" not in record and metadata(root, stat.S_ISDIR, optional=True) is not None,
                            f"missing run journal: {journal}")
                    nested = root / "run"
                    residue = {child.name for child in root.iterdir()} <= {"events.lock"}
                    require(residue or (nested in registered and (nested / "events.json").is_file()),
                            f"missing run journal: {journal}")
                    self.remnants.add(root)
                    self.warn_once(root, f"no journal at catalog path {root}")
                    yield root, None, None, None, ()
                    continue
                stamp = signature(info)
                try:
                    rows = self.journal_tasks(journal, stamp)
                except INPUT_ERRORS:
                    if not self.outside_repository(root, record):
                        raise
                    self.isolated[root] = stamp
                    self.warn_once(root, f"skipping damaged journal in a different project: {journal}")
                    continue
                for state, task_id, task, paths in rows:
                    for path in paths - resolved.keys():
                        resolved[path] = path.resolve()
                    yield root, state, task_id, task, paths | {resolved[path] for path in paths}
            except INPUT_ERRORS as error:
                message = str(error)
                raise CatalogError(message if str(journal) in message else f"{journal}: {message}") from error

    def lock_journals(self, stack):
        # A readable run can add a log pointing into another task's checkout.
        roots = sorted({record[0] for record in self.snapshot})
        # Keep every proof locked simultaneously, even with systemd's 1024 FD default.
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        needed = len(roots) + len(self.isolated) + 32  # Include Git pipes and sweep locks.
        if soft != resource.RLIM_INFINITY and soft < needed:
            limit = needed if hard == resource.RLIM_INFINITY else min(needed, hard)
            if limit > soft:
                resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
                stack.callback(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        for root in roots:
            lock(stack, root / "events.lock", shared=True)
            journal = root / "events.json"
            if root in self.remnants:
                changed = os.path.lexists(journal)
            else:
                changed = signature(journal.lstat()) != self.cache["journals"][journal][0]
            if changed:
                raise Skip(f"journal changed during verification: {root}")
        for root, stamp in self.isolated.items():
            lock(stack, root / "events.lock", shared=True, optional=stamp is None)
            journal = root / "events.json"
            info = metadata(journal, stat.S_ISREG, optional=True)
            if (signature(info) if info is not None else None) != stamp:
                raise Skip(f"journal changed during verification: {root}")

    def runs(self, entry, inventory):
        # Resolve the full catalog only once for a preview. An actual removal
        # gets a fresh inventory, registry and path resolution under the locks.
        if self.catalog_error is not None:
            raise self.catalog_error
        if self.snapshot is None:
            try:
                self.snapshot = list(self.load_runs())
            except CatalogError as error:
                self.catalog_error = error
                raise
        repo_paths = {worktree.path for worktree in inventory}
        for root, state, task_id, task, paths in self.snapshot:
            if paths_overlap(root, entry.path):
                raise Skip("overlaps a registered run journal")
            if task is None:
                continue
            delivery = task["spec"]["delivery"]
            same_branch = (delivery.get("branch") == entry.ref.removeprefix("refs/heads/")
                           and absolute(delivery["destination"]).resolve() in repo_paths)
            if same_branch or any(paths_overlap(path, entry.path) for path in paths):
                yield root, state, task_id, task

    def owner(self, entry, inventory):
        matches = list(self.runs(entry, inventory))
        if not matches:
            raise Skip("no registered task delivery for checkout")
        if len(matches) != 1:
            active = next((match[2] for match in matches if match[3]["status"] not in ("delivered", "cancelled", "completed")
                           or match[3]["writer_pending"]), None)
            if active:
                raise Skip(f"active registered task reference: {active}")
            raise Skip("multiple registered task references")
        root, state, task_id, task = matches[0]
        if task["status"] not in ("delivered", "completed") or task["writer_pending"]:
            raise Skip(f"registered task is {task['status']} or still assigned")
        spec = task["spec"]
        completion = task.get("assignment_completion")
        delivery = spec["delivery"] if completion else task["delivery_record"]
        tip = completion["proof"]["candidate"] if completion else delivery["identity"]
        attempt = task["attempts"][-1]
        path = str(entry.path)
        if (delivery["adapter"] != "git" or spec["workspace"] != path
                or delivery["source"] != path or attempt["workspace"] != path
                or entry.ref != "refs/heads/" + delivery["branch"] or entry.tip != tip):
            raise Skip("registered workspace, branch or delivered tip differs")
        if any(other["workspace"] != path for other in task["attempts"]):
            raise Skip("registered attempt workspace changed")
        if completion:
            return root, state, task_id, task, delivery, completion["timestamp"]
        receipt = delivery | task["receipt"]
        for key in ("identity", "expected_base", "promoted_identity", "tree"):
            require(isinstance(receipt.get(key), str) and GIT_COMMIT_ID.fullmatch(receipt[key]),
                    f"invalid receipt {key}")
        ended = next(event["timestamp"] for event in reversed(state["events"])
                     if event["type"] == "finish_delivery" and event["task_id"] == task_id)
        return root, state, task_id, task, receipt, ended

    def protect_flows(self, entry, task_id, inventory):
        verified = False
        names = {task_id, re.sub(r"-retry-[0-9]+$", "", task_id), entry.ref.removeprefix(TASK_REF)}
        repo_paths = {tree.path for tree in inventory}
        for path, flow in flow_states(self.registry):
            group = path.parent
            integration = absolute(flow["integration"]) if "integration" in flow else None
            same_repo = integration is None or integration.resolve() in repo_paths
            if integration is not None and overlaps(entry.path, integration):
                raise Skip(f"references flow integration checkout: {group.name}")
            held = set(flow.get("leases", {})) | set(flow.get("stage_batch", {}).get("members", []))
            if flow.get("stage_owner") is not None:
                held.add(flow["stage_owner"])
            require(held <= flow["jobs"].keys(), f"unknown flow assignment: {path}")
            for name, job in flow["jobs"].items():
                if job["phase"] == "verified" and not (
                        name in held or job.get("uncertain_dispatch") or "in_flight" in job):
                    if (same_repo and integration is not None
                            and name == entry.ref.removeprefix(TASK_REF)
                            and (name == re.sub(r"-retry-[0-9]+$", "", task_id)
                                 or job.get("run_name") == task_id)
                            and job.get("spec", {}).get("cwd") == str(entry.path)
                            and job.get("reviewed_revision") == entry.tip):
                        verified = True
                    continue
                spec = job.get("spec", {})
                refs = [spec[key] for key in ("cwd", "destination", "brief") if key in spec]
                if "queue_cwd" in job:
                    refs.append(job["queue_cwd"])
                lease = flow.get("leases", {}).get(name, {})
                for owner in (lease, spec):
                    for source in (owner, owner.get("resources", {})):
                        paths = source.get("paths", [])
                        require(isinstance(paths, list), "invalid flow paths")
                        for value in paths:
                            require(isinstance(value, str) and value, "invalid flow path")
                            if owner is lease and not Path(value).is_absolute() and "path_base" not in lease:
                                raise Skip(f"active or unresolved flow reference: {group.name}/{name} (unknown lease base)")
                            bases = [absolute(lease.get("path_base", Path.cwd()))]
                            if "cwd" in spec:
                                bases.append(absolute(spec["cwd"]))
                            if integration is not None:
                                bases.append(integration)
                            refs.extend(base / value for base in bases)
                named = name in names or job.get("run_name") in names
                assigned = (name in held or job["phase"] != "ready" or job["attempt"]
                            or "in_flight" in job or job.get("uncertain_dispatch"))
                if (any(overlaps(entry.path, absolute(ref)) for ref in refs)
                        or same_repo and (named or "cwd" not in spec and assigned)):
                    raise Skip(f"active or unresolved flow reference: {group.name}/{name}")

        return verified


def flow_states(registry):
    flows = registry.root / "flows"
    if metadata(flows, stat.S_ISDIR, optional=True) is None:
        return
    for group in sorted(flows.iterdir()):
        metadata(group, stat.S_ISDIR)
        path = group / "state.json"
        if metadata(path, stat.S_ISREG, optional=True) is not None:
            state = load_state(path, group.name)
            # Removing a dashboard entry must never release worktree protection.
            state["jobs"].update(state.get("archived_jobs", {}))
            yield path, state


def protect_run(stack, entry, owner):
    root, state, task_id, task, _, _ = owner
    starts = {}
    for event in state["events"]:
        if event.get("task_id") != task_id:
            continue
        if "launch" in event:
            launch = launch_observation(event)
            require(launch, "unrecognized launch evidence")
            key = event["attempt_id"], launch["id"]
            prior = starts.get(key)
            require(not (prior and (prior["role"] != launch["role"] or launch["phase"] == "start")),
                    "ambiguous launch sequence")
            starts[key] = launch
        if any(overlaps(entry.path, path) for path in evidence_paths(event)):
            raise Skip("contains a recorded log, report or reference")
    if any(launch["phase"] == "start" for launch in starts.values()) or pending_jobs({task_id: task}):
        raise Skip("unresolved launch or queue assignment")
    for attempt in task["attempts"]:
        if any("result" not in qa and "release" not in qa for qa in attempt.get("qa", [])):
            raise Skip("active QA assignment")
        ident = attempt["attempt_id"]
        require(ident not in (".", "..") and Path(ident).name == ident and ident.isprintable(),
                "invalid attempt ID")
        lock(stack, root.parent / "handoffs" / f".launch-{ident}.lock", optional=True)
        path = root / "heartbeats" / f"{ident}.json"
        beat = read_json(path, optional=True)
        if beat is not None or os.path.lexists(path):
            require(isinstance(beat, dict) and beat.get("task_id", task_id) == task_id,
                    f"invalid attempt heartbeat: {path}")
            if type(beat.get("exit_code")) is not int:
                raise Skip("unresolved attempt heartbeat")


def identity(entry, common, delivered_at):
    path = entry.path
    git_dir, actual_common = layout(path)
    if (actual_common != common or git_dir.parent != common / "worktrees"
            or not GIT_COMMIT_ID.fullmatch(entry.tip)):
        raise Skip("Git worktree layout or tip changed")
    marker, backlink = path / ".git", git_dir / "gitdir"
    head = git_dir / "HEAD"
    files = [metadata(item, stat.S_ISREG) for item in (marker, backlink, head)]
    for reflog in (git_dir / "logs" / "HEAD", common / "logs" / entry.ref):
        info = metadata(reflog, stat.S_ISREG, optional=True)
        if info is not None:
            files.append(info)
    link, reverse = marker.read_text().removesuffix("\n"), backlink.read_text().removesuffix("\n")
    if (not link.startswith("gitdir: ") or Path(os.path.normpath(path / link[8:])) != git_dir
            or Path(os.path.normpath(git_dir / reverse)) != marker):
        raise Skip("Git worktree pointers do not agree")
    stamp = datetime.fromisoformat(delivered_at)
    require(stamp.tzinfo is not None, "receipt timestamp has no timezone")
    since_epoch = stamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
    finished = since_epoch // datetime.resolution * 1000
    if finished > time.time_ns() or any(info.st_ctime_ns > finished for info in files):
        raise Skip("worktree identity changed after delivery or clock is inconsistent")
    if (line(path, "symbolic-ref", "--no-recurse", "HEAD") != entry.ref
            or line(path, "show-ref", "--verify", "--hash", entry.ref) != entry.tip
            or line(path, "rev-parse", "--verify", "HEAD^{commit}") != entry.tip):
        raise Skip("Git branch or tip changed")
    return git_dir, tuple((info.st_dev, info.st_ino) for info in [path.lstat(), *files])


def require_clean(entry, git_dir, *, allow_extras=False, empty_dirs=()):
    if any(os.path.lexists(git_dir / marker) for marker in GIT_MARKERS):
        raise Skip("Git worktree is locked or has an in-progress operation")
    snapshot = git(entry.path, "ls-files", "-v", "--stage", "-z").stdout
    tracked = set()
    directories = set()
    for item in filter(None, snapshot.split(b"\0")):
        header, _, name = item.partition(b"\t")
        if not header.startswith(b"H ") or header.startswith(b"H 160000 ") or not name:
            raise Skip("unverified index entries or submodules")
        path = Path(os.fsdecode(name))
        tracked.add(path)
        directories.update(path.parents)
    status = git(entry.path, "-c", "core.filemode=true", "-c", "core.symlinks=true",
                 "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored",
                 "--ignore-submodules=none").stdout
    extras = None
    if status:
        rows = status.removesuffix(b"\0").split(b"\0")
        if not allow_extras or not all(row.startswith(b"!! ") for row in rows):
            raise Skip("tracked, untracked or ignored changes")
        try:
            extras = inspect_extras(entry.path, ignored=tuple(os.fsdecode(row[3:]) for row in rows))
        except ValueError as error:
            raise Skip(f"tracked, untracked or ignored changes: {error}") from error
        for name in extras.paths:
            tracked.add(Path(name))
            directories.update(Path(name).parents)
    for name in empty_dirs:
        empty = entry.path / name
        info = metadata(empty, stat.S_ISDIR)
        if info.st_uid != os.getuid() or any(empty.iterdir()) or os.path.ismount(empty):
            raise Skip("inventory directory is no longer empty or safe")
        directories.add(Path(name))
    # Git status omits empty directories and some special files, which remove can erase.
    root = entry.path
    device = root.stat().st_dev
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as children:
            for child in children:
                path = Path(child.path)
                relative = path.relative_to(root)
                attrs = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(attrs.st_mode) and relative in directories and attrs.st_dev == device:
                    pending.append(path)
                elif ((relative in tracked or relative == Path(".git"))
                      and (stat.S_ISREG(attrs.st_mode) or stat.S_ISLNK(attrs.st_mode))
                      and attrs.st_dev == device):
                    continue
                else:
                    raise Skip(f"unexpected filesystem entry: {str(relative)!r}")
    return extras


def check(repo, common, entry, inventory, evidence, stack):
    precheck(entry, inventory, repo, common, evidence.registry.root)
    owner = evidence.owner(entry, inventory)
    _, _, task_id, task, receipt, ended = owner
    destination = absolute(receipt["destination"])
    if overlaps(entry.path, destination) or layout(destination)[1] != common:
        raise Skip("receipt destination differs from repository or overlaps checkout")
    git_dir, inode = identity(entry, common, ended)
    protect_run(stack, entry, owner)
    evidence.protect_flows(entry, task_id, inventory)
    main = line(repo, "show-ref", "--verify", "--hash", MAIN)
    if git(repo, "merge-base", "--is-ancestor", entry.tip, main, allowed=(0, 1)).returncode:
        raise Skip("delivered tip is absent from local main")
    if task["status"] == "completed":
        completion = task["assignment_completion"]["proof"]
        check_landing(repo, receipt, completion, main)
    elif not verify_delivery(receipt):
        raise Skip("historical delivery receipt did not verify")
    extras = require_clean(entry, git_dir, allow_extras=True)
    if identity(entry, common, ended) != (git_dir, inode) or line(
            repo, "show-ref", "--verify", "--hash", MAIN) != main:
        raise Skip("worktree identity or main changed during verification")
    stamp = evidence.cache["journals"][owner[0] / "events.json"][0]
    return inode, ((str(owner[0]), task_id, task["status"], ended, stamp),), main, extras


def check_landing(repo, delivery, proof, main):
    """Keep independently closed assignments tied to their verified integration history."""
    merge, verified = proof["integration_merge"], proof["verified_head"]
    target = line(repo, "show-ref", "--verify", "--hash", "refs/heads/" + delivery["target_branch"])
    parents = line(repo, "rev-list", "--parents", "-n", "1", merge).split()
    if (len(parents) != 3 or parents[2] != proof["candidate"]
            or any(git(repo, "merge-base", "--is-ancestor", older, newer, allowed=(0, 1)).returncode
                   for older, newer in ((merge, verified), (verified, main), (verified, target)))):
        raise Skip("verified integration is absent from local main or the delivery target")


def assignment_owner(entry, inventory, evidence):
    matches = list(evidence.runs(entry, inventory))
    if len(matches) != 1:
        return None
    root, _, task_id, task = matches[0]
    spec, attempt = task["spec"], f"{task_id}-attempt-1"
    delivery = spec["delivery"]
    if (task["status"] != "running" or not task["writer_pending"] or task.get("rework_request")
            or task["current_attempt"] != attempt or spec["checks"] != ["review"]
            or delivery["adapter"] != "git" or delivery["branch"] != entry.ref.removeprefix("refs/heads/")
            or spec["workspace"] != str(entry.path) or delivery["source"] != str(entry.path)
            or task["attempts"][-1]["workspace"] != str(entry.path)
            or root.name != "run" or not root.parent.name.endswith(f"-{task_id}-factory")):
        return None
    return matches[0]


def verified_flows(registry):
    indexed = defaultdict(list)
    for path, flow in flow_states(registry):
        for name, record in flow["jobs"].items():
            spec = record.get("spec", {})
            if (record["phase"] == "verified" and record["attempt"] > 0
                    and spec.get("target") == flow.get("target")):
                key = (record.get("run_name"), spec.get("cwd"), spec.get("target"))
                indexed[key].append((path, flow, name, record))
    return indexed


def reconcile_assignment(repo, common, entry, inventory, evidence, candidate, apply):
    match, (path, flow, name, record) = candidate
    root, state, task_id, task = match
    spec = record["spec"]
    group = path.parent.name
    delivery = task["spec"]["delivery"]
    precheck(entry, inventory, repo, common, evidence.registry.root)
    integration = absolute(flow["integration"])
    # Flow specs may name the primary checkout while the journal names linked integration.
    require(all(layout(absolute(path))[1] == common
                for path in (integration, spec["destination"], delivery["destination"])),
            "verified assignment belongs to a different Git repository")
    sha, merge, verified = verified_pins(flow, name, record)
    require(entry.tip == sha, "worktree tip differs from the verified assignment")
    checks = record.get("integration_checks")
    require(isinstance(checks, list) and checks and len(checks) == record.get("phase_index"),
            "verified assignment has incomplete integration checks")
    phases = [item["phase"] for item in checks]
    require(len(set(phases)) == len(phases), "verified assignment repeats integration checks")
    proof = dict(group=group, job=name, candidate=sha, integration_merge=merge, verified_head=verified)
    main = line(repo, "show-ref", "--verify", "--hash", MAIN)
    check_landing(repo, delivery, proof, main)
    with ExitStack() as locks:
        protect_run(locks, entry, (*match, None, None))
        evidence.protect_flows(entry, task_id, inventory)
    manifest = dict(group=group, integration=str(integration))
    check, report, launch, receipts, _ = verified_evidence(
        manifest, spec | {"name": name}, record, task_id, root.parent, phases, sha, merge, verified)
    reviewed_at = launch["end"]["timestamp"]
    observed_identity = identity(entry, common, reviewed_at)
    proof.update(candidate_check=str(Path(check["job"]) / "job.json"),
                 review_reference=report, integration_receipts=receipts)
    if apply:
        with ExitStack() as locks:
            registry = evidence.registry
            lock(locks, registry.root / "registry.lock", shared=True)
            lock(locks, registry.root / "flows", directory=True, shared=True)
            require(load_state(path, group) == flow, "flow changed during assignment reconciliation")
            current = worktrees(repo)
            require(entry in current and identity(entry, common, reviewed_at) == observed_identity,
                    "worktree changed during assignment reconciliation")
            live = evidence.refresh(current)
            require(list(live.runs(entry, current)) == [match],
                    "registered assignment changed during reconciliation")
            protect_run(locks, entry, (*match, None, None))
            live.protect_flows(entry, task_id, current)
            check_landing(repo, delivery, proof, line(repo, "show-ref", "--verify", "--hash", MAIN))
            RunStore(root).reconcile_assignment(task_id, task["current_attempt"], proof, len(state["events"]))
        evidence.snapshot = None


def read_handoff(path, repo, common):
    path = absolute(path)
    info = metadata(path, stat.S_ISREG)
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o022,
            "reconciliation config must be owned by this user and writable only by its owner")
    config = read_json(path)
    require(isinstance(config, dict) and config.keys() ==
            {"repo", "docs", "worktrees", "approver", "authority", "flows"},
            "reconciliation config requires repo, docs, worktrees, approver, authority and flows")
    require(absolute(config["repo"]) == repo, "reconciliation config names a different checkout")
    for key in ("docs", "worktrees"):
        metadata(absolute(config[key]), stat.S_ISDIR)
    for key in ("approver", "authority"):
        value = config[key]
        require(isinstance(value, str) and value.strip() and value.isprintable(),
                f"reconciliation config requires a nonempty {key}")
    flows = config["flows"]
    require(isinstance(flows, list) and flows, "reconciliation config requires scoped flows")
    manifests = {}
    for scope in flows:
        require(isinstance(scope, dict) and scope.keys() == {"manifest", "group", "target"},
                "each reconciliation scope requires manifest, group and target")
        manifest_path = absolute(scope["manifest"])
        metadata(manifest_path, stat.S_ISREG)
        manifest = read_manifest(manifest_path)
        group, target = scope["group"], scope["target"]
        require(group == manifest["group"] and group not in manifests, "flow group differs or is duplicated")
        require(isinstance(target, str) and target and
                all(job["target"] == target for job in manifest["jobs"]),
                f"flow {group} contains a job outside the approved target")
        require(layout(absolute(manifest["integration"]))[1] == common,
                f"flow {group} integration belongs to a different repository")
        manifests[group] = manifest, target
    return config, manifests


def handoff_candidates(manifests, inventory, evidence):
    by_workspace = {str(entry.path): entry for entry in inventory if entry.ref.startswith(TASK_REF)}
    if evidence.snapshot is None:
        evidence.snapshot = list(evidence.load_runs())
    delivered = {task["spec"]["workspace"] for _, _, _, task, _ in evidence.snapshot
                 if task is not None and task["status"] == "delivered"}
    for group, (manifest, target) in sorted(manifests.items()):
        state_path = evidence.registry.root / "flows" / group / "state.json"
        if metadata(state_path, stat.S_ISREG, optional=True) is None:
            continue
        state = load_state(state_path, group)
        if not state["jobs"]:
            continue
        require(state.get("integration") == manifest["integration"] and state.get("target") == target,
                f"persisted flow {group} differs from its approval scope")
        for job in sorted(manifest["jobs"], key=lambda item: item["name"]):
            name = job["name"]
            record = state["jobs"].get(name, {})
            entry = by_workspace.get(job["cwd"])
            if entry and job["cwd"] not in delivered and record.get("phase") == "verified":
                yield group, name, job, entry


def handoff_candidate(repo, common, inventory, evidence, candidate, locks):
    group, name, job, entry, matches = candidate
    precheck(entry, inventory, repo, common, evidence.registry.root)
    require(len(matches) == 1, "expected exactly one registered task for the worktree")
    root, state, task_id, task = matches[0]
    spec = task["spec"]
    delivery = spec["delivery"]
    require(delivery["adapter"] == "git" and spec["workspace"] == delivery["source"] == job["cwd"]
            and delivery["destination"] == job["destination"] and delivery["target_branch"] == job["target"]
            and entry.ref == "refs/heads/" + delivery["branch"],
            "registered task is outside the flow scope")
    require(layout(absolute(job["destination"]))[1] == common,
            "job destination belongs to a different repository")
    require(task["status"] in {"running", "accepted", "blocked", "delivering"},
            f"journal status needs attention: {task['status']}")
    recorded = load_state(evidence.registry.root / "flows" / group / "state.json", group)["jobs"][name]
    require(entry.tip == recorded.get("reviewed_revision"), "worktree tip differs from the reviewed revision")
    main = line(repo, "show-ref", "--verify", "--hash", MAIN)
    if git(repo, "merge-base", "--is-ancestor", entry.tip, main, allowed=(0, 1)).returncode:
        raise Skip("reviewed tip is absent from local main")
    protect_run(locks, entry, (root, state, task_id, task, None, None))
    evidence.protect_flows(entry, task_id, inventory)
    require(line(entry.path, "rev-parse", "--verify", "HEAD^{commit}") == entry.tip,
            "worktree tip changed during reconciliation")
    return root, task_id, len(state["events"])


def guard_verified_close(repo, proof, assignment, sha, locks):
    """Take shared state locks after the long read-only proof and recheck its pins."""
    registry = RunRegistry()
    lock(locks, registry.root / "registry.lock", shared=True)
    lock(locks, registry.root / "flows", directory=True, shared=True)
    repo = absolute(repo)
    _, common = layout(repo)
    current = worktrees(repo)
    evidence = Evidence(registry, common=common, inventory=current)
    group, job, record = (proof[key] for key in ("group", "job", "record"))
    name = job["name"]
    state = load_state(registry.root / "flows" / group / "state.json", group)
    require(state["jobs"].get(name) == record and state.get("target") == job["target"]
            and state.get("integration") == proof["integration"], "verified flow changed during reconciliation")
    entry = next((entry for entry in current if str(entry.path) == job["cwd"]), None)
    require(entry and entry.tip == sha, "reviewed worktree changed during reconciliation")
    candidate = group, name, job, entry, list(evidence.runs(entry, current))
    require(handoff_candidate(repo, common, current, evidence, candidate, locks) == assignment,
            "registered assignment changed during reconciliation")


def close_verified(config, manifest, name, registry, root, task_id, sequence):
    # Pin the validated manifest. A controller can reload the source manifest independently.
    with tempfile.TemporaryDirectory(prefix="df-retire-") as directory:
        path = Path(directory) / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        env = dict(os.environ, DF_DOCS=config["docs"], DF_WT=config["worktrees"], DF_GAME=config["repo"],
                   XDG_STATE_HOME=str(registry.root.parent),
                   DF_FACTORY=str(Path(__file__).resolve().parents[2]), DF_PYTHON=sys.executable)
        command = [sys.executable, "-B", str(Path(__file__).with_name("df-close")), name,
                   "--verified-flow", str(path), "--approver=" + config["approver"],
                   "--authority=" + config["authority"], "--expected-run", str(root),
                   "--expected-task", task_id, "--expected-sequence", str(sequence)]
        with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True) as process:
            try:
                output, error = process.communicate(timeout=RECONCILE_TIMEOUT)
            except subprocess.TimeoutExpired as timeout:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
                raise ValueError(f"verified close timed out after {RECONCILE_TIMEOUT} seconds") from timeout
        require(process.returncode == 0, (error or output).strip() or f"df-close exited {process.returncode}")


def reconcile_before_retirement(repo, common, config, manifests, inventory, evidence, apply):
    cursor_path = common / "df-retirement-handoff.json"
    cursor = read_json(cursor_path, optional=True)
    require(cursor is None or isinstance(cursor, list) and len(cursor) == 2
            and all(isinstance(value, str) for value in cursor), "invalid reconciliation cursor")
    candidates = list(handoff_candidates(manifests, inventory, evidence))
    if cursor:
        candidates.sort(key=lambda candidate: (candidate[:2] <= tuple(cursor), candidate[:2]))
    for candidate in candidates[:RECONCILE_LIMIT]:
        group, name = candidate[:2]
        prefix = f"verified flow {group}/{name}"
        try:
            with ExitStack() as locks:
                registry = evidence.registry
                current = worktrees(repo)
                live = evidence.refresh(current)
                require(candidate[3] in current, "worktree changed during reconciliation")
                refreshed = candidate + (list(live.runs(candidate[3], current)),)
                root, task_id, sequence = handoff_candidate(repo, common, current, live, refreshed, locks)
            if apply:
                close_verified(config, manifests[group][0], name, registry, root, task_id, sequence)
                task = next((item[3] for item in live.load_runs() if (item[0], item[2]) == (root, task_id)), None)
                require(task and task["status"] == "delivered" and
                        task["receipt"]["identity"] == candidate[3].tip, "no matching delivery was recorded")
                print(f"{prefix}: reconciled")
            else:
                print(f"{prefix}: would check original evidence and reconcile")
        except INPUT_ERRORS as error:
            print(f"{prefix}: retained ({error})", file=sys.stderr)
        if apply:
            durable_json(cursor_path, [group, name])
    # Retirement must see any newly appended delivery and initialize a fresh catalog snapshot.
    evidence.snapshot = None


def reconcile_completed_assignments(repo, common, entries, candidates, evidence, apply):
    """Run bounded, fair recovery with no per-project approval configuration."""
    cursor_path = common / "df-assignment-reconciliation.json"
    cursor = read_json(cursor_path, optional=True)
    require(cursor is None or isinstance(cursor, str), "invalid assignment reconciliation cursor")
    pending = sorted(candidates, key=lambda entry: (bool(cursor and str(entry.path) <= cursor), entry.path))
    indexed = None
    count = 0
    for entry in pending:
        try:
            match = assignment_owner(entry, entries, evidence)
            if match is None:
                continue
            if indexed is None:
                indexed = verified_flows(evidence.registry)
            _, _, task_id, task = match
            delivery = task["spec"]["delivery"]
            key = (task_id, str(entry.path), delivery["target_branch"])
            matches = indexed.get(key, ())
            if len(matches) != 1:
                continue
        except CatalogError:
            # The normal sweep reports the cached error once.
            return
        except Skip:
            continue
        except INPUT_ERRORS as error:
            # Retirement still reports relevant registry or flow errors per checkout.
            print(f"assignment reconciliation unavailable ({error})", file=sys.stderr)
            return
        count += 1
        try:
            reconcile_assignment(repo, common, entry, entries, evidence, (match, matches[0]), apply)
            action = "reconciled" if apply else "would reconcile"
            print(f"{action} verified assignment {str(entry.path)!r}")
        except INPUT_ERRORS as error:
            print(f"assignment {str(entry.path)!r}: retained ({error})", file=sys.stderr)
        if count >= RECONCILE_LIMIT:
            if apply:
                durable_json(cursor_path, str(entry.path))
            return


@dataclass(frozen=True)
class Result:
    path: Path
    action: str
    reason: str = ""


def check_history(repo, common, entry, entries, evidence, stack, archive):
    """Retire only the checkout. No receipt, delivery or assignment is inferred."""
    precheck(entry, entries, repo, common, evidence.registry.root)
    if archive.pins.get(entry.path) != (entry.ref, entry.tip):
        raise Skip("outside inventory or pin changed")
    main = line(repo, "show-ref", "--verify", "--hash", MAIN)
    if git(repo, "merge-base", "--is-ancestor", entry.tip, main, allowed=(0, 1)).returncode:
        raise Skip("unmerged: " + compare_to_main(repo, entry.tip, main))
    git_dir, inode = identity(entry, common, archive.cutoff)
    extras = require_clean(entry, git_dir, allow_extras=True, empty_dirs=archive.empty_dirs[entry.path])
    matches = list(evidence.runs(entry, entries))
    owners = []
    for root, state, task_id, task in matches:
        spec = task["spec"]
        delivery = spec["delivery"]
        path = str(entry.path)
        if (delivery["adapter"] != "git" or spec["workspace"] != path or delivery["source"] != path
                or entry.ref != "refs/heads/" + delivery["branch"]
                or absolute(delivery["destination"]).resolve() not in {item.path for item in entries}
                or overlaps(entry.path, absolute(delivery["destination"]))
                or any(attempt["workspace"] != path for attempt in task["attempts"])):
            raise Skip(f"conflicting historical ownership: {task_id}")
        journal = (root / "events.json").stat()
        if journal.st_ctime_ns > archive.stamp or journal.st_mtime_ns > archive.stamp:
            raise Skip(f"journal newer than inventory: {task_id}")
        protect_run(stack, entry, (root, state, task_id, task, None, None))
        for attempt in task["attempts"]:
            for job in attempt.get("queue_jobs", {}).values():
                if overlaps(entry.path, absolute(job["log"])):
                    raise Skip("contains a recorded queue log")
        if task.get("rework_request") or task["status"] not in {"running", "completed", "delivered", "cancelled"}:
            raise Skip(f"unresolved assignment: {task_id} ({task['status']})")
        if task["status"] == "running":
            events = [launch_observation(event) for event in state["events"]
                      if event.get("task_id") == task_id and event.get("attempt_id") == task["current_attempt"]]
            workers = [launch for launch in events if launch.get("role") == "worker"]
            if not workers or workers[-1]["phase"] != "end" or not any(
                    event["phase"] == "start" and event["id"] == workers[-1]["id"] for event in workers):
                raise Skip(f"no closed worker launch: {task_id}")
            last = workers[-1]
            if last["outcome"] != "exited" or last["exit_code"] != 0:
                raise Skip(f"unsuccessful final worker launch: {task_id}")
            heartbeat = root / "heartbeats" / (task["current_attempt"] + ".json")
            beat = read_json(heartbeat, optional=True)
            if (not beat or beat.get("task_id") != task_id or beat.get("exit_code") != 0
                    or beat.get("completion") != "reported" or heartbeat.stat().st_ctime_ns > archive.stamp):
                raise Skip(f"unconfirmed or newer worker heartbeat: {task_id}")
        elif task["writer_pending"]:
            raise Skip(f"pending writer: {task_id}")
        verified = evidence.protect_flows(entry, task_id, entries)
        # Old flow controllers left writer_pending set after verification.
        # A worker exit alone never establishes that an assignment is obsolete.
        if task["writer_pending"] and not verified:
            raise Skip(f"pending writer without verified flow for exact tip: {task_id}")
        owners.append((str(root), task_id, task["status"], signature(journal)))
    if not matches:
        evidence.protect_flows(entry, entry.ref.removeprefix(TASK_REF), entries)
    return inode, tuple(owners), main, extras


def protect_activity(entry, common, queue, stack, *, refresh):
    for path, directory, branch in queue.references(stack, lock, refresh=refresh):
        if paths_overlap(path, entry.path) or (directory == str(common) and
                                              branch == entry.ref.removeprefix("refs/heads/")):
            raise Skip("active queue checkout or branch")
    if pid := in_use(entry.path):
        raise Skip(f"live process uses checkout: {pid}")


def sweep(repo, *, apply=False, registry=None, reconcile_config=None, archive_inventory=None,
          compare_unmerged=False):
    """Return one decision per task ref currently in this repository's worktree list."""
    repo = absolute(repo)
    _, common = layout(repo)
    registry = registry or RunRegistry()
    archive = inventory_for(repo, archive_inventory) if archive_inventory is not None else None
    require(not (archive and reconcile_config), "historical retirement cannot reconcile assignments")
    queue = QueueActivity()
    results = []
    catalog_errors = set()
    with ExitStack() as sweep_locks:
        common_fd = lock(sweep_locks, common, directory=True, shared=not apply)
        require(layout(repo)[1] == common, "named checkout changed repositories")
        scoped = read_handoff(reconcile_config, repo, common) if reconcile_config is not None else None
        entries = worktrees(repo)
        evidence = Evidence(registry, common=common, inventory=entries)
        candidates = [entry for entry in entries if entry.ref.startswith(TASK_REF)]
        if not candidates:
            return results
        require(line(repo, "rev-parse", "--is-shallow-repository") == "false"
                and not os.path.lexists(common / "info" / "grafts"),
                "retirement requires complete, ungrafted history")
        if scoped:
            reconcile_before_retirement(repo, common, *scoped, entries, evidence, apply)
        if not archive:
            reconcile_completed_assignments(repo, common, entries, candidates, evidence, apply)

        def inspect(entry, inventory, proof, stack):
            if archive:
                return check_history(repo, common, entry, inventory, proof, stack, archive)
            if compare_unmerged:
                head = line(repo, "show-ref", "--verify", "--hash", MAIN)
                if git(repo, "merge-base", "--is-ancestor", entry.tip, head, allowed=(0, 1)).returncode:
                    raise Skip("unmerged: " + compare_to_main(repo, entry.tip, head))
            return check(repo, common, entry, inventory, proof, stack)

        registry_lock = registry.root / "registry.lock"
        flow_root = registry.root / "flows"
        for entry in candidates:
            try:
                with ExitStack() as locks:
                    observed = inspect(entry, entries, evidence, locks)
                    inode, owners, main, extras = observed
                    empty_dirs = archive.empty_dirs[entry.path] if archive else ()
                    protect_activity(entry, common, queue, locks, refresh=False)
                    detail = extras.summary if extras else ""
                    if empty_dirs:
                        detail += f" inventory directories {empty_dirs}"
                if apply:
                    with ExitStack() as locks:
                        registry_fd = lock(locks, registry_lock, shared=True)
                        flow_fd = lock(locks, flow_root, directory=True, shared=True, optional=True)
                        current = worktrees(repo)
                        if entry not in current or layout(repo)[1] != common:
                            raise Skip("worktree listing or repository changed during sweep")
                        live = evidence.refresh(current)
                        if inspect(entry, current, live, locks) != observed:
                            raise Skip("worktree or run evidence changed during sweep")
                        live.lock_journals(locks)
                        receipt = None
                        if archive or extras:
                            receipt, record = prepare_record(
                                registry.root, repo, entry, main, owners, extras, empty_dirs)
                            detail = f"{detail} recovery {receipt}".strip()
                        protect_activity(entry, common, queue, locks, refresh=True)
                        recheck_lock(common, common_fd)
                        recheck_lock(registry_lock, registry_fd)
                        recheck_lock(flow_root, flow_fd)
                        cutoff = archive.cutoff if archive else owners[0][3]
                        git_dir, current_inode = identity(entry, common, cutoff)
                        if (current_inode != inode or line(repo, "show-ref", "--verify", "--hash", MAIN) != main
                                or require_clean(entry, git_dir, allow_extras=True, empty_dirs=empty_dirs) != extras):
                            raise Skip("checkout or main changed before removal")
                        # Git makes its own final check and refuses if it sees changes or a lock.
                        git(repo, "worktree", "remove", "--", str(entry.path))
                        if receipt:
                            durable_json(receipt, record | {"status": "removed"})
                results.append(Result(entry.path, "removed" if apply else "eligible", detail))
            except Skip as error:
                results.append(Result(entry.path, "skipped", str(error)))
            except CatalogError as error:
                message = str(error)
                if message in catalog_errors:
                    results.append(Result(entry.path, "skipped", "catalog verification failed"))
                else:
                    catalog_errors.add(message)
                    results.append(Result(entry.path, "error", message))
            except INPUT_ERRORS as error:
                results.append(Result(entry.path, "error", str(error)))
    return results


def report(decisions, *, apply, verbose):
    counts, reasons = Counter(), Counter()
    for item in decisions:
        counts[item.action] += 1
        if item.action == "skipped":
            reasons[item.reason.split(": ", 1)[0]] += 1
        if verbose or item.action != "skipped":
            status = "would remove" if item.action == "eligible" else item.action
            detail = f" ({item.reason})" if item.reason else ""
            print(f"{status} {str(item.path)!r}{detail}")
    mode = "apply" if apply else "dry run"
    print(f"{mode}: {len(decisions)} task worktrees, {counts['eligible']} eligible, "
          f"{counts['removed']} removed, {counts['skipped']} skipped, {counts['error']} errors")
    if reasons:
        print("Skipped: " + ", ".join(f"{count} {reason}" for reason, count in sorted(reasons.items())))
    return 2 if counts["error"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--repo", type=Path, metavar="ABSOLUTE_CHECKOUT")
    selection.add_argument("--all", action="store_true", help="discover all registered Git repositories")
    parser.add_argument("--apply", action="store_true", help="remove eligible worktrees (default is a dry run)")
    parser.add_argument("--reconcile-config", type=Path, metavar="ABSOLUTE_JSON",
                        help="opt in to bounded verified-flow reconciliation with scoped standing authority")
    parser.add_argument("--archive-inventory", type=Path, metavar="ABSOLUTE_JSON",
                        help="retire only pinned historical merged checkouts, preserving assignments")
    parser.add_argument("--daily-report", action="store_true",
                        help="save a private all-project report including unmerged comparisons")
    parser.add_argument("--compare-unmerged", action="store_true", help="describe unmerged task changes")
    parser.add_argument("--verbose", "-v", action="store_true", help="show the reason for each retained task worktree")
    args = parser.parse_args(argv)
    if args.daily_report and not args.all:
        parser.error("--daily-report requires --all")
    if args.archive_inventory and (args.all or args.reconcile_config):
        parser.error("--archive-inventory requires --repo and excludes --reconcile-config")
    if args.all and args.reconcile_config is not None:
        parser.error("--all reads standing grants from each repository's Git common directory")
    try:
        if args.all:
            from df_retire_all import retire_repositories
            return retire_repositories(RunRegistry(), apply=args.apply, verbose=args.verbose,
                                       compare_unmerged=args.compare_unmerged, daily_report=args.daily_report)
        decisions = sweep(args.repo, apply=args.apply, reconcile_config=args.reconcile_config,
                          archive_inventory=args.archive_inventory, compare_unmerged=args.compare_unmerged)
    except INPUT_ERRORS as error:
        print(f"df-retire: {error}", file=sys.stderr)
        return 2
    return report(decisions, apply=args.apply, verbose=args.verbose)
