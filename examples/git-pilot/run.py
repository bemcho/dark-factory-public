"""Reproducible local toy Git pilot and equivalent manual-control workflow.

This fixture simulates role handoffs; it does not authenticate identities or
launch agents. All project commands are fixed Python/Git commands on new folders.
"""
from datetime import datetime, timezone
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parents[2]
TASK = "format-count"
CHECKS = {"zero": (0, "0 items"), "one": (1, "1 item"), "two": (2, "2 items")}
ENV = os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}


def command(cwd, *args, expected=0):
    result = subprocess.run(args, cwd=cwd, env=ENV, capture_output=True, text=True)
    if result.returncode != expected:
        raise RuntimeError(f"{args}: {result.returncode}, expected {expected}\n"
                           f"{result.stdout}\n{result.stderr}")
    return result.stdout + result.stderr


def git(cwd, *args):
    return command(cwd, "git", *args).strip()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def fixture(root):
    destination = root / "integration"
    worker = root / "worker"
    destination.mkdir(parents=True)
    git(destination, "init", "-b", "pilot-integration")
    git(destination, "config", "user.name", "Fixture Operator")
    git(destination, "config", "user.email", "fixture@example.invalid")
    (destination / "count.py").write_text(
        'def format_count(n):\n    return f"{n} items"\n')
    (destination / "test_count.py").write_text(tests(["zero", "two"]))
    git(destination, "add", "count.py", "test_count.py")
    git(destination, "commit", "-m", "Initial plural formatter")
    base = git(destination, "rev-parse", "HEAD")
    git(destination, "worktree", "add", "-b", "pilot-worker", str(worker), base)
    return destination, worker, base


def tests(checks):
    lines = ["import unittest", "from count import format_count", "",
             "class CountTests(unittest.TestCase):"]
    for check in checks:
        n, expected = CHECKS[check]
        lines.extend([f"    def test_{check}(self):",
                      f"        self.assertEqual(format_count({n}), {expected!r})"])
    return "\n".join(lines) + "\n"


def worker_attempt(worker, attempt, evidence_dir):
    """The deliberately incomplete first attempt misses the zero case."""
    checks = ["one", "two"] if attempt == 1 else list(CHECKS)
    expression = "n <= 1" if attempt == 1 else "n == 1"
    (worker / "test_count.py").write_text(tests(checks))
    failing_check = "one" if attempt == 1 else "zero"
    red = command(worker, sys.executable, "-m", "unittest",
                  f"test_count.CountTests.test_{failing_check}", "-v", expected=1)
    if f"FAIL: test_{failing_check}" not in red:
        raise RuntimeError("test did not fail on intended behavior")
    (evidence_dir / f"worker-{attempt}-red.txt").write_text(
        f"before code change; base={git(worker, 'rev-parse', 'HEAD')}\n" + red)
    (worker / "count.py").write_text(
        f'def format_count(n):\n    return f"{{n}} item" if {expression} else f"{{n}} items"\n')
    git(worker, "add", "count.py", "test_count.py")
    git(worker, "commit", "-m", f"Formatting candidate {attempt}")
    identity = git(worker, "rev-parse", "HEAD")
    log = evidence_dir / f"worker-{attempt}.txt"
    log.write_text(identity + "\n" + command(
        worker, sys.executable, "-m", "unittest", "-v"))
    evidence = [{
        "check_id": check,
        "candidate_identity": identity,
        "method": f"python -m unittest test_count.CountTests.test_{check}",
        "result": "pass",
        "reference": str(log),
        "source": "fixture-worker",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    } for check in checks]
    return identity, evidence


def review_candidate(worker, identity, evidence_dir, attempt):
    """Read the exact committed source independently; test all brief cases."""
    snapshot = evidence_dir / f"review-{attempt}"
    snapshot.mkdir()
    for filename in ("count.py", "test_count.py"):
        (snapshot / filename).write_text(git(worker, "show", f"{identity}:{filename}") + "\n")
    results = {}
    lines = [f"candidate: {identity}"]
    for check, (n, expected) in CHECKS.items():
        # A separate interpreter reads the committed snapshot, never dirty worker files.
        actual = command(snapshot, sys.executable, "-c",
                         f"from count import format_count; print(format_count({n}))").strip()
        results[check] = "pass" if actual == expected else "fail"
        lines.append(f"{check}: actual={actual!r} expected={expected!r} {results[check]}")
    log = evidence_dir / f"review-{attempt}.txt"
    log.write_text("\n".join(lines) + "\n")
    return results, log


def verify_merged(destination, identity, base, evidence_dir):
    merged = git(destination, "rev-parse", "HEAD")
    parents = git(destination, "show", "-s", "--format=%P", "HEAD").split()
    if parents != [base, identity]:
        raise RuntimeError(f"unexpected merge parents: {parents}")
    tree = git(destination, "rev-parse", "HEAD^{tree}")
    if tree != git(destination, "rev-parse", f"{identity}^{{tree}}"):
        raise RuntimeError("merged tree differs from reviewed tree")
    log = evidence_dir / "merged-tests.txt"
    log.write_text(f"merge={merged}\nparents={parents}\ntree={tree}\n" +
                   command(destination, sys.executable, "-m", "unittest", "-v"))
    return merged


def run(root, factory):
    started = time.monotonic()
    destination, worker, base = fixture(root)
    evidence_dir = root / "evidence"
    evidence_dir.mkdir()
    run_dir = root / "run"
    cli_calls = 0
    def cli(*args, expected=0):
        nonlocal cli_calls
        cli_calls += 1
        output = command(PROJECT, sys.executable, "-m", "dark_factory", "--run-dir",
                         str(run_dir), *map(str, args), expected=expected)
        (evidence_dir / f"cli-{cli_calls:02d}.txt").write_text(output)
        return json.loads(output) if expected == 0 else output

    def record(kind, attempt, **data):
        event = {"type": kind, "task_id": TASK, "attempt_id": str(attempt), **data}
        cli("record", write_json(evidence_dir / f"{attempt}-{kind}.json", event))

    brief = (Path(__file__).parent / "brief.json").read_text()
    project = json.loads(brief.replace("$BASE", base).replace("$WORKER", str(worker))
                         .replace("$DESTINATION", str(destination)))
    delivery = project["tasks"][0]["delivery"]
    write_json(root / "brief.json", project)
    if factory:
        cli("init", root / "brief.json")
        cli("deliver", TASK, expected=1)  # No approval, no merge.
        if git(destination, "rev-parse", "HEAD") != base:
            raise RuntimeError("unapproved delivery modified the destination")

    for attempt in (1, 2):
        if factory:
            record("claim", attempt, worker="fixture-worker")
            packet = cli("packet", TASK)
            if packet["task"]["spec"]["workspace"] != str(worker):
                raise RuntimeError("wrong task workspace")
        identity, evidence = worker_attempt(worker, attempt, evidence_dir)
        if factory:
            record("candidate", attempt, identity=identity, evidence=evidence)
            packet = cli("packet", TASK)
            if packet["task"]["attempts"][-1]["candidate"]["identity"] != identity:
                raise RuntimeError("wrong review identity")
        checks, log = review_candidate(worker, identity, evidence_dir, attempt)
        accepted = all(result == "pass" for result in checks.values())
        if accepted != (attempt == 2):
            raise RuntimeError("fixture failed to reject/accept as designed")
        if factory:
            record("review", attempt, identity=identity, reviewer="fixture-reviewer",
                   decision="accept" if accepted else "reject", checks=checks,
                   delivery=delivery, reference=str(log))

    if factory:
        record("approve", 2, identity=identity, approver="fixture-operator", delivery=delivery)
        # The prior CLI process has exited; no in-memory state can support resume.
        before = cli("status")
        if before["tasks"][TASK]["status"] != "accepted" or git(
                destination, "rev-parse", "HEAD") != base:
            raise RuntimeError("approval checkpoint not durable")
        receipt = cli("deliver", TASK)
        merged = verify_merged(destination, identity, base, evidence_dir)
        if receipt["promoted_identity"] != merged:
            raise RuntimeError("delivery receipt is not the tested commit")
        cli("deliver", TASK)
        final = cli("status")
        if final["tasks"][TASK]["status"] != "delivered" or git(
                destination, "rev-parse", "HEAD") != merged:
            raise RuntimeError("repeat delivery changed the commit")
        write_json(root / "final.json", final)
    else:
        # Equivalent explicit local approval and reviewed merge, without orchestration.
        if git(destination, "rev-parse", "HEAD") != base:
            raise RuntimeError("base changed")
        git(destination, "merge", "--no-ff", "pilot-worker", "-m", "Verified formatting")
        merged = verify_merged(destination, identity, base, evidence_dir)

    return {"wall_seconds": round(time.monotonic() - started, 3),
            "review_count": 2, "human_interventions": 0, "simulated_approvals": 1,
            "cli_invocations": cli_calls, "candidate": identity, "merged": merged}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new output directory outside existing projects")
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir()  # Refuse overwriting any prior evidence.
    metrics = {"factory": run(root / "factory", True),
               "manual_control": run(root / "manual", False),
               "limitations": "Scripted roles; actual human time and token usage unavailable."}
    write_json(root / "metrics.json", metrics)
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
