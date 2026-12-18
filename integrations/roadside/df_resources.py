"""Resource admission for the opt-in df-flow scheduler.

The scheduler owns the lease writes. Resource measurements can be collected
before the shared flow lock, then compared with the persisted peer leases
under the lock.
"""
from pathlib import Path, PurePosixPath
import math
import os
import shutil
import subprocess
from typing import NamedTuple

from df_stage import _git, integration_head, repairable_failure
from dark_factory.promotion import GIT_OBJECT_ID, _git_layout


TERMINAL_PHASES = {"blocked", "failed", "verified", "done", "complete"}
WORKER_DISPATCH = {"ready", "repair"}
GPU_RESOURCES = ("vram_gb", "gpu_percent")
NUMERIC_RESOURCES = ("cpu", "ram_gb", "disk_gb", *GPU_RESOURCES)
UNFINISHED_GIT_MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                          "sequencer", "BISECT_LOG", "index.lock", "HEAD.lock")


class ScopeDeclaration(NamedTuple):
    """The files a standalone run says its open attempt writes. `paths` is None when it says nothing."""
    folder: Path
    checkout: Path
    branch: str
    target: str
    paths: list | None


class JournalWriter(NamedTuple):
    """An open writer in a run journal. `declaration` is None unless its attempt declared a write scope."""
    task: str
    checkout: Path
    declaration: ScopeDeclaration | None = None


class LineCapacityWait(str):
    """The job passed resource admission apart from its line limit."""


def _number(value, label):
    if type(value) in (int, float) and value >= 0:
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    raise ValueError(f"{label} must be a finite non-negative number")


def _numbers(values, label, keys=NUMERIC_RESOURCES):
    if not isinstance(values, dict):
        raise ValueError(f"{label} must be an object")
    return {key: _number(values.get(key, 0), f"{label}.{key}") for key in keys}


def _resources(owner):
    value = owner.get("resources", {})
    if not isinstance(value, dict):
        raise ValueError("resources must be an object")
    return value


def _path_list(owner, resources, *, base=None):
    values = owner.get("paths", resources.get("paths", []))
    if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
        raise ValueError("paths must be an array of non-empty strings")
    if base is not None and (not isinstance(base, str) or not Path(base).is_absolute()):
        raise ValueError("lease path_base must be an absolute path")
    directory = Path(base) if base else Path.cwd()
    return [(directory / item).resolve(strict=False) for item in values]


def _keys(owner, resources):
    values = owner.get("resource_keys", resources.get("keys", []))
    if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
        raise ValueError("resource_keys must be an array of non-empty strings")
    return set(values)


def write_scope(owner):
    if "write_scope" not in owner:
        return None
    values = owner["write_scope"]
    if not isinstance(values, list):
        raise ValueError("write_scope must be a list of repository-relative paths")
    paths = []
    for item in values:
        if not isinstance(item, str) or not item or "\0" in item:
            raise ValueError("write_scope paths must be non-empty strings")
        path = PurePosixPath(item)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != item or path in paths:
            raise ValueError(f"invalid or duplicate repository-relative write_scope path: {item!r}")
        paths.append(path)
    return paths


def scope_repository(cwd):
    if cwd:
        try:
            return str(_git_layout(Path(cwd))[1])
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def _scope_wait(scope, repo, other, other_repo, owner):
    if scope == [] or other == [] or scope is None and other is None:
        return ""
    if repo is None or other_repo is None:
        return f"waiting for Git write scope ownership of {owner} (repository unavailable)"
    if repo != other_repo:
        return ""
    if scope is None:
        return f"waiting for undeclared Git write scope of requesting job (declared scope held by {owner})"
    if other is None:
        return f"waiting for undeclared Git write scope of {owner}"
    for left in scope:
        if any(_overlap(left, right) for right in other):
            return f"waiting for overlapping Git write scope {left} held by {owner}"
    return ""


def _active_leases(state):
    leases = state.get("leases", {})
    if not isinstance(leases, dict):
        raise ValueError("state leases must be an object keyed by job name")
    jobs = state.get("jobs", {})
    if not isinstance(jobs, dict):
        raise ValueError("state jobs must be an object")
    batch = state.get("stage_batch")
    members = batch.get("members", ()) if isinstance(batch, dict) and state.get("stage_owner") else ()
    active = []
    for name, lease in leases.items():
        if not isinstance(name, str) or not isinstance(lease, dict):
            raise ValueError("each lease must map a job name to a resource object")
        record = jobs.get(name, {})
        if not isinstance(record, dict):
            raise ValueError(f"invalid flow job record for {name}")
        retained_stage = record.get("phase") == "blocked" and name in members
        if record.get("phase") in TERMINAL_PHASES and not (record.get("uncertain_dispatch") or retained_stage):
            continue
        active.append((name, lease, record))
    return active


def _worker_lease(record):
    return (record.get("phase") == "working" or record.get("in_flight") in WORKER_DISPATCH
            or record.get("uncertain_dispatch"))


def _available_ram_gb():
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _available_gpu():
    """Return headroom on device 0, with None for unavailable measurements."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--id=0", "--query-gpu=memory.free,utilization.gpu",
             "--format=csv,noheader,nounits"],
            check=True, capture_output=True, text=True, timeout=2,
        )
        memory, utilization = result.stdout.strip().split(",")
    except (OSError, ValueError, subprocess.SubprocessError):
        return (None, None)

    def metric(value, label):
        try:
            return _number(float(value), label)
        except ValueError:
            return None

    memory = metric(memory, "free VRAM")
    utilization = metric(utilization, "GPU utilization")
    return (memory / 1024 if memory is not None else None,
            100 - utilization if utilization is not None and utilization <= 100 else None)


def measure(manifest, job):
    """Measure host headroom independently of project ceilings."""
    requested = _numbers(_resources(job), "resources")
    configured = manifest.get("resources", {})
    _numbers(configured, "manifest resources")
    measured = {"cpu": os.cpu_count() if requested["cpu"] else None,
                "ram_gb": _available_ram_gb() if requested["ram_gb"] else None,
                "disk_gb": (shutil.disk_usage(job.get("cwd") or ".").free / (1024 ** 3)
                            if requested["disk_gb"] else None)}
    if any(requested[key] for key in GPU_RESOURCES):
        measured.update(zip(GPU_RESOURCES, _available_gpu()))
    return measured


def _same_disk(cwd, record):
    other_cwd = record.get("spec", {}).get("cwd")
    try:
        return not other_cwd or os.stat(cwd).st_dev == os.stat(other_cwd).st_dev
    except OSError:
        # Older or moved checkouts may have no usable device identity.
        return True


def _uncovered_holds(group, cwd, used, keys):
    from dark_factory.budgets import reservations_by_group

    holds = dict.fromkeys(keys, 0)
    for owner, amounts in reservations_by_group(cwd).items():
        if owner != group:
            for key, amount in _numbers(amounts, "foreign reservations", keys).items():
                holds[key] += max(0, amount - used.get(owner, {}).get(key, 0))
    return holds


def _overlap(left, right):
    return left == right or left in right.parents or right in left.parents


def _quiescent(record):
    return "in_flight" not in record and record.get("uncertain_dispatch", False) is False


def _record_checkout(record):
    spec = record.get("spec")
    cwd = spec.get("cwd") if isinstance(spec, dict) else None
    return cwd if isinstance(cwd, str) else None


def _failed_batch_members(manifest, state, owner, repair):
    """Use the controller's saved failure evidence for admission."""
    batch = state.get("stage_batch")
    if state.get("stage_owner") != owner or not isinstance(batch, dict):
        return ()
    members, merged = batch.get("members"), batch.get("merged")
    if (not isinstance(members, list) or not members or members[0] != owner or repair in members
            or not all(isinstance(name, str) and name for name in members) or len(set(members)) != len(members)
            or type(merged) is not int or merged != len(members)):
        return ()
    records = state.get("jobs", {})
    for name in members:
        record = records.get(name)
        if not isinstance(record, dict) or record.get("phase") != "blocked" or not _quiescent(record):
            return ()
    lead = records[owner]
    if not repairable_failure(state.get("stage_phases"), lead.get("phase_index")):
        return ()
    from df_recovery import failed_stage_receipt, validate_batch

    ident = lead.get("job_id")
    receipt = failed_stage_receipt(manifest, state, owner, ident, allow_cancelled=True)
    validate_batch(manifest, state, batch, Path(manifest["integration"]), owner, ident, receipt["state"])
    return members


def reviewed_stage_workspace(record):
    revision = record.get("revision")
    cwd = _record_checkout(record)
    if (record.get("phase") == "stage" and record.get("reason") == "review PASS" and _quiescent(record)
            and isinstance(revision, str) and GIT_OBJECT_ID.fullmatch(revision)
            and cwd and Path(cwd).is_absolute()):
        return Path(cwd)
    return None


def _verifying_deltas(state, repository, requester):
    """Prove a peer is checking the merged integration, with no pending candidate writes."""
    import df_flow as flow
    from df_recovery import batch_merge_chain
    from dark_factory.queue_lanes import current_home, lane_homes
    from dark_factory.work_queue import JOB_ID

    try:
        batch, owner = state["stage_batch"], state["stage_owner"]
        members, integration = batch["members"], state["integration"]
        if (not flow.text_list(members) or not members or members[0] != owner
                or type(batch["merged"]) is not int or batch["merged"] != len(members)
                or _overlap(Path(requester).resolve(strict=True), Path(integration).resolve(strict=True))):
            return {}
        for name in members:
            record = state["jobs"][name]
            if (name not in state["leases"] or not _quiescent(record) or "stage_repair" in record
                    or record["spec"]["target"] != state["target"]
                    or not record.get("candidate_check_id") or not flow.printable(record["candidate_check_id"])
                    or (name != owner and (record["phase"] != "verify" or record.get("job_id")))):
                return {}
        lead = state["jobs"][owner]
        ident, index = lead["job_id"], lead["phase_index"]
        if (lead["phase"] != "verifying" or lead["queue_cwd"] != integration
                or not isinstance(ident, str) or not JOB_ID.fullmatch(ident)
                or type(index) is not int or not 0 <= index < len(state["stage_phases"])):
            return {}
        paths = [home / ident / "job.json" for home in lane_homes(current_home()).values()]
        receipt, = [flow.read_json(path) for path in paths if path.is_file()]
        if (receipt["id"] != ident or receipt["checkout"] != integration or receipt["revision"] != batch["head"]
                or receipt["kind"] != state["stage_phases"][index] or receipt["state"] not in ("queued", "running")
                or receipt.get("resource_group") not in (None, "", state["group"])
                or integration_head(state, state["target"]) != batch["head"]
                or scope_repository(integration) != repository):
            return {}
        return batch_merge_chain(state, batch, Path(integration), owner)
    except (AttributeError, IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return {}


def _read_git(checkout, *args):
    result = _git(checkout, "--no-optional-locks", "--no-replace-objects", *args)
    if result.stderr:
        raise RuntimeError(result.stderr)
    return result.stdout


def _settled_head(checkout, repository):
    """Return HEAD of a checkout of this repository, provided Git can report every change in it."""
    layout = _read_git(checkout, "rev-parse", "--path-format=absolute", "--show-toplevel",
                       "--absolute-git-dir", "--git-common-dir", "HEAD").splitlines()
    if len(layout) != 4 or layout[0] != str(checkout) or layout[2] != repository:
        raise ValueError("checkout is not a worktree root of this repository")
    if any((Path(layout[1]) / marker).exists() for marker in UNFINISHED_GIT_MARKERS):
        raise ValueError("checkout has an unfinished Git operation")
    tracked = _read_git(checkout, "ls-files", "-v", "-z").split("\0")
    if any(entry.startswith("S ") or entry[:1].islower() for entry in tracked):
        raise ValueError("checkout hides changes from Git")
    return layout[3]


def _branch_head(checkout, branch):
    return _read_git(checkout, "show-ref", "--verify", "--hash", f"refs/heads/{branch}").strip()


def _sole_merge_base(checkout, target, revision):
    base = _read_git(checkout, "merge-base", "--all", target, revision).strip()
    if not GIT_OBJECT_ID.fullmatch(base):
        raise ValueError("no single merge base with the target branch")
    return base


def _changed_files(checkout, *revisions):
    return _read_git(checkout, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--ignore-submodules=none",
                     "-z", *revisions, "--").split("\0")


def _first_outside(paths, files):
    """Return the first file that no declared path covers, or an empty string."""
    for file in filter(None, files):
        change = PurePosixPath(file)
        if not any(path == change or path in change.parents for path in paths):
            return file
    return ""


def _reviewed_lease_scope(job, lease, record, target, repository, busy_checkouts, *, delta=None, head=None):
    """Use a reviewed job's persisted reservation only when its files prove it."""
    if delta:
        cwd = _record_checkout(record)
        checkout = Path(cwd) if cwd and Path(cwd).is_absolute() else None
    else:
        checkout = reviewed_stage_workspace(record)
    if not checkout or not isinstance(target, str) or not target or record["spec"].get("target") != target:
        return None
    spec = record["spec"]
    base = Path(repository).parent
    if Path(repository) != base / ".git" or lease.get("path_base") != str(base):
        return None
    try:
        def reserved_paths(owner):
            nested = _resources(owner).get("paths")
            paths = owner.get("paths", nested)
            if nested is not None and paths != nested:
                return []
            return write_scope({"write_scope": paths})

        reserved = reserved_paths(lease)
        if not reserved or set(reserved) != set(reserved_paths(spec)):
            return None
        if "write_scope" in spec or any(not path.is_absolute() for path in busy_checkouts):
            return None
        if (checkout.resolve(strict=True) != checkout or _overlap(Path(job["cwd"]).resolve(strict=True), checkout)
                or any(_overlap(path, checkout) for path in busy_checkouts)):
            return None

        revision = record["reviewed_revision"] if delta else record["revision"]
        if _settled_head(checkout, repository) != revision:
            return None
        if _read_git(checkout, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
            return None
        pin = _branch_head(checkout, target)
        if delta and pin != head:
            return None
        merge_base = _sole_merge_base(checkout, delta[0] if delta else pin, revision)
        # Once merged, the target already contains the candidate. Compare with
        # its pre-merge base and include any changes introduced by the merge.
        comparisons = [(merge_base, revision)]
        if delta:
            comparisons.append(delta)
        if any(_first_outside(reserved, _changed_files(checkout, *pair)) for pair in comparisons):
            return None
    except (KeyError, OSError, RuntimeError, ValueError):
        return None
    return reserved


def proven_scope(declaration, repository):
    """Return the declared paths once Git shows that the run changed nothing else. Raise otherwise."""
    paths = write_scope({"write_scope": declaration.paths})
    checkout = declaration.checkout
    if checkout.resolve(strict=True) != checkout:
        raise ValueError("claimed checkout was replaced by a link")
    head = _settled_head(checkout, repository)
    if _read_git(checkout, "rev-parse", "--symbolic-full-name", "HEAD").strip() != f"refs/heads/{declaration.branch}":
        raise ValueError("checkout is not on its claimed branch")
    base = _sole_merge_base(checkout, _branch_head(checkout, declaration.target), head)
    # Compare each state with the base. A staged change can be undone in the worktree and the reverse.
    for files in (_changed_files(checkout, base, head), _changed_files(checkout, "--cached", base),
                  _changed_files(checkout, base),
                  _read_git(checkout, "ls-files", "--others", "--exclude-standard", "-z").split("\0")):
        if outside := _first_outside(paths, files):
            raise ValueError(f"{outside} lies outside the declared scope")
    return paths


def _standalone_wait(scope, repository, writer):
    """Compare a job with one standalone writer. Only a proven declaration counts as its scope."""
    task, checkout, declaration = writer
    if scope is None and declaration is None:
        return ""
    other_repo = scope_repository(checkout)
    declared, doubt = None, ""
    if declaration and repository and other_repo == repository:
        try:
            if declaration.checkout != checkout:
                raise ValueError(f"the declaration covers {declaration.checkout}")
            declared = proven_scope(declaration, repository)
        except (OSError, RuntimeError, ValueError) as error:
            reason = "".join(char if char.isprintable() else " " for char in str(error))
            doubt = f" (declaration not proven: {' '.join(reason.split())})"
    wait = _scope_wait(scope, repository, declared, other_repo, f"{task} in {checkout}")
    return wait and wait + doubt


def _reviewed_backlog_allowance(manifest, state, line, entries, occupied_workspaces):
    limit = manifest.get("reviewed_backlog_limits", {}).get(line, 0)
    if not limit:
        return 0
    if state.get("stage_owner"):
        owner = state.get("jobs", {}).get(state["stage_owner"], {})
        if owner.get("phase") != "blocked" or not _quiescent(owner):
            return 0
    else:
        # A dirty checkout, lock contention or transient Git error is not a conflict.
        sync = state.get("main_sync", {})
        if sync.get("conflict") is not True or not all(
                isinstance(sync.get(key), str) and GIT_OBJECT_ID.fullmatch(sync[key])
                for key in ("head", "main")):
            return 0
    approved = {job["name"] for job in manifest["jobs"]
                if job.get("approved") is True and job.get("independent") is True and not job.get("blocked")}
    count = 0
    for name, _, record in entries:
        cwd = reviewed_stage_workspace(record)
        if name in approved and cwd and not any(_overlap(cwd, path) for path in occupied_workspaces):
            count += 1
            if count == limit:
                break
    return count


def _numeric_wait(group, cwd, requested, leases, capacities, ceilings):
    keys = [key for key, amount in requested.items() if amount]
    used = {}
    for project, owner, lease, record in leases:
        if not _worker_lease(record):
            continue
        amounts = _numbers(_resources(lease), f"lease {project}/{owner}", keys)
        if amounts.get("disk_gb") and not _same_disk(cwd, record):
            amounts["disk_gb"] = 0
        project_used = used.setdefault(project, dict.fromkeys(keys, 0))
        for key in keys:
            project_used[key] += amounts[key]
    holds = _uncovered_holds(group, cwd, used, keys)
    for key in keys:
        local = used.get(group, {}).get(key, 0)
        if key in ceilings and local + requested[key] > ceilings[key]:
            return f"waiting for {key} capacity (project ceiling {ceilings[key]:g})"
        capacity = capacities.get(key)
        if capacity is None:
            source = "NVIDIA GPU 0 telemetry" if key in GPU_RESOURCES else "host measurement"
            return f"waiting for {key} capacity ({source} unavailable)"
        leased = _number(sum(amounts[key] for amounts in used.values()), f"combined {key} leases")
        if leased + holds[key] + requested[key] > capacity:
            return (f"waiting for {key} capacity ({requested[key]:g} requested, {leased:g} leased, "
                    f"{holds[key]:g} reserved for other projects, {capacity:g} available)")
    return ""


def reason(manifest, job, state, *, capacities=None, peers=(), occupied_workspaces=(),
           journal_writers=(), repository=None, lease_conflicts=None):
    """Return the primary wait. Dry runs can also collect incompatible Git leases."""
    waits = _waits(manifest, job, state, capacities, peers, occupied_workspaces, journal_writers, repository)
    primary, conflict = next(waits, ("", ""))
    if lease_conflicts is not None:
        if conflict:
            lease_conflicts.append(conflict)
        lease_conflicts.extend(conflict for _, conflict in waits if conflict)
    return primary


def _waits(manifest, job, state, capacities, peers, occupied_workspaces, journal_writers, repository):
    """Yield each admission wait with any associated Git or path lease conflict."""
    if not all(isinstance(value, dict) for value in (manifest, job, state)):
        raise ValueError("manifest, job and state must be objects")
    name = job.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("job.name must be a non-empty string")

    requested = _resources(job)
    numbers = _numbers(requested, "resources")
    group = state.get("group")
    local = [(owner, lease, record) for owner, lease, record in _active_leases(state) if owner != name]
    exempt = set()
    if "repair_for" in job:
        if job.get("approved") is not True or job.get("independent") is not True or job.get("blocked"):
            yield "requires approval, independence and no manifest blocker", ""
            return
        owner = job["repair_for"]
        wait = f"waiting for pinned failed integration batch owned by {owner}"
        try:
            members = _failed_batch_members(manifest, state, owner, name) if isinstance(owner, str) and owner != name else ()
        except (KeyError, OSError, ValueError) as error:
            yield f"{wait} ({error})", ""
            return
        if not members:
            yield wait, ""
            return
        # Keep every lease for resource keys and hardware admission.
        for owner, _, record in local:
            cwd = reviewed_stage_workspace(record)
            if owner not in members and cwd and not any(_overlap(cwd, path) for path in occupied_workspaces):
                exempt.add(owner)
    leases = [(group, owner, lease, record) for owner, lease, record in local]
    peer_states, peer_deltas = {}, {}
    for peer, snapshot in peers:
        peer_states[peer] = snapshot
        leases.extend((peer, owner, lease, record) for owner, lease, record in _active_leases(snapshot))

    if requested.get("gpu"):
        holds = _uncovered_holds(group, job.get("cwd") or ".", {}, GPU_RESOURCES)
        if any(holds.values()):
            yield "waiting for GPU capacity reserved by another project", ""

    if any(numbers.values()):
        if capacities is None:
            capacities = measure(manifest, job)
        wait = _numeric_wait(group, job.get("cwd") or ".", numbers, leases, capacities, manifest.get("resources", {}))
        if wait:
            yield wait, ""

    line_wait = ""
    line = job.get("line")
    limits = manifest.get("line_limits", {})
    if not isinstance(limits, dict):
        raise ValueError("line_limits must be an object")
    if line is not None:
        if not isinstance(line, str) or not line:
            raise ValueError("job.line must be a non-empty string")
        limit = limits.get(line)
        if limit is not None:
            if type(limit) is not int or limit < 1:
                raise ValueError(f"line_limits.{line} must be a positive integer")
            entries = [(owner, lease, record) for owner, lease, record in local
                       if lease.get("line") == line and owner not in exempt]
            count = len(entries)
            if count >= limit and "repair_for" not in job:
                limit += _reviewed_backlog_allowance(manifest, state, line, entries, occupied_workspaces)
            if count >= limit:
                # Check the other leases before counting this job as reserve.
                line_wait = LineCapacityWait(f"waiting for line {line} capacity ({count}/{limit})")

    paths = _path_list(job, requested)
    keys = _keys(job, requested)
    gpu = requested.get("gpu")
    numeric_gpu = any(numbers[key] for key in GPU_RESOURCES)
    lane = requested.get("lane")
    scope = write_scope(job)
    if scope or any(lease.get("write_scope") for _, _, lease, _ in leases):
        repository = repository or scope_repository(job.get("cwd"))
        if scope and repository is None:
            yield "waiting for Git repository identity of declared write scope", ""
            return
    if scope:
        busy_checkouts = {writer.checkout for writer in journal_writers}
        busy_checkouts.update(occupied_workspaces)
        busy_checkouts.update(Path(cwd) for _, _, _, record in leases
                              if _worker_lease(record) and (cwd := _record_checkout(record)))
    undeclared_scope_waits = []
    for index, (project, owner, lease, record) in enumerate(leases):
        skip_overlap = index < len(local) and owner in exempt
        member = owner
        owner = owner if project == group else f"{project}/{owner}"
        other_resources = _resources(lease)
        other_paths = _path_list(lease, other_resources, base=lease.get("path_base"))
        if not skip_overlap and any(_overlap(left, right) for left in paths for right in other_paths):
            conflict = f"waiting for overlapping job paths held by {owner}"
            yield str(line_wait) or conflict, conflict
            continue
        other_scope = write_scope(lease)
        if scope or other_scope:
            other_repo = lease.get("scope_repo")
            if scope and other_scope is None and other_repo in (None, repository):
                # Pinned repairs guard local reviewed checkouts through admission.
                if skip_overlap or index >= len(local):
                    snapshot = state if skip_overlap else peer_states[project]
                    delta = head = None
                    if not skip_overlap and record.get("phase") in ("verify", "verifying"):
                        if project not in peer_deltas:
                            peer_deltas[project] = _verifying_deltas(snapshot, repository, job.get("cwd"))
                        delta = peer_deltas[project].get(member)
                        if delta:
                            head = snapshot["stage_batch"]["head"]
                    other_scope = _reviewed_lease_scope(job, lease, record, snapshot.get("target"), repository,
                                                        busy_checkouts, delta=delta, head=head)
                if other_scope:
                    other_repo = repository
            other_repo = other_repo or scope_repository(_record_checkout(record))
            wait = _scope_wait(scope, repository, other_scope, other_repo, owner)
            if wait:
                # Surface a concrete owner first for dependency tracking.
                if (scope is None or other_scope is None) and repository and repository == other_repo:
                    undeclared_scope_waits.append(wait)
                else:
                    yield wait, wait
                continue
        conflict = keys & _keys(lease, other_resources)
        if conflict:
            yield str(line_wait) or f"waiting for resource key {sorted(conflict)[0]} held by {owner}", ""
            continue
        other_gpu = other_resources.get("gpu")
        gpu_conflict = gpu and other_gpu and (gpu is True or other_gpu is True or gpu == other_gpu)
        other_numeric_gpu = gpu and _worker_lease(record) and any(
            _numbers(other_resources, f"lease {owner}", GPU_RESOURCES).values())
        if gpu_conflict or (other_gpu and numeric_gpu) or other_numeric_gpu:
            yield str(line_wait) or f"waiting for GPU lease held by {owner}", ""
            continue
        other_lane = other_resources.get("lane")
        if lane and lane == other_lane:
            yield str(line_wait) or f"waiting for lane {lane} lease held by {owner}", ""
    for wait in undeclared_scope_waits:
        yield wait, wait
    if scope != []:
        represented = {(record.get("run_name"), _record_checkout(record))
                       for _, _, _, record in leases}
        for writer in journal_writers:
            if (writer.task, str(writer.checkout)) in represented:
                continue
            if wait := _standalone_wait(scope, repository, writer):
                yield wait, wait
    if line_wait:
        yield line_wait, ""
