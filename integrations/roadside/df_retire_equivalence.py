"""Read-only comparison of a task snapshot against local main for triage."""
import os
from pathlib import Path
import re
import subprocess


COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def git(repo, *args, allowed=(0,)):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", *args],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
    )
    if result.returncode not in allowed:
        raise ValueError(f"Git {args[0]} failed")
    return result.stdout


def changed_paths(repo, left, right):
    """Use Git tree entries so a mode, gitlink or type change counts as a difference."""
    paths = git(repo, "diff-tree", "-r", "--no-commit-id", "--name-only", "-z",
                "--no-renames", "--no-relative", "--no-ext-diff", "--no-textconv",
                "--ignore-submodules=none", left, right)
    return set(paths.removesuffix(b"\0").split(b"\0")) if paths else set()


def compare_to_main(repo: Path, head: str, main: str) -> str:
    """Describe committed content at two pinned Git IDs without proving delivery."""
    if not all(isinstance(pin, str) and COMMIT_ID.fullmatch(pin) for pin in (head, main)):
        return "comparison unavailable: expected full commit IDs"
    try:
        head_tree = git(repo, "rev-parse", "--verify", f"{head}^{{commit}}^{{tree}}").strip()
        main_tree = git(repo, "rev-parse", "--verify", f"{main}^{{commit}}^{{tree}}").strip()
        if head_tree == main_tree:
            return "task tree matches local main exactly"

        layout = git(repo, "rev-parse", "--is-shallow-repository",
                     "--path-format=absolute", "--git-common-dir")
        shallow, common = layout.removesuffix(b"\n").split(b"\n", 1)
        if shallow != b"false" or os.path.lexists(Path(os.fsdecode(common)) / "info" / "grafts"):
            return "comparison unavailable: incomplete or grafted history"

        bases = git(repo, "merge-base", "--all", head, main, allowed=(0, 1)).splitlines()
        if not bases:
            return "comparison unavailable: no common ancestor"
        if len(bases) != 1:
            return "comparison unavailable: multiple merge bases"

        task_paths = changed_paths(repo, os.fsdecode(bases[0]), head)
        if not task_paths:
            return "task has no net changes since its merge base with local main"
        differing = task_paths & changed_paths(repo, head, main)
        if not differing:
            return "all task-changed paths match local main"
        return f"{len(differing)} of {len(task_paths)} task-changed paths differ from local main"
    except ValueError as error:
        return f"comparison unavailable: {error}"
    except (OSError, subprocess.SubprocessError):
        return "comparison unavailable: Git inspection failed"
