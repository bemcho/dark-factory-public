"""Evidence checks for reconciliation of verified df-flow assignments and deliveries."""
import json
import re
from pathlib import Path

import df_actions
import df_flow
import df_stage
import df_common as df
from dark_factory.registry import RunRegistry
from dark_factory.promotion import _git_inspect


def git(repo, *args, check=True):
    result = df_stage._git(repo, "--no-replace-objects", *args, check=check)
    return result.stdout.strip() if check else result.returncode


def git_common(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def verified_pins(state, name, record):
    """Read immutable Git pins from a verified flow with no outstanding work."""
    if record.get("phase") != "verified":
        raise ValueError(f"{name}: flow job is not verified")
    batch = state.get("stage_batch", {})
    if (state.get("stage_owner") == name or name in batch.get("members", [])
            or record.get("in_flight") or record.get("uncertain_dispatch")
            or name in state.get("leases", {})):
        raise ValueError(f"{name}: flow still owns a lease, stage, batch, or uncertain dispatch")
    sha = record.get("reviewed_revision")
    merge = record.get("merge_revision")
    verified_head = record.get("revision")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
        raise ValueError(f"{name}: no full reviewed candidate pin")
    if not isinstance(merge, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", merge):
        raise ValueError(f"{name}: no full verified integration merge pin")
    if not isinstance(verified_head, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", verified_head):
        raise ValueError(f"{name}: no full verified integration head")
    return sha, merge, verified_head


def require_brief_pin(name, task_name, run, launch, sha):
    """Prove that this reviewer launch was ordered for exactly the given candidate commit."""
    reviewer_start = launch.get("start", {}).get("launch", {})
    brief = reviewer_start.get("brief")
    if not isinstance(brief, str):
        log = reviewer_start.get("log")
        if isinstance(log, str):
            request_path = Path(log).parent / "request.json"
            try:
                request = json.loads(request_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                request = None
            if (isinstance(request, dict) and request.get("id") == reviewer_start.get("id")
                    and request.get("run") == str(run) and isinstance(request.get("options"), dict)
                    and request["options"].get("role") == "reviewer" and request["options"].get("name") == task_name):
                brief = request.get("options", {}).get("brief")
    pin = f"Review the committed worker result for {name} at exact revision {sha}."
    if (not isinstance(brief, str) or not Path(brief).is_file()
            or not Path(brief).read_text(errors="replace").startswith(pin)):
        raise ValueError(f"{name}: reviewer brief does not pin the verified candidate")


def verified_evidence(manifest, job, record, task_name, run, phases, sha, merge, verified_head):
    """Check original review, task-linked check and integration receipts."""
    name = job["name"]
    if not df_actions._run_exists(run):
        raise ValueError(f"{name}: original worker journal is unavailable")
    launches = df_actions._launches(run, task_name)
    if any(not entry["end"] for entry in launches):
        raise ValueError(f"{name}: original launch still pending")
    # Running journals retain writer_pending until the candidate event.
    worker, outcome = df_actions._launch_result(run, task_name, "worker")
    if not worker or not worker["start"] or not df_actions._succeeded(outcome):
        raise ValueError(f"{name}: no successful completed worker launch")
    review_label = df_actions._rereview_label(record)
    launch, result = df_actions._launch_result(run, task_name, "reviewer", review_label)
    if not launch or not result or launch != launches[-1]:
        raise ValueError(f"{name}: no completed independent reviewer launch")
    if not df_actions._read_only_review(launch, result, review_label):
        raise ValueError(f"{name}: reviewer launch was not completed in read-only mode")
    verdict, reviewed_report, _ = df_actions._review_verdict(run, launch["end"], result)
    if verdict != "PASS":
        raise ValueError(f"{name}: original reviewer did not record PASS")
    report = launch["end"].get("launch", {}).get("report")
    if not isinstance(report, str) or reviewed_report != Path(report) or not Path(report).is_file():
        raise ValueError(f"{name}: reviewer report is unavailable")
    require_brief_pin(name, task_name, run, launch, sha)

    # Validate the task-linked candidate receipt against its original task run.
    check_id = record.get("candidate_check_id")
    if not isinstance(check_id, str) or not re.fullmatch(r"[a-f0-9]{32}", check_id):
        raise ValueError(f"{name}: missing candidate check receipt ID")
    candidate = record | {"job_id": check_id, "revision": sha, "queue_cwd": str(Path(job["cwd"]).resolve())}
    manifest = manifest | {"pwq": str(df_stage.canonical_pwq(manifest))}
    check = df_stage.candidate_check(manifest, candidate, Path(job["cwd"]).resolve(), run, task_name)

    # The final integration receipt must prove each configured phase on the
    # exact pinned merge, and the merge must be the no-ff merge of base + SHA.
    checks = record.get("integration_checks")
    if not isinstance(checks, list) or len(checks) != len(phases):
        raise ValueError(f"{name}: verified integration receipts are incomplete")
    integration = Path(manifest["integration"])
    branch = df_flow.integration_branch(manifest)
    if branch != job["target"]:
        raise ValueError(f"{name}: integration branch changed")
    head = git(integration, "rev-parse", "--verify", "refs/heads/" + branch)
    if git(integration, "merge-base", "--is-ancestor", verified_head, head, check=False) != 0:
        raise ValueError(f"{name}: verified integration head is no longer on {branch}")
    if git(integration, "merge-base", "--is-ancestor", merge, verified_head, check=False) != 0:
        raise ValueError(f"{name}: verified candidate merge is absent from the pinned integration head")
    receipt_refs = []
    for phase, item in zip(phases, checks):
        submission = item.get("submission") if isinstance(item, dict) else None
        result = item.get("result") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.get("phase") != phase or not isinstance(submission, dict)
                or not isinstance(submission.get("id"), str)
                or not re.fullmatch(r"[a-f0-9]{32}", submission["id"])
                or submission.get("revision") != verified_head or submission.get("state") != "queued"
                or result != {"id": submission["id"], "revision": verified_head, "state": "passed"}):
            raise ValueError(f"{name}: {phase} has no pinned passing receipt")
        receipt = df_stage._queue(manifest, integration, "status", submission["id"])
        if (receipt.get("id") != submission["id"] or receipt.get("revision") != verified_head
                or receipt.get("state") != "passed" or receipt.get("kind") != phase
                or receipt.get("checkout") != str(integration.resolve())
                or type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0
                or not isinstance(receipt.get("job"), str) or not isinstance(receipt.get("log"), str)):
            raise ValueError(f"{name}: {phase} receipt no longer verifies")
        receipt_refs.append(str(Path(receipt["job"]) / "job.json"))
    parents = git(integration, "rev-list", "--parents", "-n", "1", merge).split()
    if len(parents) != 3 or parents[2] != sha:
        raise ValueError(f"{name}: integration merge does not have the reviewed candidate as second parent")
    tree = git(integration, "rev-parse", f"{merge}^{{tree}}")
    expected = git(integration, "merge-tree", "--write-tree", parents[1], sha).splitlines()[0]
    if tree != expected:
        raise ValueError(f"{name}: integration merge tree differs from the reviewed candidate merge")
    return check, report, launch, receipt_refs, head


def reconcile_spec(manifest_path, name, approver, authority, landing_commit, *, proof=None):
    """Return a close spec only when terminal flow and journal evidence agree.

    `approver` and `authority` are required human-supplied standing delivery
    authority. Flow admission booleans are deliberately not treated as approval.
    """
    if not approver.strip() or not authority.strip():
        raise ValueError("explicit approver and standing delivery authority are required")
    manifest = df_flow.read_manifest(Path(manifest_path))
    jobs = {job["name"]: job for job in manifest["jobs"]}
    if name not in jobs:
        raise ValueError(f"{name}: not present in the flow manifest")
    job = jobs[name]
    if df_flow.approval_reason(job):
        raise ValueError(f"{name}: flow admission is blocked")
    if git_common(manifest["integration"]) != git_common(job["destination"]):
        raise ValueError(f"{name}: destination is not in the flow integration repository")
    registry = RunRegistry()
    state_path = registry.root / "flows" / manifest["group"] / "state.json"
    state = df_flow.load_state(state_path, manifest["group"])
    record = state.get("jobs", {}).get(name)
    if not isinstance(record, dict) or record.get("phase") != "verified":
        raise ValueError(f"{name}: flow job is not verified")
    if (record.get("spec") != df_flow.identity(job) or state.get("integration") != manifest["integration"]
            or state.get("target") != job["target"] or job["checks"] != ["review"]):
        raise ValueError(f"{name}: flow identity changed or unsupported task checks")
    sha, merge, verified_head = verified_pins(state, name, record)
    run_name = record.get("run_name")
    if not isinstance(run_name, str):
        raise ValueError(f"{name}: missing original run assignment")
    *_, task_name, run = df_actions._paths(manifest, job | {"run_name": run_name}, record["attempt"])
    phases = manifest.get("phases", df_stage.DEFAULT_PHASES)
    check, report, launch, receipt_refs, head = verified_evidence(
        manifest, job, record, task_name, run, phases, sha, merge, verified_head)
    reviewer_start = launch["start"]["launch"]
    integration = Path(manifest["integration"])
    branch = job["target"]

    folder = df.run_folder(task_name)
    task = json.loads(df.factory(folder, "packet", task_name).stdout)["task"]
    delivery = task["spec"]["delivery"]
    if (str(Path(task["spec"]["workspace"]).resolve()) != str(Path(job["cwd"]).resolve())
            or str(Path(delivery["source"]).resolve()) != str(Path(job["cwd"]).resolve())
            or git_common(delivery["destination"]) != git_common(job["destination"])
            or delivery.get("target_branch") != job["target"]):
        raise ValueError(f"{name}: flow manifest and original task delivery do not match")
    if task["spec"]["checks"] != ["review"] or folder.resolve() != run.resolve():
        raise ValueError(f"{name}: original task run or checks differ")
    landing = landing_commit(integration, sha, head)
    if (not landing or len(landing[1]) != 2
            or git(integration, "merge-base", "--is-ancestor", merge, landing[0], check=False)):
        raise ValueError(f"{name}: target landing does not include the verified merge")
    if git(integration, "rev-parse", "--verify", "refs/heads/" + branch) != head:
        raise ValueError(f"{name}: integration branch moved during evidence verification")
    if proof is not None:
        proof.update(group=manifest["group"], integration=manifest["integration"],
                     job=job, record=record, landing=landing[0])
    if task["status"] in {"accepted", "blocked", "delivering", "delivered"}:
        approval = task["attempts"][-1].get("approval") if task["attempts"] else None
        if not isinstance(approval, dict) or approval.get("identity") != sha:
            raise ValueError(f"{name}: existing {task['status']} journal has no matching approval")
        approved_delivery = approval.get("delivery", {})
        if any(approved_delivery.get(key) != delivery.get(key)
               for key in ("adapter", "destination", "target_branch", "branch")):
            raise ValueError(f"{name}: existing approval names a different delivery")
        if task["status"] == "delivered" and task.get("receipt", {}).get("identity") != sha:
            raise ValueError(f"{name}: delivered receipt differs from the verified flow candidate")
        return sha, None, task_name
    if (task["status"] != "running"
            or task["current_attempt"] != f"{task_name}-attempt-1"):
        raise ValueError(f"{name}: journal status or current attempt changed")

    # A sync can introduce a previously verified merge through a side branch.
    # Pin only a unique common ancestor, before recording any close events.
    bases = git(integration, "merge-base", "--all", sha, landing[1][0]).splitlines()
    if len(bases) != 1:
        raise ValueError(f"{name}: ambiguous historical landing base")
    _git_inspect(delivery | {"identity": sha, "expected_base": bases[0], "integration_merge": landing[0]})
    evidence_ref = "\n".join([str(Path(check["job"]) / "job.json"), *receipt_refs])
    return sha, {
        "landing_base": bases[0], "rebase_reason": "Verified common base before historical integration landing",
        "reviewer": "Independent df-flow reviewer", "review_reference": report,
        "approver": approver, "authority": authority,
        "source": "verified df-flow candidate and integration receipts",
        "review_verdict": "accept", "review_launch_id": reviewer_start["id"],
        "evidence": {check_id_name: {"method": "Pinned candidate check and verified integration phases",
                                     "reference": evidence_ref, "result": "pass"}
                     for check_id_name in task["spec"]["checks"]},
    }, task_name
