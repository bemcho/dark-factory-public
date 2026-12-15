"""Repeatable, local demonstration; fault injection lives only in this fixture."""
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))
from dark_factory.promotion import identify
from dark_factory.state import RunStore


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def cli(root, *args, name):
    result = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir",
                             str(root / "run"), *map(str, args)],
                            cwd=root, env=os.environ, capture_output=True, text=True,
                            check=True)
    value = json.loads(result.stdout)
    write_json(root / f"{name}.json", value)
    return value


def handoff(root, event, name):
    path = root / "handoffs" / f"{name}.json"
    write_json(path, event)
    cli(root, "record", path, name=name + "-sequence")


def worker(source, candidate, incorrect=False):
    candidate.mkdir()
    sums = {}
    with source.open() as handle:
        for row in csv.DictReader(handle):
            sums[row["category"]] = sums.get(row["category"], 0) + int(row["quantity"])
    sums["total"] = sum(sums.values()) - int(incorrect)
    write_json(candidate / "totals.json", sums)
    (candidate / "brief.md").write_text(
        f"# Stock summary\n\nBooks: {sums['books']}\n\nTools: {sums['tools']}\n\n"
        f"Total: {sums['total']}\n\nCSV SHA-256: {hashlib.sha256(source.read_bytes()).hexdigest()}\n"
    )


def reviewer(source, candidate):
    # Independent method: group the CSV data by category, then sum each group.
    with source.open() as handle:
        rows = list(csv.DictReader(handle))
    expected = {category: sum(int(r["quantity"]) for r in rows if r["category"] == category)
                for category in {r["category"] for r in rows}}
    expected["total"] = sum(int(row["quantity"]) for row in rows)
    observed = json.loads((candidate / "totals.json").read_text())
    brief = (candidate / "brief.md").read_text()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    expected_lines = [f"Books: {expected['books']}", f"Tools: {expected['tools']}",
                      f"Total: {expected['total']}", f"CSV SHA-256: {digest}"]
    results = {"totals": observed == expected,
               "brief": all(line in brief.splitlines() for line in expected_lines),
               "source": source.read_bytes() == (HERE / "input.csv").read_bytes()}
    return {"expected": expected, "observed": observed, "source_sha256": digest,
            "checks": {k: "pass" if passed else "fail" for k, passed in results.items()}}


def prepare(root):
    source, candidate = root / "input.csv", root / "candidate"
    for directory in ("handoffs", "published", "evidence"):
        (root / directory).mkdir()
    shutil.copyfile(HERE / "input.csv", source)
    project = json.loads((HERE / "brief.json").read_text())
    project["inputs"] = [{"path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}]
    task = project["tasks"][0]
    task["workspace"] = str(candidate)
    delivery = task["delivery"]
    delivery.update(source=str(candidate), destination=str(root / "published/v2"))
    write_json(root / "project.json", project)
    cli(root, "init", root / "project.json", name="init")
    for number in (1, 2):
        attempt = f"report-{number}"
        base = {"task_id": "report", "attempt_id": attempt}
        cli(root, "packet", "report", name=f"packet-{number}")
        handoff(root, base | {"type": "claim", "worker": "fixture-worker"}, f"claim-{number}")
        # Each attempt owns an independently retained workspace.
        retained = root / ("rejected" if number == 1 else "accepted")
        worker(source, retained, incorrect=number == 1)
        identity = identify(retained)
        observation = reviewer(source, retained)
        # The worker's own evidence is a direct readback; the reviewer independently recomputes.
        # Seed the first worker's incorrect self-assessment to exercise review.
        self_check = {"candidate": str(retained), "identity": identity,
                      "observed": json.loads((retained / "totals.json").read_text()),
                      "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
        worker_log = root / "evidence" / f"worker-{number}.json"
        write_json(worker_log, self_check)
        handoff(root, base | {"type": "candidate", "identity": identity,
                              "artifact_reference": str(retained),
                              "evidence": [
                                  {"check_id": check, "candidate_identity": identity,
                                   "method": "worker readback (asserted)",
                                   "result": "pass", "reference": str(worker_log),
                                   "source": "fixture-worker",
                                   "timestamp": datetime.now(timezone.utc).isoformat()}
                                  for check in task["checks"]]}, f"candidate-{number}")
        review_log = root / "evidence" / f"review-{number}.json"
        write_json(review_log, observation | {"candidate": str(retained), "identity": identity})
        decision = "accept" if all(v == "pass" for v in observation["checks"].values()) else "reject"
        handoff(root, base | {"type": "review", "reviewer": "fixture-reviewer",
                              "identity": identity, "checks": observation["checks"],
                              "decision": decision, "delivery": delivery,
                              "reference": str(review_log)}, f"review-{number}")
        if number == 1:
            assert decision == "reject"
            cli(root, "status", name="rejected-status")
        else:
            assert decision == "accept"
            shutil.copytree(retained, candidate)
            assert identify(candidate) == identity
            handoff(root, base | {"type": "approve", "approver": "fixture-operator",
                                  "identity": identity, "delivery": delivery}, "approve")
    cli(root, "status", name="accepted-status")
    os._exit(71)  # supervisor terminates after durably recording approval


def interrupt_publication(root):
    from dark_factory.__main__ import main
    task = RunStore(root / "run").snapshot()["tasks"]["report"]
    assert task["status"] == "accepted" and not (root / "published/v2").exists()

    def crash_after_publication(*args, **kwargs):
        assert (root / "published/v2").is_dir()
        os._exit(72)  # adapter verified; before appending receipt

    RunStore.finish_delivery = crash_after_publication
    main(["--run-dir", str(root / "run"), "deliver", "report"])
    raise AssertionError("publication did not reach crash point")


def outside_git(root):
    assert shutil.which("git") is None, "Git must be unavailable"
    assert not any((parent / ".git").exists() for parent in (root, *root.parents))


def run(root):
    start = time.monotonic()
    root.mkdir(parents=True)
    # Our imports are local source via PYTHONPATH, not dependent on Git.
    os.environ["PYTHONPATH"] = str(REPO)
    os.environ["PATH"] = ""
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    outside_git(root)
    for phase, exit_code in (("prepare", 71), ("interrupt", 72)):
        proc = subprocess.run([sys.executable, str(HERE / "run.py"), str(root), phase],
                              cwd=root, env=os.environ)
        assert proc.returncode == exit_code, f"Unexpected {phase} exit: {proc.returncode}"
    cli(root, "status", name="interrupted-status")
    published = root / "published/v2"
    before = published.stat().st_ino, identify(published)
    # Mark the interrupted delivery's receipt as uncertain before recovery.
    RunStore(root / "run").block_delivery("report", "fixture process exited before receipt")
    cli(root, "status", name="blocked-status")
    cli(root, "deliver", "report", name="delivery")
    cli(root, "deliver", "report", name="repeat-delivery")
    state = cli(root, "status", name="delivered-status")
    assert before == (published.stat().st_ino, identify(published))
    assert state["tasks"]["report"]["receipt"]["promoted_identity"] == before[1]
    assert reviewer(root / "input.csv", published)["checks"] == {
        "totals": "pass", "brief": "pass", "source": "pass"}
    elapsed = time.monotonic() - start
    # Measure an equivalent direct script without durable state/recovery/review handoffs.
    manual = root / "manual-baseline"
    start = time.monotonic()
    worker(root / "input.csv", manual, incorrect=True)
    assert reviewer(root / "input.csv", manual)["checks"]["totals"] == "fail"
    worker(root / "input.csv", root / "manual-corrected")
    assert all(v == "pass" for v in reviewer(root / "input.csv", root / "manual-corrected")["checks"].values())
    shutil.copytree(root / "manual-corrected", root / "manual-published")
    write_json(root / "metrics.json", {
        "factory_seconds": elapsed, "direct_script_seconds": time.monotonic() - start,
        "attempts": 2, "reviews": 2, "simulated_operator_approvals": 1,
        "simulated_restarts": 2, "human_interventions": 0,
        "paid_calls": 0, "agent_token_usage": "not measured",
        "git_available_on_path": False, "published_inode_unchanged_after_retry": True,
        "comparison": "scripted direct baseline; not measured human workflow"
    })
    print(root / "metrics.json")


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    phase = sys.argv[2] if len(sys.argv) > 2 else None
    if phase:
        outside_git(root)
        {"prepare": prepare, "interrupt": interrupt_publication}[phase](root)
    else:
        run(root)
