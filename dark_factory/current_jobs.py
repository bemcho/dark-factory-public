"""Read the native work queue and match live jobs to registered Git tasks."""
from functools import lru_cache
import os
import re
from pathlib import Path
from shlex import quote
import subprocess
import time

from .binary_lanes import AGENT_BRANCH, AGENT_PROJECT, select_binaries
from .promotion import GIT_OBJECT_ID, _git, _git_layout
from .queue_lanes import current_home, lane_homes, rank
from .work_queue import FLOW_STATE_LIMIT, JOB_ID, local_json, queued_wait


def live_units():
    env = os.environ.copy()
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if (runtime / "bus").is_socket():
        env.setdefault("XDG_RUNTIME_DIR", str(runtime))
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    result = subprocess.run(
        ["systemctl", "--user", "list-units", "--state=activating,active", "--plain",
         "--no-legend", "--no-pager", "roadside-queue-*.service"],
        check=True, capture_output=True, text=True, timeout=3, env=env)
    return {line.split()[0] for line in result.stdout.splitlines() if line.strip()}


@lru_cache(maxsize=32)
def ancestors(repo, revision):
    return frozenset(_git(repo, "--no-replace-objects", "rev-list", revision, "--").splitlines())


@lru_cache(maxsize=1024)
def branch_commits(repo, tip, base):
    # Keep the moving target's history separate so its advances don't invalidate these ranges.
    return tuple(_git(repo, "--no-replace-objects", "rev-list", "--first-parent",
                      "--no-merges", tip, "^" + base, "--").splitlines())


def branch_refs(repo):
    try:
        return dict(line.split(" ", 1) for line in _git(
            repo, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads/").splitlines())
    except (ValueError, OSError):
        return {}


def task_row(run, task, kind, marker):
    return {"task": task["id"], "name": task["name"], "run": run["id"],
            "kind": kind, "commit": marker, "worker": task.get("worker"),
            "model": task.get("model"), "reasoning_effort": task.get("reasoning_effort"),
            "contributors": task.get("contributors", {})}


def included(repo, revision, tasks, refs):
    rows = []
    if not tasks:
        return rows
    try:
        history = ancestors(repo, revision)
    except (ValueError, OSError):
        return rows
    for run, task in tasks:
        if task["status"] in ("ready", "pending", "cancelled", "completed"):
            continue
        git = task["git"]
        candidate = git["candidate"]
        delivered = (task.get("completed") or {}).get("identity")
        if delivered in history:
            kind = "Delivered in this revision" if delivered == revision else "Delivered task"
            rows.append(task_row(run, task, kind, delivered))
        elif candidate in history:
            rows.append(task_row(run, task, "Candidate", candidate))
        else:
            # A queued pin may contain part of a task whose branch has since moved.
            base = git["expected_base"]
            tip = candidate or refs.get(git["branch"])
            boundary = delivered + "^1" if delivered else refs.get(git["target_branch"])
            if not tip or not boundary or not base or not GIT_OBJECT_ID.fullmatch(base):
                continue
            try:
                boundary_history = ancestors(repo, boundary)
                if revision in boundary_history:
                    continue
                work = branch_commits(repo, tip, base)
            except (ValueError, OSError):
                continue
            marker = next((sha for sha in work if sha in history and sha not in boundary_history), None)
            if marker:
                kind = "Task branch" if marker == tip else "Earlier task revision"
                rows.append(task_row(run, task, kind, marker))
    return rows


def playtest_verify(job):
    phases = job.get("phases")
    verify = phases.get("verify") if isinstance(phases, dict) else None
    commands = verify.get("run") if isinstance(verify, dict) else None
    return job.get("kind") == "verify" and isinstance(commands, list) and any(
        isinstance(cmd, str) and ("walk.sh" in cmd or "--agent-playtest" in cmd)
        for cmd in commands)


def running_playtest_verify(job):
    if job.get("isolated_walks") is True:
        return job.get("kind") == "verify" and job.get("playtest_active") is True
    return playtest_verify(job)


def valid_pin(job):
    common, revision = job.get("common"), job.get("revision")
    return (isinstance(common, str) and bool(common) and isinstance(revision, str)
            and GIT_OBJECT_ID.fullmatch(revision) is not None)


def completed_jobs(homes, in_project=None):
    for lane, root in homes.items():
        for entry in root.iterdir():
            record = entry / "job.json"
            if not JOB_ID.fullmatch(entry.name) or entry.is_symlink() or record.is_symlink():
                continue
            job = local_json(record)
            if (not job or job.get("id") != entry.name or job.get("state") != "passed"
                    or job.get("kind") not in ("build", "walk", "gate", "verify")):
                continue
            ended = job.get("ended")
            if (type(ended) in (int, float) and 0 <= ended < float("inf")
                    and valid_pin(job) and (in_project is None or in_project(job))):
                yield lane, entry, job


# Hold a shared lease through execution and recheck the tracked assets at launch.
RETAINED_LAUNCH = """common=$1
revision=$2
binary=$3
expected=$4
shift 4
exec 9<"$binary" || exit 1
flock -s 9 || exit 1
test "$binary" -ef /proc/self/fd/9 || {
    printf 'Retained executable was replaced. Refresh the dashboard command.\\n' >&2
    exit 1
}
if test -n "$expected"; then
    actual=$(sha256sum /proc/self/fd/9) || exit 1
    test "${actual%% *}" = "$expected" || {
        printf 'Retained executable does not match the recorded SHA-256.\\n' >&2
        exit 1
    }
fi
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
export GIT_OPTIONAL_LOCKS=0
for root do
    cd "$root" || continue
    top=$(git rev-parse --show-toplevel) || continue
    test "$top" = "$(pwd -P)" || continue
    actual_common=$(git rev-parse --path-format=absolute --git-common-dir) || continue
    test "$actual_common" = "$common" || continue
    required=$(git --no-replace-objects rev-parse --verify "$revision^{tree}") || continue
    actual=$(git --no-replace-objects rev-parse --verify 'HEAD^{tree}') || continue
    test "$actual" = "$required" || continue
    status=$(git --no-replace-objects status --porcelain --untracked-files=no) || continue
    test -z "$status" || continue
    BEVY_ASSET_ROOT="$PWD" exec /proc/self/fd/9
done
printf 'No checkout has clean tracked assets for revision %s.\\n' "$revision" >&2
exit 1
"""


def retained_artifact(entry, job, project_names):
    phases = job.get("phases")
    build = phases.get("build") if isinstance(phases, dict) else None
    keep = build.get("keep") if isinstance(build, dict) else None
    common = Path(job["common"])
    if job.get("driver") != "commands" or not isinstance(keep, list) or not valid_pin(job):
        return None
    if not common.is_absolute() or not str(common).isprintable():
        return None
    out = entry / "out"
    for name in keep:
        if not isinstance(name, str):
            continue
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or relative.name.casefold() not in project_names:
            continue
        binary = out / relative
        if not str(binary).isprintable():
            continue
        try:
            if binary.resolve(strict=True) != binary or not binary.is_file() or not os.access(binary, os.X_OK):
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        digest = ""
        if "executable_sha256" in job:
            digests = job["executable_sha256"]
            digest = digests.get(str(relative)) if isinstance(digests, dict) else None
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                continue
        return binary, digest
    return None


def retained_command(entry, job, project_names):
    artifact = retained_artifact(entry, job, project_names)
    if not artifact:
        return None
    binary, digest = artifact
    common = Path(job["common"])
    roots = [str(common.parent)]
    checkout = job.get("checkout")
    if (isinstance(checkout, str) and checkout.isprintable() and Path(checkout).is_absolute()
            and checkout not in roots):
        roots.insert(0, checkout)
    return " ".join(map(quote, ["sh", "-c", RETAINED_LAUNCH, "sh",
                                str(common), job["revision"], str(binary), digest, *roots]))


def verified_for_launch(job, proofs):
    return job["kind"] == "verify" or any(
        proof.get("task_link") is None and proof["ended"] > job["ended"]
        and all(proof.get(key) == job.get(key)
                for key in ("common", "revision", "checkout_branch", "resource_group"))
        for proof in proofs
    )


def reusable_command(binary, entry, job, project, root, proofs):
    """Only follow verified integration receipts with explicit ownership."""
    branch = job.get("checkout_branch")
    if not binary["verified"] or not isinstance(branch, str) or job.get("task_link") is not None:
        return
    match = AGENT_BRANCH.fullmatch(branch)
    if not match and branch != "integration":
        return
    suffix = match[1] if match else ""
    if job.get("resource_group") not in (project, project + suffix):
        return
    repo = Path(job["common"]).parent
    if not verified_for_launch(job, proofs) or not retained_artifact(entry, job, {project.casefold()}):
        return
    helper = Path(__file__).resolve().parents[1] / "integrations/roadside/df-run-latest"
    args = [str(helper), str(repo), suffix.lstrip("-") or "shared"]
    if repo.name != project:
        args.extend(["--project", project])
    root = root or current_home()
    if Path(root) != Path.home() / ".local/state/roadside-queue":
        args.extend(["--queue", str(root)])
    binary.update(command=" ".join(map(quote, args)), reusable=True)


def latest_evidence(jobs, idle, project_names, binary_scope, project, root):
    latest, builds, verified, proofs = {}, [], set(), []
    for lane, entry, job in jobs:
        kind = job["kind"]
        playtest = playtest_verify(job)
        if kind != "verify" or playtest:
            for section, artifact in (("build", "binary_sha256"), ("playtest", "walk_output")):
                if (section in idle and (job.get(artifact) or (section == "playtest" and playtest))
                        and (section not in latest or job["ended"] > latest[section][1]["ended"])):
                    latest[section] = (lane, job)
        if not project_names or kind not in ("build", "verify") or not binary_scope(job):
            continue
        pin = (job["common"], job["revision"])
        if kind == "verify":
            verified.add(pin)
            proofs.append(job)
            if job.get("checkout_branch") != "integration":
                continue
        if command := retained_command(entry, job, project_names):
            builds.append((pin, job, command, entry))
    best = max(builds, key=lambda build: (build[0] in verified, build[1]["ended"], build[1]["id"]),
               default=None)
    if best is None:
        return latest, None
    pin, job, command, entry = best
    binary = {"id": job["id"], "revision": job["revision"], "ended": job["ended"], "verified": pin in verified,
              "digest_available": "executable_sha256" in job, "command": command}
    if project:
        reusable_command(binary, entry, job, project, root, proofs)
    return latest, binary


def project_tasks(runs, common_for):
    repositories = {}
    for run in runs:
        for task in run["tasks"]:
            if not task.get("git"):
                continue
            repo = Path(task["git"]["destination"])
            if common := common_for(repo):
                # Linked checkouts share refs and commit objects. Use one Git
                # checkout per common directory for all jobs in this response.
                _, tasks = repositories.setdefault(common, (repo, []))
                tasks.append((run, task))
    return repositories


def repository_common(path):
    try:
        if (path / ".git").exists():
            return str(_git_layout(path)[1])
    except (ValueError, OSError):
        pass
    return None


def linked_run(job):
    link = job.get("task_link")
    if not isinstance(link, dict) or not isinstance(link.get("run_dir"), str):
        return None
    path = Path(link["run_dir"])
    if not path.is_absolute():
        return None
    # The catalog imports the live queue reader via task_queue.
    from .registry import run_identity
    try:
        return run_identity(path)
    except (ValueError, OSError):
        return None


def recorded_task(tasks, name, task_id, kind, revision, run_id=None, group=None):
    matches = [(run, task) for run, task in tasks if task["id"] == task_id
               and (run_id is None or run["id"] == run_id)
               and (group is None or run.get("flow_group", run.get("project_group", {}).get("id")) == group)]
    if len(matches) == 1:
        row = task_row(*matches[0], kind, revision)
        return dict(row, name=name or row["name"])
    return {"name": name or task_id, "kind": kind, "commit": revision}


def flow_owners(root, active, project_group):
    """Index checking and verifying receipts by their exact queue pin."""
    owners = {}
    if not active:
        return owners
    for path in root.glob("*/state.json"):
        group = path.parent.name
        if project_group is not None and group != project_group:
            continue
        state = local_json(path, limit=FLOW_STATE_LIMIT)
        if not state or state.get("group") != group or not isinstance(state.get("jobs"), dict):
            continue
        jobs = state["jobs"]
        batch = state.get("stage_batch")
        members = batch.get("members") if isinstance(batch, dict) else None
        for name, record in jobs.items():
            if not isinstance(record, dict) or record.get("phase") not in ("checking", "verifying"):
                continue
            key = (str(record.get("job_id")), str(record.get("revision")))
            job = active.get(key)
            if not job or job.get("resource_group") not in (None, "", group):
                continue
            names = [name]
            if (record["phase"] == "verifying" and state.get("stage_owner") == name
                    and isinstance(members, list) and members and members[0] == name
                    and batch.get("head") == key[1] and batch.get("merged") == len(members)
                    and all(isinstance(member, str) and isinstance(jobs.get(member), dict)
                            for member in members)):
                names = members
            owners[key] = (group, [(member, jobs[member].get("run_name") or member) for member in names])
    return owners


def job_summary(job, name, repository, refs_for, flow=None):
    revision = job["revision"]
    repo, tasks = repository
    matches = included(repo, revision, tasks, refs_for(repo)) if tasks else []
    summary = {"lane": name, "id": job["id"], "operation": job["kind"], "revision": revision}
    if reason := queued_wait(job):
        summary["wait_reason"] = reason
    if flow:
        group, members = flow
        summary["flow_task"] = members[0][0]
        kind = "DF batch member" if len(members) > 1 else "DF task"
        owners = [recorded_task(tasks, member, task_id, kind, revision, group=group)
                  for member, task_id in members]
    elif (run_id := linked_run(job)) and isinstance(job["task_link"].get("task_id"), str):
        owners = [recorded_task(tasks, None, job["task_link"]["task_id"], "Queue task", revision, run_id=run_id)]
    else:
        owners = [row for row in matches if row["commit"] == revision and row["kind"] != "Earlier task revision"]
    owned_tasks = {(row.get("run"), row.get("task")) for row in owners}
    inherited = [row for row in matches if (row["run"], row["task"]) not in owned_tasks]
    return dict(summary, tasks=owners, inherited_tasks=inherited)


def current_jobs(catalog, root=None, get_units=live_units, *, run_id=None):
    homes = {name: home for name, home in lane_homes(Path(root) if root else current_home()).items()
             if home.is_dir()}
    home_names = {str(home): name for name, home in homes.items()}
    result = {"build": [], "playtest": [], "waiting": [], "latest": {}, "latest_binary": None, "error": None}
    runs = catalog["runs"]
    runs_by_id = {run["id"]: run for run in runs}
    run_groups = {run["id"]: run.get("project_group", {}).get("id") for run in runs}
    group = None
    project_names = set()
    if run_id is not None:
        if run_id not in run_groups:
            return result
        group = run_groups[run_id]
        runs = [run for run in runs if run_groups[run["id"]] == group]
        selected = runs_by_id[run_id].get("project_group", {})
        if group:
            project_names = {"-".join(name.casefold().split()) for name in (group, selected.get("name")) if name}
    common_for = lru_cache(maxsize=None)(repository_common)
    repositories = project_tasks(runs, common_for)
    known_groups = {group for group in run_groups.values() if group}

    @lru_cache(maxsize=None)
    def repository_groups(common):
        return {run_groups[run["id"]] for run in runs_by_id.values()
                if any(common_for(Path(task["git"]["destination"])) == common
                       for task in run["tasks"] if task.get("git"))}

    refs_for = lru_cache(maxsize=None)(branch_refs)
    selected_agent = AGENT_PROJECT.fullmatch(group or "")
    parent = selected_agent[1] if selected_agent else group
    branches = {ref for repo, _ in repositories.values() for ref in refs_for(repo)
                if parent and AGENT_BRANCH.fullmatch(ref)}

    def task_lane(task):
        git = task.get("git") or {}
        target = git.get("target_branch")
        if target in branches:
            return target
        # Older manual dispatches recorded the lead separately from the delivery target.
        assigned = f"integration-agent{task.get('agent_id')}"
        return assigned if assigned in branches else None

    linked_lanes = {(run["id"], task.get("id")): task_lane(task) for run in catalog["runs"]
                    if run_groups[run["id"]] == parent for task in run["tasks"]}

    def lane_for(job):
        branch = job.get("checkout_branch")
        linked = linked_run(job)
        owner = run_groups.get(linked) or job.get("resource_group")
        if not isinstance(owner, str) or not isinstance(branch, (str, type(None))):
            return None
        if owner == parent and linked and branch not in branches and branch != "integration":
            task_id = job["task_link"].get("task_id")
            if isinstance(task_id, str) and (lane := linked_lanes.get((linked, task_id))):
                return lane
        if owner.startswith(parent + "-agent"):
            target = "integration" + owner[len(parent):]
            if target in branches and (branch not in branches or branch == target):
                return target
        if owner == parent and branch in branches:
            return branch
        return None

    def in_project(job, *, unambiguous=False):
        if run_id is None:
            return True
        if job["common"] not in repositories:
            return False
        if branches and not selected_agent and lane_for(job):
            return False
        linked = linked_run(job)
        if linked in run_groups:
            return run_groups[linked] == group
        resource_group = job.get("resource_group")
        if isinstance(resource_group, str) and resource_group in known_groups:
            return resource_group == group
        return not unambiguous or repository_groups(job["common"]) <= {group}

    def binary_scope(job):
        branch = job.get("checkout_branch")
        if not selected_agent and isinstance(branch, str) and AGENT_BRANCH.fullmatch(branch):
            return False
        if not in_project(job, unambiguous=True):
            return False
        common = Path(job["common"])
        return common.name == ".git" and common_for(common.parent) == job["common"]

    def lane_binary_scope(job):
        common, branch = job["common"], job.get("checkout_branch")
        if job["kind"] not in ("build", "verify") or common not in repositories or not isinstance(branch, str):
            return False
        lane = AGENT_BRANCH.fullmatch(branch)
        if not lane or branch not in refs_for(repositories[common][0]):
            return False
        owner = parent + lane[1]
        resource_group = job.get("resource_group")
        grouped = resource_group in (parent, owner)
        if not grouped and (resource_group not in (None, "") or job["kind"] != "verify"
                            or repository_groups(common) - {parent, owner}):
            return False
        link = job.get("task_link")
        if link is None:
            return True
        ident = linked_run(job)
        if ident is None or not isinstance(link.get("task_id"), str):
            return False
        linked = runs_by_id.get(ident)
        if not linked:
            return grouped  # An explicit group can still identify a retired run's receipt.
        if run_groups[ident] not in (parent, owner) or linked.get("flow_group", parent) not in (parent, owner):
            return False
        return any(task.get("id") == link["task_id"] and task.get("git")
                   and common_for(Path(task["git"]["destination"])) == common
                   and task_lane(task) in (None, branch) for task in linked["tasks"])

    try:
        # A crashed worker can leave stale metadata behind in the queue.
        units = get_units()
    except (OSError, subprocess.SubprocessError):
        result["error"] = "Could not read the live work queue."
        units = set()
    live = {lane: [] for lane in ("build", "playtest", "waiting")}
    for name, home in homes.items():
        add_live_jobs(live, name, home, units, in_project, home_names)
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    active = {(job["id"], job["revision"]): job for entries in live.values() for _, job in entries}
    flows = flow_owners(state_home / "dark-factory" / "flows", active, group)

    def summarize(name, job, flow=None):
        return job_summary(job, name, repositories.get(job["common"], (None, [])), refs_for, flow)

    for lane, entries in live.items():
        result[lane] = [summarize(name, job, flows.get((job["id"], job["revision"]))) for name, job in entries]
    idle = {lane for lane in ("build", "playtest") if not result[lane]}
    # Read each receipt once, even when both shared and agent panels need evidence.
    shared_history, lane_history = [], []
    if idle or project_names or branches:
        for record in completed_jobs(homes):
            job = record[2]
            if (idle or project_names) and in_project(job):
                shared_history.append(record)
            if branches and lane_binary_scope(job):
                lane_history.append(record)
    if idle or project_names:
        latest, binary = latest_evidence(shared_history, idle, project_names, binary_scope, parent, root)
        result["latest"] = {lane: dict(summarize(name, job), ended=job["ended"])
                            for lane, (name, job) in latest.items()}
        if binary:
            result["latest_binary"] = dict(binary, project=group)
    if branches:
        def belongs(job):
            return job["common"] in repositories and lane_for(job) is not None

        queues = {key: [] for key in live}
        for name, home in homes.items():
            add_live_jobs(queues, name, home, units, belongs, home_names)
        builds, verifies, sources = [], [], {}
        for _, entry, job in lane_history:
            common = Path(job["common"])
            command = None
            if common.name == ".git" and common_for(common.parent) == job["common"]:
                command = retained_command(entry, job, {parent, *project_names})
            if command:
                sources[job["id"]] = (entry, job)
            if job["kind"] == "verify":
                verifies.append((job, command))
            elif command:
                builds.append((job, command))
        binaries = {item["branch"]: item for item in select_binaries(builds, verifies, parent)}
        for binary in binaries.values():
            reusable_command(binary, *sources[binary["id"]], parent, root, (job for job, _ in verifies))
        result["lanes"] = []
        for branch in sorted(branches, key=lambda value: (len(value), value)):
            suffix = AGENT_BRANCH.fullmatch(branch)[1]
            owner = parent + suffix
            lane_runs = []
            for run in catalog["runs"]:
                if run_groups[run["id"]] not in (owner, parent):
                    continue
                tasks = [task for task in run["tasks"] if task.get("git") and task_lane(task) == branch
                         and common_for(Path(task["git"]["destination"])) in repositories]
                if tasks or (not run["tasks"] and run_groups[run["id"]] == owner):
                    lane_runs.append(dict(run, tasks=tasks))
            repos = project_tasks(lane_runs, common_for)
            panel = dict(branch=branch, label="Agent " + suffix[6:], runs=lane_runs,
                         latest_binary=binaries.get(branch), error=result["error"])
            pending = {(j["id"], j["revision"]): j for rows in queues.values()
                       for _, j in rows if lane_for(j) == branch}
            owners = flow_owners(state_home / "dark-factory" / "flows", pending, owner)
            for key, rows in queues.items():
                panel[key] = [job_summary(j, name, repos.get(j["common"], (None, [])), refs_for,
                                          owners.get((j["id"], j["revision"])))
                              for name, j in rows if lane_for(j) == branch]
            result["lanes"].append(panel)
        result["agent_view"] = bool(selected_agent)
    return result


def add_live_jobs(result, name, root, units, in_project, home_names):
    waiting = []
    for unit in sorted(units):
        ident = unit.removeprefix("roadside-queue-").removesuffix(".service")
        if not JOB_ID.fullmatch(ident):
            continue
        job = local_json(root / ident / "job.json")
        if not job or job.get("unit") != unit or job.get("id") != ident:
            continue
        if not valid_pin(job) or not in_project(job):
            continue
        state, kind = job.get("state"), job.get("kind")
        if state == "queued" and isinstance(kind, str):
            waiting.append(job)
            continue
        if (state == "walking" and kind == "walk") or (state == "running" and running_playtest_verify(job)):
            lane = "playtest"
        elif state == "running" and kind in ("walk", "build", "check", "gate", "test", "verify"):
            lane = "build"
        else:
            continue
        execution = job.get("execution_home")
        actual = home_names.get(execution, name) if isinstance(execution, str) else name
        result[lane].append((actual, job))
    now = time.time()
    waiting.sort(key=lambda job: rank(job, now) if "submitted" in job else (False, 0, 0), reverse=True)
    result["waiting"].extend((name, job) for job in waiting)
