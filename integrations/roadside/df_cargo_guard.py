#!/usr/bin/env python3
"""PATH shim used by df-launch runtimes to route Cargo through pwq."""
import os
from pathlib import Path
import shutil
import sys

GUARD_BIN = Path(__file__).resolve().parent / "cargo-guard-bin"
BLOCKED_CARGO = {"b", "c", "r", "t", "d", "build", "check", "clippy", "test", "bench", "run", "doc", "fix", "rustc", "rustdoc",
                 "install", "package", "publish"}


def cargo_command(args):
    """Return Cargo's subcommand after global flags and an optional toolchain selector."""
    args = list(args)
    while args and args[0].startswith("+"):
        args.pop(0)
    takes_value = {"--color", "--config", "-Z"}
    flags = {"--verbose", "-v", "--quiet", "-q", "--locked", "--offline", "--frozen"}
    while args:
        token = args[0]
        if token in takes_value:
            args = args[2:]
        elif token in flags or token.startswith("--config=") or token.startswith("-Z"):
            args.pop(0)
        elif token.startswith("-"):
            # Unknown global switches are allowed; Cargo will validate them.
            args.pop(0)
        else:
            return token
    return ""


def rustup_cargo(args):
    """Return Cargo args from `rustup run TOOLCHAIN cargo ...`, if present."""
    args = list(args)
    while args and args[0].startswith("+"):
        args.pop(0)
    if args[:2] == ["toolchain", "run"]:
        args = ["run", *args[2:]]
    if len(args) >= 4 and args[0] == "run":
        executable = Path(args[2]).name
        if executable == "cargo":
            return args[3:]
        if executable in {"rustc", "rustdoc"} and args[3:] not in (["--version"], ["-V"], ["--help"], ["-h"]):
            return [executable, *args[3:]]
    return None


def denied(name, args):
    if name == "cargo":
        return cargo_command(args) in BLOCKED_CARGO
    if name == "rustup":
        forwarded = rustup_cargo(args)
        return forwarded is not None and (cargo_command(forwarded) in BLOCKED_CARGO or forwarded[0] in {"rustc", "rustdoc"})
    if name in {"rustc", "rustdoc"}:
        return args not in (["--version"], ["-V"], ["--help"], ["-h"])
    return False


def main():
    name = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if denied(name, args):
        print(f"df-launch: {name} compile operation is disabled for this queue-only Cargo project; submit it with pwq",
              file=sys.stderr)
        return 126
    search_path = os.pathsep.join(part for part in os.environ.get("PATH", "").split(os.pathsep)
                                  if Path(part or ".").resolve() != GUARD_BIN)
    executable = shutil.which(name, path=search_path)
    if executable is None:
        print(f"df-launch: cannot find real {name} outside the Cargo guard", file=sys.stderr)
        return 127
    os.execvpe(executable, [executable, *args], {**os.environ, "PATH": search_path})


if __name__ == "__main__":
    raise SystemExit(main())
