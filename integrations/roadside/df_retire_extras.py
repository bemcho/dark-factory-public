"""Recognize disposable Python bytecode and back up worktree-local settings."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import MAGIC_NUMBER
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


CONFIGS = {".codex/config.toml", ".claude/settings.local.json"}
CACHE_TAG = re.escape(sys.implementation.cache_tag or "")
CACHE_NAME = re.compile(rf"(.+?)(\.?){CACHE_TAG}(?:\.opt-[1-9][0-9]*)?\.pyc")
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Extra:
    path: str
    signature: tuple
    config_digest: bytes | None = None


@dataclass(frozen=True)
class ExtrasPlan:
    files: tuple[Extra, ...]

    @property
    def paths(self):
        return tuple(extra.path for extra in self.files)

    @property
    def config_paths(self):
        return tuple(extra.path for extra in self.files if extra.config_digest is not None)

    @property
    def summary(self):
        configs = len(self.config_paths)
        return f"{len(self.files) - configs} Python bytecode files, {configs} local configuration files"


def git_files(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    result = subprocess.run(
        ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "-z", *args),
        cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True,
    )
    return tuple(map(os.fsdecode, filter(None, result.stdout.split(b"\0"))))


def signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_nlink,
            info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def directory(root, *, private=False):
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError(f"noncanonical directory: {root}")
    fd = os.open(root, DIRECTORY_FLAGS)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError(f"backup directory must be owned and private: {root}")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def source_file(root_fd, path):
    parts = Path(path).parts
    parent_fd = os.dup(root_fd)
    device = os.fstat(root_fd).st_dev
    try:
        for directory_name in parts[:-1]:
            child_fd = os.open(directory_name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = child_fd
            if os.fstat(parent_fd).st_dev != device:
                raise ValueError(f"ignored path crosses filesystem: {path!r}")
        info = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device:
            raise ValueError(f"unsafe ignored file: {path!r}")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as stream:
            identity = signature(info)
            if signature(os.fstat(stream.fileno())) != identity:
                raise ValueError(f"ignored file changed before opening: {path!r}")
            yield stream, identity
            if signature(os.fstat(stream.fileno())) != identity:
                raise ValueError(f"ignored file changed during inspection: {path!r}")
    finally:
        os.close(parent_fd)


def cache_source(path):
    if Path(path).parent.name != "__pycache__" or not CACHE_TAG:
        return None
    match = CACHE_NAME.fullmatch(Path(path).name)
    if match is None:
        return None
    stem, dot = match.groups()
    return str(Path(path).parent.parent / (stem + ".py" if dot else stem))


def hash_and_copy(source, destination=None):
    digest = sha256()
    for chunk in iter(lambda: source.read(64 * 1024), b""):
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return digest.digest()


def inspect_extras(path: Path, *, ignored=None) -> ExtrasPlan:
    """Return a snapshot of safe ignored files, or raise ValueError on unsafe contents."""
    try:
        entries = git_files(path, "--others", "--ignored", "--exclude-standard") if ignored is None else ignored
        return _inspect_extras(path, sorted(set(entries)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise ValueError(f"cannot inspect ignored files: {error}") from error


def _inspect_extras(path, entries):
    result = []
    with directory(path) as root_fd:
        tracked = None
        for name in entries:
            relative = Path(name)
            if relative.is_absolute() or relative.as_posix() != name or ".." in relative.parts:
                raise ValueError(f"unsafe ignored path: {name!r}")
            if name in CONFIGS:
                with source_file(root_fd, name) as (stream, identity):
                    result.append(Extra(name, identity, hash_and_copy(stream)))
                continue
            source = cache_source(name)
            if source is None:
                raise ValueError(f"unsupported ignored path: {name!r}")
            if tracked is None:
                tracked = set(git_files(path, "--cached"))
            if source not in tracked:
                raise ValueError(f"ignored bytecode has no tracked source: {name!r}")
            with source_file(root_fd, name) as (stream, identity):
                header = stream.read(16)
                if (len(header) != 16 or identity[2] <= 16 or header[:4] != MAGIC_NUMBER
                        or int.from_bytes(header[4:8], "little") not in (0, 1, 3)):
                    raise ValueError(f"unrecognized Python bytecode: {name!r}")
                result.append(Extra(name, identity))
    return ExtrasPlan(tuple(result))


def preserve_extras(path: Path, plan: ExtrasPlan, destination: Path):
    """Copy the observed settings to a new private location outside the worktree."""
    if not plan.config_paths:
        return
    try:
        _preserve_extras(path, plan, destination)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"cannot preserve worktree settings: {error}") from error


def _preserve_extras(path, plan, destination):
    if not destination.is_absolute() or destination.resolve() != destination or destination.is_relative_to(path):
        raise ValueError("the settings backup must be outside the worktree")
    with directory(path) as root_fd, directory(destination.parent, private=True) as parent_fd:
        os.mkdir(destination.name, mode=0o700, dir_fd=parent_fd)
        try:
            backup_fd = os.open(destination.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                for extra in plan.files:
                    if extra.config_digest is not None:
                        copy_config(root_fd, backup_fd, extra)
                os.fsync(backup_fd)
            finally:
                os.close(backup_fd)
            os.fsync(parent_fd)
        except BaseException:
            shutil.rmtree(destination.name, dir_fd=parent_fd)
            raise


def copy_config(root_fd, backup_fd, extra):
    if extra.path not in CONFIGS:
        raise ValueError(f"unsupported configuration path: {extra.path!r}")
    folder, filename = Path(extra.path).parts
    with source_file(root_fd, extra.path) as (source, identity):
        if identity != extra.signature:
            raise ValueError(f"local configuration changed: {extra.path!r}")
        os.mkdir(folder, mode=0o700, dir_fd=backup_fd)
        folder_fd = os.open(folder, DIRECTORY_FLAGS, dir_fd=backup_fd)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(filename, flags, mode=0o600, dir_fd=folder_fd)
            with os.fdopen(fd, "wb") as target:
                if hash_and_copy(source, target) != extra.config_digest:
                    raise ValueError(f"local configuration changed: {extra.path!r}")
                target.flush()
                os.fsync(target.fileno())
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)
