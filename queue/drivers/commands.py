"""Declarative shell phases from a project's committed pwq.json."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from threading import Lock

import cargo_cache
import isolated_walks
from lane_support import lane_fds, save

ENV_NAMES = ("ROADSIDE_QUEUE_JOBS", *cargo_cache.ENV_NAMES)
CARGO_SHIM = Path(__file__).resolve().with_name("locked_cargo.py")
LOG_LOCK = Lock()
VERIFY_SUMMARY_LIMIT = 8
VERIFY_ERROR_LIMIT = 120
VERIFY_TAIL_BYTES = 8192
VERIFY_TAIL_LINES = 6
VERIFY_TAIL_LINE_LIMIT = 240
WALK_DIAGNOSTIC_PREFIX = "PWQ_WALK_DIAGNOSTIC "
ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DEFAULT_WALK_SLOTS = 3
MAX_WALK_SLOTS = 8
PHASES = {
    "check": "fast static proof",
    "test": "selected tests",
    "gate": "everything a merge needs",
    "build": "produce the runnable artifact",
    "verify": "verify the user-visible outcome and retain evidence",
}


def keys(obj, allowed, label):
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    for key in obj:
        if key not in allowed:
            raise ValueError(f"unknown {label} key: {key}")


def strings(value, label):
    if not isinstance(value, list) or not all(isinstance(item, str) and item and "\0" not in item for item in value):
        raise ValueError(f"{label} must be a list of nonempty strings")


def has_cargo_token(command):
    words = shlex.shlex(command, posix=True, punctuation_chars=True)
    words.commenters = ""  # A hash inside a shell word does not begin a comment.
    words.whitespace_split = True
    try:
        return any(word.rsplit("/", 1)[-1] == "cargo" for word in words)
    except ValueError:
        # Leave shell syntax beyond this token check to /bin/sh.
        return False


def validate_walk_groups(phase):
    slots = phase.get("walk_slots", DEFAULT_WALK_SLOTS)
    if type(slots) is not int or not 1 <= slots <= MAX_WALK_SLOTS:
        raise ValueError(f"verify.walk_slots must be an integer from 1 to {MAX_WALK_SLOTS}")
    if "gpu_target" not in phase and "walk_groups" not in phase:
        if "walk_slots" in phase:
            raise ValueError("verify.walk_slots requires verify.gpu_target and verify.walk_groups")
        return
    if "gpu_target" not in phase or "walk_groups" not in phase:
        raise ValueError("verify.gpu_target and verify.walk_groups must be specified together")

    target = phase["gpu_target"]
    if type(target) is not int or target != 90:
        raise ValueError("verify.gpu_target must be the integer 90")

    groups = phase["walk_groups"]
    if not isinstance(groups, list) or not groups:
        raise ValueError("verify.walk_groups must be a nonempty list")
    count = len(phase["run"])
    next_first = 0
    for group in groups:
        if not isinstance(group, list) or len(group) != 2 or any(type(index) is not int for index in group):
            raise ValueError("verify.walk_groups entries must be [first, last] integer ranges")
        first, last = group
        if first != next_first or not first <= last < count:
            raise ValueError("verify.walk_groups must partition verify.run in order without gaps or overlaps")
        next_first = last + 1
    if next_first != count:
        raise ValueError("verify.walk_groups must cover all of verify.run")
    for index, command in enumerate(phase["run"]):
        if has_cargo_token(command):
            raise ValueError(f"verify.run[{index}] must not contain a Cargo token. "
                             "Run Cargo in a prerequisite phase.")


def validate_config(config):
    keys(config, {"driver", "env", "phases", "queue_only_cargo", "parallel_builds"}, "pwq.json")
    if "parallel_builds" in config and type(config["parallel_builds"]) is not bool:
        raise ValueError("parallel_builds must be a boolean")
    if "queue_only_cargo" in config and type(config["queue_only_cargo"]) is not bool:
        raise ValueError("queue_only_cargo must be a boolean")
    env = config.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("env must be an object")
    for key, value in env.items():
        if not key or "=" in key or "\0" in key or not isinstance(value, str) or "\0" in value:
            raise ValueError(f"env.{key} must be a valid environment assignment")
    phases = config.get("phases")
    keys(phases, PHASES, "phases")
    if not phases:
        raise ValueError("phases must declare at least one phase")
    for name, phase in phases.items():
        allowed = {"run", "needs", "mem_gb", "keep"}
        if name == "verify":
            allowed.update(("gpu_target", "walk_groups", "walk_slots"))
        keys(phase, allowed, name)
        strings(phase.get("run"), f"{name}.run")
        if not phase["run"]:
            raise ValueError(f"{name}.run must not be empty")
        if name == "verify":
            validate_walk_groups(phase)
        need = phase.get("needs")
        if "needs" in phase and (not isinstance(need, str) or need not in phases):
            raise ValueError(f"{name}.needs must name a declared phase: {need!r}")
        mem = phase.get("mem_gb", 0)
        if type(mem) not in (int, float) or mem < 0 or mem > sys.float_info.max or not math.isfinite(mem):
            raise ValueError(f"{name}.mem_gb must be a finite nonnegative number")
        strings(phase.get("keep", []), f"{name}.keep")
        for pattern in phase.get("keep", []):
            path = Path(pattern)
            if path.is_absolute() or ".." in path.parts or "\0" in pattern:
                raise ValueError(f"{name}.keep must stay inside the tree: {pattern}")
    for name in phases:
        seen = set()
        current = name
        while current:
            if current in seen:
                raise ValueError(f"{name}.needs contains a cycle")
            seen.add(current)
            current = phases[current].get("needs")


def actions(config):
    validate_config(config)
    return {name: help_line for name, help_line in PHASES.items() if name in config["phases"]}


def add_options(parser, action):
    parser.add_argument("command_args", nargs=argparse.REMAINDER,
                        help="after --: arguments for the phase commands")


def validate(args, config, root):
    arguments = args.command_args
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    return {"phases": config["phases"], "env": config.get("env", {}), "args": arguments}


def validate_isolated_walks(phases):
    verify = phases["verify"]
    if verify.get("needs") != "build" or not {"walk_groups", "gpu_target", "walk_slots"} <= verify.keys():
        raise ValueError("DF_ISOLATED_WALKS requires verify.needs=build, walk_groups, gpu_target and walk_slots")
    isolated_walks.artifact_paths(phases["build"].get("keep", []))


def phase_chain(data, name):
    phase = data["phases"][name]
    if "needs" in phase:
        yield from phase_chain(data, phase["needs"])
    yield name, phase


def describe(data):
    return "commands"


def memory(data):
    return max(phase.get("mem_gb", 0) for _, phase in phase_chain(data, data["kind"]))


def keep_files(tree, out, patterns, digests=None):
    for pattern in patterns:
        # A trailing ** means all files recursively, including on Python 3.11
        # where pathlib's bare ** matches only directories.
        if pattern.rstrip("/").endswith("**"):
            pattern = pattern.rstrip("/") + "/*"
        for source in tree.glob(pattern):
            if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(tree):
                continue
            target = out / source.relative_to(tree)
            if not target.resolve().is_relative_to(out) or target.is_symlink():
                raise ValueError(f"keep destination outside output folder: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if digests is not None and target.stat().st_mode & 0o111:
                with target.open("rb") as binary:
                    digests[str(target.relative_to(out))] = hashlib.file_digest(binary, "sha256").hexdigest()


def prepare(data, tree, job):
    env = dict(os.environ, **data["env"])
    env.pop("PWQ_WALK_SLOTS", None)
    home = Path(data["execution_home"]) if "execution_home" in data else job.parent
    env.update(PWQ_TREE=str(tree), PWQ_OUT=str(job / "out"),
               PWQ_CACHE=str(home / "cache" / tree.name),
               PWQ_JOBS=str(max(1, int(os.getenv("ROADSIDE_QUEUE_JOBS", "6")))))
    if limit := data.get("cpu_jobs_limit"):
        env["CARGO_BUILD_JOBS"] = str(limit)
    if (tree / "Cargo.toml").is_file():
        target = tree / "target"
        if target.is_symlink():
            raise ValueError(f"Cargo build directory must be private to the snapshot: {target}")
        env.update(CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target))
        if baseline := cargo_cache.configure(tree, env):
            data["sccache_start"] = baseline
    return env


@contextmanager
def phase_cargo_path(env, tree, job, *, grouped_verify):
    path = env.get("PATH", os.defpath)
    if grouped_verify:
        body = ("echo 'pwq: Cargo is disabled during grouped verification. "
                "Run Cargo in a prerequisite phase.' >&2\nexit 1\n")
    else:
        # Resolve relative PATH entries from the same directory as the phase shell.
        cargo = shutil.which("cargo", path=os.pathsep.join(str(tree / entry) for entry in path.split(os.pathsep)))
        if not cargo:
            yield env
            return
        command = shlex.join([sys.executable, "-B", str(CARGO_SHIM), cargo])
        body = f'exec {command} "$@"\n'

    with tempfile.TemporaryDirectory(prefix="cargo-", dir=job) as directory:
        launcher = Path(directory) / "cargo"
        launcher.write_text("#!/bin/sh\n" + body)
        launcher.chmod(0o700)
        yield dict(env, PATH=directory + os.pathsep + path)


def log_progress(message):
    with LOG_LOCK:
        sys.stdout.write(f"== {message}\n")
        sys.stdout.flush()


def bounded_log_tail(output, start):
    fd = output.fileno()
    end = os.fstat(fd).st_size
    if end <= start:
        return []
    offset = max(start, end - VERIFY_TAIL_BYTES)
    data = os.pread(fd, end - offset, offset)
    if offset > start and os.pread(fd, 1, offset - 1) != b"\n":
        _, _, data = data.partition(b"\n")
    return data.decode("utf-8", errors="replace").splitlines()


def walk_diagnostic(line):
    try:
        fields = json.loads(line[len(WALK_DIAGNOSTIC_PREFIX):])
    except (ValueError, RecursionError):
        return {}
    if not isinstance(fields, dict):
        return {}
    evidence = {}
    pid = fields.get("game_pid")
    if type(pid) is int and 0 < pid < 2**31:
        evidence["game_pid"] = pid
    version = fields.get("python_version")
    if isinstance(version, str) and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){1,2}", version):
        evidence["python_version"] = version
    for key, suffix in (("last_capture", ".png"), ("game_log", ".log")):
        path = fields.get(key)
        if isinstance(path, str) and len(path) <= 1024 and path.isprintable() and path.endswith(suffix):
            evidence[key] = path
    exit_code = fields.get("game_exit")
    if type(exit_code) is int and -255 <= exit_code <= 255:
        evidence["game_exit"] = exit_code
    return evidence


def failure_diagnostic(error, command_index, output, start):
    evidence = {"command": command_index, "exit_code": error.returncode}
    try:
        lines = bounded_log_tail(output, start)
    except OSError:
        return evidence
    tail = []
    for line in lines:
        if line.startswith(WALK_DIAGNOSTIC_PREFIX):
            if fields := walk_diagnostic(line):
                evidence["walk"] = fields
            continue
        clean = "".join(char for char in ANSI_CSI.sub("", line) if char.isprintable())
        if clean:
            if len(clean) > VERIFY_TAIL_LINE_LIMIT:
                clean = clean[:VERIFY_TAIL_LINE_LIMIT - 1] + "…"
            tail.append(clean)
    if tail:
        evidence["output_tail"] = tail[-VERIFY_TAIL_LINES:]
    return evidence


def run_commands(commands, label, args, tree, env, fds, *, output=None, first_command=0):
    for index, command in enumerate(commands, first_command):
        log_progress(f"{label}: {command}")
        start = output.tell() if output is not None else None
        try:
            subprocess.run(["/bin/sh", "-c", command, "pwq", *args],
                           cwd=tree, env=env, check=True, pass_fds=fds, stdout=output,
                           stderr=subprocess.STDOUT if output is not None else None)
        except subprocess.CalledProcessError as error:
            if output is not None:
                error.diagnostic = failure_diagnostic(error, index, output, start)
            raise


@contextmanager
def group_output(label, path):
    with path.open("w+b") as output:
        log_progress(f"{label}: live output at {path}")
        try:
            yield output
        finally:
            # Mirror completed output for existing run.log readers. Bound the
            # copy in case a descendant is still writing to the original log.
            try:
                with path.open("rb") as source, LOG_LOCK:
                    remaining = os.fstat(source.fileno()).st_size
                    if remaining:
                        sys.stdout.write(f"== {label}: output from {path}\n")
                        sys.stdout.flush()
                        while remaining and (chunk := source.read(min(remaining, 65536))):
                            sys.stdout.buffer.write(chunk)
                            remaining -= len(chunk)
                        sys.stdout.buffer.write(b"\n")
                        sys.stdout.buffer.flush()
            except OSError as err:
                log_progress(f"{label}: could not copy output from {path}: {err}")


class GroupedVerificationError(RuntimeError):
    def __init__(self, failures, returncode, log_path):
        self.returncode = returncode
        details = [
            f"group {failure['group']} [{failure['commands'][0]},{failure['commands'][1]}] {failure['error']}"
            for failure in failures[:VERIFY_SUMMARY_LIMIT]
        ]
        if len(failures) > VERIFY_SUMMARY_LIMIT:
            details.append(f"{len(failures) - VERIFY_SUMMARY_LIMIT} more in verify_failures")
        noun = "group" if len(failures) == 1 else "groups"
        super().__init__(f"{len(failures)} verification {noun} failed. "
                         f"{' · '.join(details)}. Full log: {log_path}")


def describe_group_failure(error):
    if isinstance(error, subprocess.CalledProcessError):
        message = f"exit {error.returncode} from {error.cmd[2]}"
    else:
        message = str(error) or type(error).__name__
    message = " ".join(message.split())
    if len(message) > VERIFY_ERROR_LIMIT:
        return message[:VERIFY_ERROR_LIMIT - 1] + "…"
    return message


def effective_walk_slots(data, phase):
    requested = phase.get("walk_slots", DEFAULT_WALK_SLOTS)
    state = data.get("state_home") or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    limit = Path(state) / "dark-factory" / "walk-slots"
    try:
        value = limit.read_text().strip()
    except FileNotFoundError:
        return requested
    if not value.isdecimal() or not 1 <= int(value) <= MAX_WALK_SLOTS:
        raise ValueError(f"{limit} must be an integer from 1 to {MAX_WALK_SLOTS}")
    return min(requested, int(value))


def run_walk_groups(data, phase, tree, job, env, fds):
    groups = phase["walk_groups"]
    slots = effective_walk_slots(data, phase)
    data["effective_walk_slots"] = slots
    save(job / "job.json", data)
    log_progress(f"verify walk slots: {slots}")
    walk_env = dict(env, PWQ_GPU_TARGET=str(phase["gpu_target"]), PWQ_WALK_SLOTS=str(slots))
    if fds:
        walk_env["PWQ_LANE_FD"] = str(fds[0])

    def group_log(number):
        return job / f"verify-group-{number}.log"

    def run_group(number, first, last):
        label = f"verify group {number}/{len(groups)} [{first},{last}]"
        log_progress(f"{label}: started")
        try:
            with group_output(label, group_log(number)) as output:
                run_commands(phase["run"][first:last + 1], label, data["args"],
                             tree, walk_env, fds, output=output, first_command=first)
        except Exception as err:
            log_progress(f"{label}: failed: {err}")
            raise
        log_progress(f"{label}: passed")

    with ThreadPoolExecutor(max_workers=slots) as pool:
        futures = [pool.submit(run_group, number, first, last)
                   for number, (first, last) in enumerate(groups, 1)]
    # Join every group before reporting results. Keep receipt order independent
    # of execution order and keep the first failing group's exit status.
    failures = []
    returncode = 1
    for number, (future, bounds) in enumerate(zip(futures, groups), 1):
        try:
            future.result()
        except Exception as error:
            if not failures:
                returncode = getattr(error, "returncode", 1)
            failure = {"group": number, "commands": bounds,
                       "error": describe_group_failure(error)}
            if (path := group_log(number)).is_file():
                failure["log"] = str(path)
            if diagnostic := getattr(error, "diagnostic", None):
                failure["diagnostic"] = diagnostic
            failures.append(failure)
    if failures:
        data["verify_failures"] = failures
        raise GroupedVerificationError(failures, returncode, data["log"])


def perform(data, tree, job, record, env, *, isolated_dir=None):
    try:
        return perform_phases(data, tree, job, record, env, isolated_dir=isolated_dir)
    finally:
        cargo_cache.report(env, data.get("sccache_start"))


def perform_phases(data, tree, job, record, env, *, isolated_dir=None):
    out = Path(env["PWQ_OUT"])
    out.mkdir()
    Path(env["PWQ_CACHE"]).mkdir(parents=True, exist_ok=True)
    data["out"] = str(out)
    save(record, data)
    # Capture the lane descriptors before starting threads with fresh contexts.
    fds = lane_fds()
    artifacts = ()
    if isolated_dir is not None:
        artifacts = isolated_walks.artifact_paths(data["phases"]["build"]["keep"])
    for name, phase in phase_chain(data, data["kind"]):
        if name == "build" and artifacts:
            isolated_walks.clear_artifacts(tree, data["revision"], artifacts, fds)
        if name == "verify" and isolated_dir is not None:
            walk_tree = isolated_walks.stage(tree, isolated_dir, data["revision"], artifacts, fds)
            return walk_tree, isolated_walks.environment(env, walk_tree)
        perform_phase(data, name, phase, tree, job, env, fds)


def perform_isolated_walks(data, tree, job, env, lease):
    perform_phase(data, "verify", data["phases"]["verify"], tree, job, env, (lease,))


def perform_phase(data, name, phase, tree, job, env, fds):
    grouped_verify = name == "verify" and "walk_groups" in phase
    try:
        with phase_cargo_path(env, tree, job, grouped_verify=grouped_verify) as phase_env:
            if grouped_verify:
                run_walk_groups(data, phase, tree, job, phase_env, fds)
            else:
                run_commands(phase["run"], name, data["args"], tree, phase_env, fds)
    finally:
        digests = data.setdefault("executable_sha256", {}) if name == "build" else None
        keep_files(tree, Path(env["PWQ_OUT"]), phase.get("keep", []), digests)
