"""Local JSON event journal, with serialized validation and atomic replacement.

Worker/reviewer/approver identities are operator-entered labels, not authenticated
credentials. This is an integrity protocol for a trusted local operator.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import tempfile


GIT_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_agent_id(value):
    require(type(value) is int and value > 0, "Agent ID must be a positive integer")


def validate_worker_model(value):
    require(nonempty(value) and value.strip() == value and value.isprintable()
            and len(value) <= 128, "Worker model must be printable text (1–128 characters)")


def worker_metadata(event):
    metadata = {}
    if "model" in event:
        validate_worker_model(event["model"])
        metadata["model"] = event["model"]
    if "reasoning_effort" in event:
        effort = event["reasoning_effort"]
        require(nonempty(effort) and effort.strip() == effort and effort.isprintable()
                and len(effort) <= 64, "Reasoning effort must be printable text (1–64 characters)")
        metadata["reasoning_effort"] = effort
    return metadata


def launch_observation(event):
    record = event.get("launch")
    if (isinstance(record, dict) and nonempty(record.get("id"))
            and record.get("role") in ("worker", "reviewer") and record.get("phase") in ("start", "end")):
        return record
    return {}


def review_observation(event):
    record = event.get("review_round")
    if isinstance(record, dict) and record.get("verdict") in ("accept", "accept-with-nits", "reject"):
        return record
    return {}


def validate_launch(record):
    fields(record, ("id", "role", "phase"))
    require(nonempty(record["id"]) and record["role"] in ("worker", "reviewer")
            and record["phase"] in ("start", "end"), "Invalid launch")
    worker_metadata(record)
    for key in ("runtime", "sandbox", "log"):
        if key in record:
            require(nonempty(record[key]), f"Invalid launch {key}")
    if "log" in record:
        require(os.path.isabs(record["log"]), "Launch log must be an absolute path")
    if "cwd" in record:
        require(nonempty(record["cwd"]) and "\0" not in record["cwd"] and os.path.isabs(record["cwd"]),
                "Launch cwd must be an absolute path")
    if "cost_usd" in record:
        require(type(record["cost_usd"]) in (int, float) and math.isfinite(record["cost_usd"])
                and record["cost_usd"] >= 0, "Invalid launch cost")
    if record["phase"] == "end":
        require(record.get("outcome") in ("exited", "did-not-start")
                and type(record.get("exit_code")) is int, "Invalid launch outcome")
        seconds = record.get("seconds")
        require(type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0,
                "Invalid launch seconds")


def validate_review_round(record, decision=None):
    fields(record, ("verdict",))
    require(record["verdict"] in ("accept", "accept-with-nits", "reject"), "Invalid review round verdict")
    if decision is not None:
        require((record["verdict"] == "reject") == (decision == "reject"), "Review round disagrees with decision")
    worker_metadata(record)
    for key in ("runtime", "launch_id", "report", "candidate_identity", "kind"):
        if key in record:
            require(nonempty(record[key]), f"Invalid review round {key}")
    if "blocking" in record:
        require(type(record["blocking"]) is int and record["blocking"] >= 0, "Invalid blocking finding count")


def fields(record, names):
    require(isinstance(record, dict) and all(name in record for name in names),
            f"Missing fields: {', '.join(names)}")


def validate_project(project):
    fields(project, ("id", "name", "outcome", "revision", "inputs", "scope",
                     "approval_policy", "budget", "tasks"))
    if "project_group" in project:
        group = project["project_group"]
        require(isinstance(group, dict) and all(
            nonempty(group.get(key)) and group[key].strip() == group[key]
            and group[key].isprintable() and len(group[key]) <= 128 for key in ("id", "name")),
            "Project group requires a printable ID and name (1–128 characters)")
    require(isinstance(project["tasks"], list) and project["tasks"], "No tasks")
    graph = {}
    for task in project["tasks"]:
        fields(task, ("id", "depends_on", "checks", "workspace", "artifacts",
                      "delivery"))
        key = task["id"]
        require(nonempty(key) and key not in graph, "Invalid or duplicate task ID")
        for name in ("depends_on", "checks", "artifacts"):
            require(isinstance(task[name], list) and all(map(nonempty, task[name])),
                    f"Invalid {name}")
        require(task["checks"] and len(set(task["checks"])) == len(task["checks"]),
                "Acceptance checks must be nonempty and unique")
        if "kinds" in task:
            tags = task["kinds"]
            require(isinstance(tags, list) and all(nonempty(tag) and tag.isprintable()
                    and tag == tag.strip() and len(tag) <= 64 for tag in tags)
                    and len(set(tags)) == len(tags), "Invalid task kinds")
        validate_qa_checks(task.get("qa_checks", []))
        if "agent_id" in task:
            validate_agent_id(task["agent_id"])
        require(nonempty(task["workspace"]) and Path(task["workspace"]).is_absolute(),
                "Absolute workspace required")
        delivery = task["delivery"]
        fields(delivery, ("adapter", "source", "destination", "expected_base"))
        require(delivery["adapter"] in ("files", "git"), "Unsupported adapter")
        require(all(nonempty(delivery[k]) and Path(delivery[k]).is_absolute()
                    for k in ("source", "destination")), "Absolute delivery paths required")
        require("identity" not in delivery, "Identity comes from the candidate")
        if delivery["adapter"] == "git":
            fields(delivery, ("branch", "target_branch"))
            require(nonempty(delivery["branch"]) and nonempty(delivery["target_branch"]),
                    "Missing Git branch")
            base = delivery["expected_base"]
            if isinstance(base, dict):
                require(set(base) == {"delivered_by"} and base["delivered_by"] in task["depends_on"],
                        "Git base must name a direct dependency")
            else:
                require(nonempty(base), "Missing Git identity")
        else:
            require(delivery["expected_base"] is None, "Files require a new destination")
        graph[key] = task["depends_on"]

    deliveries = {task["id"]: task["delivery"] for task in project["tasks"]}
    for delivery in deliveries.values():
        base = delivery["expected_base"]
        if isinstance(base, dict):
            previous = deliveries.get(base["delivered_by"], {})
            require(all(previous.get(k) == delivery[k] for k in ("adapter", "destination", "target_branch")),
                    "Git base dependency must deliver to the same target")

    visiting, done = set(), set()

    def visit(key):
        require(key in graph, f"Unknown dependency {key}")
        require(key not in visiting, "Cyclic dependency graph")
        if key in done:
            return
        visiting.add(key)
        for dependency in graph[key]:
            visit(dependency)
        visiting.remove(key)
        done.add(key)

    for key in graph:
        visit(key)


def refresh(state):
    for task in state["tasks"].values():
        if task["status"] == "pending" and all(
                state["tasks"][key]["status"] == "delivered"
                for key in task["spec"]["depends_on"]):
            delivery = task["spec"]["delivery"]
            base = delivery["expected_base"]
            if isinstance(base, dict):
                receipt = state["tasks"][base["delivered_by"]]["receipt"]
                commit = receipt["promoted_identity"]
                require(GIT_COMMIT_ID.fullmatch(commit), "Dependency lacks a full Git merge identity")
                # Keep the original manifest immutable during replay.
                task["spec"] = task["spec"] | {"delivery": delivery | {"expected_base": commit}}
            task["status"] = "ready"


def current(task, event):
    require(task["attempts"] and event.get("attempt_id") == task["current_attempt"],
            "Obsolete or unknown attempt")
    return task["attempts"][-1]


def apply_queue_job(task, event):
    fields(event, ("job_id", "phase", "revision", "checkout", "log", "outcome", "message"))
    ident = event["job_id"]
    require(nonempty(ident) and re.fullmatch(r"[a-f0-9]{32}", ident), "Invalid queue job ID")
    require(nonempty(event["phase"]) and nonempty(event["message"])
            and nonempty(event["revision"]) and GIT_COMMIT_ID.fullmatch(event["revision"]),
            "Invalid queue job details")
    require(nonempty(event["log"]) and Path(event["log"]).is_absolute()
            and Path(event["log"]).parts[-2:] == (ident, "run.log"), "Invalid queue job log")
    outcome = event["outcome"]
    require(outcome in ("submitted", "passed", "failed", "interrupted"), "Invalid queue outcome")
    if outcome == "submitted":
        attempt = current(task, event)
        require(task["status"] == "running" and task["writer_pending"],
                "Queue submission requires the current running attempt")
        require(event["checkout"] == attempt["workspace"], "Queue job must use the claimed workspace")
    else:
        attempt = next((a for a in task["attempts"] if a["attempt_id"] == event.get("attempt_id")), None)
        require(attempt is not None, "Unknown queue job attempt")
    jobs = attempt.setdefault("queue_jobs", {})
    previous = jobs.get(ident)
    if outcome == "submitted":
        require(previous is None, "Queue job already submitted")
    else:
        require(previous is not None and previous["outcome"] == "submitted"
                and all(previous[k] == event[k] for k in ("phase", "revision", "checkout", "log")),
                "Queue result does not match an outstanding submission")
    jobs[ident] = event


def matching_candidate(attempt, event):
    require(attempt.get("candidate") and event.get("identity") ==
            attempt["candidate"]["identity"], "Candidate identity mismatch")



def validate_qa_checks(checks):
    require(isinstance(checks, list), "QA checks must be a list")
    for check in checks:
        fields(check, ("id", "title", "instructions", "required"))
        require(all(nonempty(check[key]) for key in ("id", "title", "instructions"))
                and type(check["required"]) is bool, "Invalid QA check")
    require(len({check["id"] for check in checks}) == len(checks),
            "Duplicate QA check ID")


def qa_checks(task):
    return task["spec"].get("qa_checks", []) + task.get("qa_offers", [])


def offer_qa(task, check):
    validate_qa_checks([check])
    require(not check["required"], "Required QA belongs in the project manifest")
    require(task["status"] != "cancelled", "Cancelled task cannot accept QA offers")
    require(task["status"] != "completed", "Completed assignment cannot accept QA offers")
    require(all(other["id"] != check["id"] for other in qa_checks(task)),
            "Duplicate QA check ID")
    task.setdefault("qa_offers", []).append(check)


QA_ACTIONS = ("qa_claim", "qa_result", "qa_release")


def apply_qa(state, task, attempt, event):
    check = next((check for check in qa_checks(task)
                  if check["id"] == event.get("check_id")), None)
    require(check is not None, "Unknown QA check")
    allowed = ("review",) if check["required"] else (
        "review", "awaiting-approval", "accepted", "delivering", "delivered")
    require(task["status"] in allowed, "QA is unavailable for this task state")
    matching_candidate(attempt, event)
    require(nonempty(event.get("claim_id")) and nonempty(event.get("actor")),
            "QA claim and actor required")
    require("promoted_identity" in event, "Missing QA delivery identity")
    records = attempt.setdefault("qa", [])
    previous = [record for record in records if record["claim"]["check_id"] == check["id"]]
    last = previous[-1] if previous else None
    active = last if last and "result" not in last and "release" not in last else None
    kind = event["type"]
    if kind == "qa_claim":
        require(active is None, "QA check already claimed")
        promoted = task["receipt"]["promoted_identity"] if task["status"] == "delivered" else None
        require(event["promoted_identity"] == promoted, "QA delivery identity mismatch")
        require(not any(record.get("result", {}).get("result") == "pass"
                        and record["claim"]["promoted_identity"] == promoted
                        for record in previous), "QA already passed for this identity")
        require(not any(record["claim"]["claim_id"] == event["claim_id"]
                        for other in state["tasks"].values() for other_attempt in other["attempts"]
                        for record in other_attempt.get("qa", [])), "QA claim ID already used")
        records.append({"claim": event})
        return
    require(active is not None and all(active["claim"][key] == event[key]
            for key in ("actor", "claim_id", "promoted_identity")), "Wrong or released QA claim")
    if kind == "qa_release":
        active["release"] = event
    else:
        require(event.get("result") in ("pass", "fail") and nonempty(event.get("notes"))
                and nonempty(event.get("reference")), "QA result requires notes and evidence reference")
        active["result"] = event


def required_qa_passed(task, attempt):
    passed = {record["claim"]["check_id"] for record in attempt.get("qa", [])
              if record.get("result", {}).get("result") == "pass"
              and record["claim"]["promoted_identity"] is None}
    return all(check["id"] in passed for check in qa_checks(task) if check["required"])

def apply(state, event):
    kind = event.get("type")
    if kind == "init":
        require(state["project"] is None, "Run already initialized")
        validate_project(event.get("project"))
        state["project"] = event["project"]
        state["tasks"] = {task["id"]: {"spec": task, "status": "pending",
                                      "attempts": [], "current_attempt": None,
                                      "writer_pending": False,
                                      "agent_id": task.get("agent_id")}
                          for task in event["project"]["tasks"]}
        refresh(state)
        return

    task_id = event.get("task_id")
    require(task_id in state["tasks"], "Unknown task")
    task = state["tasks"][task_id]
    status = task["status"]
    if kind == "assign_agent":
        validate_agent_id(event.get("agent_id"))
        require(nonempty(event.get("actor")) and nonempty(event.get("reason")),
                "Agent assignment requires actor and reason")
        task["agent_id"] = event["agent_id"]
        return
    if kind == "annotate_worker_model":
        metadata = worker_metadata(event)
        require(metadata, "Annotation requires a model or reasoning effort")
        require(nonempty(event.get("actor")) and nonempty(event.get("reason")),
                "Worker model annotation requires actor and reason")
        attempt = next((record for record in task["attempts"]
                        if record["attempt_id"] == event.get("attempt_id")), None)
        require(attempt is not None, "Unknown attempt")
        target = attempt
        label = "worker"
        if "contributor" in event:
            contributor = event["contributor"]
            require(nonempty(contributor) and contributor.strip() == contributor
                    and contributor.isprintable() and len(contributor) <= 128,
                    "Contributor must be printable text (1–128 characters)")
            target = attempt.setdefault("contributors", {}).setdefault(contributor, {})
            label = "contributor"
        for key, value in metadata.items():
            require(key not in target or target[key] == value, f"Conflicting {label} {key}")
        target.update(metadata)
        return
    if kind == "qa_offer":
        offer_qa(task, event.get("check"))
        return
    if kind == "queue_job":
        apply_queue_job(task, event)
        return
    if kind == "claim":
        require(status in ("ready", "revision-required"), "Task is not claimable")
        attempt_id, worker = event.get("attempt_id"), event.get("worker")
        require(nonempty(attempt_id) and nonempty(worker), "Missing attempt or worker")
        require(not any(attempt["attempt_id"] == attempt_id
                        for other in state["tasks"].values()
                        for attempt in other["attempts"]), "Attempt ID already used")
        # The supervisor captures the resolved path at claim time. Replay
        # must not depend on the current targets of filesystem symlinks.
        workspace = Path(event["workspace"])
        for other in state["tasks"].values():
            if other["writer_pending"]:
                active = Path(other["attempts"][-1]["workspace"])
                require(workspace != active and workspace not in active.parents
                        and active not in workspace.parents,
                        "Workspace writer still active or unreconciled")
        attempt = {"attempt_id": attempt_id, "worker": worker, "workspace": str(workspace)}
        attempt.update(worker_metadata(event))
        task["attempts"].append(attempt)
        task["writer_pending"] = True
        task["current_attempt"] = attempt_id
        task["status"] = "running"
        return

    if kind in ("interrupt", "block", "cancel", "resume"):
        require(event.get("attempt_id") == task["current_attempt"],
                "Obsolete or unknown attempt")
        attempt = task["attempts"][-1] if task["attempts"] else None
    else:
        attempt = current(task, event)
    if kind == "operator_verdict":
        require(status in ("running", "review", "revision-required", "awaiting-approval",
                           "accepted", "delivering", "delivered", "blocked", "interrupted"),
                "No current reviewable attempt")
        require(event.get("task_status") == status, "Task state changed; refresh first")
        require("identity" in event and event["identity"] == attempt.get("candidate", {}).get("identity"),
                "Candidate identity mismatch")
        require("promoted_identity" in event and event["promoted_identity"] == task.get("receipt", {}).get("promoted_identity"),
                "Delivery identity mismatch")
        require(event.get("verdict") in ("ok", "needs-rework"), "Invalid operator verdict")
        require(isinstance(event.get("notes"), str) and len(event["notes"]) <= 2000,
                "Verdict notes must be text (up to 2000 characters)")
        if "preview" in event:
            preview = event["preview"]
            require(isinstance(preview, dict) and all(nonempty(preview.get(k))
                    for k in ("kind", "reference", "revision", "digest")), "Missing preview binding")
        attempt.setdefault("operator_verdicts", []).append(event)
        return
    if kind in QA_ACTIONS:
        apply_qa(state, task, attempt, event)
        return
    if kind == "progress":
        require(status == "running" and task["writer_pending"],
                "Progress requires a current running attempt")
        require(nonempty(event.get("message")), "Progress message required")
        if launch := launch_observation(event):
            validate_launch(launch)
        if review := review_observation(event):
            validate_review_round(review)
        if "rework" in event:
            require(event["rework"] in ("open", "resolved"), "Unknown rework disposition")
            if event["rework"] == "open":
                task["rework_request"] = {"source": "Work in progress", "actor": event.get("actor") or attempt["worker"],
                                          "reason": event["message"], "time": event["timestamp"]}
            else:
                task.pop("rework_request", None)
        # Journal observation: no change to ownership, evidence,
        # acceptance, authorization or dependency state.
        return
    if kind == "reconcile_assignment":
        require(status == "running" and task["writer_pending"] and not task.get("rework_request"),
                "Only a running Git assignment without a rework hold can be reconciled")
        require(task["spec"]["delivery"]["adapter"] == "git",
                "Assignment reconciliation requires Git")
        verdicts = attempt.get("operator_verdicts", [])
        require(not verdicts or verdicts[-1]["verdict"] != "needs-rework",
                "Assignment reconciliation cannot clear an operator rework hold")
        require(required_qa_passed(task, attempt), "Required human QA missing or failed")
        proof = event.get("proof")
        fields(proof, ("group", "job", "candidate", "integration_merge", "verified_head",
                       "candidate_check", "review_reference", "integration_receipts"))
        require(all(isinstance(proof[key], str) and GIT_COMMIT_ID.fullmatch(proof[key])
                    for key in ("candidate", "integration_merge", "verified_head")),
                "Assignment reconciliation requires full Git pins")
        require(all(nonempty(proof[key]) for key in ("group", "job", "candidate_check", "review_reference"))
                and isinstance(proof["integration_receipts"], list) and proof["integration_receipts"]
                and all(nonempty(value) for value in proof["integration_receipts"]),
                "Assignment reconciliation requires original verification references")
        task.update(status="completed", writer_pending=False, assignment_completion=event)
        return
    if kind == "candidate":
        require(status == "running", "Task must be running")
        require(nonempty(event.get("identity")), "Missing candidate identity")
        evidence = event.get("evidence")
        require(isinstance(evidence, list), "Missing evidence list")
        seen = set()
        for check in evidence:
            fields(check, ("check_id", "candidate_identity", "method", "result",
                           "reference", "source", "timestamp"))
            require(all(nonempty(value) for value in check.values()), "Empty evidence field")
            require(check["candidate_identity"] == event["identity"], "Stale evidence")
            require(check["check_id"] not in seen, "Duplicate check evidence")
            require(check["result"] in ("pass", "fail"), "Invalid check result")
            seen.add(check["check_id"])
        attempt["candidate"] = event
        task["writer_pending"] = False
        task["status"] = "review"
    elif kind == "review":
        require(status == "review", "Task not ready for review")
        matching_candidate(attempt, event)
        require(nonempty(event.get("reviewer")) and event["reviewer"] != attempt["worker"],
                "Independent reviewer required")
        require(event.get("delivery") == task["spec"]["delivery"], "Delivery mismatch")
        decision, checks = event.get("decision"), event.get("checks")
        require(decision in ("accept", "reject") and isinstance(checks, dict) and
                all(value in ("pass", "fail") for value in checks.values()),
                "Invalid review decision")
        if review := review_observation(event):
            validate_review_round(review, decision)
            require(review.get("candidate_identity", event["identity"]) == event["identity"],
                    "Review round candidate mismatch")
        if decision == "accept":
            passed = {check["check_id"] for check in attempt["candidate"]["evidence"]
                      if check["result"] == "pass"}
            require(all(key in passed and checks.get(key) == "pass"
                        for key in task["spec"]["checks"]) and
                    all(value == "pass" for value in checks.values()),
                    "Required acceptance evidence missing or failed")
            require(required_qa_passed(task, attempt), "Required human QA missing or failed")
            task.pop("rework_request", None)
            task["status"] = "awaiting-approval"
        else:
            task["status"] = "revision-required"
        attempt["review"] = event
    elif kind == "approve":
        require(status == "awaiting-approval", "Independent acceptance required")
        matching_candidate(attempt, event)
        require(nonempty(event.get("approver")), "Missing approver")
        require(event.get("delivery") == task["spec"]["delivery"], "Delivery mismatch")
        attempt["approval"] = event
        task["status"] = "accepted"
    elif kind in ("interrupt", "block", "cancel"):
        require(status in ("running", "review", "ready", "pending", "revision-required",
                           "awaiting-approval", "accepted"), "Cannot disrupt this state")
        require(kind == "cancel" or nonempty(event.get("reason")), "Missing reason")
        if status == "running" and kind == "cancel":
            require(event.get("confirmed_stopped") is True, "Writer not confirmed stopped")
        if event.get("confirmed_stopped") is True:
            task["writer_pending"] = False
        task["status"] = {"interrupt": "interrupted", "block": "blocked",
                          "cancel": "cancelled"}[kind]
    elif kind == "rebase":
        rebase(task, status, attempt, event)
    elif kind == "rebase_blocked_delivery":
        require(status == "blocked" and "delivery_record" in task,
                "No blocked delivery to re-pin")
        previous_delivery = task.pop("delivery_record")
        rebase(task, "accepted", attempt, event)
        attempt["superseded"][-1]["delivery_record"] = previous_delivery
    elif kind == "resume":
        require(status in ("blocked", "interrupted") and "delivery_record" not in task,
                "Task cannot resume work; delivery needs reconciliation")
        require(event.get("confirmed_stopped") is True, "Writer not confirmed stopped")
        task["writer_pending"] = False
        task["status"] = "pending"
        refresh(state)
    elif kind == "begin_delivery":
        require(status == "accepted", "Accepted and approved candidate required")
        matching_candidate(attempt, event)
        task["delivery_record"] = {**task["spec"]["delivery"], "identity": event["identity"]}
        task["status"] = "delivering"
    elif kind == "block_delivery":
        require(status in ("delivering", "blocked") and "delivery_record" in task,
                "No uncertain delivery")
        task["status"] = "blocked"
    elif kind == "finish_delivery":
        require(status in ("delivering", "blocked") and "delivery_record" in task,
                "No outstanding delivery")
        validate_receipt(task["delivery_record"], event.get("receipt"))
        task["receipt"] = event["receipt"]
        task["status"] = "delivered"
        refresh(state)
    else:
        raise ValueError(f"Unknown event type: {kind}")


def rebase(task, status, attempt, event):
    """Re-pin a Git task's `expected_base` after the integration branch moved.

    The writer keeps its attempt: it merges the new base into the task branch and
    records fresh evidence. A candidate, review and approval bound to the old base
    stop counting (kept under the attempt's `superseded`), so acceptance repeats on
    the new identity. Delivery verification keeps requiring the branch tip to equal
    the pinned base, so the pin must be the tip when delivery runs.
    """
    delivery = task["spec"]["delivery"]
    require(delivery["adapter"] == "git", "Rebase requires a Git delivery")
    require(status in ("running", "review", "revision-required", "awaiting-approval",
                       "accepted"), "Cannot rebase this state")
    base = event.get("expected_base")
    require(isinstance(base, str) and GIT_COMMIT_ID.fullmatch(base),
            "expected_base must be a full commit hash")
    require(base != delivery["expected_base"], "expected_base is already the pinned base")
    require(nonempty(event.get("reason")), "Missing reason")
    reopened = status in ("review", "awaiting-approval", "accepted")
    superseded = None
    if reopened:
        superseded = attempt["candidate"]["identity"]
        attempt.setdefault("superseded", []).append(
            {"base": delivery["expected_base"],
             **{key: attempt.pop(key) for key in ("candidate", "review", "approval")
                if key in attempt}})
        task["status"], task["writer_pending"] = "running", True
    task.setdefault("rebases", []).append(
        {"attempt_id": attempt["attempt_id"], "from": delivery["expected_base"], "to": base,
         "reason": event["reason"], "superseded_candidate": superseded})
    # Replace the spec rather than edit it: the journal's manifest event is shared.
    task["spec"] = {**task["spec"], "delivery": {**delivery, "expected_base": base}}


def validate_receipt(record, receipt):
    fields(receipt, ("status", "identity", "destination", "promoted_identity"))
    require(receipt["status"] == "delivered" and nonempty(receipt["promoted_identity"]),
            "Missing successful delivery receipt")
    require(all(receipt.get(k, v) == v for k, v in record.items()),
            "Receipt conflicts with approved operation")


class RunStore:
    """Durable local records; inspection never invokes an adapter."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.journal = self.root / "events.json"

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "events.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _load(self):
        state = {"project": None, "tasks": {}, "events": []}
        if self.journal.exists():
            events = json.loads(self.journal.read_text())
            require(isinstance(events, list), "Invalid journal")
            for seq, event in enumerate(events, 1):
                require(event.get("seq") == seq, "Invalid event sequence")
                apply(state, event)
                state["events"].append(event)
        return state

    def _commit(self, state, event):
        sequence = self._apply_next(state, event)
        self._write_events(state["events"])
        return sequence

    @staticmethod
    def _apply_next(state, event):
        event = dict(event, seq=len(state["events"]) + 1,
                     timestamp=datetime.now(timezone.utc).isoformat())
        apply(state, event)
        state["events"].append(event)
        return event["seq"]

    def _write_events(self, events):
        # Whole-journal replacement is deliberately small-scale: fsync the new
        # file first, then atomically expose it and fsync its parent directory.
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.root, delete=False) as out:
                tmp = Path(out.name)
                json.dump(events, out, indent=2, allow_nan=False)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.journal)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def record_verified_close(self, events, expected_sequence):
        """Record one scoped verified close or leave the journal exactly as it was."""
        kinds = [event.get("type") for event in events]
        require(kinds in (["candidate", "review", "approve"], ["rebase", "candidate", "review", "approve"]),
                "Invalid verified close sequence")
        require(len({(event.get("task_id"), event.get("attempt_id")) for event in events}) == 1,
                "Verified close must stay within one task attempt")
        with self._locked():
            state = self._load()
            require(len(state["events"]) == expected_sequence, "Journal changed during verified close")
            for event in events:
                self._apply_next(state, event)
            self._write_events(state["events"])

    def reconcile_assignment(self, task_id, attempt_id, proof, expected_sequence):
        """Close a proved external assignment without recording delivery approval."""
        with self._locked():
            state = self._load()
            require(len(state["events"]) == expected_sequence, "Journal changed during assignment reconciliation")
            return self._commit(state, dict(type="reconcile_assignment", task_id=task_id,
                                            attempt_id=attempt_id, proof=proof))

    def append(self, event: dict) -> int:
        require(isinstance(event, dict), "Expected event object")
        require(event.get("type") not in ("begin_delivery", "finish_delivery", "block_delivery",
                                          "rebase_blocked_delivery", "reconcile_assignment"),
                "Delivery events require the supervisor promotion path")
        require(event.get("type") != "operator_verdict", "Verdicts require a displayed preview")
        with self._locked():
            state = self._load()
            if event.get("type") == "claim":
                task_id = event.get("task_id")
                require(task_id in state["tasks"], "Unknown task")
                workspace = Path(state["tasks"][task_id]["spec"]["workspace"]).resolve()
                event = dict(event, workspace=str(workspace))
            return self._commit(state, event)

    def repin_git_delivery(self, event, verify):
        """Recover a blocked delivery only after inspecting its actual checkout."""
        require(event.get("type") == "rebase", "Expected a rebase")
        with self._locked():
            state = self._load()
            task_id = event.get("task_id")
            require(task_id in state["tasks"], "Unknown task")
            task = state["tasks"][task_id]
            if task["status"] == "blocked" and "delivery_record" in task:
                attempt = current(task, event)
                blocked = next(past for past in reversed(state["events"])
                               if past["type"] == "block_delivery"
                               and past["task_id"] == task_id
                               and past["attempt_id"] == attempt["attempt_id"])
                verify(task["delivery_record"], event.get("expected_base"), blocked.get("reason"))
                event = dict(event, type="rebase_blocked_delivery")
            return self._commit(state, event)

    def append_preview_verdict(self, event, verify):
        """Recheck the live preview against the same locked journal projection."""
        require(event.get("type") == "operator_verdict", "Expected a verdict")
        with self._locked():
            state = self._load()
            require(verify(self, state, event), "Implementation preview changed or is unavailable; refresh first")
            return self._commit(state, event)

    def snapshot(self) -> dict:
        with self._locked():
            return self._load()

    def task_packet(self, task_id: str) -> dict:
        state = self.snapshot()
        require(task_id in state["tasks"], "Unknown task")
        task = state["tasks"][task_id]
        project = {k: v for k, v in state["project"].items() if k != "tasks"}
        return {"version": 1, "project": project, "task": task}

    def begin_delivery(self, task_id: str, *, expected=None) -> dict:
        with self._locked():
            state = self._load()
            require(task_id in state["tasks"], "Unknown task")
            task = state["tasks"][task_id]
            if expected is not None:
                current_record = task.get("delivery_record")
                if task["status"] == "accepted":
                    current_record = task["spec"]["delivery"] | {
                        "identity": task["attempts"][-1]["candidate"]["identity"]}
                require(current_record == expected, "queued delivery changed")
            if task["status"] in ("delivering", "blocked") and "delivery_record" in task:
                return task["delivery_record"]
            require(task["status"] == "accepted", "Task must be accepted and approved")
            self._commit(state, {"type": "begin_delivery", "task_id": task_id,
                                 "attempt_id": task["current_attempt"],
                                 "identity": task["attempts"][-1]["candidate"]["identity"]})
            return task["delivery_record"]

    def block_delivery(self, task_id: str, reason: str) -> int:
        with self._locked():
            state = self._load()
            require(task_id in state["tasks"], "Unknown task")
            return self._commit(state, {"type": "block_delivery", "task_id": task_id,
                                       "attempt_id": state["tasks"][task_id]["current_attempt"],
                                       "reason": reason})

    def finish_delivery(self, task_id: str, receipt: dict, *, verify) -> int:
        with self._locked():
            state = self._load()
            require(task_id in state["tasks"], "Unknown task")
            task = state["tasks"][task_id]
            require(task["status"] in ("delivering", "blocked") and "delivery_record" in task,
                    "No outstanding delivery")
            record = task["delivery_record"]
            validate_receipt(record, receipt)
            require(verify({**record, **receipt}) is True, "Delivery verification failed")
            return self._commit(state, {"type": "finish_delivery", "task_id": task_id,
                                       "attempt_id": task["current_attempt"], "receipt": receipt})
