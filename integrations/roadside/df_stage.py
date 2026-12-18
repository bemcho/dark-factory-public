"""Queue checks and stage reviewed candidates on a linked integration branch."""
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import time

KIT = Path(__file__).resolve().parent
PWQ = KIT / "pwq"
DEFAULT_PHASES = ("build", "test", "gate", "verify")
TERMINAL = {"passed", "failed", "interrupted"}
SINGLE_REASON = "integration verification runs on the shared integration branch"
LANE_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LANE_LOCKS = ("lane.lock", "submit.lock")
BUILTIN_DRIVERS = ("commands", "roadside")


class MergeConflict(RuntimeError):
    """The locked merge preflight found a conflict before touching the checkout."""

    def __init__(self, message, *, head=None, paths=()):
        super().__init__(message)
        self.head, self.paths = head, paths


def repairable_failure(phases, index):
    if (not isinstance(phases, list) or type(index) is not int
            or not 0 <= index < len(phases) or "build" not in phases):
        return False
    phase = phases[index]
    return phase in ("build", "test", "gate") or phase == "verify" and index == len(phases) - 1


def failed_batch_receipt_error(checks, phases, failure_index, head, ident, failure_state):
    """Validate the saved queue summaries through the failed phase."""
    if not isinstance(checks, list) or len(checks) != failure_index + 1:
        return "batch must record exactly the saved verification checks through failure"
    seen = set()
    for index, (check, phase) in enumerate(zip(checks, phases)):
        failed = index == failure_index
        submission = check.get("submission") if isinstance(check, dict) else None
        job_id = submission.get("id") if isinstance(submission, dict) else None
        if (not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id) or job_id in seen
                or check.get("phase") != phase or submission.get("revision") != head
                or submission.get("state") != "queued"
                or check.get("result") != dict(id=job_id, revision=head, state=failure_state if failed else "passed")
                or (failed and job_id != ident)):
            return f"batch has inconsistent saved {phase} receipt evidence"
        seen.add(job_id)
    return ""


def git_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return env


def _git(cwd, *args, check=True, pass_fds=()):
    env = git_environment()
    result = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, env=env, pass_fds=pass_fds)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result


def canonical_pwq(manifest):
    message = "recovery requires the canonical pwq helper"
    executable = manifest.get("pwq", str(PWQ))
    if not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError(message)
    try:
        canonical = PWQ.resolve(strict=True)
        configured = Path(executable).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError(message) from error
    if configured != canonical or not canonical.is_file() or not os.access(canonical, os.X_OK):
        raise ValueError(message)
    return canonical


@contextmanager
def staging_lock(integration, *, blocking=True):
    # Lock the Git directory owned by this checkout even with Git overrides in the shell.
    directory = _git(integration, "rev-parse", "--absolute-git-dir").stdout.strip()
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise RuntimeError("integration staging lock is busy") from error
        yield fd
    finally:
        os.close(fd)


def queue_home():
    home = Path(os.environ.get("ROADSIDE_QUEUE_HOME") or
                Path.home() / ".local/state/roadside-queue").expanduser().absolute()
    message = f"queue home must use a canonical path without symlinks: {home}"
    try:
        canonical = home.resolve()
    except RuntimeError as error:
        raise ValueError(message) from error
    if canonical != home:
        raise ValueError(message)
    return home


def lock_exists(directory, path):
    try:
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError(f"queue lock must be a private regular file: {path}")
    return True


def _state_directory(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ValueError(f"queue state must be a directory without symlinks: {path}")
    return True


def validate_lane(directory, home):
    """Return missing locks after checking the lane's writable state roots."""
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(f"queue home must be private and owned by the current user: {home}")
    missing = [home / name for name in LANE_LOCKS if not lock_exists(directory, home / name)]
    _state_directory(home / "target")
    # Inspect the project entries and snapshot target roots, without walking build trees.
    for name in ("cache", "snapshots"):
        root = home / name
        if _state_directory(root):
            for project in root.iterdir():
                if _state_directory(project) and name == "snapshots":
                    _state_directory(project / "target")
    return missing


def _queue(manifest, cwd, *args):
    executable = manifest.get("pwq", str(PWQ))
    env = os.environ.copy()
    if lane := manifest.get("check_lane"):
        # Use the same homes validated by the controller from each queue command's cwd.
        env["ROADSIDE_QUEUE_HOME"] = str(queue_home())
    if group := manifest.get("group"):
        env["DF_RESOURCE_GROUP"] = group
    else:
        env.pop("DF_RESOURCE_GROUP", None)
    # Submissions can prefix the action with --task NAME. Status calls start with the action.
    phase_index = 2 if args[0] == "--task" else 0
    phase = args[phase_index]
    if phase == "verify" and manifest.get("isolated_walks") is True:
        env["DF_ISOLATED_WALKS"] = "1"
    else:
        env.pop("DF_ISOLATED_WALKS", None)
    if phase == "check" and lane:
        env.pop("ROADSIDE_QUEUE_TARGET", None)
        args = (*args[:phase_index], "--lane", lane, *args[phase_index:])
    result = subprocess.run([str(executable), "-C", str(cwd), *args], cwd=cwd,
                            text=True, capture_output=True, env=env)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "pwq failed")
    try:
        receipt = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"pwq returned invalid JSON: {result.stdout.strip()}") from error
    if not isinstance(receipt, dict):
        raise RuntimeError("pwq did not return a JSON object")
    return receipt


def _entry(state, job):
    jobs = state.setdefault("jobs", {})
    name = job["name"]
    if name not in jobs:
        jobs[name] = {"phase": "check", "reason": "", "updated": int(time.time()),
                      "attempt": 0, "revision": ""}
    return jobs[name]


def _update(entry, **values):
    return {**values, "updated": int(time.time())}


def _keyed_queue(manifest, evidence):
    executable = canonical_pwq(manifest)
    if evidence.get("queue_home") != str(queue_home()):
        raise RuntimeError("queue home changed during keyed verification")
    return {**manifest, "pwq": str(executable)}


def _submit(manifest, job, entry, cwd, phase, next_phase, *, integration=False, evidence=None):
    # Worker claims pin their own checkout. Integration receipts belong
    # to the flow, or to a separate claim on the integration worktree.
    task = (manifest.get("integration_task") if integration else
            entry.get("run_name") or job.get("run_name") or job["name"])
    args = []
    if task:
        args.extend(("--task", task))
    args.append(phase)
    if integration and phase != "check":
        lane = manifest.get("lane", "")
        parallel_build = (bool(manifest.get("check_lane")) and isinstance(lane, str)
                          and re.fullmatch(r"agent[1-9][0-9]*", lane) and phase in {"build", "test", "gate"}
                          and _git(cwd, "symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
                          == f"integration-{lane}")
        if not parallel_build:
            args.extend(("--single", SINGLE_REASON))
    key = evidence.get("submission_key") if evidence is not None else None
    if key:
        manifest = _keyed_queue(manifest, evidence)
        args.extend(("--submission-key", key))
    receipt = _queue(manifest, cwd, *args)
    if evidence is not None and not key:
        evidence["submission"] = {key: receipt.get(key) for key in ("id", "revision", "state")}
    ident = receipt.get("id")
    revision = receipt.get("revision")
    if not isinstance(ident, str) or not ident or not isinstance(revision, str) or not revision:
        raise RuntimeError("pwq submission did not return an id and pinned revision")
    if entry.get("revision") and revision != entry["revision"]:
        raise RuntimeError("pwq pinned a different revision than the reviewed candidate")
    if key:
        if ident != key or receipt.get("submission_key") != key:
            raise RuntimeError("pwq returned a different verification submission key")
        # A recovered job may have progressed. Only status supplies its result.
        evidence["submission"] = {"id": ident, "revision": revision, "state": "queued"}
    from dark_factory.work_queue import queued_wait
    return _update(entry, phase=next_phase, reason="", job_id=ident, revision=revision,
                   queue_cwd=str(Path(cwd).resolve()), queue_wait_reason=queued_wait(receipt))


def _poll(manifest, entry, failure_phase, *, evidence=None):
    ident = entry.get("job_id")
    if not ident:
        raise RuntimeError("queue polling state has no durable job id")
    key = evidence.get("submission_key") if evidence is not None else None
    if key:
        manifest = _keyed_queue(manifest, evidence)
    data = _queue(manifest, entry.get("queue_cwd", "."), "status", ident)
    if key and (ident != key or data.get("submission_key") != key):
        raise RuntimeError("pwq status returned a different verification submission key")
    if evidence is not None and (data.get("state") in TERMINAL or data.get("id") != ident):
        evidence["result"] = {key: data.get(key) for key in ("id", "revision", "state")}
    if data.get("id") != ident:
        raise RuntimeError("pwq status returned a different job id")
    if data.get("state") not in TERMINAL:
        from dark_factory.work_queue import queued_wait
        if data.get("revision") == entry.get("revision"):
            reason = queued_wait(data)
            if reason != entry.get("queue_wait_reason", ""):
                return {"queue_wait_reason": reason}
        return None
    if (failure_phase == "repair" and entry.get("plan_origin")
            and data.get("revision") != entry.get("revision")):
        raise RuntimeError("pwq completed a different pinned revision")
    if data.get("state") != "passed":
        return _update(entry, phase=failure_phase, queue_wait_reason="",
                       reason=f"pwq {data.get('state')}: {data.get('error', '')}".strip())
    if data.get("revision") != entry.get("revision"):
        raise RuntimeError("pwq completed a different pinned revision")
    return data


def candidate_check(manifest, entry, checkout, run, task):
    """Read the actual completed branch check for this candidate and task claim."""
    ident = entry.get("job_id")
    revision = entry.get("revision")
    if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident):
        raise RuntimeError("candidate check has no valid pinned job ID")
    if (not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision)
            or entry.get("queue_cwd") != str(checkout)):
        raise RuntimeError("candidate check has no matching pinned revision and checkout")
    data = _queue(manifest, checkout, "status", ident)
    link = {"run_dir": str(run / "run"), "task_id": task, "attempt_id": f"{task}-attempt-1"}
    expected = {"id": ident, "revision": revision, "checkout": str(checkout), "kind": "check",
                "state": "passed", "task_link": link}
    if (any(data.get(key) != value for key, value in expected.items())
            or type(data.get("exit_code")) is not int or data["exit_code"] != 0):
        raise RuntimeError(f"candidate check {ident} does not prove a successful check of this pinned branch and task")
    if data.get("driver") not in BUILTIN_DRIVERS:
        raise RuntimeError(f"candidate check {ident} has no supported task-linked driver")
    directory = data.get("job")
    if (not isinstance(directory, str) or not Path(directory).is_absolute() or Path(directory).name != ident
            or data.get("log") != str(Path(directory) / "run.log")):
        raise RuntimeError(f"candidate check {ident} has invalid receipt or log paths")
    return data


def candidate_check_summary(manifest, data, task):
    executable = manifest.get("pwq", str(PWQ))
    fields = ("id", "revision", "checkout", "kind", "state", "exit_code", "task_link", "log")
    summary = {key: data[key] for key in fields}
    summary["scope"] = "candidate branch check for the pinned source checkout and revision"
    summary["receipt"] = str(Path(data["job"]) / "job.json")
    summary["queue_command"] = shlex.join([executable, "-C", data["checkout"], "--task", task, "check"])
    summary["receipt_command"] = shlex.join([executable, "-C", data["checkout"], "status", data["id"]])
    summary["driver"] = data.get("driver")
    if data.get("driver") == "roadside":
        summary["scope"] += "; formatting, Clippy, and test-target type checking"
    elif data.get("driver") == "commands":
        # The receipt retains the project configuration that the lane actually ran.
        phases = data.get("phases")
        chain = {}
        phase = "check"
        while phase is not None:
            config = phases.get(phase) if isinstance(phases, dict) and isinstance(phase, str) else None
            commands = config.get("run") if isinstance(config, dict) else None
            if (not isinstance(commands, list) or not commands
                    or not all(isinstance(command, str) and command.strip() for command in commands)
                    or phase in chain):
                raise RuntimeError(f"candidate check {data['id']} has invalid command metadata")
            chain[phase] = commands
            phase = config.get("needs")
        summary["commands_in_execution_order"] = [
            {"phase": name, "run": commands} for name, commands in reversed(chain.items())
        ]
    return summary


def _integration(manifest):
    value = manifest.get("integration")
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("manifest integration must be an absolute linked checkout")
    path = Path(value).resolve(strict=True)
    top = Path(_git(path, "rev-parse", "--show-toplevel").stdout.strip()).resolve()
    if top != path:
        raise ValueError("integration must name the linked checkout root")
    git_dir, common = _git(path, "rev-parse", "--path-format=absolute",
                           "--git-dir", "--git-common-dir").stdout.splitlines()
    if Path(git_dir).resolve() == Path(common).resolve():
        raise ValueError("integration must be a linked Git worktree")
    branch = _git(path, "branch", "--show-current").stdout.strip()
    if branch in {"main", "master"}:
        raise ValueError("refusing to stage on main or master")
    dirty = _git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all").stdout
    if dirty:
        raise ValueError("integration checkout must be clean before staging")
    return path, Path(git_dir).resolve()


def _branch_head(integration, branch):
    if not branch:
        raise RuntimeError("integration branch changed")
    ref = f"refs/heads/{branch}"
    head, tip = _git(integration, "rev-parse", "HEAD", ref).stdout.splitlines()
    if _git(integration, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != ref:
        raise RuntimeError("integration branch changed")
    if head != tip:
        raise RuntimeError("integration checkout moved")
    return head


def integration_head(manifest, branch):
    integration, _ = _integration(manifest)
    return _branch_head(integration, branch)


def local_main_pins(integration, branch):
    head = _branch_head(integration, branch)
    refs = _git(integration, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/main")
    if refs.stderr:
        raise RuntimeError(refs.stderr.strip())
    main = dict(line.split() for line in refs.stdout.splitlines()).get("refs/heads/main", "")
    if main and _git(integration, "rev-parse", "--verify", f"{main}^{{commit}}").stdout.strip() != main:
        raise RuntimeError("local main does not point to a commit")
    return head, main


def require_sync_checkout(integration, branch, lock_fd):
    directory = Path(_git(integration, "rev-parse", "--absolute-git-dir").stdout.strip())
    if not os.path.samestat(directory.stat(), os.fstat(lock_fd)):
        raise RuntimeError("integration checkout changed while locking")
    worktrees = _git(integration, "worktree", "list", "--porcelain", "-z").stdout.split("\0")
    if worktrees.count(f"branch refs/heads/{branch}") != 1:
        raise RuntimeError(f"use a single linked checkout of {branch}")
    markers = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
               "sequencer", "BISECT_LOG", "index.lock", "HEAD.lock")
    if any((directory / marker).exists() for marker in markers):
        raise RuntimeError("finish the active Git operation on the integration checkout")
    status = _git(integration, "--no-optional-locks", "status", "--porcelain",
                  "--untracked-files=all", "--ignore-submodules=none")
    if status.stdout or status.stderr:
        raise RuntimeError("inspect and clean the integration checkout")
    tracked = _git(integration, "ls-files", "-v", "-z").stdout.split("\0")
    if any(entry.startswith("S ") or entry[:1].islower() for entry in tracked):
        raise RuntimeError("inspect sparse or assume-unchanged files in the integration checkout")


def _ancestor(integration, older, newer):
    result = _git(integration, "merge-base", "--is-ancestor", older, newer, check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip() or "cannot determine integration ancestry")
    return result.returncode == 0


def reviewed_sync(integration, head, main, resolution):
    """Accept only the exact supervisor-pinned commit for this conflict."""
    if (resolution["head"], resolution["main"]) != (head, main):
        raise MergeConflict("stale sync resolution; review the current integration and main tips")
    revision = resolution["revision"]
    commit = _git(integration, "rev-parse", "--verify", f"{revision}^{{commit}}").stdout.strip()
    if commit != revision or not all(_ancestor(integration, tip, revision) for tip in (head, main)):
        raise MergeConflict("sync resolution must be a commit containing both pinned tips")
    return revision


def prepare_local_main(integration, head, main):
    if not main or head == main or _ancestor(integration, main, head):
        return head
    check = _git(integration, "merge-tree", "--write-tree", head, main, check=False)
    if check.returncode == 1:
        raise MergeConflict("local main conflicts with integration; ask the supervisor to reconcile the branches")
    if check.returncode:
        raise RuntimeError("local main preflight failed: " + check.stderr.strip())
    tree = check.stdout.partition("\n")[0]
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tree):
        raise RuntimeError("local main preflight did not return a tree")
    if _ancestor(integration, head, main):
        if _git(integration, "rev-parse", f"{main}^{{tree}}").stdout.strip() != tree:
            raise RuntimeError("local main tree differs from preflight")
        return main
    # Materialize the exact clean tree and both parents, then install it via
    # FF-only. Applying the plan cannot run the merge strategy a second time.
    return _git(integration, "commit-tree", tree, "-p", head, "-p", main,
                "-m", "Merge local main into integration").stdout.strip()


def apply_local_main(integration, branch, head, main, revision, *lock_fds):
    # Lock HEAD and the named ref together before touching the files. A
    # checkout switch must never redirect this transaction to another branch.
    ref = f"refs/heads/{branch}"
    with subprocess.Popen(["git", "update-ref", "--no-deref", "--stdin", "-m", "DF sync local main"],
                          cwd=integration, env=git_environment(), pass_fds=lock_fds,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as proc:
        def send(command, expected):
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
            if proc.stdout.readline().strip() != expected:
                raise RuntimeError(proc.stderr.read().strip() or "sync transaction failed")

        send("start", "start: ok")
        # Keep the local main pin stable through the checkout update.
        proc.stdin.write(f"verify refs/heads/main {main}\n")
        send(f"update {ref} {revision} {head}\nprepare", "prepare: ok")
        # Git locks HEAD implicitly when updating its referent. Check the
        # symbolic name after prepare, including switches to a same-tip ref.
        if _branch_head(integration, branch) != head:
            raise RuntimeError("integration moved before sync")
        # Closing stdin aborts the prepared transaction if checkout fails.
        _git(integration, "read-tree", "-m", "-u", head, revision, pass_fds=lock_fds)
        send("commit", "commit: ok")
    if _branch_head(integration, branch) != revision:
        raise RuntimeError("integration checkout did not reach the preflighted revision")


def stage_candidate(manifest, entry, job, *, branch=None, head=None):
    source = Path(job["cwd"]).resolve(strict=True)
    revision = entry.get("revision")
    if not revision:
        raise RuntimeError("reviewed candidate has no pinned revision")
    if entry.get("reason") != "review PASS":
        raise RuntimeError("candidate has no recorded review PASS")
    valid_revision = (isinstance(revision, str) and len(revision) in (40, 64)
                      and all(c in "0123456789abcdef" for c in revision))
    if not valid_revision:
        raise RuntimeError("reviewed candidate revision is not a full pinned Git revision")
    if _git(source, "rev-parse", "HEAD").stdout.strip() != revision:
        raise RuntimeError("candidate checkout moved after review")
    integration, git_dir = _integration(manifest)
    if _git(integration, "cat-file", "-e", f"{revision}^{{commit}}", check=False).returncode:
        raise RuntimeError("reviewed candidate is not available in the integration repository")
    with staging_lock(integration):
        if branch is None:
            branch = _git(integration, "branch", "--show-current").stdout.strip()
        previous = _branch_head(integration, branch)
        if head is not None and previous != head:
            raise RuntimeError("integration checkout moved before staging")
        # merge-tree computes the result without touching the checkout.
        check = _git(integration, "merge-tree", "--write-tree", "--name-only", "-z", previous, revision, check=False)
        if _git(source, "rev-parse", "HEAD").stdout.strip() != revision:
            raise RuntimeError("candidate checkout moved after review")
        if (_integration(manifest) != (integration, git_dir)
                or _branch_head(integration, branch) != previous):
            raise RuntimeError("integration checkout moved before staging")
        if check.returncode == 1:
            # First NUL record is the tree, followed by conflicted paths and a blank record.
            files, separator, _ = check.stdout.partition("\0\0")
            paths = files.split("\0")[1:] if separator else []
            raise MergeConflict("merge conflict in integration preflight", head=previous, paths=paths)
        if check.returncode:
            raise RuntimeError("integration preflight failed: " + check.stderr.strip())
        merged = _git(integration, "merge", "--no-ff", "--no-edit", revision, check=False)
        commit = _branch_head(integration, branch)
        if merged.returncode:
            raise RuntimeError("integration merge failed: " + merged.stderr.strip())
        if _integration(manifest) != (integration, git_dir):
            raise RuntimeError("integration checkout changed during merge")
        parents = _git(integration, "rev-list", "--parents", "-n", "1", commit).stdout.split()
        if len(parents) != 3 or parents[1:] != [previous, revision]:
            raise RuntimeError("integration did not create the expected no-ff merge commit")
        if _git(integration, "rev-parse", f"{commit}^{{tree}}").stdout.strip() != check.stdout.partition("\0")[0]:
            raise RuntimeError("integration merge tree differs from preflight")
    return integration, commit


def _matches_merge(integration, base, candidate, commit):
    parents = _git(integration, "rev-list", "--parents", "-n", "1", commit).stdout.split()
    if parents != [commit, base, candidate]:
        return False
    expected = _git(integration, "merge-tree", "--write-tree", base, candidate, check=False)
    actual = _git(integration, "rev-parse", f"{commit}^{{tree}}").stdout.strip()
    return expected.returncode == 0 and expected.stdout.partition("\n")[0] == actual


def recover_stage_tip(manifest, branch, base, candidate, *, prefix=(), allow_unchanged=False):
    """Return a proven integration tip after checking all recorded merges and the interrupted one."""
    pins = (base, candidate, *(pin for merge in prefix for pin in merge))
    if not all(isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", pin) for pin in pins):
        return None
    integration, _ = _integration(manifest)
    with staging_lock(integration) as lock_fd:
        require_sync_checkout(integration, branch, lock_fd)
        tip = _branch_head(integration, branch)
        proven = allow_unchanged if tip == base else _matches_merge(integration, base, candidate, tip)
        if not proven:
            return None
        if all(_matches_merge(integration, *merge) for merge in prefix):
            require_sync_checkout(integration, branch, lock_fd)
            if _branch_head(integration, branch) == tip:
                return tip
    return None


def landed_stage(manifest, branch, base, candidate):
    """Prove that the current integration tip is the exact staged merge."""
    tip = recover_stage_tip(manifest, branch, base, candidate)
    if tip:
        return _update({}, phase="verify", reason="", revision=tip, integration=manifest["integration"],
                       phase_index=0, job_id="")
    return None


def advance(manifest, job, state, *, evidence=None):
    """Advance one queued stage action; return partial per-job state changes."""
    entry = _entry(state, job)
    phase = entry.get("phase", "check")
    cwd = job["cwd"]
    recovery = bool(entry.get("verify_retries") or entry.get("stage_repair"))

    if phase in {"verify", "verifying"} and recovery:
        # A controller can reload the manifest after recovery was recorded.
        manifest = {**manifest, "pwq": str(canonical_pwq(manifest))}

    if phase == "check":
        checkout = Path(cwd).resolve(strict=True)
        if _git(checkout, "status", "--porcelain", "--untracked-files=all").stdout:
            raise RuntimeError("candidate checkout must be clean before queue check")
        revision = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        if entry.get("revision") and revision != entry["revision"]:
            raise RuntimeError("candidate checkout moved after its revision was pinned")
        return _submit(manifest, job, {**entry, "revision": revision}, checkout, "check", "checking")

    if phase == "checking":
        result = _poll(manifest, entry, "repair")
        if result is None:
            return {}
        if "phase" in result or "queue_wait_reason" in result:
            return result
        return _update(entry, phase="review", reason="", queue_wait_reason="")

    if phase == "stage":
        phases = manifest.get("phases", DEFAULT_PHASES)
        if not isinstance(phases, list) or not all(isinstance(item, str) and item for item in phases):
            raise ValueError("manifest phases must be a list of nonempty queue phase names")
        integration, commit = stage_candidate(manifest, entry, job, branch=state.get("target") or job.get("target"),
                                              head=state.get("stage_base"))
        return _update(entry, phase="verify", reason="", revision=commit,
                       integration=str(integration), phase_index=0, candidate_check_id=entry.get("job_id"), job_id="")

    if phase == "verify":
        integration = Path(entry["integration"]) if entry.get("integration") else _integration(manifest)[0]
        phases = manifest.get("phases", DEFAULT_PHASES)
        if not phases:
            return _update(entry, phase="verified", reason="")
        index = entry.get("phase_index", 0)
        if index >= len(phases):
            return _update(entry, phase="verified", reason="")
        with staging_lock(integration) if recovery else nullcontext():
            head = (integration_head(manifest, state["target"]) if recovery
                    else _git(integration, "rev-parse", "HEAD").stdout.strip())
            if head != entry["revision"]:
                raise RuntimeError("integration checkout moved during queued verification")
            return _submit(manifest, job, entry, integration, phases[index], "verifying",
                           integration=True, evidence=evidence)

    if phase == "verifying":
        integration = Path(entry.get("integration") or entry["queue_cwd"])
        branch = state.get("target") or job.get("target")

        def verify_head():
            head = (_branch_head(integration, branch) if branch else
                    _git(integration, "rev-parse", "HEAD").stdout.strip())
            if head != entry["revision"]:
                raise RuntimeError("integration checkout moved during queued verification")

        verify_head()
        result = _poll(manifest, entry, "blocked", evidence=evidence)
        verify_head()
        if result is None:
            return {}
        if "phase" in result or "queue_wait_reason" in result:
            return result
        index = entry.get("phase_index", 0) + 1
        phases = manifest.get("phases", DEFAULT_PHASES)
        return _update(entry, phase="verified" if index >= len(phases) else "verify",
                       reason="", phase_index=index, job_id="", queue_wait_reason="")

    if phase in {"review", "reviewing", "repair", "blocked", "verified"}:
        return {}
    raise ValueError(f"unknown staging phase: {phase}")
