"""Persistent, opt-in orchestration for pre-approved linked worktree jobs.

Use the df-pool job fields and supply a linked integration checkout. Jobs
wait for named dependencies to verify. One group controller owns admission
and serializes integration work. An interrupted side effect requires
reconciliation before it can be retried.
"""
import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
import fcntl
from functools import partial
from graphlib import CycleError, TopologicalSorter
import hashlib
from importlib import import_module
import json
import math
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import df_common as df

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import df_heartbeat  # noqa: E402
import df_plan  # noqa: E402
import df_stage  # noqa: E402
from df_resources import (JournalWriter, LineCapacityWait, ScopeDeclaration, _path_list, _resources,  # noqa: E402
                          reviewed_stage_workspace, scope_repository, write_scope)
from dark_factory import channel_relay, credit_wait, impact  # noqa: E402
from dark_factory.file_events import changes  # noqa: E402
from dark_factory.queue_lanes import current_home, lane_homes  # noqa: E402
from dark_factory.budgets import BudgetError  # noqa: E402
from dark_factory.promotion import GIT_OBJECT_ID, _git, _git_layout, _require_quiet  # noqa: E402
from dark_factory.registry import (RunRegistry, confirmed_successors, confirmed_withdrawals,  # noqa: E402
                                   recorded_task_scope)
from dark_factory.state import launch_observation, require  # noqa: E402
from dark_factory.work_queue import durable_json, sync_directory  # noqa: E402

# df-pool is an extensionless executable. Reuse its manifest primitives and
# exact journal accounting without introducing a second admission policy.
POOL = runpy.run_path(str(HERE / "df-pool"))
NAME = POOL["NAME"]
printable = POOL["printable"]
overlaps = POOL["overlaps"]
json_object = POOL["json_object"]
group_runs = POOL["group_runs"]
PoolJournalPending = POOL["PoolJournalPending"]
UnreadableRun = POOL["UnreadableRun"]
occupied_slots = POOL["occupied_slots"]
journal_occupancy = POOL["journal_occupancy"]

MAX_ATTEMPTS = 3
MAX_BATCH_SIZE = 10
CLAUDE_MODELS = ("sonnet", "opus")
CODEX_EFFORTS = {
    "gpt-6.2-sol": ("high", "xhigh", "max"),
    "gpt-6-luna": ("high",),
    "gpt-6.3-astra": ("medium", "high"),
}
DEFAULT_PHASES = ["build", "test", "gate", "verify"]
WORKER_DISPATCH = {"ready", "repair"}
DISPATCH = WORKER_DISPATCH | {"review"}
POLL = {"working", "reviewing", "checking", "verifying"}
STAGE = {"stage", "verify", "verifying"}
TERMINAL = {"blocked", "verified"}
ACTION_PHASES = DISPATCH | {"working", "reviewing"}
JOB_PHASES = ACTION_PHASES | STAGE | TERMINAL | {"check", "checking"}
IDENTITY_FIELDS = POOL["JOB_FIELDS"] - {"approved", "independent"} | {"depends_on", "checks", "id", "repair_for", "requires_verified", "plan_recovery"}
IDENTITY_FIELDS |= {"worker_runtime", "reviewer_runtime", "worker_model", "worker_effort", "reviewer_model", "reviewer_effort"}
LEASE_FIELDS = {"line", "resources", "paths", "resource_keys", "write_scope"}
LANE = re.compile(r"agent[1-9][0-9]*")
SYNC_BRANCH = re.compile(r"integration(?:-agent[1-9][0-9]*)?")
SYNC_RETRY_SECONDS = 60
HANDOFF_TRANSITION_TAG = " [handoff transition "
TRANSITIONS = {
    "ready": {"working"},
    "working": {"ready", "check", "repair"},
    "check": {"checking"},
    "checking": {"review", "repair"},
    "review": {"reviewing"},
    "reviewing": {"stage", "repair"},
    "repair": {"working"},
    "stage": {"verify"},
    "verify": {"verifying", "verified"},
    "verifying": {"verify", "verified"},
}
ACTION_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=json_object)


def absolute_path(value, field):
    require(printable(value) and Path(value).is_absolute(), f"{field} must be absolute")
    return str(Path(value).resolve())


def text_list(value):
    return isinstance(value, list) and all(map(printable, value)) and len(value) == len(set(value))


def validate_check_lane(lane, integration):
    from dark_factory.queue_lanes import lane_homes

    require(isinstance(lane, str) and re.fullmatch(r"[a-z]", lane),
            "check_lane must be a single lowercase ASCII letter (a-z)")
    common = df_stage.queue_home()
    homes = lane_homes(common)
    require(lane in homes, f"check_lane {lane!r} is not discovered by pwq")
    home = homes[lane]
    try:
        directory = os.open(home, df_stage.LANE_DIRECTORY)
    except FileNotFoundError:
        # pwq creates the default lane on its first submission.
        if lane != "a":
            raise
    else:
        try:
            df_stage.validate_lane(directory, home)
        finally:
            os.close(directory)
    if home != common:
        target = Path(integration) / os.environ.get("ROADSIDE_QUEUE_TARGET", common / "target")
        try:
            target = target.resolve()
        except RuntimeError as error:
            raise ValueError(f"cannot resolve common queue target: {target}") from error
        require(not overlaps(home, target), f"common queue target overlaps check lane {lane}: {target}")


def authorized_repairs(manifest):
    first = manifest.get("auto_stage_repairs", {})
    followups = manifest.get("auto_stage_followups", {})
    require(isinstance(first, dict) and isinstance(followups, dict), "repair authorizations must be maps")
    require(first.keys().isdisjoint(followups), "cannot authorize both initial and follow-up staging for one job")
    return first | followups


def validate_hold(value, lane, name):
    if type(value) is bool:
        return
    error = f"{name}: blocked requires a boolean or a hold with by, since, reason and until"
    limits = {"by": 32, "since": 35, "reason": 80, "until": 60}
    if isinstance(value, dict) and "defer_text" in value:
        review = value["defer_text"]
        require(isinstance(review, dict) and review.keys() == {"issue", "proof"}
                and isinstance(review["issue"], str) and NAME.fullmatch(review["issue"])
                and printable(review["proof"]) and 0 < len(review["proof"]) <= 240
                and value.get("until") == "impact threshold",
                f"{name}: blocked.defer_text requires an issue, proof and until=impact threshold")
        value = {k: v for k, v in value.items() if k != "defer_text"}
    require(isinstance(value, dict) and value.keys() == limits.keys()
            and all(printable(value[k]) and 0 < len(value[k]) <= n for k, n in limits.items()), error)
    require(NAME.fullmatch(value["by"]) and (not lane or value["by"] == lane),
            f"{name}: blocked.by must identify the owning lane")
    try:
        start = datetime.fromisoformat(value["since"])
    except ValueError as exc:
        raise ValueError(f"{name}: invalid blocked.since") from exc
    require(start.tzinfo is not None and 0 < start.timestamp() <= time.time(),
            f"{name}: blocked.since must be a past timestamp with timezone")


def read_manifest(path):
    manifest = read_json(path)
    if isinstance(manifest, dict):
        manifest.setdefault("cap", df.DEFAULT_AGENT_CAP)
    require(isinstance(manifest, dict) and {"group", "cap", "integration", "jobs"} <= manifest.keys(),
            "manifest requires group, integration and jobs")
    group, cap, jobs = (manifest[key] for key in ("group", "cap", "jobs"))
    require(printable(group) and len(group) <= 128 and Path(group).name == group and group != "..",
            "group must be a single state-directory name")
    require(type(cap) is int and cap > 0, "cap must be a positive integer")
    threshold = manifest.setdefault("refill_at", cap // 4)
    require(threshold is None or type(threshold) is int and 0 <= threshold <= cap,
            "refill_at must be null or an integer between zero and cap")
    phases = manifest.setdefault("phases", DEFAULT_PHASES.copy())
    require(text_list(phases) and phases and all(NAME.fullmatch(phase) for phase in phases),
            "phases must be a nonempty list of distinct queue phases")
    if "isolated_walks" in manifest:
        require(type(manifest["isolated_walks"]) is bool, "isolated_walks must be a boolean")
    batch_size = manifest.setdefault("integration_batch_size", 1)
    require(type(batch_size) is int and 1 <= batch_size <= MAX_BATCH_SIZE,
            f"integration_batch_size must be an integer from 1 to {MAX_BATCH_SIZE}")
    attempts = manifest.setdefault("max_attempts", MAX_ATTEMPTS)
    require(type(attempts) is int and 1 <= attempts <= MAX_ATTEMPTS,
            f"max_attempts must be an integer from 1 to {MAX_ATTEMPTS}")
    integration = manifest["integration"]
    manifest["integration"] = absolute_path(integration, "integration")
    if "check_lane" in manifest:
        validate_check_lane(manifest["check_lane"], manifest["integration"])
    lane = manifest.get("lane")
    if "lane" in manifest:
        require(isinstance(lane, str) and LANE.fullmatch(lane), "lane must be agentN with N a positive integer")
        require(group.endswith(f"-{lane}") and group != f"-{lane}", f"group must end in -{lane}")
        require(integration == manifest["integration"] and Path(integration).name == f"integration-{lane}",
                f"integration must be the canonical integration-{lane} path")
        limits = manifest.get("line_limits")
        require(isinstance(limits, dict) and limits.keys() == {lane}
                and type(limits[lane]) is int and limits[lane] > 0,
                f"line_limits must have a positive integer limit for {lane} only")
    if "reviewed_backlog_limits" in manifest:
        limits = manifest.get("line_limits", {})
        backlog = manifest["reviewed_backlog_limits"]
        require(isinstance(limits, dict) and isinstance(backlog, dict) and all(
            printable(line) and type(extra) is int and extra >= 0
            and type(limits.get(line)) is int and limits[line] > 0
            for line, extra in backlog.items()
        ), "reviewed_backlog_limits requires a nonnegative integer for each configured line")
    if "todo" in manifest:
        require(printable(manifest["todo"]) and Path(manifest["todo"]).is_absolute(), "todo must be absolute")

    require(isinstance(jobs, list), "jobs must be an array")
    for role in ("worker", "reviewer"):
        runtime_key = f"{role}_runtime"
        model_key = f"{role}_model"
        require(manifest.get(runtime_key, "codex") in ("codex", "claude"), f"invalid {runtime_key}")
        if model_key in manifest:
            require(manifest[model_key] in CLAUDE_MODELS, f"invalid {model_key}")
    names, workspaces = set(), []
    for job in jobs:
        require(isinstance(job, dict) and POOL["JOB_FIELDS"] <= job.keys(), "job has missing fields")
        name = job["name"]
        require(isinstance(name, str) and NAME.fullmatch(name), f"invalid job name {name!r}")
        require(all(name != other and not name.endswith(f"-{other}") and not other.endswith(f"-{name}")
                    for other in names), f"duplicate or conflicting job name {name!r}")
        names.add(name)
        for field in ("cwd", "brief", "destination"):
            job[field] = absolute_path(job[field], f"{name}: {field}")
        workspace = Path(job["cwd"])
        require(not any(overlaps(workspace, other) for other in workspaces),
                f"{name}: duplicate or overlapping worktree {workspace}")
        require(not overlaps(workspace, Path(manifest["integration"])),
                f"{name}: job and integration worktrees must be separate")
        workspaces.append(workspace)
        require(all(printable(job[field]) for field in ("target", "outcome")), f"{name}: invalid target or outcome")
        if lane:
            require(job.get("line") == lane, f"{name}: job line must be {lane}")
            require(job["target"] == f"integration-{lane}", f"{name}: job target must be integration-{lane}")
        require(all(type(job.get(field, False)) is bool for field in ("approved", "independent")),
                f"{name}: approved and independent must be booleans")
        validate_hold(job.get("blocked", False), lane, name)
        for role, default in (("worker", "gpt-6.2-sol"), ("reviewer", "gpt-6-luna")):
            key = f"{role}_runtime"
            runtime = job.get(key, manifest.get(key, "codex"))
            require(runtime in ("codex", "claude"), f"{name}: invalid {key}")
            if runtime == "claude":
                job[key] = runtime
                model_key = f"{role}_model"
                model = job.setdefault(model_key, manifest.get(model_key, "sonnet"))
                require(model in CLAUDE_MODELS, f"{name}: invalid {model_key}")
                require(job.get(f"{role}_effort", "high") == "high", f"{name}: invalid {role}_effort for {model}")
                continue
            model = job.get(f"{role}_model", default)
            effort = job.get(f"{role}_effort", "high")
            require(isinstance(model, str) and model in CODEX_EFFORTS, f"{name}: invalid {role}_model")
            require(effort in CODEX_EFFORTS[model],
                    f"{name}: invalid {role}_effort for {model}")
        require(text_list(job.setdefault("depends_on", [])), f"{name}: invalid depends_on")
        if "requires_verified" in job:
            pins = job["requires_verified"]
            require(lane and isinstance(pins, dict) and pins and all(
                isinstance(ref, str) and LANE.fullmatch(ref.partition("/")[0])
                and ref.partition("/")[0] != lane and NAME.fullmatch(ref.partition("/")[2])
                and isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", pin)
                for ref, pin in pins.items()),
                f"{name}: requires_verified must map another agentN/job to a full revision")
        require(text_list(job.setdefault("checks", ["review"])) and job["checks"], f"{name}: invalid checks")
        try:
            write_scope(job)
            df_plan.validate(job)
        except ValueError as error:
            raise ValueError(f"{name}: {error}") from error

    if "todo" in manifest:
        require(text_list([job.get("id") for job in jobs]), "todo sync needs a distinct backlog id for each job")
    for key in ("finish_drafts", "retry_workers"):
        retries = manifest.get(key, {})
        require(isinstance(retries, dict) and all(name in names and type(n) is int and 0 < n < attempts
                                                  for name, n in retries.items()), f"invalid {key}")
    for key in ("recheck_reviews", "rereview_candidates"):
        reviews = manifest.get(key, {})
        require(isinstance(reviews, dict) and all(name in names and type(n) is int and 0 < n <= attempts
                                                  for name, n in reviews.items()), f"invalid {key}")
    dependencies = {job["name"]: job["depends_on"] for job in jobs}
    for job in jobs:
        name = job["name"]
        if "repair_for" in job:
            owner = job["repair_for"]
            require(isinstance(owner, str) and owner in names and owner != name,
                    f"{name}: repair_for must name another job in this manifest")
        missing = set(dependencies[name]) - names
        require(not missing, f"{name}: unknown dependencies {', '.join(sorted(missing))}")
    links = manifest.get("superseded_by", {})
    require(isinstance(links, dict) and all(old in names and isinstance(new, str)
            and new in names and new not in links for old, new in links.items()),
            "superseded_by must link distinct manifest jobs directly to their latest successor")
    if "sync_resolution" in manifest:
        resolution = manifest["sync_resolution"]
        require(isinstance(resolution, dict) and resolution.keys() == {"head", "main", "revision"}
                and all(isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", pin)
                        for pin in resolution.values()), "sync_resolution requires full head, main and revision pins")
        require([phase for phase in phases if phase in DEFAULT_PHASES] == DEFAULT_PHASES,
                "sync_resolution requires build, test, gate and verify")
    included = manifest.get("included_repairs", {})
    require(isinstance(included, dict) and included.keys() <= {
        job["name"] for job in jobs if "repair_for" in job
    } and all(isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", pin)
              for pin in included.values()), "included_repairs requires repair jobs and full verified revisions")
    repairs = authorized_repairs(manifest)
    require(all(
        isinstance(ident, str) and re.fullmatch(r"[a-f0-9]{32}", ident) for ident in repairs.values()
    ), "auto_stage_repairs and auto_stage_followups must map repair jobs to failed pwq receipt IDs")
    require(included.keys().isdisjoint(repairs), "cannot stage and reconcile the same repair")
    owners = [job["repair_for"] for job in jobs if job["name"] in repairs and "repair_for" in job]
    require(len(owners) == len(repairs) and len(owners) == len(set(owners)),
            "authorize only one repair_for job per owner across initial and follow-up repairs")
    require(not repairs or batch_size >= 2, "automatic repair requires integration_batch_size >= 2")
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as error:
        raise ValueError(f"dependency cycle: {' -> '.join(error.args[1])}") from error
    return manifest


def protected_branches(path):
    protected = {"main", "master"}
    for line in _git(path, "for-each-ref", "--format=%(refname) %(symref)", "refs/remotes").splitlines():
        ref, _, symref = line.partition(" ")
        prefix = ref.removesuffix("HEAD")
        if ref.endswith("/HEAD") and symref.startswith(prefix):
            protected.add(symref.removeprefix(prefix))
    return protected


def integration_branch(manifest):
    path = Path(manifest["integration"])
    git_dir, common = _git_layout(path)
    require(git_dir != common, "integration must be a linked worktree")
    branch = _git(path, "branch", "--show-current")
    require(branch and branch not in protected_branches(path), "integration must be on a non-default local branch")
    if lane := manifest.get("lane"):
        require(branch == f"integration-{lane}", f"integration must be on branch integration-{lane}")
    return branch


def expected_branch(manifest, state):
    if lane := manifest.get("lane"):
        return f"integration-{lane}"
    if branch := state.get("target"):
        return branch
    targets = {job["target"] for job in manifest["jobs"]}
    if len(targets) == 1:
        return next(iter(targets))
    return ""


def private_directory(path):
    if not path.is_dir():
        private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        sync_directory(path.parent)


@contextmanager
def controller_lock(registry, group):
    private_directory(registry.root)
    # Match df-pool's group lock, including its registry root and filename.
    key = hashlib.sha256(group.encode()).hexdigest()
    with (registry.root / f"pool-{key}.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another controller is running for {group!r}") from error
        yield


@contextmanager
def flow_state_lock(root, *, create=True):
    # State files are replaced atomically. Lock their stable parent directory.
    if create:
        private_directory(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def new_submission_key():
    return uuid.uuid4().hex


def new_job():
    return dict(phase="ready", reason="", updated=int(time.time()), attempt=0, revision="")


def next_worker_attempt(record):
    reserved = record.get("retry_reserved") or (record["phase"] == "ready" and "checkout_retry_at" in record)
    return record["attempt"] + (not reserved)


def validate_record(record):
    require(isinstance(record, dict) and {"phase", "reason", "updated", "attempt", "revision"} <= record.keys(),
            "invalid job in flow state")
    require(isinstance(record["phase"], str) and record["phase"] in JOB_PHASES
            and isinstance(record["reason"], str) and isinstance(record["revision"], str)
            and type(record["updated"]) in (int, float) and math.isfinite(record["updated"])
            and type(record["attempt"]) is int and 0 <= record["attempt"] <= MAX_ATTEMPTS + 1,
            "invalid job fields in flow state")
    if "plan_repair" in record or record["attempt"] > MAX_ATTEMPTS:
        repair = record.get("plan_repair")
        require(isinstance(repair, dict) and type(repair.get("attempt")) is int
                and 1 <= repair["attempt"] <= MAX_ATTEMPTS
                and repair["attempt"] <= record["attempt"] <= repair["attempt"] + 1
                and record.get("spec", {}).get("plan_recovery") and record.get("plan_origin"),
                "invalid job fields in flow state")
    require("in_flight" not in record or record["in_flight"] == record["phase"] != "blocked",
            "invalid in-flight action in flow state")
    if "rereviewed_attempt" in record:
        attempt = record["rereviewed_attempt"]
        require(type(attempt) is int and 0 < attempt <= record["attempt"], "invalid evidence re-review attempt")
    if "checkout_retry_at" in record:
        require(type(record["checkout_retry_at"]) is int and record["checkout_retry_at"] > 0,
                "invalid worker checkout retry time")


def load_state(path, group):
    try:
        state = read_json(path)
    except FileNotFoundError:
        require(not path.is_symlink(), f"flow state is unavailable: {path}")
        return {"group": group, "jobs": {}}
    return validate_state(state, group)


def validate_state(state, group):
    require(isinstance(state, dict) and state.get("group") == group and isinstance(state.get("jobs"), dict),
            "flow state has an invalid group or jobs")
    history = state.get("archived_jobs", {})
    require(isinstance(history, dict) and not history.keys() & state["jobs"].keys(), "invalid job archive")
    for record in history.values():
        validate_record(record)
    for record in state["jobs"].values():
        validate_record(record)
    verifying = {name for name, record in state["jobs"].items() if record["phase"] in {"verify", "verifying"}}
    owner = state.get("stage_owner")
    require(owner is None or isinstance(owner, str) and owner in state["jobs"]
            and state["jobs"][owner]["phase"] in STAGE | {"blocked"},
            "flow state has an invalid integration owner")
    members = [owner]
    if "stage_batch" in state:
        batch = state["stage_batch"]
        require(isinstance(batch, dict), "invalid integration batch")
        members, merged = batch.get("members"), batch.get("merged")
        require(text_list(members) and 1 <= len(members) <= MAX_BATCH_SIZE + 1 and members[0] == owner
                and all(name in state["jobs"] for name in members)
                and type(merged) is int and 0 <= merged <= len(members)
                and printable(batch.get("head")) and isinstance(batch.get("checks"), list)
                and all(isinstance(item, dict) for item in batch["checks"])
                and text_list(state.get("stage_phases")) and state["stage_phases"],
                "invalid integration batch")
        repair = state["jobs"][owner].get("stage_repair")
        original = repair.get("batch") if isinstance(repair, dict) else None
        if original is not None:
            require(isinstance(original, dict) and len(members) >= 2
                    and original.get("members") == members[:-1] and members[-1] == repair.get("repair")
                    and original.get("merged") == len(members) - 1 and merged >= original["merged"]
                    and batch.get("base") == original.get("base")
                    and (merged == len(members) or batch["head"] == original.get("head")),
                    "invalid repaired integration batch")
        else:
            require(len(members) <= MAX_BATCH_SIZE, "integration batch exceeds the maximum size")
        for index, name in enumerate(members):
            phase = state["jobs"][name]["phase"]
            expected = {"verify", "verifying"} if index < merged else {"stage"}
            require(phase in ({"blocked"} if state["jobs"][owner]["phase"] == "blocked" else expected)
                    and (phase != "verifying" or name == owner and merged == len(members)),
                    "invalid job phase in integration batch")
    require(not verifying - set(members), "flow state has verification without an integration owner")
    require(isinstance(state.get("leases", {}), dict), "flow leases must be an object")
    if "main_sync" in state:
        blocker = state["main_sync"]
        require(isinstance(blocker, dict) and printable(blocker.get("reason"))
                and type(blocker.get("retry_at", 0)) is int, "invalid local main sync blocker")
    return state


def save_state(path, state):
    private_directory(path.parent)
    durable_json(path, state)


def identity(job):
    # Older assignments implicitly used Codex. Explicit Codex pins must match them.
    spec = {key: job[key] for key in IDENTITY_FIELDS | LEASE_FIELDS if key in job}
    for key in ("worker_runtime", "reviewer_runtime"):
        if spec.get(key) == "codex":
            del spec[key]
    return spec


def worker_lease(job, repository):
    lease = {key: job[key] for key in LEASE_FIELDS if key in job}
    if repository:
        lease["scope_repo"] = repository
    if lease.get("paths") or lease.get("resources", {}).get("paths"):
        lease["path_base"] = str(Path.cwd())
    return lease


def validate_reload(manifest, branch, state, *, pin_outcomes=False):
    ignored = []
    require(not any(job["name"] in state.get("archived_jobs", {}) for job in manifest["jobs"]),
            "use a new job name for an archived assignment")
    require(manifest["group"] == state["group"], "cannot change group during watch")
    require(state.get("integration", manifest["integration"]) == manifest["integration"]
            and state.get("target", branch) == branch, "cannot change a flow's integration checkout or branch")
    owner = state.get("stage_owner")
    lead = state["jobs"].get(owner, {})
    if lead.get("verify_retries") or lead.get("stage_repair"):
        import_module("df_stage").canonical_pwq(manifest)
    require(state.get("stage_phases", manifest["phases"]) == manifest["phases"],
            f"cannot edit integration phases while {owner} holds the integration slot")
    jobs = {job["name"]: job for job in manifest["jobs"]}
    members = state.get("stage_batch", {}).get("members", [])
    for name, record in state["jobs"].items():
        if name not in members and (record["phase"] in TERMINAL or record["phase"] == "ready" and not (
                record["attempt"] or "in_flight" in record or "admission_recovery" in record)):
            continue
        job = jobs.get(name)
        spec = record.get("spec", {})
        if pin_outcomes and job and "outcome" in spec and job["outcome"] != spec["outcome"]:
            job["outcome"] = spec["outcome"]
            ignored.append(name)
        require(job and record.get("spec", identity(job)) == identity(job),
                f"cannot remove or change the execution fields of active job {name}")
    return ignored


def text_key(job):
    payload = json.dumps([identity(job), job["blocked"]], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def effective_job(job, state):
    hold = job.get("blocked")
    if isinstance(hold, dict) and "defer_text" in hold and text_key(job) in state.get("deferred_text", {}):
        return job | {"blocked": False}
    return job


def approval_reason(job):
    if not job["approved"] or not job["independent"] or job.get("blocked"):
        return "requires approval, independence and no manifest blocker"
    return ""


def wait_description(job, reason):
    if reason == approval_reason(job) and reason:
        return ", ".join(label for blocked, label in (
            (not job["approved"], "approval required"),
            (not job["independent"], "independence required"),
            (job.get("blocked"), "manifest blocker present"),
        ) if blocked)
    if reason.startswith("waiting for line "):
        reason += " in-progress leases, including staging and verification"
    for prefix in ("waiting for repair checkout ownership", "waiting for shared resource state",
                   "waiting for pinned failed integration checkout", "waiting for pinned failed integration batch"):
        if reason.startswith(prefix):
            return reason.split(" (", 1)[0]
    return " ".join(reason.split())[:240]


def upstream_paths(manifest, root):
    """Only sibling numbered lanes in this project can satisfy a pin."""
    project = manifest["group"].rsplit("-", 1)[0]
    lanes = {ref.split("/")[0] for job in manifest["jobs"] for ref in job.get("requires_verified", {})}
    return {lane: root / f"{project}-{lane}" / "state.json" for lane in lanes}


def upstream_snapshot(manifest, state, root):
    peers = {}
    for lane, path in upstream_paths(manifest, root).items():
        try:
            peer_state = load_state(path, path.parent.name)
            peers[lane] = peer_state.get("archived_jobs", {}) | peer_state["jobs"]
        except (OSError, ValueError, TypeError, KeyError):
            peers[lane] = None
    edges = {}
    for job in manifest["jobs"]:
        name = job["name"]
        if state["jobs"][name]["phase"] != "ready":
            continue
        for ref, pin in job.get("requires_verified", {}).items():
            lane, source = ref.split("/")
            peer = peers[lane]
            status = "unavailable" if peer is None else "missing"
            if peer is not None and source in peer:
                record = peer[source]
                status = record["phase"]
                if status == "verified" and record["revision"] != pin:
                    status = "revision mismatch"
            edges.setdefault(name, []).append(dict(source=ref, revision=pin, status=status))
    return edges


def dependency_reason(job, state):
    waiting = [name for name in job["depends_on"] if state["jobs"][name]["phase"] != "verified"]
    for edge in state.get("upstream", {}).get(job["name"], []):
        if edge["status"] != "verified":
            waiting.append(f'{edge["source"]}@{edge["revision"][:10]} ({edge["status"]})')
    return f"awaiting verified dependencies: {', '.join(waiting)}" if waiting else ""


def launch_workspace(event):
    launch = event["launch"]
    cwd = launch.get("cwd")
    if cwd is None and "log" in launch:
        # Older df-launch versions recorded the report path but kept cwd in the request.
        path = Path(launch["log"]).with_name("request.json")
        request = read_json(path)
        require(isinstance(request, dict) and request.get("id") == launch["id"],
                f"request does not match active launch {launch['id']}: {path}")
        cwd = request.get("cwd")
    if cwd is None and "log" not in launch:
        return None  # Legacy journal entries with only the declared workspace.
    require(isinstance(cwd, str) and "\0" not in cwd and os.path.isabs(cwd),
            f"working directory for active launch {launch['id']} must be an absolute path")
    return Path(cwd).resolve()


def recovery_docs(state):
    """Use the controller's journal root, never the implicit Roadside default."""
    saved = state.get("docs_root")
    configured = os.environ.get("DF_DOCS", "")
    require(saved or configured.strip(), "set DF_DOCS to the controller's run directory for this legacy flow")
    root = Path(saved or configured)
    require(root.is_absolute() and root.is_dir(), f"controller run directory unavailable: {root}")
    require(not configured.strip() or Path(configured).resolve() == root.resolve(),
            "DF_DOCS differs from the saved controller run directory")
    return root.resolve()


def runs_job(task_name, job_name):
    return task_name == job_name or task_name.startswith(f"{job_name}-retry-")


def admission(registry, docs, state, *, occupied_workspaces=None, existing_runs=None):
    active = pending = 0
    names, workspaces = set(), set()
    reservations = {name for name, record in state["jobs"].items()
                    if record["phase"] in {"working", "reviewing"} or record.get("uncertain_dispatch")}
    for run in group_runs(registry, docs, state["group"]):
        running, reserved = occupied_slots(run)
        active += running
        pending += reserved
        names.update(run["tasks"])
        for task_name, task in run["tasks"].items():
            workspace = Path(task["spec"]["workspace"]).resolve()
            workspaces.add(workspace)
            if existing_runs is not None:
                existing_runs.append((task_name, workspace))
            matches = {name for name in reservations if state["jobs"][name].get("spec", {}).get("cwd") == str(workspace)
                       and runs_job(task_name, name)}
            if not matches and occupied_workspaces is None:
                continue
            scoped = {"handoffs": run.get("handoffs"), "tasks": {task_name: task},
                      "events": [event for event in run["events"] if event.get("task_id") == task_name]}
            if sum(occupied_slots(scoped)):
                reservations.difference_update(matches)
                if occupied_workspaces is not None:
                    occupied_workspaces.add(workspace)
    workspaces.update(Path(record["spec"]["cwd"]) for record in state["jobs"].values()
                      if record.get("uncertain_dispatch"))
    return active, pending + len(reservations), names, workspaces


ESCALATION_LIMIT = 8
CAPACITY_STALL_REASON = "Codex capacity reconnect stalled"
BLOCKER_CATEGORIES = {
    CAPACITY_STALL_REASON: "worker_capacity_stall",
    "interrupted during ": "interrupted",
    "worktree is not clean:": "draft",
    "review completed without a structured ": "review_verdict",
    "review must contain exactly one structured verdict:": "review_verdict",
    "reviewer handoff timed out": "review_launch",
    "read-only review launch failed": "review_launch",
    "worker handoff timed out": "worker_launch",
    "worker launch timed out": "worker_launch",
    "worker failed": "worker_launch",
    "pwq failed": "queue_failure",
    "pwq interrupted": "queue_failure",
    "merge conflict in integration preflight": "merge_conflict",
}


def escalation_category(record):
    reason = record["reason"]
    if reason == "worker exited without a new commit":
        return "review_unchanged" if record.get("feedback") else "unchanged_candidate"
    if reason in {"attempt limit reached", "worker retry limit reached",
                  "worker capacity unavailable; retry limit reached",
                  "review requested repair; retry limit reached"}:
        return "attempt_limit"
    return next((category for prefix, category in BLOCKER_CATEGORIES.items()
                 if reason.startswith(prefix)), "other")


def escalation_fingerprint(record, *details):
    fields = ("reason", "attempt", "revision", "job_id", "candidate_check_id", "run_name", "rechecked_attempt",
              "rereviewed_attempt")
    fingerprint = [escalation_category(record), *(record.get(key) for key in fields), *details]
    return hashlib.sha256(json.dumps(fingerprint).encode()).hexdigest()


def superseded_jobs(state, manifest):
    if not manifest.get("superseded_by"):
        return {}
    jobs = manifest["jobs"]
    eligible = {job["name"] for job in jobs if not approval_reason(job) and not job.get("repair_for")}
    for job in jobs:
        if state["jobs"].get(job["name"], {}).get("phase") != "verified":
            eligible.difference_update(job.get("depends_on", []))
    return confirmed_successors(state, manifest.get("superseded_by"), eligible)


def current_blockers(state, manifest):
    """Select blockers that still need attention from retained flow state."""
    names = {job["name"] for job in manifest["jobs"]}
    names.difference_update(superseded_jobs(state, manifest))
    owner = state.get("stage_owner")
    withdrawn = confirmed_withdrawals(state)
    return {name: record for name, record in state["jobs"].items()
            if name not in withdrawn and record["phase"] == "blocked"
            and (name in names or record.get("uncertain_dispatch") or name == owner)}


def hook_result(hook, payload):
    try:
        return subprocess.run([hook], input=json.dumps(payload), text=True, timeout=5,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except (FileNotFoundError, PermissionError, BlockingIOError):
        return 75
    except (OSError, subprocess.TimeoutExpired):
        return 2


def hook_path(hook):
    return Path(shutil.which(hook) or hook).resolve()


def escalation_target():
    refill_hook = os.environ.get("DF_REFILL_HOOK")
    escalation_hook = os.environ.get("DF_ESCALATION_HOOK")
    refill_path = hook_path(refill_hook) if refill_hook else None
    if not escalation_hook and refill_path == HERE / "df-refill-codex":
        escalation_hook = str(refill_path)
    shared = bool(escalation_hook and refill_path and hook_path(escalation_hook) == refill_path)
    return escalation_hook, shared


def checkout_work_in_flight(record):
    return (record.get("phase") in POLL | {"verify"} or "in_flight" in record
            or record.get("uncertain_dispatch", False) is not False
            or str(record.get("reason", "")).startswith("interrupted during "))


def peer_checkout_work(peers):
    """Find peer work from durable intent, even before its journal exists."""
    for group, state in peers:
        jobs = state.get("jobs")
        require(isinstance(jobs, dict), f"invalid flow jobs for {group}")
        if state.get("stage_owner") or "stage_batch" in state:
            yield Path(absolute_path(state.get("integration"), f"integration checkout for peer {group}"))
        for name, record in jobs.items():
            require(isinstance(record, dict), f"invalid flow job {group}/{name}")
            if not checkout_work_in_flight(record):
                continue
            spec = record.get("spec")
            label = f"checkout for active peer work {group}/{name}"
            require(isinstance(spec, dict), f"{label} is unknown")
            yield Path(absolute_path(spec.get("cwd"), label))
            for field in ("queue_cwd", "integration"):
                if field in record:
                    yield Path(absolute_path(record[field], label))


def _absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _legacy_scope_checkout(run, name, checkout, active):
    """Recover repository identity only. Never release a journal writer or its workspace."""
    task = run["tasks"][name]
    if task.get("status") != "delivered" or task.get("writer_pending") is not False:
        return checkout
    attempt = task["current_attempt"]
    finish = run["events"][-1]
    receipt = task.get("receipt")
    delivery = task["spec"].get("delivery")
    if not isinstance(receipt, dict) or not isinstance(delivery, dict):
        return checkout
    if (finish.get("type") != "finish_delivery" or finish.get("task_id") != name
            or finish.get("attempt_id") != attempt or finish.get("receipt") != receipt
            or receipt.get("status") != "delivered" or receipt.get("verified") is not True
            or delivery.get("adapter") != "git" or delivery.get("source") != str(checkout)
            or delivery.get("destination") != receipt.get("destination")):
        return checkout
    # Only pre-lock launches without a separate execution directory qualify.
    if any(event.get("attempt_id") != attempt or launch_workspace(event) is not None
           for event in active if event["task_id"] == name):
        return checkout
    if (not attempt or Path(attempt).name != attempt or not _absent(checkout)
            or not _absent(run["handoffs"] / f".launch-{attempt}.lock")):
        return checkout
    destination = Path(receipt["destination"])
    pin = receipt.get("promoted_identity")
    if (not destination.is_absolute() or destination.resolve() != destination
            or not isinstance(pin, str) or not GIT_OBJECT_ID.fullmatch(pin)):
        return checkout
    try:
        _git(destination, "--no-replace-objects", "cat-file", "-e", f"{pin}^{{commit}}")
    except (OSError, ValueError):
        return checkout
    return destination


def scope_declaration(run, name, active):
    """Return the newest write scope recorded by the open attempt, or None without one."""
    task = run["tasks"][name]
    attempt = task["current_attempt"]
    if not task["writer_pending"] or any(
            event["task_id"] == name and event["attempt_id"] != attempt for event in active):
        return None
    recorded = [event["write_scope"] for event in run["events"] if "write_scope" in event
                and event.get("task_id") == name and event.get("attempt_id") == attempt]
    if not recorded:
        return None
    delivery = task["spec"]["delivery"]
    return ScopeDeclaration(folder=run["handoffs"].parent, checkout=Path(task["attempts"][-1]["workspace"]),
                            branch=delivery.get("branch"), target=delivery.get("target_branch"), paths=recorded[-1])


def open_checkouts(run, active, pending, workspace):
    """Pair each open writer of a run with the checkouts it uses. `workspace` finds the one its task claims."""
    names = set(pending) | {event["task_id"] for event in active}
    writers = {(name, workspace(name)) for name in names}
    writers.update((event["task_id"], cwd) for event in active if (cwd := launch_workspace(event)) is not None)
    return sorted(writers)


def worker_launches(active):
    return [event for event in active if launch_observation(event)["role"] == "worker"]


def claimed_workspace(run, name):
    return Path(run["tasks"][name]["spec"]["workspace"]).resolve()


def journal_writers(registry, docs, *, include_reviewers=False):
    for run in group_runs(registry, docs, None):
        active, pending = journal_occupancy(run)
        if not include_reviewers:
            active = worker_launches(active)
        yield from open_checkouts(run, active, pending, partial(claimed_workspace, run))


def scope_writers(registry, docs):
    """Yield each open writer that a Git write scope is compared with, and what its attempt declared."""
    for run in group_runs(registry, docs, None):
        try:
            writers = run_scope_writers(run)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise UnreadableRun(run["path"], df.described(error)) from error
        yield from writers


def run_scope_writers(run):
    active, pending = journal_occupancy(run)
    active = worker_launches(active)

    def workspace(name):
        checkout = claimed_workspace(run, name)
        return checkout if name in pending else _legacy_scope_checkout(run, name, checkout, active)

    return [JournalWriter(name, checkout, scope_declaration(run, name, active))
            for name, checkout in open_checkouts(run, active, pending, workspace)]


def registered_repositories(record):
    """Return the repositories a run was registered for, or nothing when one of them is no longer there."""
    scope = recorded_task_scope(record) if isinstance(record, dict) else None
    repositories = scope["git_common_dirs"] if scope else ()
    return set(map(str, repositories)) if all(path.is_dir() for path in repositories) else set()


class RepositoryRuns:
    """The run catalog without the runs registered for other repositories, whose files may be damaged or gone.

    It serves checks that only need declared scopes, because a declaration covers the registered checkout alone.
    A scoped flow job also waits for undeclared writers. They can work in any checkout, so it reads every run.
    """

    def __init__(self, registry, repository):
        self.path = registry.path
        self.repository = repository
        self.registered = [(record, registered_repositories(record)) for record in registry.records()]

    def records(self):
        return [record for record, repositories in self.registered
                if not repositories or self.repository in repositories]

    def repository_of(self, declaration):
        """Prefer the registration to the checkout, which may be gone. None when neither tells."""
        run = str(declaration.folder / "run")
        registered_here = any(self.repository in repositories and record["path"] == run
                              for record, repositories in self.registered)
        return self.repository if registered_here else scope_repository(declaration.checkout)

    def scope_writers(self):
        # The catalog directory holds no run folders, so this reads catalogued runs only. An unfinished
        # or abandoned folder has no claim yet, and every claim needs the catalog lock.
        return scope_writers(self, self.path.parent)


def registered_checkout_writers(registry, checkout):
    """Return the open writers in a checkout by the runs registered for it. No other journal is read."""
    records = [record for record in registry.records() if isinstance(record, dict)
               and (scope := recorded_task_scope(record)) and checkout in scope["paths"]]
    runs = SimpleNamespace(path=registry.path, records=lambda: records)
    return [writer for writer in scope_writers(runs, registry.path.parent) if writer.checkout == checkout]


def active_checkout_run(registry, docs, checkout):
    return next((name for name, path in journal_writers(registry, docs, include_reviewers=True)
                 if overlaps(path, checkout)), None)


def flow_state_files(root):
    return sorted(root.glob("*/state.json"))


def flow_states(paths):
    for path in paths:
        state = read_json(path)
        require(isinstance(state, dict) and state.get("group") == path.parent.name, f"invalid flow state: {path}")
        yield path.parent.name, state


class Flow:
    def __init__(self, path, state, registry, docs, *, dry_run=False, require_relay=False, manifest_path=None):
        self.manifest_path = manifest_path
        self.retirement_session = uuid.uuid4().hex
        self.require_relay = require_relay
        self.path = path
        self.state = state
        self.registry = registry
        self.docs = docs
        self.dry_run = dry_run
        self.occupied_workspaces = set()

    def save(self):
        if not self.dry_run:
            save_state(self.path, self.state)

    def other_checkout_owner(self, manifest, root):
        # Called under the directory lock. State writes are atomic replacements.
        for path in root.glob("*/state.json"):
            if path == self.path:
                continue
            other = read_json(path)
            require(isinstance(other, dict), f"invalid flow state: {path}")
            if other.get("integration") == manifest["integration"] and other.get("stage_owner"):
                return path.parent.name
        return ""

    def checkout_use(self, manifest, root):
        """Check durable stages, work and leases while holding the flow state lock."""
        checkout = Path(manifest["integration"])

        def touches(path):
            return path and overlaps(checkout, Path(path).resolve())

        if any(touches(path) for path in self.occupied_workspaces):
            return "active run on the integration checkout; wait for its handoff"
        jobs = {job["name"]: job for job in manifest["jobs"]}
        for group, state in [(manifest["group"], self.state), *self.peer_leases(root)]:
            if state.get("stage_owner") or "stage_batch" in state:
                require(state.get("integration"), f"integration checkout is unknown for the stage in {group}")
                if touches(state["integration"]):
                    return f"integration checkout held by stage {group}/{state.get('stage_owner', '?')}"
            leases = state.get("leases", {})
            records = state["jobs"]
            require(isinstance(leases, dict) and isinstance(records, dict), f"invalid flow state for {group}")
            for name in leases.keys() | records.keys():
                record = records.get(name, {})
                require(isinstance(record, dict), f"invalid flow job {group}/{name}")
                spec = record.get("spec", jobs.get(name, {}) if state is self.state else {})
                require(isinstance(spec, dict), f"invalid flow job checkout for {group}/{name}")
                if name in leases:
                    lease = leases[name]
                    require(isinstance(lease, dict), f"invalid flow lease for {group}/{name}")
                    paths = _path_list(lease, _resources(lease), base=lease.get("path_base"))
                    require(spec.get("cwd") or paths, f"checkout for lease {group}/{name} is unknown")
                    if touches(spec.get("cwd")) or any(touches(path) for path in paths):
                        return f"integration checkout leased by {group}/{name}; wait for lease release"
                if checkout_work_in_flight(record):
                    checkouts = (spec.get("cwd"), record.get("queue_cwd"), record.get("integration"))
                    require(any(checkouts), f"checkout for active work {group}/{name} is unknown")
                    if any(touches(path) for path in checkouts):
                        return f"work in flight on integration checkout for {group}/{name}; reconcile its handoff"
        return ""

    def main_sync_blocker(self, reason="", **pins):
        if reason:
            blocker = {"reason": " ".join(str(reason).split())[:220], **pins}
            if self.state.get("main_sync") != blocker:
                self.state["main_sync"] = blocker
                self.save()
            return blocker["reason"]
        if self.state.pop("main_sync", None) is not None:
            self.save()
        return ""

    def check_integration_branch(self, manifest, branch):
        require(integration_branch(manifest) == branch, f"switch the integration checkout back to {branch}")

    def checkout_writers(self, checkouts):
        if not checkouts:
            return
        yield from (path for _, path in self.journal_writers(include_reviewers=True)
                    if any(overlaps(path, checkout) for checkout in checkouts))

    def journal_writers(self, *, include_reviewers=False):
        yield from journal_writers(self.registry, self.docs, include_reviewers=include_reviewers)

    def scope_writers(self):
        return sorted(scope_writers(self.registry, self.docs), key=lambda writer: (writer.task, writer.checkout))

    def checkout_has_writer(self, integration):
        return next(self.checkout_writers((integration,)), None) is not None

    def sync_local_main(self, manifest, branch, *, claim=None):
        root = self.registry.root / "flows"
        integration = Path(manifest["integration"])
        pins = {}
        claiming = False
        try:
            self.check_integration_branch(manifest, branch)
            with df_stage.staging_lock(integration, blocking=False) as lock_fd:
                with flow_state_lock(root):
                    reason = self.checkout_use(manifest, root)
                if reason:
                    return self.main_sync_blocker(reason)
                head, main = df_stage.local_main_pins(integration, branch)
                if main:
                    df_stage.require_sync_checkout(integration, branch, lock_fd)
                pins = {"head": head, "main": main}
                previous = self.state.get("main_sync", {})
                resolution = manifest.get("sync_resolution")
                if (all(previous.get(key) == value for key, value in pins.items())
                        and previous.get("resolution") == resolution
                        and previous.get("retry_at", 0) > time.time()):
                    return previous["reason"]
                resolving = False
                try:
                    revision = df_stage.prepare_local_main(integration, head, main)
                except df_stage.MergeConflict:
                    if not resolution:
                        raise
                    pins.update(conflict=True, resolution=resolution)
                    revision = df_stage.reviewed_sync(integration, head, main, resolution)
                    # Only install a reviewed resolution with an eligible stage.
                    # Never treat the resolution as a verification receipt.
                    if not claim:
                        self.main_sync_blocker("resolution ready for an approved stage", **pins)
                        return ""
                    resolving = True
                if revision != head or claim:
                    # Preflight does not hold the shared state lock. Before
                    # applying or reserving the stage, check ownership and
                    # both refs again under the locks used to claim work.
                    with flow_state_lock(root) as state_fd:
                        reason = self.checkout_use(manifest, root)
                        if reason:
                            return self.main_sync_blocker(reason)
                        # Refresh journals after preflight, including standalone
                        # writers registered outside this controller's group.
                        if self.checkout_has_writer(integration):
                            return self.main_sync_blocker("active run on the integration checkout; wait for its handoff")
                        self.check_integration_branch(manifest, branch)
                        if main:
                            df_stage.require_sync_checkout(integration, branch, lock_fd)
                        if df_stage.local_main_pins(integration, branch) != (head, main):
                            return self.main_sync_blocker("integration or local main moved during preflight; retrying")
                        if revision != head:
                            if resolving:
                                require(self.manifest_path, "sync authorization requires a trusted manifest")
                                latest = self.effective_manifest(read_manifest(self.manifest_path))
                                require(latest == manifest, "sync authorization or manifest changed during preflight")
                            df_stage.apply_local_main(integration, branch, head, main, revision, lock_fd, state_fd)
                            df_stage.require_sync_checkout(integration, branch, lock_fd)
                            if df_stage.local_main_pins(integration, branch) != (revision, main):
                                return self.main_sync_blocker("integration or local main moved during sync; retrying")
                        if claim:
                            claiming = True
                            claim(revision)
        except (KeyError, TypeError, *ACTION_ERRORS) as error:
            if claiming:
                raise
            if pins:
                pins["retry_at"] = int(time.time()) + SYNC_RETRY_SECONDS
                if isinstance(error, df_stage.MergeConflict):
                    pins["conflict"] = True
            return self.main_sync_blocker(str(error), **pins)
        return self.main_sync_blocker()

    def claim_stage(self, manifest, job, *, candidates=None):
        root = self.registry.root / "flows"
        if candidates is not None and self.state.get("stage_owner"):
            return ""

        def claim(head):
            name = job["name"]
            if candidates is None:
                record = self.state["jobs"][name]
                record.setdefault("spec", identity(job))
                record["in_flight"] = "stage"
                if head is not None:
                    self.state["stage_base"] = head
            else:
                self.state["stage_batch"] = dict(members=candidates, base=head, head=head, merged=0, checks=[])
                for member in manifest["jobs"]:
                    if member["name"] in candidates:
                        self.state["jobs"][member["name"]].setdefault("spec", identity(member))
            self.state.update(stage_owner=name, stage_phases=manifest["phases"])
            self.save()

        branch = self.state["target"]
        if SYNC_BRANCH.fullmatch(branch):
            return self.sync_local_main(manifest, branch, claim=claim)
        with flow_state_lock(root):
            other = self.other_checkout_owner(manifest, root)
            if other:
                return f"integration checkout held by flow {other}"
            head = _git(Path(manifest["integration"]), "rev-parse", "HEAD") if candidates is not None else None
            claim(head)
        return ""

    def update(self, record, **changes):
        if any(record.get(key) != value for key, value in changes.items()):
            record.update(changes, updated=int(time.time()))
            self.save()

    def peer_leases(self, root):
        yield from flow_states(path for path in flow_state_files(root) if path != self.path)

    def worker_retry_wait(self, manifest, job, record, peers):
        checkout = Path(job["cwd"])
        if existing := active_checkout_run(self.registry, self.docs, checkout):
            return f"worker retry checkout held by run {existing}"
        other_jobs = {name: item for name, item in self.state["jobs"].items() if name != job["name"]}
        own_work = self.state["group"], self.state | {"jobs": other_jobs}
        if any(overlaps(path, checkout) for path in peer_checkout_work([own_work, *peers])):
            return "worker retry checkout held by active flow work"
        import_module("df_actions").check_worker_retry(manifest, job, record)
        return ""

    def worker_admission(self, manifest, job, *, claim, retry_worker=False, lease_conflicts=None):
        root = self.registry.root / "flows"
        name = job["name"]
        record = self.state["jobs"][name]
        resources = import_module("df_resources")
        occupied = self.occupied_workspaces
        repair_checkouts = set()
        journal_writers = ()
        repository = None
        with ExitStack() as stack:
            try:
                capacities = resources.measure(manifest, job)
                scoped = write_scope(job)
                if "repair_for" in job:
                    repair_checkouts = {cwd for owner in self.state.get("leases", {})
                                        if (cwd := reviewed_stage_workspace(self.state["jobs"].get(owner, {}))) is not None}
                checkouts = repair_checkouts | ({Path(job["cwd"])} if retry_worker else set())
                if checkouts:
                    try:
                        if claim:
                            # Take checkout locks before the catalog and flow locks.
                            # Keep writer publication and registration out of the scan-to-save window.
                            for checkout in sorted(checkouts):
                                stack.enter_context(df_stage.staging_lock(checkout, blocking=False))
                            stack.enter_context(self.registry.locked())
                        if repair_checkouts:
                            occupied = occupied.union(self.checkout_writers(repair_checkouts))
                    except (KeyError, TypeError, *ACTION_ERRORS) as error:
                        operation = "worker retry" if retry_worker else "repair"
                        return f"waiting for {operation} checkout ownership ({error})"
                if scoped != []:
                    repository = scope_repository(job["cwd"])
                    if scoped and not repository:
                        return "waiting for Git repository identity of declared write scope"
                if repository:
                    try:
                        if claim and not checkouts:
                            stack.enter_context(self.registry.locked())
                        journal_writers = (self.scope_writers() if scoped else
                                           list(RepositoryRuns(self.registry, repository).scope_writers()))
                    except (KeyError, TypeError, *ACTION_ERRORS) as error:
                        return f"waiting for journal write scope ownership ({error})"
                if claim:
                    stack.enter_context(flow_state_lock(root))
                peers = self.peer_leases(root)
                if repair_checkouts or retry_worker:
                    peers = list(peers)
                if repair_checkouts:
                    try:
                        occupied = occupied.union(peer_checkout_work(peers))
                    except (KeyError, TypeError, *ACTION_ERRORS) as error:
                        return f"waiting for repair checkout ownership ({error})"
                if retry_worker:
                    try:
                        if reason := self.worker_retry_wait(manifest, job, record, peers):
                            return reason
                    except (KeyError, TypeError, *ACTION_ERRORS) as error:
                        return f"worker retry waiting ({error})"
                reason = resources.reason(manifest, job, self.state, capacities=capacities,
                                          peers=peers, occupied_workspaces=occupied,
                                          journal_writers=journal_writers, repository=repository,
                                          lease_conflicts=lease_conflicts)
                require(isinstance(reason, str), "df_resources.reason must return a string")
            except (OSError, ValueError, RuntimeError) as error:
                if retry_worker:
                    return f"worker retry waiting ({error})"
                if isinstance(error, (OSError, BudgetError)):
                    return f"waiting for shared resource state ({error})"
                self.state.get("leases", {}).pop(name, None)
                self.update(record, phase="blocked", reason=str(error))
                return ""
            if (not reason or isinstance(reason, LineCapacityWait)) and "repair_for" in job:
                try:
                    head = df_stage.integration_head(manifest, self.state["target"])
                except ACTION_ERRORS as error:
                    return f"waiting for pinned failed integration checkout ({error})"
                if head != self.state["stage_batch"]["head"]:
                    return "waiting for integration checkout at the pinned failed batch head"
            if claim and not reason:
                if retry_worker:
                    record.update(phase="repair", reason="retry-worker", spec=identity(job))
                else:
                    record.setdefault("spec", identity(job))
                record["in_flight"] = record["phase"]
                self.state.setdefault("leases", {})[name] = worker_lease(job, repository if scoped else None)
                self.save()
        return reason

    def recover(self, manifest=None):
        messages = []
        jobs = {job["name"]: job for job in manifest["jobs"]} if manifest else {}
        batch = self.state.get("stage_batch")
        verification_owner = None
        if batch:
            for name in batch["members"]:
                record = self.state["jobs"][name]
                phase = record.get("in_flight")
                if phase:
                    if phase == "verify" and self.pending_verification(manifest, jobs, batch, name):
                        verification_owner = name
                        continue
                    result = self.recover_batch_stage(manifest, jobs, batch, name) if phase == "stage" else ""
                    messages.append(result or self.finish_batch(
                        f"interrupted during {phase} of {name}; reconcile existing effects", preserve_leases=True))
                    break
        for name, record in self.state["jobs"].items():
            if name == verification_owner:
                continue
            phase = record.pop("in_flight", None)
            if not phase:
                continue
            job = jobs.get(name)
            if (not self.dry_run and not batch and phase == "stage" and job
                    and name == self.state.get("stage_owner") and self.state.get("stage_base")
                    and record.get("reason") == "review PASS" and record.get("spec") == identity(job)
                    and not approval_reason(job) and not dependency_reason(job, self.state)):
                try:
                    _require_quiet(Path(manifest["integration"]))
                    landed = df_stage.landed_stage(manifest, self.state["target"],
                                                   self.state["stage_base"], record["revision"])
                except ACTION_ERRORS:
                    landed = None
                if landed:
                    self.update(record, candidate_check_id=record.get("job_id"), **landed)
                    messages.append(f"Recovered landed integration merge for {name}")
                    continue
            if phase in DISPATCH:
                record["uncertain_dispatch"] = True
            if phase not in WORKER_DISPATCH:
                self.state.get("leases", {}).pop(name, None)
            self.update(record, phase="blocked", reason=f"interrupted during {phase}; reconcile existing effects")
        return messages

    def pending_verification(self, manifest, jobs, batch, name):
        record = self.state["jobs"][name]
        index, checks = record.get("phase_index"), batch["checks"]
        phases = self.state.get("stage_phases", ())
        if (not manifest or name != self.state.get("stage_owner") or record["phase"] != "verify"
                or batch["merged"] != len(batch["members"]) or record["revision"] != batch["head"]
                or phases != manifest["phases"] or type(index) is not int
                or not 0 <= index < len(phases) or len(checks) != index + 1):
            return False
        intent = checks[index]
        key = intent.get("submission_key")
        return (intent.get("phase") == phases[index]
                and isinstance(key, str) and re.fullmatch(r"[a-f0-9]{32}", key)
                and printable(intent.get("queue_home"))
                and all(member in jobs and self.state["jobs"][member].get("spec") == identity(jobs[member])
                        and not approval_reason(jobs[member]) and not dependency_reason(jobs[member], self.state)
                        for member in batch["members"]))

    def recover_batch_stage(self, manifest, jobs, batch, name):
        members, merged = batch["members"], batch["merged"]
        records = self.state["jobs"]
        if (self.dry_run or not manifest or batch["checks"] or merged >= len(members) or members[merged] != name
                or self.state.get("integration") != manifest["integration"]
                or self.state.get("stage_phases") != manifest["phases"]):
            return ""
        branch = self.state["target"]
        repairing = "stage_repair" in records[members[0]]
        if repairing:
            from df_recovery import validate_repair_resume
            try:
                validate_repair_resume(manifest, self.state, batch, name)
            except ACTION_ERRORS + (KeyError, TypeError, IndexError, AttributeError):
                return ""
        previous, prefix = batch.get("base"), []
        for index, member in enumerate(members):
            job, record = jobs.get(member), records[member]
            if (not job or record.get("spec") != identity(job) or job["target"] != branch
                    or approval_reason(job) or dependency_reason(job, self.state)
                    or record.get("in_flight") != ("stage" if member == name else None)
                    or record.get("uncertain_dispatch")):
                return ""
            if index < merged:
                repaired_owner = repairing and index == 0
                if (record["phase"] != "verify" or not record.get("reviewed_revision")
                        or not repaired_owner and (record["reviewed_revision"] != record.get("revision")
                                                   or not printable(record.get("candidate_check_id")))):
                    return ""
                prefix.append((previous, record["reviewed_revision"], record.get("merge_revision")))
                previous = record.get("merge_revision")
            elif record["phase"] != "stage" or record["reason"] != "review PASS" or not printable(record.get("job_id")):
                return ""
        if previous != batch["head"]:
            return ""
        try:
            tip = df_stage.recover_stage_tip(manifest, branch, previous, records[name]["revision"],
                                            prefix=prefix, allow_unchanged=True)
        except ACTION_ERRORS:
            return ""
        if not tip:
            return ""
        if tip != previous:
            self.record_batch_merge(batch, records[name], tip)
            return f"Recovered landed batch merge for {name}"
        records[name].pop("in_flight")
        self.save()
        return f"Resuming batch stage for {name} at the unchanged integration tip"

    def advance(self, manifest, job):
        name = job["name"]
        record = self.state["jobs"][name]
        phase = record["phase"]
        module = "df_actions" if phase in ACTION_PHASES else "df_stage"
        try:
            advance = import_module(module).advance
        except ImportError as error:
            if phase in WORKER_DISPATCH:
                self.state.get("leases", {}).pop(name, None)
                record.pop("in_flight", None)
                self.update(record, phase="blocked", reason=f"cannot load {module}: {error}")
                return True
            raise RuntimeError(f"cannot load {module}: {error}") from error

        # A poll only reads evidence. Persist an intent before every handoff,
        # queue submission or merge so an interrupted call cannot be replayed.
        leases = self.state.setdefault("leases", {})
        if phase in WORKER_DISPATCH:
            require(record.get("in_flight") == phase and name in leases, "worker launch has no durable lease")
        elif phase not in POLL and phase != "stage":
            with flow_state_lock(self.registry.root / "flows"):
                record.setdefault("spec", identity(job))
                record["in_flight"] = phase
                self.save()
        action_returned = False
        try:
            if phase == "stage":
                require(integration_branch(manifest) == self.state["target"], "integration branch changed before staging")
            if phase in WORKER_DISPATCH or phase == "working":
                manifest = manifest | {"_handoff_state_dir": self.path.parent.resolve()}
            changes = advance(manifest, job, self.state)
            action_returned = True
            require(isinstance(changes, dict), f"{module}.advance must return a dict")
            updated = record | changes
            if phase in WORKER_DISPATCH:
                require(updated["phase"] in {"working", "blocked"}, "worker launch returned no outcome")
            # The retry budget is for worker launches, independent of how
            # many queue phases a candidate needs.
            launching = phase in WORKER_DISPATCH and updated["phase"] == "working"
            updated["attempt"] = next_worker_attempt(record) if launching else record["attempt"]
            if launching:
                updated.pop("retry_reserved", None)
            if phase == "working" and updated["phase"] == "ready" and changes.get("attempt") == record["attempt"] + 1:
                updated.update(attempt=changes["attempt"], retry_reserved=True)
            if phase == "working" and updated["phase"] == "review":
                updated["phase"] = "check"
            if phase in {"verify", "verifying"} and updated["phase"] == "repair":
                updated["phase"] = "blocked"
            if (df_plan.eligible(job, record, self.state) and record["attempt"] == manifest["max_attempts"]
                    and not dependency_reason(job, self.state)):
                if (phase == "reviewing" and updated["phase"] == "blocked"
                        and updated["reason"] == "review requested repair; retry limit reached"):
                    df_plan.reserve(updated, "review", feedback=updated["feedback"])
                if (phase == "checking" and updated["phase"] == "repair"
                        and updated["reason"].startswith("pwq failed:")):
                    df_plan.reserve(updated, "check", failure=updated["reason"])
            updated.pop("in_flight", None)
            validate_record(updated)
            require(updated["phase"] in TRANSITIONS[phase] | {phase, "blocked"},
                    f"invalid transition from {phase} to {updated['phase']}")
            if phase == "working" and updated["reason"].startswith(("worker handoff timed out",
                                                                   "worker launch timed out")):
                updated["uncertain_dispatch"] = True
                if updated["phase"] == "blocked" and updated["reason"] == df.HANDOFF_TIMEOUT_REASON:
                    updated["handoff_transition_id"] = os.urandom(16).hex()
        except ACTION_ERRORS as error:
            updated = record | {"phase": "blocked", "reason": str(error)}
            updated.pop("in_flight", None)
            if (phase == "stage" and isinstance(error, df_stage.MergeConflict)
                    and df_plan.eligible(job, record, self.state)
                    and error.head and error.paths and set(error.paths) <= set(job["write_scope"])
                    and self.state.get("stage_owner") == name and not self.state.get("stage_batch")
                    and not dependency_reason(job, self.state)):
                df_plan.reserve(updated, "merge conflict", integration=error.head, conflicts=error.paths)
                self.release_stage()
            # df_actions reports a dirty draft only after reading the worker's exit.
            poll_uncertain = phase == "working" and not str(error).startswith("worktree is not clean:")
            launch_uncertain = phase in WORKER_DISPATCH and (
                action_returned or str(error).startswith(("incomplete run reservation", "ambiguous run folders")))
            if poll_uncertain or launch_uncertain:
                updated["uncertain_dispatch"] = True

        if updated["phase"] != "working":
            updated.pop("handoff_result_id", None)
            if (updated["phase"] != "ready"
                    or updated.get("checkout_retry_at") == record.get("checkout_retry_at")):
                updated.pop("checkout_retry_at", None)
        if updated == record:
            return False
        updated["updated"] = int(time.time())
        if not updated.get("uncertain_dispatch") and (
                updated["phase"] in TERMINAL or updated["phase"] == "ready" and (
                    not updated["attempt"] or "checkout_retry_at" in updated)):
            leases.pop(name, None)
        if self.state.get("stage_owner") == name and updated["phase"] == "verified":
            self.release_stage()
        self.state["jobs"][name] = updated
        self.save()
        return updated["phase"] != phase

    def release_stage(self):
        for key in ("stage_owner", "stage_phases", "stage_batch", "stage_base"):
            self.state.pop(key, None)

    def finish_batch(self, reason=None, *, preserve_leases=False):
        batch = self.state["stage_batch"]
        passed = reason is None
        for name in batch["members"]:
            record = self.state["jobs"][name]
            record.pop("in_flight", None)
            if not preserve_leases:
                self.state.get("leases", {}).pop(name, None)
            record.update(phase="verified" if passed else "blocked", reason=reason or "", updated=int(time.time()))
            if passed:
                record.update(revision=batch["head"], integration_checks=batch["checks"], job_id="",
                              phase_index=len(batch["checks"]))
        if passed:
            self.release_stage()
        self.save()
        names = ", ".join(batch["members"])
        return f"Verified integration batch: {names}" if passed else f"Block integration batch {names} ({reason})"

    def record_batch_merge(self, batch, record, commit):
        record.pop("in_flight")
        record.update(phase="verify", reason="", updated=int(time.time()), phase_index=0,
                      reviewed_revision=record["revision"], merge_revision=commit,
                      candidate_check_id=record.get("job_id"), job_id="")
        batch.update(head=commit, merged=batch["merged"] + 1)
        self.save()

    def advance_batch(self, manifest, candidates, stopping):
        """Merge the selected candidates or advance verification for the merged group."""
        stage = import_module("df_stage")
        branch = self.state["target"]
        jobs = {job["name"]: job for job in manifest["jobs"]}
        records = self.state["jobs"]
        owner = self.state.get("stage_owner") or candidates[0]
        reason = self.claim_stage(manifest, jobs[owner], candidates=candidates)
        if reason:
            return f"Wait for integration batch ({reason})"
        batch = self.state["stage_batch"]
        if records[owner]["phase"] == "blocked":
            return f"Integration slot held by blocked batch owner {owner}"
        names = ", ".join(batch["members"])
        for name in batch["members"]:
            reason = approval_reason(jobs[name]) or dependency_reason(jobs[name], self.state)
            if reason:
                return self.finish_batch(f"{name}: {reason}",
                                         preserve_leases=records[owner].get("in_flight") == "verify")

        repair = records[owner].get("stage_repair")
        pending = batch["members"][batch["merged"]:]
        for name in pending:
            if stopping():
                return ""
            job, record = jobs[name], records[name]
            if repair:
                try:
                    import_module("df_recovery").validate_repair_resume(manifest, self.state, batch, name)
                except ACTION_ERRORS + (KeyError, TypeError, IndexError, AttributeError) as error:
                    return self.finish_batch(f"{name}: repair evidence changed ({error})", preserve_leases=True)
            record["in_flight"] = "stage"
            self.save()
            try:
                require(job["target"] == branch, f"{name}: job target differs from the integration branch")
                if repair:
                    require(name == repair["repair"] and record["revision"] == repair["repair_revision"],
                            "integration repair differs from the selected reviewed candidate")
                    _require_quiet(Path(manifest["integration"]), Path(job["cwd"]))
                _, commit = stage.stage_candidate(manifest, record, job, branch=branch, head=batch["head"])
            except stage.MergeConflict as error:
                if repair:
                    return self.finish_batch(f"{name}: {error}")
                record.pop("in_flight")
                self.state.get("leases", {}).pop(name, None)
                record.update(phase="blocked", reason=str(error), updated=int(time.time()))
                del batch["members"][batch["merged"]:]
                if not batch["members"]:
                    self.release_stage()
                self.save()
                return f"Block {name} ({error})"
            except ACTION_ERRORS as error:
                return self.finish_batch(f"{name}: {error}")
            self.record_batch_merge(batch, record, commit)
        if pending:
            return f"Staged integration batch: {names}"

        job, lead = jobs[owner], records[owner]
        polling = lead["phase"] == "verifying"
        message = self.advance_batch_check(manifest, job, lead, batch, stopping)
        if polling and lead["phase"] == "verify" and not stopping():
            return self.advance_batch_check(manifest, job, lead, batch, stopping) or message
        return message

    def advance_batch_check(self, manifest, job, lead, batch, stopping):
        stage = import_module("df_stage")
        branch, owner = self.state["target"], job["name"]
        head, checks = batch["head"], batch["checks"]
        phases = self.state["stage_phases"]
        index = lead.get("phase_index")
        submitting = lead["phase"] == "verify"
        recovering = submitting and lead.get("in_flight") == "verify"
        try:
            require(stage.integration_head(manifest, branch) == head,
                    "integration checkout moved during batch verification")
            require(type(index) is int and 0 <= index < len(phases)
                    and len(checks) == index + (recovering or not submitting), "invalid batch verification progress")
        except ACTION_ERRORS as error:
            return self.finish_batch(f"{owner}: {error}", preserve_leases=recovering)
        if submitting:
            if stopping():
                return ""
            if not recovering:
                intent = {"phase": phases[index]}
                try:
                    df_stage.canonical_pwq(manifest)
                except ValueError:
                    pass
                else:
                    try:
                        intent.update(submission_key=new_submission_key(), queue_home=str(df_stage.queue_home()))
                    except ACTION_ERRORS as error:
                        return self.finish_batch(f"{owner}: {error}")
                checks.append(intent)
                # Save the exact phase and queue key before invoking pwq.
                lead.update(in_flight="verify", revision=head)
                self.save()
        try:
            changes = stage.advance(manifest, job, self.state, evidence=checks[index])
            if not changes:
                return ""
            require(stage.integration_head(manifest, branch) == head,
                    "integration checkout moved during batch verification")
            phase = changes.get("phase")
            if phase == "blocked":
                raise RuntimeError(changes.get("reason") or "batch verification failed")
            if phase == "verified":
                require(len(checks) == len(phases) and all(
                    item.get("phase") == phase and isinstance(item.get("submission"), dict)
                    and printable(item["submission"].get("id")) and item["submission"].get("revision") == head
                    and item.get("result") == {"id": item["submission"]["id"], "revision": head, "state": "passed"}
                    for item, phase in zip(checks, phases)),
                    "batch verification is missing pinned passing receipts")
        except ACTION_ERRORS as error:
            intent = checks[index]
            if submitting and intent.get("submission_key") and not intent.get("submission"):
                if not recovering:
                    lead["reason"] = f"reconciling verification submission: {error}"
                    self.save()
                    return f"Reconcile integration batch verification ({owner}: {error})"
                return self.finish_batch(f"{owner}: could not recover verification submission "
                                         f"{intent['submission_key']}: {error}", preserve_leases=True)
            return self.finish_batch(f"{owner}: {error}",
                                     preserve_leases=bool(intent.get("submission_key") and not intent.get("result")))
        if phase == "verified":
            return self.finish_batch()
        lead.pop("in_flight", None)
        lead.update(changes)
        self.save()
        return f"Integration batch {phase}: {', '.join(batch['members'])}" if phase else ""

    def update_waits(self, manifest, waits, sync_wait, batch_wait):
        records = self.state["jobs"]
        names = {job["name"] for job in manifest["jobs"]}
        names.difference_update(confirmed_withdrawals(self.state))
        owner = self.state.get("stage_owner")
        batch_members = self.state.get("stage_batch", {}).get("members", ())
        waiting = {}
        previous = self.state.get("scheduler", {}).get("waiting_jobs", {})
        now = int(time.time())
        for job in manifest["jobs"]:
            name = job["name"]
            if name not in names:
                continue
            record = records[name]
            phase = record["phase"]
            reason = waits.get((name, phase), "")
            if phase in {"stage", "verify"} and not reason:
                reason = approval_reason(job) or (dependency_reason(job, self.state) if phase == "stage" else "")
                if not reason and owner not in (None, name):
                    reason = (f"waiting for batch verification by {owner}" if name in batch_members
                              else f"integration slot held by {owner}")
                reason = reason or sync_wait or (batch_wait if phase == "stage" else "")
                reason = reason or ("awaiting integration staging" if phase == "stage"
                                    else "awaiting verification submission")
            if phase in DISPATCH and not reason:
                reason = approval_reason(job) or (dependency_reason(job, self.state)
                                                  if phase in {"ready", "review"} else "")
                reason = reason or "awaiting scheduler admission"
            if phase == "check":
                reason = "awaiting candidate check submission"
            if phase in {"checking", "verifying"}:
                reason = record.get("queue_wait_reason", "")
            if reason:
                reason = wait_description(job, reason)
                old = previous.get(name, {})
                since = old.get("since", now) if old.get("phase") == phase and old.get("reason") == reason else now
                wait = waiting[name] = {"phase": phase, "reason": reason, "since": since}
                hold = job.get("blocked")
                if phase == "ready" and hold:
                    wait["dependencies_met"] = not dependency_reason(job, self.state)
                    if isinstance(hold, dict):
                        wait["hold"] = hold
                        wait["since"] = int(datetime.fromisoformat(hold["since"]).timestamp())
                    else:
                        wait["hold_note"] = (
                            "No hold owner, reason or release condition recorded. Request a hold review.")
        names.difference_update(superseded_jobs(self.state, manifest))
        lane_wait = ""
        if not names:
            lane_wait = "no jobs in the current manifest"
        elif all(records[name]["phase"] == "verified" for name in names):
            lane_wait = "no eligible work remains in the current manifest"
        elif owner and records.get(owner, {}).get("phase") == "blocked":
            staged = sum(records[name]["phase"] == "stage" for name in names)
            lane_wait = f"Integration held by blocked job {owner} · {staged} awaiting staging"
        elif not owner and all(records[name]["phase"] in TERMINAL for name in names):
            lane_wait = "only blocked jobs remain in the current manifest"
        elif not owner and all(
            records[job["name"]]["phase"] == "ready" and
            (approval_reason(job) or dependency_reason(job, self.state))
            for job in manifest["jobs"] if records[job["name"]]["phase"] not in TERMINAL
        ):
            lane_wait = "no ready job can start under current manifest rules"
        status = {"waiting_jobs": waiting, "lane_wait": lane_wait}
        if self.state.get("upstream"):
            status["upstream"] = {name: edges for name, edges in self.state["upstream"].items()
                                  if records[name]["phase"] == "ready"}
        if self.state.get("scheduler") != status:
            self.state["scheduler"] = status
            self.save()

    def state_change(self, manifest):
        hook = os.environ.get("DF_STATUS_HOOK")
        if not hook:
            return
        scheduler = self.state["scheduler"]
        jobs = {job["name"]: self.state["jobs"][job["name"]]["phase"] for job in manifest["jobs"]}
        current = dict(jobs=jobs, **scheduler)
        previous = self.state.get("status_notification", {})
        if current == previous:
            return
        if not Path(hook).is_absolute():
            return "Status notification hook requires an absolute path"
        # Report each observed transition once, even if delivery is ambiguous.
        self.state["status_notification"] = current
        self.save()
        changed = {name: phase for name, phase in jobs.items() if previous.get("jobs", {}).get(name) != phase}
        payload = dict(event="flow-status", group=manifest["group"], changed_jobs=changed,
                       removed_jobs=sorted(previous.get("jobs", {}).keys() - jobs.keys()), **scheduler)
        code = hook_result(hook, payload)
        if code:
            return f"Status notification delivery returned {code}"

    def heartbeat_snapshot(self, manifest, issue=""):
        manifest = self.effective_manifest(manifest)
        if self.require_relay:
            try:
                address = df_heartbeat.channel_address(self.state["group"], manifest)
                if not channel_relay.status(*address)["bound"]:
                    issue = " | ".join(filter(None, (issue, "supervisor relay disconnected")))
            except (OSError, ValueError):
                issue = " | ".join(filter(None, (issue, "supervisor relay status unavailable")))
        stalls = self.state.get("escalation", {}).get("capacity_stalls", {})
        beat = df_heartbeat.snapshot(self.state, manifest, current_blockers(self.state, manifest), issue,
                                     capacity_stalls=sorted(stalls))
        if not issue and (links := superseded_jobs(self.state, manifest)):
            beat["superseded_by"] = links
        beat["retirement_session"] = self.retirement_session
        beat["blocked_stage_id"] = None if issue or stalls else self.blocked_stage_id(manifest)
        if beat["blocked_stage_id"]:
            beat["stage_impact"] = impact.assess(manifest, self.state, self.path.parent.parent,
                                                 self.state["stage_owner"])
        return beat

    def blocked_stage_id(self, manifest):
        """Only a quiet integration with an already reported queue failure can wake its owner."""
        owner = self.state.get("stage_owner")
        jobs = self.state["jobs"]
        record = jobs.get(owner, {})
        if record.get("phase") != "blocked" or record.get("uncertain_dispatch") or self.state.get("main_sync"):
            return None
        if not any(j["name"] == owner and j.get("approved") and not j.get("blocked") for j in manifest["jobs"]):
            return None
        if not record["reason"].removeprefix(f"{owner}: ").startswith(("pwq failed", "pwq interrupted")):
            return None
        journal = self.state.get("escalation", {})
        if (journal.get("request", {}).get("status") != "delivered"
                or journal.get("covered", {}).get(owner) != escalation_fingerprint(record)):
            return None
        # Staged followers retain their leases while waiting for this integration.
        if any("in_flight" in j or j["phase"] not in {"verified", "blocked", "stage", "ready"}
               for j in jobs.values()):
            return None
        if any(jobs.get(name, {}).get("phase") != "stage" for name in self.state.get("leases", {})):
            return None
        return record.get("job_id")

    def capacity_stalls(self, manifest, previous):
        """Keep confirmed incidents across unreadable samples. Only alert on fresh evidence."""
        try:
            from df_actions import worker_capacity_stall
        except ImportError:
            worker_capacity_stall = None

        unresolved, confirmed = {}, {}
        for job in manifest["jobs"]:
            name = job["name"]
            record = self.state["jobs"].get(name, {})
            run = record.get("run_name")
            if record.get("phase") != "working" or not isinstance(run, str) or not NAME.fullmatch(run):
                continue
            assignment = {"attempt": record["attempt"], "run_name": run}
            evidence = worker_capacity_stall(self.docs, run) if worker_capacity_stall else None
            if evidence:
                confirmed[name] = unresolved[name] = assignment | evidence
            elif evidence is None and name in previous and all(
                    previous[name].get(key) == value for key, value in assignment.items()):
                unresolved[name] = previous[name]
        return unresolved, confirmed

    def escalate(self, manifest):
        """Report changed blockers with durable delivery intent."""
        previous = self.state.get("escalation", {})
        stalls, confirmed = self.capacity_stalls(manifest, previous.get("capacity_stalls", {}))
        jobs = current_blockers(self.state, manifest) | {name: evidence | {"reason": CAPACITY_STALL_REASON}
                                                        for name, evidence in confirmed.items()}
        main_sync = self.state.get("main_sync", {})
        sync_conflict = (dict(branch=self.state["target"], head=main_sync["head"], main=main_sync["main"])
                         if main_sync.get("conflict") is True else None)
        sync_changed = bool(sync_conflict and sync_conflict != previous.get("sync_conflict"))
        if not jobs and not sync_conflict and not previous:
            return "", False

        # Compare all blockers, including those omitted from the bounded notice.
        fingerprints = {}
        for name, record in jobs.items():
            details = (record["launch_id"], record["last_progress_at"]) if name in confirmed else ()
            fingerprints[name] = escalation_fingerprint(record, *details)
        covered = {name: digest for name, digest in previous.get("covered", {}).items()
                   if name in jobs or name in stalls}
        changed = sorted(name for name, digest in fingerprints.items() if covered.get(name) != digest)
        journal = previous | {"covered": covered}
        if stalls:
            journal["capacity_stalls"] = stalls
        else:
            journal.pop("capacity_stalls", None)
        request = journal.get("request", {})
        waiting = request.get("status") in {"pending", "retry"}
        if not changed and not sync_changed:
            if waiting:
                journal.pop("request")
            if journal != previous:
                self.state["escalation"] = journal
                self.save()
            request = journal.get("request", {})
            message = (f"Last supervisor escalation {request['id']} ({request['status']})"
                       if (jobs or sync_conflict) and request else "")
            return message, False

        now = int(time.time())
        if not waiting:
            if request.get("status") == "uncertain":
                journal["last_uncertain"] = request
            request = {"id": os.urandom(16).hex(), "created": now, "status": "pending"}
        request = request | {"count": len(changed) + sync_changed}
        journal["request"] = request

        escalation_hook, shared = escalation_target()
        if escalation_hook and now >= request.get("retry_at", 0):
            blockers = []
            limit = ESCALATION_LIMIT - sync_changed
            for name in changed:
                if len(blockers) == limit:
                    break
                if len(name) > 128 or not NAME.fullmatch(name):
                    continue
                record = jobs[name]
                item = {"task": name, "category": escalation_category(record)}
                job_id = record.get("job_id") or record.get("candidate_check_id")
                if isinstance(job_id, str) and re.fullmatch(r"[a-f0-9]{32}", job_id):
                    item["job_id"] = job_id
                blockers.append(item)
            payload = dict(event="escalation", id=request["id"], group=manifest["group"],
                           state_path=str(self.path.absolute()),
                           blockers=blockers, omitted=len(changed) - len(blockers))
            request.pop("retry_at", None)
            request["status"] = "uncertain"
            journal["covered"] = covered | fingerprints
            if sync_changed:
                payload["main_sync"] = sync_conflict
                journal["sync_conflict"] = sync_conflict
            self.state["escalation"] = journal
            self.save()
            code = hook_result(escalation_hook, payload)
            if code == 0:
                request["status"] = "delivered"
            elif code == 75:
                request.update(status="retry", retry_at=now + 60)
                journal["covered"] = covered
                if "sync_conflict" in previous:
                    journal["sync_conflict"] = previous["sync_conflict"]
                else:
                    journal.pop("sync_conflict", None)
            self.save()
        elif journal != previous:
            self.state["escalation"] = journal
            self.save()
        return (f"Supervisor escalation {request['id']} ({request['status']}, {request['count']} blockers)",
                shared and request["status"] == "retry")

    def refill(self, manifest, ready, *, defer_hook=False):
        """Keep one durable request per low-water episode, including an initially empty flow."""
        limit = manifest["refill_at"]
        request = self.state.get("refill")
        if limit is None or ready > limit:
            if self.state.pop("refill", None):
                self.save()
            return ""
        now = int(time.time())
        if not request:
            request = {"id": os.urandom(16).hex(), "created": now, "status": "pending"}
            self.state["refill"] = request
        if request.get("ready") != ready or request.get("threshold") != limit:
            request.update(ready=ready, threshold=limit)
            self.save()
        hook = os.environ.get("DF_REFILL_HOOK")
        if hook and not defer_hook and request["status"] in {"pending", "retry"} and now >= request.get("retry_at", 0):
            # Persist before delivery. A crash or timeout can leave acceptance uncertain.
            request.update(status="uncertain")
            self.save()
            payload = dict(event="refill", id=request["id"], group=manifest["group"],
                           ready=ready, threshold=limit, cap=manifest["cap"])
            code = hook_result(hook, payload)
            if code == 0:
                request.update(status="delivered")
            elif code == 75:
                request.update(status="retry", retry_at=now + 60)
            self.save()
        return f"Next batch requested: {ready} ready (threshold {limit}, {request['status']})"

    def recover_idle(self, manifest, beat):
        """One bounded escalation through the bound controller, never inbox content."""
        stage = beat.get("blocked_stage_id")
        field = "blocked_stage_id" if stage else "idle_refill_id"
        ident = beat.get(field)
        if not (ident and manifest.get("lane") and self.manifest_path and not self.dry_run):
            return
        hook, _ = escalation_target()
        if not hook or not Path(hook).is_absolute():
            return
        if stage:
            if self.blocked_stage_id(self.effective_manifest(manifest)) != stage:
                return
            request = self.state["jobs"][self.state["stage_owner"]]
            slot = "stage_recovery"
        else:
            request = self.state.get("refill", {})
            if request.get("id") != ident or request.get("status") != "delivered" or self.state.get("leases"):
                return
            slot = "recovery"
        now = int(time.time())
        wake = request.get(slot, {})
        if stage and wake.get("stage_for") != stage:
            wake = {}
        if (wake.get("status") not in (None, "retry") or now < wake.get("retry_at", 0)
                or beat.get("capacity_stalled_jobs")):
            return
        project, lane = df_heartbeat.channel_address(manifest["group"], manifest)
        path = self.registry.root / "supervisors" / f"{project}.json"
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
                info = os.fstat(src.fileno())
                if info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
                    return
                incident = json.load(src, object_pairs_hook=json_object)[lane]
            issued = incident["wake_at"]
            if (incident["issue"] != {field: ident}
                    or type(issued) is not int or not 0 <= now - issued < 300
                    or not all(re.fullmatch(r"[a-f0-9]{32}", incident[k]) for k in ("lead", "key"))
                    or not channel_relay.status(project, lane)["bound"]
                    or credit_wait.status(project, lane, timeout=0)
                    or read_manifest(self.manifest_path) != manifest):
                return
        except (OSError, ValueError, TypeError, KeyError):
            return
        # A timeout or crash after handoff cannot safely be retried.
        wake = request[slot] = dict(id=incident["key"], status="uncertain", attempted=now)
        if stage:
            wake["stage_for"] = stage
        self.save()
        code = hook_result(hook, dict(event="escalation", group=manifest["group"],
                                      id=wake["id"], blockers=[],
                                      **({"stage_for": stage} if stage else {"recovery_for": ident})))
        if code == 0:
            wake.update(status="delivered")
        elif code == 75:
            if now + 60 < issued + 300:
                wake.update(status="retry", retry_at=now + 60)
            else:
                wake.update(status="busy")
        self.save()
        print(f"Idle recovery {ident} ({wake['status']})", flush=True)

    def auto_stage_repair(self, manifest, owner, waits):
        repairs = authorized_repairs(manifest)
        if not (repairs and self.manifest_path and owner and self.state["jobs"][owner]["phase"] == "blocked"):
            return ""
        for job in manifest["jobs"]:
            name = job["name"]
            if job.get("repair_for") != owner or name not in repairs:
                continue
            if self.state["jobs"][name]["phase"] != "stage":
                return ""
            ident = repairs[name]
            follow_up = name in manifest.get("auto_stage_followups", {})
            field = "auto_stage_followups" if follow_up else "auto_stage_repairs"
            if self.dry_run:
                return f"Would validate automatic integration repair {name} for {owner} ({ident})"
            try:
                import_module("df_recovery").prepare_stage_repair(
                    self, manifest, owner, name, ident, f"Authorized by manifest {field}", follow_up=follow_up)
            except ACTION_ERRORS as error:
                reason = f"automatic integration repair waiting ({error})"
                waits[name, "stage"] = reason
                return f"Wait {name} ({reason})"
            return f"Prepared automatic integration repair {name} for {owner} after {ident}"
        return ""

    def effective_manifest(self, manifest):
        return manifest | {"jobs": [effective_job(j, self.state) for j in manifest["jobs"]]}

    def defer_text(self, manifest, messages):
        """Apply only owner-authorized cosmetic deferrals. Keep the source manifest intact."""
        jobs = []
        for job in manifest["jobs"]:
            hold = job.get("blocked")
            if not isinstance(hold, dict) or "defer_text" not in hold:
                jobs.append(job)
                continue
            name = job["name"]
            record = self.state["jobs"][name]
            key = text_key(job)
            if key not in self.state.get("deferred_text", {}):
                if (record["phase"] != "ready" or record["attempt"] or "in_flight" in record
                        or not job["approved"] or not job["independent"] or dependency_reason(job, self.state)):
                    jobs.append(job)
                    continue
                report = impact.assess(manifest, self.state, self.path.parent.parent, name)
                if report["priority"] != "high":
                    jobs.append(job)
                    continue
                issue = hold["defer_text"]["issue"]
                if not self.dry_run:
                    entry = dict(hold=hold, impact=report, priority="low", deferred_at=int(time.time()))
                    self.state.setdefault("deferred_text", {})[key] = entry
                    self.save()
                messages.append(f"{'Would defer' if self.dry_run else 'Deferred'} {issue} for {name}"
                                f" (low priority, impact {report['score']})")
            jobs.append(job | {"blocked": False})
        return manifest | {"jobs": jobs}

    def tick(self, manifest, branch, stopping=lambda: False):
        group = self.state["group"]
        messages = self.recover(manifest)
        missing = {job["name"]: new_job() for job in manifest["jobs"] if job["name"] not in self.state["jobs"]}
        worktree_root = str(Path(os.environ.get("DF_WT", df.WT)).resolve())
        initialize = missing or "integration" not in self.state
        if initialize:
            self.state.update(integration=manifest["integration"], target=branch)
            self.state["jobs"].update(missing)
        upstream = upstream_snapshot(manifest, self.state, self.path.parent.parent)
        dependencies_changed = upstream != self.state.get("upstream", {})
        if dependencies_changed:
            self.state["upstream"] = upstream
        docs_root = str(self.docs.resolve())
        if (initialize or dependencies_changed or self.state.get("worktree_root") != worktree_root
                or self.state.get("docs_root") != docs_root):
            self.state.update(worktree_root=worktree_root, docs_root=docs_root)
            self.save()
        source = manifest
        manifest = self.defer_text(source, messages)
        worker_retries = set()
        for job in manifest["jobs"]:
            name = job["name"]
            record = self.state["jobs"][name]
            if (record["phase"] != "blocked" or "withdrawal" in record or record.get("uncertain_dispatch")
                    or name == self.state.get("stage_owner")
                    or name in self.state.get("stage_batch", {}).get("members", [])
                    or approval_reason(job) or dependency_reason(job, self.state)):
                continue
            attempt = record["attempt"]
            if (manifest.get("retry_workers", {}).get(name) == attempt
                    and escalation_category(record) == "unchanged_candidate"
                    and 0 < attempt < manifest["max_attempts"]
                    and not record.get("retry_reserved")
                    and name not in self.state.get("leases", {})):
                spec = record.get("spec")
                editable = {"brief", "paths"}
                if (isinstance(spec, dict) and
                        {key: value for key, value in spec.items() if key not in editable}
                        == {key: value for key, value in identity(job).items() if key not in editable}):
                    worker_retries.add(name)
                    continue
                messages.append(f"Wait {name} (worker retry must retain its approved assignment)")
            if record.get("spec") != identity(job):
                continue
            if (record["reason"].startswith("worktree is not clean:")
                    and manifest.get("finish_drafts", {}).get(name) == attempt):
                self.update(record, phase="repair", reason="finish-draft")
            elif (record["reason"].startswith("review completed without a structured")
                  and manifest.get("recheck_reviews", {}).get(name) == attempt
                  and record.get("rechecked_attempt") != attempt):
                self.update(record, phase="reviewing", reason="", rechecked_attempt=attempt)
            elif (not self.dry_run and not stopping()
                  and manifest.get("rereview_candidates", {}).get(name) == attempt
                  and record.get("rereviewed_attempt") != attempt):
                actions = import_module("df_actions")
                if record["reason"] in actions.REREVIEW_REASONS or record["reason"].startswith(actions.MISSING_VERDICT):
                    try:
                        actions.check_rereview(manifest, job, record)
                    except ACTION_ERRORS as error:
                        messages.append(f"Wait {name} (evidence re-review: {error})")
                    else:
                        self.update(record, phase="review", reason="", rereviewed_attempt=attempt,
                                    rereview_reason=record["reason"])
        inclusion_waits = {}
        for name, head in manifest.get("included_repairs", {}).items():
            if self.state["jobs"][name]["phase"] != "stage" or stopping():
                continue
            try:
                import_module("df_recovery").include_repair(self, source, name, head)
            except ACTION_ERRORS + (KeyError, TypeError, IndexError, AttributeError) as error:
                inclusion_waits[name, "stage"] = f"repair inclusion waiting ({error})"
            else:
                action = "Would reconcile" if self.dry_run else "Reconciled"
                messages.append(f"{action} {name} via verified repair at {head}")
        jobs = [(job, self.state["jobs"][job["name"]]["phase"]) for job in manifest["jobs"]]
        sync_enabled = not self.dry_run and SYNC_BRANCH.fullmatch(branch)
        owner = self.state.get("stage_owner")
        branch_wait = ""
        if sync_enabled and owner:
            try:
                self.check_integration_branch(manifest, branch)
            except ACTION_ERRORS as error:
                branch_wait = self.main_sync_blocker(error)
            else:
                self.main_sync_blocker()

        # Poll first so fresh terminal evidence can free capacity this pass.
        batch_owner = owner if "stage_batch" in self.state else None
        for job, phase in jobs:
            name = job["name"]
            if (phase in POLL and name != batch_owner and not (branch_wait and name == owner)
                    and not stopping()):
                if self.dry_run:
                    messages.append(f"Would poll {name} ({phase})")
                elif self.advance(manifest, job):
                    record = self.state["jobs"][name]
                    message = f"{name} advanced to {record['phase']}"
                    if record["reason"]:
                        message += f" ({record['reason']})"
                    if transition_id := record.get("handoff_transition_id"):
                        message += f"{HANDOFF_TRANSITION_TAG}{transition_id}]"
                    messages.append(message)

        self.occupied_workspaces.clear()
        existing_runs = []
        active, pending, names, workspaces = admission(
            self.registry, self.docs, self.state,
            occupied_workspaces=self.occupied_workspaces if sync_enabled else None,
            existing_runs=existing_runs)
        slots = max(0, manifest["cap"] - active - pending)
        messages.insert(0, f"{group}: {active} active, {pending} pending writers, cap {manifest['cap']}")
        owner = self.state.get("stage_owner")
        sync_wait = self.sync_local_main(manifest, branch) if sync_enabled and not owner and not stopping() else ""
        repairs = authorized_repairs(manifest)
        batch_members = self.state.get("stage_batch", {}).get("members", ())
        waits = {(job["name"], "stage"): ("awaiting the authorized failed integration receipt"
                                         if job["name"] in repairs else "awaiting supervised repair staging")
                 for job, _ in jobs if "repair_for" in job
                 and self.state["jobs"][job["name"]]["phase"] == "stage"
                 and job["name"] not in batch_members and job["name"] != owner}
        waits.update(inclusion_waits)
        if not (sync_wait or branch_wait or stopping()):
            if message := self.auto_stage_repair(source, owner, waits):
                messages.append(message)
        batch_owner = owner if "stage_batch" in self.state else None
        limit = manifest["integration_batch_size"]
        batching = batch_owner is not None or owner is None and limit > 1
        candidates = []
        batch_wait = ""
        sync_status = "waiting for local main synchronization" if branch_wait or sync_wait else ""
        if batching and not (sync_wait or branch_wait) and not stopping():
            if batch_owner is None:
                candidates = [
                    job["name"] for job in manifest["jobs"]
                    if self.state["jobs"][job["name"]]["phase"] == "stage"
                    and (job["name"], "stage") not in waits
                    and not approval_reason(job) and not dependency_reason(job, self.state)
                ][:limit]
            if self.dry_run and candidates:
                messages.append("Would stage integration batch: " + ", ".join(candidates))
            elif not self.dry_run and (batch_owner or candidates):
                message = self.advance_batch(manifest, candidates, stopping)
                if message:
                    messages.append(message)
                if message and message.startswith("Wait for integration batch ("):
                    batch_wait = ("waiting for local main synchronization" if self.state.get("main_sync")
                                  else message.removeprefix("Wait for integration batch (").removesuffix(")"))
        ready = 0
        launched_fresh = False
        dispatch_order = []
        for job, phase in jobs:
            record = self.state["jobs"][job["name"]]
            if job["name"] in worker_retries:
                phase = "repair"
            elif phase in POLL and record["phase"] in DISPATCH | {"stage", "verify"}:
                phase = record["phase"]
            dispatch_order.append((job, phase))
        # Finish admitted work before spending a shared slot on a first launch.
        # Stable ordering keeps manifest priority within each group.
        def dispatch_priority(item):
            job, phase = item
            if phase != "ready" or self.state["jobs"][job["name"]]["attempt"]:
                return 0
            # Keep a first-time repair ahead of ordinary work using the reserve.
            if "repair_for" in job and manifest.get("reviewed_backlog_limits", {}).get(job.get("line")):
                return 1
            return 2

        dispatch_order.sort(key=dispatch_priority)
        for job, phase in dispatch_order:
            if stopping():
                break
            if phase in TERMINAL | POLL or batching and phase in STAGE:
                continue
            name = job["name"]
            record = self.state["jobs"][name]
            retry_worker = name in worker_retries
            reason = approval_reason(job) or (dependency_reason(job, self.state)
                                              if phase in {"ready", "review", "stage"} or retry_worker or df_plan.pending(record) else "")
            if not reason and phase == "ready" and time.time() < record.get("checkout_retry_at", 0):
                reason = record["reason"]
            if not reason and phase == "ready" and (not record["attempt"] or "checkout_retry_at" in record) and (
                    name in names or any(overlaps(Path(job["cwd"]), p) for p in workspaces)):
                reason = "existing run"
                if existing := next((run for run, workspace in existing_runs
                                     if run == name or overlaps(Path(job["cwd"]), workspace)), None):
                    reason += f" {existing}"
            if not reason and phase in WORKER_DISPATCH and not df_plan.pending(record) and (
                    record.get("plan_repair") or next_worker_attempt(record) > manifest["max_attempts"]):
                self.state.get("leases", {}).pop(name, None)
                self.update(record, phase="blocked", reason="attempt limit reached")
                messages.append(f"Block {name} (attempt limit reached)")
                continue
            if not reason and phase in STAGE:
                reason = waits.get((name, phase), "")
            if not reason and phase in STAGE and owner not in (None, name):
                reason = f"integration slot held by {owner}"
            if not reason and phase in STAGE:
                reason = branch_wait or sync_wait
            if not reason and phase == "stage" and not self.dry_run:
                reason = self.claim_stage(manifest, job)
            lease_conflicts = [] if self.dry_run else None
            if not reason and phase in WORKER_DISPATCH:
                reason = self.worker_admission(manifest, job, claim=bool(slots) and not self.dry_run,
                                               retry_worker=retry_worker, lease_conflicts=lease_conflicts)
                if record["phase"] == "blocked" and not retry_worker:
                    messages.append(f"Block {name} ({record['reason']})")
                    continue
            if phase in DISPATCH and (isinstance(reason, LineCapacityWait) or (not reason and not slots)):
                ready += 1
                reason = reason or "worker and reviewer capacity is full"
            if reason:
                if phase == "ready" and not record["attempt"]:
                    self.update(record, reason=reason)
                waits[name, record["phase"] if retry_worker else phase] = (
                                      "waiting for local main synchronization" if phase in STAGE
                                      and self.state.get("main_sync", {}).get("reason") == reason else reason)
                messages.append(f"Wait {name} ({reason})")
                if lease_conflicts:
                    messages.extend(f"Lease conflict for {name} ({conflict})"
                                    for conflict in dict.fromkeys(lease_conflicts) if conflict != reason)
                continue
            if self.dry_run:
                messages.append(f"Would {phase} {name}")
                changed = True
            else:
                changed = self.advance(manifest, job)
                if self.state["jobs"][name]["phase"] == "blocked":
                    messages.append(f"Block {name} ({self.state['jobs'][name]['reason']})")
                elif changed:
                    messages.append(f"{name} advanced to {self.state['jobs'][name]['phase']}")
            if changed and phase in DISPATCH:
                result = self.state["jobs"][name]
                if self.dry_run or phase == "review" or result["phase"] == "working" or result.get("uncertain_dispatch"):
                    slots -= 1
                if phase == "ready" and not record["attempt"] and result["phase"] == "working":
                    launched_fresh = True
            if phase == "stage":
                owner = name if self.dry_run else self.state.get("stage_owner")

        defer_refill = False
        if not self.dry_run and not stopping():
            escalation, defer_refill = self.escalate(manifest)
            if escalation:
                messages.append(escalation)

        # The backlog projection edits the integration checkout. Defer it
        # until this batch is settled so it cannot dirty a checkout in use.
        if ("todo" in manifest and not self.dry_run and not self.state.get("stage_owner")
                and not self.state.get("main_sync") and all(
                self.state["jobs"][job["name"]]["phase"] in TERMINAL for job, _ in jobs)):
            root = self.registry.root / "flows"
            with flow_state_lock(root):
                if not (self.checkout_use(manifest, root) if sync_enabled else self.other_checkout_owner(manifest, root)):
                    import_module("df_sync").sync(manifest, self.state)
        if blocker := self.state.get("main_sync"):
            messages.append(f"Local main sync waiting on {branch}: {blocker['reason']}")
        if not self.dry_run and not stopping():
            # Small top-ups can dispatch immediately. Keep the existing request
            # through dispatch, then rearm once below half occupancy.
            previous = self.state.get("refill")
            if previous and previous["status"] == "delivered":
                if launched_fresh and not previous.get("replenished"):
                    previous["replenished"] = True
                    self.save()
                # Keep the refill armed if a poll produced work still waiting to dispatch.
                newly_ready = any(phase in POLL and self.state["jobs"][job["name"]]["phase"] in DISPATCH
                                  for job, phase in jobs)
                records = (self.state["jobs"][job["name"]] for job, _ in jobs)
                retry_waiting = any(record["phase"] == "ready" and "checkout_retry_at" in record
                                    for record in records)
                below_half = 2 * slots > manifest["cap"]
                if (previous.get("replenished") and below_half and not launched_fresh
                        and not newly_ready and not retry_waiting and not ready):
                    self.state.pop("refill")
            request = self.refill(manifest, ready, defer_hook=defer_refill)
            if request:
                messages.append(request)
            self.update_waits(manifest, waits, sync_status, batch_wait)
            if issue := self.state_change(manifest):
                messages.append(issue)
        return tuple(messages)


def activity_paths(manifest_path, state, docs):
    """Observe this flow's manifest, active journals and queue receipts."""
    yield manifest_path
    runs, receipts = set(), set()
    for name, record in state["jobs"].items():
        if record["phase"] in {"working", "reviewing"}:
            runs.add(record.get("run_name") or name)
        elif record["phase"] in {"checking", "verifying"}:
            key = record.get("job_id")
            if isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key):
                receipts.add(key)
    if runs:
        for folder in docs.glob("*-factory"):
            match = re.fullmatch(r"\d{4}-\d{2}-\d{2}-(.+)-factory", folder.name)
            if match and match[1] in runs and (folder / "run/events.json").is_file():
                yield folder / "run/events.json"
    if receipts:
        for home in lane_homes(current_home()).values():
            for key in receipts:
                path = home / key / "job.json"
                if path.is_file():
                    yield path


def wait_for_activity(fd):
    timeout = POOL["POLL_SECONDS"]
    if fd is not None:
        try:
            select.select([fd], [], [], timeout)
            return
        except (OSError, ValueError):
            pass
    time.sleep(timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("manifest", type=Path, help=f"flow manifest with worker/reviewer cap (default {df.DEFAULT_AGENT_CAP})")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="advance one pass")
    mode.add_argument("--watch", action="store_true", help="keep reloading the manifest (default for live runs)")
    mode.add_argument("--impact", metavar="JOB", help="show downstream waits and priority without writes")
    mode.add_argument("--failed-stage-status", action="store_true", help="report failed stage quiescence without writes")
    mode.add_argument("--retire-lane", action="store_true", help="preview retirement of a drained controller")
    parser.add_argument("--apply", action="store_true", help="ask the live controller to complete --retire-lane")
    mode.add_argument("--notify-drain", metavar="OWNER", help="send a one-shot controller drain notice")
    parser.add_argument("--rollout", help="unique rollout ID for --notify-drain")
    parser.add_argument("--drain-timeout", type=int, metavar="SECONDS", help="drain deadline (default 7200)")
    parser.add_argument("--queue-job", action="append", metavar="ID", help="additional queue receipt to await")
    parser.add_argument("--allow-idle-waits", action="store_true", help="allow proved idle waits in --notify-drain")
    parser.add_argument("--dry-run", action="store_true", help="preview without writes or helper actions")
    parser.add_argument("--require-relay", action="store_true",
                        help="require a bound supervisor relay before starting and report later disconnects")
    parser.add_argument("--heartbeat", action="store_true", help="read supervisor status, add --watch for 5s updates")
    args = parser.parse_args(argv)
    if args.apply and (not args.retire_lane or args.dry_run):
        parser.error("--apply requires --retire-lane without --dry-run")
    if args.retire_lane and (args.heartbeat or args.require_relay):
        parser.error("--retire-lane is a separate operation")
    if args.notify_drain is not None:
        if args.dry_run or args.heartbeat or args.require_relay:
            parser.error("--notify-drain is a separate notification mode")
        from df_drain import notify
        try:
            print(notify(args.manifest, args.notify_drain, args.rollout,
                         7200 if args.drain_timeout is None else args.drain_timeout, args.queue_job or [],
                         allow_idle_waits=args.allow_idle_waits))
            return 0
        except (OSError, ValueError, RuntimeError) as error:
            print(f"df-flow: {error}", file=sys.stderr)
            return 1
    if args.rollout is not None or args.drain_timeout is not None or args.queue_job or args.allow_idle_waits:
        parser.error("drain options require --notify-drain")
    if args.failed_stage_status and (args.dry_run or args.heartbeat or args.require_relay):
        parser.error("--failed-stage-status is a separate reporting mode")
    watch = args.watch or not (args.once or args.dry_run)
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        if args.retire_lane:
            from df_lane_retirement import retire
            print(json.dumps(retire(args.manifest, apply=args.apply), indent=2))
            return 0
        if args.failed_stage_status:
            from df_drain import failed_stage_status
            print(json.dumps(failed_stage_status(args.manifest), indent=2))
            return 0
        if args.impact is not None:
            manifest = read_manifest(args.manifest)
            require(any(job["name"] == args.impact for job in manifest["jobs"]), "unknown impact job")
            root = RunRegistry().root / "flows"
            group = manifest["group"]
            state = load_state(root / group / "state.json", group)
            report = impact.assess(manifest, state, root, args.impact)
            job = next(j for j in manifest["jobs"] if j["name"] == args.impact)
            if effective_job(job, state) != job:
                report["deferred_text"] = state["deferred_text"][text_key(job)]
            print(json.dumps(report, indent=2))
            return 0
        if args.heartbeat:
            group = read_manifest(args.manifest)["group"]
            mailbox = RunRegistry().root / "flows" / group / "heartbeat.json"
            return df_heartbeat.follow(mailbox, args.watch, lambda: stopping)
        require(all(os.environ.get(key, "").strip() for key in ("DF_DOCS", "DF_WT")),
                "set DF_DOCS and DF_WT for this project")
        manifest = read_manifest(args.manifest)
        registry = RunRegistry()
        group = manifest["group"]
        lock = nullcontext() if args.dry_run else controller_lock(registry, group)
        with lock, ExitStack() as stack:
            if not args.dry_run:
                manifest = read_manifest(args.manifest)
                require(manifest["group"] == group, "manifest group changed while acquiring the controller lock")
                marker = registry.root / "flows" / group / "retired.json"
                if marker.exists() or marker.is_symlink():
                    from dark_factory.registry import retired_flow
                    from dark_factory.work_queue import local_json
                    frozen = load_state(marker.with_name("state.json"), group)
                    require(retired_flow(marker.parent, frozen, local_json(marker.with_name("heartbeat.json")),
                                         allow_fresh=True), f"inspect inconsistent retirement record {marker}")
                    print(f"df-flow: {group} retired. Archive {marker} before authorized reactivation.", flush=True)
                    return 0
            if args.require_relay:
                project, lane = df_heartbeat.channel_address(group, manifest)
                require(channel_relay.status(project, lane)["bound"],
                        f"bind a supervisor relay first with df-channel --project {project} --lane {lane} relay")
            if not args.dry_run and (manifest.get("lane") or args.require_relay):
                project, lane = df_heartbeat.channel_address(group, manifest)
                try:
                    lead = channel_relay.select_lead(project, [])
                    if lead.get("question"):
                        print(f"df-flow: {lead['question']} Check df-channel --project {project} "
                              f"--lane {lane} df-agent before coordinating shared work.", file=sys.stderr)
                except (OSError, ValueError) as error:
                    print(f"df-flow: cannot check project lead: {error}", file=sys.stderr)
            path = registry.root / "flows" / group / "state.json"
            state = load_state(path, group)
            flow = Flow(path, state, registry, df.DOCS.resolve(), dry_run=args.dry_run,
                        require_relay=args.require_relay, manifest_path=args.manifest)
            last_messages = last_error = None
            last_notices = {}
            warned = set()
            heartbeat = None
            first = True
            subscriptions = stack.enter_context(ExitStack())
            while not stopping:
                subscriptions.close()
                if heartbeat and path.with_name("retire-request.json").is_file():
                    from df_lane_retirement import handle_request
                    if handle_request(flow, stack.close):
                        print(f"df-flow: {group} retired", flush=True)
                        return 0
                fd = None
                if watch:
                    try:
                        # Arm before reading. Atomic replacement invalidates the old watch.
                        paths = list(activity_paths(args.manifest, state, flow.docs))
                        paths.extend(p for p in upstream_paths(manifest, path.parent.parent).values() if p.is_file())
                        fd = subscriptions.enter_context(changes(paths))
                    except (OSError, AttributeError):
                        pass  # Timed fallback covers unavailable inotify and disappearing files.
                try:
                    candidate = manifest if first else read_manifest(args.manifest)
                    if not first and args.dry_run:
                        state = flow.state = load_state(path, group)
                    expected = expected_branch(candidate, state)
                    branch = (expected if not args.dry_run and SYNC_BRANCH.fullmatch(expected)
                              else integration_branch(candidate))
                    ignored = validate_reload(candidate, branch, state, pin_outcomes=watch and not args.dry_run)
                    for name in ignored:
                        if name not in warned:
                            print(f"df-flow: ignoring edited outcome for {name}, keeping dispatched outcome",
                                  file=sys.stderr, flush=True)
                    warned = set(ignored)
                except (OSError, ValueError) as error:
                    if first or not watch:
                        raise
                    if heartbeat:
                        heartbeat(flow.heartbeat_snapshot(manifest, "invalid manifest"))
                    if str(error) != last_error:
                        print(f"df-flow: waiting for a valid manifest ({error})", file=sys.stderr, flush=True)
                        last_error = str(error)
                else:
                    manifest = candidate
                    if watch and not args.dry_run and heartbeat is None:
                        private_directory(path.parent)
                        heartbeat = stack.enter_context(df_heartbeat.publisher(
                            path.with_name("heartbeat.json"), flow.heartbeat_snapshot(manifest)))
                    try:
                        messages = flow.tick(manifest, branch, lambda: stopping)
                    except PoolJournalPending as error:
                        if not watch or args.dry_run:
                            raise
                        issue = f"waiting for run journal publication ({error.path})"
                        beat = flow.heartbeat_snapshot(manifest, issue)
                        heartbeat(beat | {"lane_wait": issue})
                        if issue != last_error:
                            print(f"df-flow: {issue}", file=sys.stderr, flush=True)
                            last_error = issue
                        first = False
                        if not stopping:
                            wait_for_activity(fd)
                        continue
                    if heartbeat:
                        beat = flow.heartbeat_snapshot(manifest, "outcome pinned" if ignored else "")
                        heartbeat(beat)
                        if not stopping and not ignored:
                            flow.recover_idle(manifest, beat)
                    if watch:
                        notices = {
                            "Next batch requested:": flow.state.get("refill", {}),
                            "Supervisor escalation ": flow.state.get("escalation", {}).get("request", {}),
                            "Last supervisor escalation ": flow.state.get("escalation", {}).get("request", {}),
                        }
                        ordinary, changed_notices = [], []
                        for message in messages:
                            request = next((request for prefix, request in notices.items()
                                            if message.startswith(prefix)), None)
                            if request is None:
                                ordinary.append(message)
                            elif request.get("id") not in last_notices or (
                                    last_notices[request["id"]] != request.get("status")):
                                changed_notices.append(message)
                        changed = ordinary if ordinary != last_messages else []
                        if changed or changed_notices:
                            print("\n".join(changed + changed_notices), flush=True)
                        last_messages = ordinary
                        last_notices = {request["id"]: request.get("status")
                                        for request in notices.values() if request.get("id")}
                    else:
                        print("\n".join(messages), flush=True)
                    last_error = None
                if not watch or stopping:
                    break
                first = False
                wait_for_activity(fd)
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError) as error:
        print(f"df-flow: {error}", file=sys.stderr)
        return 1
    return 0
