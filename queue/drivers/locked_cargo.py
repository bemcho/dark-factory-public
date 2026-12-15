"""Use the snapshot's Cargo.lock, private build directories and compact logs."""
from itertools import takewhile
import json
import os
from pathlib import Path
import re
import sys


CPU_LIMIT_ENV = "PWQ_CPU_JOBS_LIMIT"
COMPILER_COMMANDS = {
    "b", "bench", "build", "c", "check", "clippy", "d", "doc", "fix",
    "r", "run", "rustc", "rustdoc", "t", "test",
}
LOCKED_COMMANDS = COMPILER_COMMANDS | {
    "fetch", "generate-lockfile", "metadata", "package", "pkgid", "tree", "update",
}


def command_index(args):
    # Cargo accepts a rustup selector and global options before its subcommand.
    skip_value = False
    for index, arg in enumerate(args):
        if skip_value:
            skip_value = False
        elif arg in ("--color", "--config", "-C", "-Z"):
            skip_value = True
        elif arg == "--":
            break
        elif not (arg.startswith("-") or (index == 0 and arg.startswith("+"))):
            return index
    return None


def compact_options(command, options, forwarded):
    defaults = []
    # Cargo forwards quiet mode to libtest, which rejects a second quiet flag.
    harness_quiet = command in {"test", "t", "bench"} and any(
        arg in {"-q", "--quiet"} for arg in takewhile(lambda arg: arg != "--", forwarded)
    )
    # Short flags can be grouped, for example `-vv` or `-rv` (release, verbose).
    if not harness_quiet and not any(
        arg in {"--quiet", "--verbose"} or re.match(r"-r?[qv]", arg) for arg in options
    ):
        defaults.append("--quiet")
    if not any(arg.partition("=")[0] == "--message-format" for arg in options):
        defaults.append("--message-format=short")
    return defaults


def check_target_options(args, target):
    for index, arg in enumerate(takewhile(lambda arg: arg != "--", args)):
        name, sep, value = arg.partition("=")
        if name != "--target-dir":
            continue
        if not sep:
            value = args[index + 1] if index + 1 < len(args) else ""
        if not value or value == "--" or Path(value).resolve() != target:
            sys.exit(f"pwq: --target-dir must select the snapshot's target directory: {target}")
        # Cargo can change directory after the wrapper resolves a relative option.
        if sep:
            args[index] = f"--target-dir={target}"
        else:
            args[index + 1] = str(target)


def capped_jobs(value, limit):
    if value == "default":
        return str(limit)
    if not re.fullmatch(r"[+-]?[0-9]+", value):
        return value
    requested = int(value)
    if requested < 0:
        requested += os.cpu_count() or 1
    return str(min(requested, limit)) if requested > 0 else value


def cap_jobs(args, index, stop, limit):
    found = False
    for pos in range(index + 1, stop):
        arg = args[pos]
        if arg == "--jobs" or re.fullmatch(r"-[qvr]*j", arg):
            if pos + 1 < stop:
                args[pos + 1] = capped_jobs(args[pos + 1], limit)
            found = True
        elif match := re.fullmatch(r"(--jobs=|-[qvr]*j=?)(.+)", arg):
            args[pos] = match[1] + capped_jobs(match[2], limit)
            found = True
    if not found:
        args.insert(index + 1, f"--jobs={limit}")


def main(cargo, args):
    target = Path(os.environ["PWQ_TREE"]) / "target"
    if target.is_symlink():
        sys.exit(f"pwq: Cargo build directory must be private to the snapshot: {target}")
    check_target_options(args, target)

    index = command_index(args)
    if index is not None:
        command = args[index]
        if command in {"add", "remove", "rm"}:
            sys.exit(f"pwq: cargo {command} edits the manifest. Run it in your worktree and commit the changes.")
        options = list(takewhile(lambda arg: arg != "--", args))
        defaults = []
        if command in LOCKED_COMMANDS and not {"--locked", "--frozen"}.intersection(options):
            defaults.append("--locked")
        if command in COMPILER_COMMANDS:
            defaults.extend(compact_options(command, options, args[len(options) + 1:]))
        if command in LOCKED_COMMANDS | {"clean"} and any(
            arg.partition("=")[0] == "--config" for arg in options
        ):
            # Cargo's CLI config can override even the build-dir environment variable.
            value = json.dumps(str(target), ensure_ascii=False)
            args[len(options):len(options)] = [
                f"--config=build.target-dir={value}", f"--config=build.build-dir={value}",
            ]
        args[index + 1:index + 1] = defaults
        # Package verification can compile, so it also needs the jobs limit.
        if command in COMPILER_COMMANDS | {"package"} and (limit := os.environ.get(CPU_LIMIT_ENV)):
            stop = len(list(takewhile(lambda arg: arg != "--", args)))
            cap_jobs(args, index, stop, int(limit))

    env = dict(os.environ, CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(target))
    # A phase can cd into a crate with its own wrapper after queue preparation.
    if env.get("PWQ_SCCACHE_BIN") and Path.cwd() != target.parent:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import cargo_cache

        key = "CARGO_BUILD_RUSTC_WRAPPER"
        if env.get(key) == str(cargo_cache.WRAPPER):
            wrapper = env.pop(key)
            if not cargo_cache.has_explicit_wrapper(Path.cwd(), env):
                env[key] = wrapper
    os.execve(cargo, ["cargo", *args], env)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
