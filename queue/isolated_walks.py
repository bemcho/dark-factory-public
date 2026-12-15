"""Prepare private command-driver playtests while the build lane is held."""
from contextlib import ExitStack, contextmanager
import fcntl
import filecmp
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


FACTORY = Path(__file__).resolve().parents[1]
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SCRATCH_NAME = re.compile(r"playtest-[a-z0-9_]+")
RECEIPT_NAME = re.compile(r"[0-9a-f]{32}")
LEASE_MARKER = ".pwq-scratch-lease-v1"


def retained_evidence(job, directory, patterns):
    """Leave scratch with evidence that was never published to the job outputs."""
    tree, out = directory / "tree", job / "out"
    if tree.is_symlink():
        return False
    for pattern in patterns:
        if not isinstance(pattern, str) or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            return False
        pattern = pattern.rstrip("/")
        if pattern.endswith("**"):
            pattern += "/*"
        for source in tree.glob(pattern):
            if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(tree):
                continue
            target = out / source.relative_to(tree)
            if target.resolve(strict=True) != target or not filecmp.cmp(source, target, shallow=False):
                return False
    return True


def remove_scratch(job, name, patterns):
    if not SCRATCH_NAME.fullmatch(name) or not shutil.rmtree.avoids_symlink_attacks:
        return False
    try:
        with ExitStack() as opened:
            job_fd = open_directory(job, opened)
            fd = open_directory(Path(name), opened, dir_fd=job_fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                return False
            marker = os.stat(LEASE_MARKER, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(marker.st_mode) or marker.st_uid != os.getuid()
                    or marker.st_size != 0 or marker.st_nlink != 1):
                return False
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.stat(name, dir_fd=job_fd, follow_symlinks=False)
            if not os.path.samestat(info, current) or not retained_evidence(job, job / name, patterns):
                return False
            shutil.rmtree(name, dir_fd=job_fd)
            return True
    except (OSError, RuntimeError, ValueError):
        return False


@contextmanager
def leased_scratch(job, patterns):
    directory = Path(tempfile.mkdtemp(prefix="playtest-", dir=job))
    with ExitStack() as opened:
        fd = open_directory(directory, opened)
        fcntl.flock(fd, fcntl.LOCK_SH)
        marker = os.open(LEASE_MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
        os.close(marker)
        try:
            yield directory, fd
        finally:
            # Close this copy without explicitly unlocking the descriptor inherited by readers.
            opened.close()
            remove_scratch(job, directory.name, patterns)


def reclaim_job(job):
    if not RECEIPT_NAME.fullmatch(job.name) or job.is_symlink() or (job / "job.json").is_symlink():
        return 0
    try:
        names = [marker.parent.name for marker in job.glob(f"playtest-*/{LEASE_MARKER}")]
        if not names:
            return 0
        data = json.loads((job / "job.json").read_text())
    except (OSError, ValueError):
        return 0
    if (not isinstance(data, dict) or data.get("id") != job.name or data.get("isolated_walks") is not True
            or data.get("driver") != "commands" or data.get("kind") != "verify"):
        return 0
    phases = data.get("phases")
    verify = phases.get("verify") if isinstance(phases, dict) else None
    patterns = verify.get("keep", []) if isinstance(verify, dict) else None
    if not isinstance(patterns, list):
        return 0
    return sum(remove_scratch(job, name, patterns) for name in names)


def reclaim_abandoned(homes):
    jobs = {marker.parent.parent for home in homes for marker in home.glob(f"*/playtest-*/{LEASE_MARKER}")}
    return sum(reclaim_job(job) for job in jobs)


def validate_path(path):
    if not path.parts or path.is_absolute() or any(part.lower() in {"..", ".git"} for part in path.parts):
        raise ValueError(f"isolated walks require a path inside the tree without .git: {path}")


def artifact_paths(artifacts):
    if not artifacts or any(path.rsplit("/", 1)[-1] in {"", "."} or any(char in path for char in "*?[]")
                            for path in artifacts):
        raise ValueError("DF_ISOLATED_WALKS requires explicit file paths in build.keep (including the binaries)")
    paths = list(dict.fromkeys(Path(path) for path in artifacts))
    for path in paths:
        validate_path(path)
    return paths


def open_directory(path, opened, *, dir_fd=None):
    parts = path.parts
    if path.is_absolute():
        dir_fd = os.open(path.anchor, DIRECTORY_FLAGS)
        opened.callback(os.close, dir_fd)
        parts = parts[1:]
    for part in parts:
        dir_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=dir_fd)
        opened.callback(os.close, dir_fd)
    return dir_fd


def git_output(tree, fds, *args):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=tree, pass_fds=fds)


def require_pinned_checkout(tree, revision, fds, when):
    if (git_output(tree, fds, "rev-parse", "HEAD").strip().decode("ascii") != revision
            or git_output(tree, fds, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none")):
        raise ValueError(f"isolated walks require an unchanged pinned checkout {when} build: {tree}")


def clear_artifacts(tree, revision, paths, fds):
    """Unlink only declared disposable outputs in the exclusively held snapshot."""
    with ExitStack() as opened:
        root_fd = open_directory(tree, opened)
        require_pinned_checkout(tree, revision, fds, "before")
        tracked = set(git_output(tree, fds, "ls-files", "--cached", "-z").split(b"\0"))
        existing = []
        for path in paths:
            prefix = os.fsencode(path) + b"/"
            if (any(os.fsencode(part) in tracked for part in (path, *path.parents))
                    or any(name.startswith(prefix) for name in tracked)):
                raise ValueError(f"isolated walks cannot clear a tracked path in build.keep: {path}")
            try:
                parent_fd = open_directory(path.parent, opened, dir_fd=root_fd)
                mode = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                continue
            except OSError as err:
                raise ValueError(
                    f"isolated walks require directories without symlinks for build.keep: {path}: {err}"
                ) from err
            if not stat.S_ISREG(mode):
                raise ValueError(f"isolated walks require a regular file in build.keep: {path}")
            existing.append((parent_fd, path))

        # Prefix ./ so names starting with a colon stay literal Git paths.
        names = {path: os.fsencode(f"./{path}") for path in paths}
        ignored = subprocess.run(["git", "--no-optional-locks", "check-ignore", "-z", "--stdin"],
                                 cwd=tree, pass_fds=fds, stdout=subprocess.PIPE,
                                 input=b"\0".join(names.values()) + b"\0")
        if ignored.returncode not in (0, 1):
            ignored.check_returncode()
        matches = set(ignored.stdout.split(b"\0"))
        for path, name in names.items():
            if name not in matches:
                raise ValueError(f"isolated walks require a Git-ignored path in build.keep: {path}")
        for parent_fd, path in existing:
            os.unlink(path.name, dir_fd=parent_fd)


def copy_file(tree, private, path):
    validate_path(path)
    target = private / path
    if target.exists():
        raise ValueError(f"isolated walk artifact overlaps a file in the pinned tree: {path}")

    # Open relative to directory descriptors so neither a file nor an ancestor
    # can redirect the copy through a symlink between checking and opening.
    with ExitStack() as opened:
        fd = os.open(tree, DIRECTORY_FLAGS)
        opened.callback(os.close, fd)
        try:
            fd = open_directory(path.parent, opened, dir_fd=fd)
        except OSError as err:
            raise ValueError(f"isolated walks require a directory without symlinks: {tree / path.parent}: {err}") from err
        try:
            file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError as err:
            raise ValueError(f"isolated walks require a regular file: {tree / path}: {err}") from err
        with os.fdopen(file_fd, "rb") as source:
            mode = os.fstat(source.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError(f"isolated walks require a regular file: {tree / path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as copy:
                shutil.copyfileobj(source, copy)
                os.fchmod(copy.fileno(), mode & 0o777)
    return mode


def stage(tree, directory, revision, artifacts, fds):
    require_pinned_checkout(tree, revision, fds, "after")

    private = directory / "tree"
    private.mkdir()
    # Copy the committed file list from the checkout so filters such as LFS
    # contribute the materialized assets. Leave ignored build outputs behind.
    for entry in git_output(tree, fds, "ls-tree", "-rz", revision).split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        mode = metadata.split()[0]
        if mode not in (b"100644", b"100755"):
            raise ValueError(f"isolated walks cannot copy a symlink or submodule: {os.fsdecode(name)}")
        copy_file(tree, private, Path(os.fsdecode(name)))

    modes = [copy_file(tree, private, path) for path in artifacts]
    if not any(mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH) for mode in modes):
        raise ValueError("isolated walks require an executable in build.keep")
    return private


def environment(env, tree):
    private = {key: value for key, value in env.items() if not key.startswith("GIT_")}
    for key in ("DF_ISOLATED_WALKS", "PWQ_LANE_FD", "ROADSIDE_WALK_OUT", "OLDPWD",
                "DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XAUTHORITY"):
        private.pop(key, None)

    # Resolve the shared walker and its tools before replacing HOME.
    home = Path(env.get("HOME") or Path.home())
    private["DF_FACTORY"] = env.get("DF_FACTORY") or str(FACTORY)
    private["XLIB_PYTHON"] = env.get("XLIB_PYTHON") or str(home / ".cache/agentic-xlib-venv/bin/python")
    x11 = home / ".local/share/dark-factory/x11-app-screenshot"
    if not env.get("X11_APP_SCREENSHOT") and x11.is_dir():
        private["X11_APP_SCREENSHOT"] = str(x11)

    directory = tree.parent
    private.update(PWQ_TREE=str(tree), PWD=str(tree), BEVY_ASSET_ROOT=str(tree),
                   GIT_CEILING_DIRECTORIES=str(directory), PYTHONDONTWRITEBYTECODE="1",
                   CARGO_TARGET_DIR=str(tree / "target"), CARGO_BUILD_BUILD_DIR=str(tree / "target"))
    for key, name in (("HOME", "home"), ("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                      ("XDG_CACHE_HOME", "cache"), ("TMPDIR", "tmp"), ("PWQ_CACHE", "pwq-cache"),
                      ("CARGO_HOME", "cargo")):
        path = directory / name
        path.mkdir()
        private[key] = str(path)
    # The walker uses these directories for host-wide GPU locks and DF's resource ledger.
    private["XDG_RUNTIME_DIR"] = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    private["XDG_STATE_HOME"] = env["XDG_STATE_HOME"]  # Pinned by the queue before HOME changed.
    return private
