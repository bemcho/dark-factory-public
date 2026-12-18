"""Catalog summaries derived from task handoffs and recorded delivery receipts."""
from pathlib import Path

from .merge_history import _target_tip
from .promotion import _git


def rework_reasons(task):
    if task["status"] in ("cancelled", "completed") or not task["attempts"]:
        return []
    reasons = [task["rework_request"]] if task.get("rework_request") else []
    attempts = task["attempts"]
    review = next((a["review"] for a in reversed(attempts) if a.get("review")), {})
    if review.get("decision") == "reject":
        failed = [check for check, result in review["checks"].items() if result == "fail"]
        reasons.append({"source": "Review", "actor": review["reviewer"],
                        "reason": review.get("reason") or review.get("notes") or review.get("note") or
                        ("Failed checks: " + ", ".join(failed) if failed else "Changes requested"),
                        "reference": review.get("reference"), "time": review["timestamp"]})

    attempt = attempts[-1]
    candidate = attempt.get("candidate", {}).get("identity")
    promoted = task.get("receipt", {}).get("promoted_identity")
    verdict = next((v for v in reversed(attempt.get("operator_verdicts", []))
                    if v.get("identity") == candidate and v.get("promoted_identity") == promoted), {})
    if verdict.get("verdict") == "needs-rework":
        reasons.append({"source": "Operator", "actor": verdict.get("actor", "Local operator"),
                        "reason": verdict.get("notes") or "No reason recorded",
                        "time": verdict["timestamp"]})
    checks = {}
    for qa in attempt.get("qa", []):
        result = qa.get("result")
        if result and result["identity"] == candidate and result.get("promoted_identity") == promoted:
            checks[result["check_id"]] = result
    for result in checks.values():
        if result["result"] == "fail":
            reasons.append({"source": "QA · " + result["check_id"], "actor": result["actor"],
                            "reason": result["notes"], "reference": result["reference"],
                            "time": result["timestamp"]})
    return reasons


def task_summary(task, delivered_at):
    spec = task["spec"]
    delivery = spec["delivery"]
    attempt = task["attempts"][-1] if task["attempts"] else {}
    candidate = attempt.get("candidate", {})
    summary = {"rework": rework_reasons(task)}
    if delivery["adapter"] == "git":
        summary["git"] = {key: delivery[key] for key in
                          ("destination", "branch", "target_branch", "expected_base")}
        summary["git"]["candidate"] = candidate.get("identity")
    if task["status"] == "delivered":
        summary["completed"] = {
            "time": delivered_at, "adapter": delivery["adapter"],
            "identity": task["receipt"]["promoted_identity"],
            "checks": [{"name": check["check_id"], "method": check["method"]}
                       for check in candidate.get("evidence", []) if check["result"] == "pass"],
        }
    return summary


def commit_page(snapshot, query):
    """Page the selected task's recorded destination, including work predating DF."""
    task = snapshot["tasks"].get(query["task"][0])
    if not task or task["spec"]["delivery"]["adapter"] != "git":
        raise ValueError("Select a Git task")
    page = int(query.get("page", ["0"])[0])
    if not 0 <= page <= 100000000:
        raise ValueError("Invalid history page")
    delivery = task["spec"]["delivery"]
    tip = _target_tip(delivery["destination"], delivery["target_branch"])
    if query.get("tip", [tip])[0] != tip:
        raise ValueError("The branch changed. Open the first page to refresh its history.")
    size = 25
    raw = _git(Path(delivery["destination"]), "--no-replace-objects", "log",
               "--format=%H%x00%cI%x00%s", f"--skip={page * size}", f"--max-count={size + 1}", tip, "--")
    rows = []
    for line in raw.split("\n") if raw else []:
        sha, date, subject = line.split("\0", 2)
        rows.append({"sha": sha, "date": date, "subject": subject})
    return {"tip": tip, "commits": rows[:size], "more": len(rows) > size}
