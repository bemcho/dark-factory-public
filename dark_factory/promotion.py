"""Local, explicitly selected delivery adapters; no remote publication."""
from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import tempfile


GIT_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
STALE_GIT_BASE = "integration base changed or merge identity is uncertain"


def _directory_identity(root: Path) -> str:
    """Hash names, types and file contents, including empty directories."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("candidate must be an ordinary directory")
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        kind = path.lstat().st_mode
        relative = path.relative_to(root)
        if stat.S_ISDIR(kind) and path.name != ".git":
            entry = [str(relative), "directory"]
        elif stat.S_ISREG(kind) and path.name != ".git":
            contents = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    contents.update(block)
            entry = [str(relative), "file", stat.S_IMODE(kind), contents.hexdigest()]
        else:
            raise ValueError(f"unsupported candidate entry: {relative}")
        digest.update(json.dumps(entry).encode("utf-8") + b"\n")
    return digest.hexdigest()


def _git(repo: Path, *args: str) -> str:
    # Never inherit overrides that change the repository or index being checked.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=env
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or f"Git {args[0]} failed")
    return result.stdout.strip()


def identify(candidate: Path) -> str:
    """A linked Git checkout identifies its HEAD; a file directory its tree."""
    candidate = Path(candidate)
    marker = candidate / ".git"
    if marker.is_file() or marker.is_dir():
        return _git(candidate, "rev-parse", "HEAD")
    return _directory_identity(candidate)


def _receipt(record: dict, status: str, **details: str) -> dict:
    return dict(status=status, identity=record.get("identity"),
                destination=record.get("destination"), **details)


def _paths(record: dict) -> tuple[Path, Path]:
    source = Path(record["source"])
    destination = Path(record["destination"])
    for path in (source, destination):
        if not path.is_absolute() or path.is_symlink() or path.resolve() != path:
            raise ValueError("delivery paths must be absolute, canonical and not symlinks")
    if (source == destination or source in destination.parents
            or destination in source.parents):
        raise ValueError("source and destination must be separate")
    return source, destination


def _files(record: dict) -> dict:
    source, destination = _paths(record)
    if record["expected_base"] is not None:
        raise ValueError("files require a fresh version destination, not replacement")
    if destination.exists():
        if _directory_identity(destination) == record["identity"]:
            return _receipt(record, "delivered", promoted_identity=record["identity"])
        raise ValueError("destination changed since approval")
    if _directory_identity(source) != record["identity"]:
        raise ValueError("source identity changed since approval")
    if not destination.parent.is_dir():
        raise ValueError("destination parent must already exist")
    return _receipt(record, "pending")


def _git_layout(repo: Path) -> tuple[Path, Path]:
    if Path(_git(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("Git path must be the checkout root")
    return tuple(
        Path(_git(repo, "rev-parse", "--path-format=absolute", label)).resolve()
        for label in ("--git-dir", "--git-common-dir")
    )


def _git_checkouts(record: dict, *, require_target_checkout: bool = True) -> tuple[Path, Path]:
    source, destination = _paths(record)
    candidate, base = record["identity"], record["expected_base"]
    if any(not isinstance(value, str) or not GIT_OBJECT_ID.fullmatch(value)
           for value in (candidate, base)):
        raise ValueError("Git identity and expected_base must be full commit hashes")
    source_dir, source_common = _git_layout(source)
    _, destination_common = _git_layout(destination)
    if source_dir == source_common or source_common != destination_common:
        raise ValueError("candidate must be a linked task worktree in the same repository")
    branch, target_branch = record["branch"], record["target_branch"]
    if not branch or _git(source, "branch", "--show-current") != branch:
        raise ValueError("checkout is not on the approved branch")
    if require_target_checkout and (
            not target_branch or _git(destination, "branch", "--show-current") != target_branch):
        raise ValueError("checkout is not on the approved branch")
    if branch == target_branch:
        raise ValueError("task branch must differ from integration branch")
    return source, destination


def _require_quiet(*checkouts: Path) -> None:
    """Refuse a checkout with uncommitted files or an unfinished Git operation.

    Needed before a merge is written, and to call a delivery still pending. Not
    needed to verify a merge already in history: a shared destination checkout
    may hold another session's work, which verification cannot touch.
    """
    for path in checkouts:
        if _git(path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("checkout is not clean")
        git_dir, _ = _git_layout(path)
        if any((git_dir / marker).exists() for marker in
               ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer")):
            raise ValueError("checkout has an unfinished Git operation")


def _integration_merge_tree(destination: Path, record: dict) -> str:
    """Prove one merge on the target branch brought the candidate in; return its tree.

    For tasks merged together on one integration branch the merge's second
    parent is the integration branch, not the candidate, and its tree holds
    the other tasks too, so only history is checked: the merge's first parent
    descends from the approved base, the candidate is reachable from the merge
    but was not in its first parent, and the merge is on the target's own
    first-parent line.
    """
    candidate, base, merge = record["identity"], record["expected_base"], record["integration_merge"]
    if not isinstance(merge, str) or not GIT_OBJECT_ID.fullmatch(merge):
        raise ValueError("integration merge must be a full commit hash")
    parents = _git(destination, "--no-replace-objects", "rev-list", "--parents", "-n", "1", merge).split()[1:]
    if len(parents) < 2:
        raise ValueError("integration merge must be a merge commit")

    def ancestor(old: str, new: str) -> bool:
        return _git(destination, "--no-replace-objects", "merge-base", old, new) == old

    target_branch = record["target_branch"]
    # Branch validation can expand @{-N}. Require the literal approved name.
    if (not isinstance(target_branch, str) or not target_branch
            or _git(destination, "check-ref-format", "--branch", target_branch) != target_branch):
        raise ValueError("integration target must be a literal branch name")
    head = _git(destination, "show-ref", "--verify", "--hash", "refs/heads/" + target_branch)
    if not (ancestor(base, parents[0]) and ancestor(candidate, merge)
            and not ancestor(candidate, parents[0]) and ancestor(merge, head)):
        raise ValueError(STALE_GIT_BASE)
    # The merge itself, not a merge inside the merged branch, is on the target's own line.
    on_line = _git(destination, "--no-replace-objects", "rev-list", "--first-parent",
                   head, "^" + parents[0]).split()
    if merge not in on_line:
        raise ValueError(STALE_GIT_BASE)
    return _git(destination, "--no-replace-objects", "rev-parse", merge + "^{tree}")


def _exact_landing(source: Path, destination: Path, record: dict) -> bool:
    merge = record["integration_merge"]
    candidate = record["identity"]
    if not isinstance(merge, str) or not GIT_OBJECT_ID.fullmatch(merge):
        return False
    if _git(source, "--no-replace-objects", "merge-base", candidate, "HEAD") != candidate:
        return False
    parents = _git(destination, "--no-replace-objects", "rev-list", "--parents",
                   "-n", "1", merge).split()
    if parents != [merge, record["expected_base"], candidate]:
        return False
    return (_git(destination, "--no-replace-objects", "rev-parse", merge + "^{tree}")
            == _git(destination, "--no-replace-objects", "rev-parse", candidate + "^{tree}"))


def _git_inspect(record: dict) -> dict:
    historical = "integration_merge" in record
    source, destination = _git_checkouts(record, require_target_checkout=not historical)
    candidate, base = record["identity"], record["expected_base"]
    if _git(source, "rev-parse", "HEAD") != candidate:
        # A rolling integration branch may already be processing its next job.
        # Only an exact, already landed merge can stand in for the old tip.
        if not historical or not _exact_landing(source, destination, record):
            raise ValueError("candidate commit changed since review")
    if base == candidate or _git(source, "merge-base", base, candidate) != base:
        raise ValueError("candidate must descend from the exact approved base and differ from it")
    if historical:
        tree = _integration_merge_tree(destination, record)
        return _receipt(record, "delivered", promoted_identity=record["integration_merge"],
                        tree=tree, integration_merge=record["integration_merge"])
    head = _git(destination, "rev-parse", "HEAD")
    if head == base:
        _require_quiet(source, destination)
        return _receipt(record, "pending")
    parents = _git(destination, "rev-list", "--parents", "-n", "1", head).split()
    tree = _git(destination, "rev-parse", "HEAD^{tree}")
    if parents == [head, base, candidate] and tree == _git(source, "rev-parse", candidate + "^{tree}"):
        return _receipt(record, "delivered", promoted_identity=head, tree=tree)
    raise ValueError(STALE_GIT_BASE)


def verify_stale_git_base(record: dict, new_base: str, reason: str) -> None:
    """Prove the old candidate is absent from the advanced integration branch."""
    if record["adapter"] != "git" or reason != f"delivery effect uncertain: {STALE_GIT_BASE}":
        raise ValueError("Only a blocked Git base change can be re-pinned")
    source, destination = _git_checkouts(record)
    _require_quiet(source, destination)
    if not isinstance(new_base, str) or not GIT_OBJECT_ID.fullmatch(new_base):
        raise ValueError("expected_base must be a full commit hash")
    if _git(destination, "rev-parse", "HEAD") != new_base:
        raise ValueError("New base must be the current integration tip")
    if _git(destination, "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("Recovery requires complete Git ancestry")
    old_base, candidate = record["expected_base"], record["identity"]
    if (new_base == old_base
            or _git(destination, "--no-replace-objects", "merge-base", old_base, new_base) != old_base):
        raise ValueError("New base must advance the previously approved base")
    if _git(destination, "--no-replace-objects", "merge-base", candidate, new_base) == candidate:
        raise ValueError("Previously approved candidate is in the integration history")
    if _git(source, "--no-replace-objects", "merge-base", new_base, "HEAD") != new_base:
        raise ValueError("The task branch must incorporate the new integration base")


def reconcile_delivery(record: dict) -> dict:
    """Inspect only; report pending exactly at the approved initial state."""
    try:
        if record["adapter"] == "files":
            return _files(record)
        if record["adapter"] == "git":
            return _git_inspect(record)
        raise ValueError("unknown delivery adapter")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return _receipt(record, "blocked", reason=str(exc))


@contextlib.contextmanager
def _lock(path: Path):
    """Serialize cooperating promotion writers at the shared destination."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _sync_directory(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _rename_noreplace(source: Path, destination: Path):
    # POSIX rename replaces an existing empty directory. On this Linux pilot,
    # use kernel-enforced no-replace; unsupported hosts fail closed instead.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise ValueError("atomic no-replace directory publication is unavailable")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def _publish_files(record: dict):
    source, destination = _paths(record)
    staging = Path(tempfile.mkdtemp(prefix=".factory-stage-", dir=destination.parent))
    # Leave staging behind on interruption or failure for inspection.
    shutil.copytree(source, staging, dirs_exist_ok=True, symlinks=True)
    if _directory_identity(staging) != record["identity"]:
        raise ValueError("staged bytes differ from accepted identity")
    for path in staging.rglob("*"):
        if path.is_file():
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
    for path in sorted(staging.rglob("*"), reverse=True):
        if path.is_dir():
            _sync_directory(path)
    _sync_directory(staging)
    # The destination is versioned and protected by the cooperating writers' lock.
    if destination.exists() or destination.is_symlink():
        raise ValueError("destination appeared during staging")
    _rename_noreplace(staging, destination)
    _sync_directory(destination.parent)


def _merge_args(candidate: str):
    return ("merge", "--no-ff", "--no-edit", "--no-overwrite-ignore", candidate)


def _merge_authority(repo: Path, candidate: str, target_branch: str):
    """Respect the local agent guard; conservatively deny protected writes.

    A noninteractive adapter cannot satisfy an ask verdict; the operator can
    merge manually and reconcile. Away from this installation, refuse writes
    to protected branches rather than assume the operator granted permission.
    """
    protected = {"main", "master"}
    for ref in _git(repo, "for-each-ref", "--format=%(symref)", "refs/remotes").splitlines():
        if ref.startswith("refs/remotes/"):
            protected.add(ref.split("/", 3)[-1])
    guard = Path.home() / "Projects/agentic/agentic-tooling/git/vcs-write-guard/guard.py"
    if guard.is_file():
        try:
            policy = runpy.run_path(str(guard))
            command = shlex.join(["git", "-C", str(repo), *_merge_args(candidate)])
            verdict = policy["decide"](command, str(repo))
        except Exception as error:
            raise ValueError(f"cannot establish Git authority: {error}") from error
        if verdict is not None and verdict[0] != "allow":
            raise ValueError(verdict[1])
        # The guard's None verdict means it permits the exact invocation.
        # Its protected-branch classification can be narrower than ours.
        if target_branch in protected - {"main", "master"} and verdict is None:
            if target_branch not in policy.get("protected", lambda repo: set())(str(repo)):
                raise ValueError("protected remote default requires operator merge")
    elif target_branch in protected:
        raise ValueError("protected target requires a separately authorized operator merge")


def stage_delivery(record: dict) -> dict:
    """Promote only a matching approved candidate; idempotent after interruption."""
    initial = reconcile_delivery(record)
    if initial["status"] != "pending":
        return initial
    try:
        _, destination = _paths(record)
        if record["adapter"] == "files":
            lock_path = destination.parent / f".{destination.name}.factory.lock"
        else:
            _, common = _git_layout(destination)
            lock_path = common / "factory-promotion.lock"
        with _lock(lock_path):
            receipt = reconcile_delivery(record)
            if receipt["status"] != "pending":
                return receipt
            if record["adapter"] == "files":
                _publish_files(record)
            else:
                _merge_authority(destination, record["identity"], record["target_branch"])
                _git(destination, *_merge_args(record["identity"]))
            result = reconcile_delivery(record)
            if result["status"] != "delivered":
                return _receipt(record, "blocked", reason="publication not verified; inspect destination")
            return result
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return _receipt(record, "blocked", reason=str(exc))


def _verify_git_receipt(record: dict) -> bool:
    """Prove a pinned merge in target history without needing the old checkout."""
    destination = Path(record["destination"])
    if not destination.is_absolute() or destination.resolve() != destination:
        return False
    _git_layout(destination)
    candidate, base = record["identity"], record["expected_base"]
    merge, tree = record["promoted_identity"], record["tree"]
    if "integration_merge" in record:
        return (merge == record["integration_merge"] and candidate != base
                and tree == _integration_merge_tree(destination, record))
    if any(not isinstance(value, str) or not GIT_OBJECT_ID.fullmatch(value)
           for value in (candidate, base, merge, tree)) or candidate == base:
        return False
    target = "refs/heads/" + record["target_branch"]
    _git(destination, "check-ref-format", target)
    head = _git(destination, "rev-parse", "--verify", target)
    parents = _git(destination, "--no-replace-objects", "rev-list", "--parents",
                   "-n", "1", merge).split()
    actual_tree = _git(destination, "--no-replace-objects", "rev-parse", merge + "^{tree}")
    candidate_tree = _git(destination, "--no-replace-objects", "rev-parse", candidate + "^{tree}")
    if parents != [merge, base, candidate] or tree != actual_tree or tree != candidate_tree:
        return False
    _git(destination, "--no-replace-objects", "merge-base", "--is-ancestor", merge, head)
    return True


def verify_delivery(record: dict) -> bool:
    """Recheck a delivery receipt, or reconcile an operation without a receipt."""
    if record.get("adapter") == "git" and "promoted_identity" in record:
        try:
            return _verify_git_receipt(record)
        except (KeyError, TypeError, ValueError, OSError):
            return False
    return verify_staged_delivery(record)


def verify_staged_delivery(record: dict) -> bool:
    """Verify the exact live destination before persisting a new receipt."""
    actual = reconcile_delivery(record)
    return actual["status"] == "delivered" and all(
        key not in record or record[key] == actual.get(key)
        for key in ("promoted_identity", "tree")
    )
