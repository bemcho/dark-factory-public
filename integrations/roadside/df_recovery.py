"""Shared validation for integration recovery and repair admission."""
import math
import re
import time
from pathlib import Path

import df_flow as flow
from df_stage import canonical_pwq, failed_batch_receipt_error, repairable_failure, staging_lock
from dark_factory.promotion import GIT_OBJECT_ID, _git, _git_layout, _require_quiet
from dark_factory.queue_lanes import current_home, lane_homes
from dark_factory.state import require


def failed_stage_receipt(manifest, state, owner, ident, *, allow_cancelled=False):
    require(isinstance(ident, str) and re.fullmatch(r"[a-f0-9]{32}", ident), "invalid pwq receipt ID")
    record = state["jobs"][owner]
    checkout = manifest["integration"]
    batch = "stage_batch" in state
    # Batch polling uses the flow checkout and does not set a per-job integration path.
    saved_checkout = state.get("integration") if batch else None
    require(state.get("integration") == record.get("integration", saved_checkout) == record.get("queue_cwd")
            == checkout, "integration checkout does not match the saved flow and queue paths")
    phases = state.get("stage_phases")
    require(phases == manifest["phases"], "integration phases do not match the saved phase list")
    index = record.get("phase_index")
    require(type(index) is int and 0 <= index < len(phases), "invalid saved verification phase index")
    blocked_reason = record.get("reason", "")
    if batch:
        prefix = f"{owner}: "
        require(isinstance(blocked_reason, str) and blocked_reason.startswith(prefix),
                "flow block reason does not match the batch owner")
        blocked_reason = blocked_reason.removeprefix(prefix)

    # Read the durable queue record. Nonterminal pwq status can contact systemd.
    paths = [home / ident / "job.json" for home in lane_homes(current_home()).values()]
    records = [path for path in paths if path.is_file()]
    require(len(records) == 1, "expected one local pwq receipt for the supplied ID")
    receipt = flow.read_json(records[0])
    expected = dict(id=ident, kind=phases[index], revision=record["revision"], checkout=checkout)
    require(isinstance(receipt, dict) and all(receipt.get(key) == value for key, value in expected.items()),
            "pwq receipt does not match the failed integration phase, revision and checkout")
    result = receipt.get("state")
    if allow_cancelled and result == "interrupted" and receipt.get("error") == "cancelled":
        canonical_pwq(manifest)
        require(batch and phases[index] == "test", "only a cancelled batch test can use stage repair")
        checks = state["stage_batch"]["checks"]
        ended = receipt.get("ended")
        require(index < len(checks) and checks[index].get("submission_key") == ident
                and checks[index].get("queue_home") == str(records[0].parent.parent)
                and receipt.get("submission_key") == ident and receipt.get("resource_group") == state["group"]
                and type(ended) in (int, float) and 0 < ended < math.inf,
                "cancelled batch test does not match the saved queue submission and terminal receipt")
    else:
        require(result == "failed", "pwq receipt does not match the failed integration phase, revision and checkout")
    # Match the reason written by df_stage._poll to rule out other ways of blocking.
    require(blocked_reason == f"pwq {result}: {receipt.get('error', '')}".strip(),
            "flow block reason does not match the pwq failure")
    return receipt


def require_quiescent(state):
    for name, entry in state["jobs"].items():
        require("in_flight" not in entry and entry.get("uncertain_dispatch", False) is False
                and entry["phase"] not in flow.POLL and not entry["reason"].startswith("interrupted during "),
                f"flow has an in-flight or uncertain operation for {name}")
    refill = state.get("refill", {})
    require(isinstance(refill, dict) and refill.get("status") != "uncertain",
            "flow has an uncertain refill")


def approved_job(manifest, state, name, record):
    job = next((job for job in manifest["jobs"] if job["name"] == name), None)
    require(job and record.get("spec") == flow.identity(job), "job does not match its saved execution spec")
    job = flow.effective_job(job, state)
    approval_block = flow.approval_reason(job)
    require(not approval_block, f"{name}: {approval_block}")
    require(all(state["jobs"].get(dep, {}).get("phase") == "verified" for dep in job["depends_on"]),
            f"{name}: job dependencies must already be verified")
    require(state.get("target") == job["target"], "integration branch does not match the saved job target")
    return job


def blocked_owner(manifest, state, name, ident):
    record = state["jobs"].get(name)
    require(record and state.get("stage_owner") == name and record["phase"] == "blocked",
            "job must be the blocked integration stage owner")
    require_quiescent(state)
    approved_job(manifest, state, name, record)
    require(record.get("job_id") == ident, "receipt ID does not match the blocked job")
    return record


def merge_parents(checkout, revision):
    parents = _git(checkout, "--no-replace-objects", "rev-list", "--parents", "-n", "1", revision).split()
    require(len(parents) == 3 and parents[0] == revision,
            "failed integration revision must be a two-parent merge")
    return parents[1:]


def validate_batch_failure(state, batch, owner, ident, failure_state):
    lead = state["jobs"][owner]
    for name in batch["members"]:
        require(state["jobs"][name]["reason"] == lead["reason"],
                f"{name}: batch block reason differs from its owner")
    receipt_error = failed_batch_receipt_error(batch["checks"], state["stage_phases"], lead["phase_index"],
                                               batch["head"], ident, failure_state)
    require(not receipt_error, receipt_error)


def batch_merge_chain(state, batch, checkout, owner):
    """Return each member's first-parent delta after validating the whole chain."""
    deltas = {}
    members = batch["members"]
    require(batch["merged"] == len(members), "repair requires a fully merged integration batch")
    lead = state["jobs"][owner]
    head, previous = batch["head"], batch.get("base")
    require(head == lead["revision"] and isinstance(previous, str) and GIT_OBJECT_ID.fullmatch(previous),
            "failed integration batch does not match the saved base and head pins")
    for name in members:
        record = state["jobs"][name]
        reviewed, merge = record.get("reviewed_revision"), record.get("merge_revision")
        require(all(isinstance(pin, str) and GIT_OBJECT_ID.fullmatch(pin) for pin in (reviewed, merge))
                and record["revision"] == (head if name == owner else reviewed)
                and merge_parents(checkout, merge) == [previous, reviewed],
                f"{name}: failed integration batch does not match the saved merge chain")
        deltas[name] = (previous, merge)
        previous = merge
    require(previous == head, "saved batch merge chain does not end at the failed head")
    return deltas


def validate_batch(manifest, state, batch, checkout, owner, ident, failure_state="failed"):
    for name in batch["members"]:
        approved_job(manifest, state, name, state["jobs"][name])
    batch_merge_chain(state, batch, checkout, owner)
    validate_batch_failure(state, batch, owner, ident, failure_state)


def failed_stage_merge_pins(manifest, state, checkout, owner, ident, failure_state):
    if batch := state.get("stage_batch"):
        validate_batch(manifest, state, batch, checkout, owner, ident, failure_state)
        return batch["members"], batch["base"], None
    record = state["jobs"][owner]
    revision = record["revision"]
    base, reviewed = merge_parents(checkout, revision)
    require(record.get("reviewed_revision", reviewed) == reviewed
            and record.get("merge_revision", revision) == revision,
            "failed integration merge does not match the saved owner pins")
    return [owner], base, reviewed


def validate_repair_resume(manifest, state, batch, name):
    """Replay the failed receipt and merge pins behind each prepared repair."""
    canonical_pwq(manifest)
    members = batch["members"]
    owner = members[0]
    jobs = state["jobs"]
    lead = jobs[owner]
    require(state["stage_owner"] == owner and members[-1] == name and len(members) == batch["merged"] + 1
            and lead["revision"] == batch["head"] and lead["phase_index"] == 0,
            "repair stage no longer matches the failed head")
    history = lead.get("stage_repair_history", [])
    require(isinstance(history, list) and len(history) + 1 < len(members), "invalid repair history")
    chain = [*history, lead["stage_repair"]]
    seen = set()
    for index, evidence in enumerate(chain, start=len(members) - len(chain)):
        fix = members[index]
        pin = jobs[fix]["revision"] if fix == name else jobs[fix]["reviewed_revision"]
        receipt = evidence["receipt"]
        ident = receipt["id"]
        require(evidence["repair"] == fix and evidence["repair_revision"] == pin
                and receipt["revision"] == jobs[members[index - 1]]["merge_revision"]
                and isinstance(ident, str) and re.fullmatch("[0-9a-f]{32}", ident) and ident not in seen
                and repairable_failure(state["stage_phases"], evidence["phase_index"]),
                "repair evidence does not match the recorded merge chain")
        seen.add(ident)
        # Reconstruct the original failure without modifying the live flow.
        prior = {member: dict(jobs[member], reason=evidence["blocked_reason"]) for member in members[:index]}
        prior[owner].update(revision=receipt["revision"], phase_index=evidence["phase_index"])
        # Only rewind prefix members. External dependencies retain their real phases.
        failed = dict(state, jobs=jobs | prior)
        previous = evidence.get("batch")
        if previous is None:
            require(index == 1, "missing failed batch evidence")
            failed.pop("stage_batch")
        else:
            require(previous["members"] == members[:index] and previous["base"] == batch["base"],
                    "repair batch prefix changed")
            failed["stage_batch"] = previous
        require(failed_stage_receipt(manifest, failed, owner, ident, allow_cancelled=True) == receipt,
                "repair receipt changed")
        if previous is not None:
            validate_batch(manifest, failed, previous, Path(manifest["integration"]), owner, ident, receipt["state"])


def repair_revision(job, record, checkout, head):
    source = Path(job["cwd"])
    git_dir, common = _git_layout(source)
    require(git_dir != common and common == _git_layout(checkout)[1],
            "repair must be a linked task worktree in the integration repository")
    _require_quiet(source)
    revision = record["revision"]
    require(GIT_OBJECT_ID.fullmatch(revision) and _git(source, "rev-parse", "HEAD") == revision,
            "repair checkout must be pinned to the reviewed revision")
    require(_git(checkout, "--no-replace-objects", "rev-list", "-n", "1", revision, "--not", head) == revision,
            "reviewed repair revision is already in the integration checkout")
    return revision


def follow_up_history(state, record, batch, ident, revision):
    history = record.get("stage_repair_history", [])
    members = batch["members"]
    require(isinstance(history, list) and len(history) + 1 < len(members),
            "invalid integration repair history")
    history = [*history, record["stage_repair"]]
    # validate_batch has already matched these pins to the actual Git merge chain.
    jobs = state["jobs"]
    for index, evidence in enumerate(history, start=len(members) - len(history)):
        receipt = evidence.get("receipt") if isinstance(evidence, dict) else None
        require(isinstance(receipt, dict) and isinstance(receipt.get("id"), str)
                and re.fullmatch(r"[a-f0-9]{32}", receipt["id"])
                and isinstance(receipt.get("revision"), str) and GIT_OBJECT_ID.fullmatch(receipt["revision"]),
                "invalid integration repair history receipt")
        require(receipt["id"] != ident, "follow-up requires a distinct failed receipt")
        require(receipt["revision"] != revision, "follow-up requires a distinct failed head")
        name = members[index]
        require(evidence.get("repair") == name and evidence.get("repair_revision") == jobs[name]["reviewed_revision"]
                and receipt["revision"] == jobs[members[index - 1]]["merge_revision"],
                "failed batch does not include the prior pinned repair chain")
    return history


def resume_dependency_block(scheduler, manifest, owner, repair, ident, reason):
    """Reopen only a prepared batch falsely blocked by prefix-only replay."""
    state = scheduler.state
    batch = state.get("stage_batch", {})
    members = batch.get("members", [])
    jobs = state["jobs"]
    lead = jobs.get(owner, {})
    evidence = lead.get("stage_repair", {})
    require(members and members[0] == owner and members[-1] == repair and not batch["checks"]
            and evidence.get("repair") == repair and evidence.get("receipt", {}).get("id") == ident,
            "expected the original prepared repair and failed receipt")
    blocked = lead["reason"]
    require(any(blocked == f"{repair}: repair evidence changed ({member}: job dependencies must already be verified)"
                and any(dep not in members for dep in jobs[member]["spec"]["depends_on"])
                for member in members[:-1]), "expected an external dependency replay block")
    for member in members:
        record = jobs[member]
        require(record["phase"] == "blocked" and record["reason"] == blocked, "batch block changed")
        approved_job(manifest, state, member, record)
    require(not lead["job_id"] and "merge_revision" not in jobs[repair], "repair already advanced")
    validate_repair_resume(manifest, state, batch, repair)
    checkout = Path(manifest["integration"])
    require(flow.read_manifest(scheduler.manifest_path) == manifest, "manifest changed during repair validation")
    require(_git(checkout, "rev-parse", "HEAD") == batch["head"], "integration checkout moved from the failed revision")
    now = int(time.time())
    updated = jobs.copy()
    for member in members[:-1]:
        updated[member] = dict(jobs[member], phase="verify", reason="", updated=now)
    updated[repair] = dict(jobs[repair], phase="stage", reason="review PASS", updated=now)
    updated[owner]["repair_resume"] = dict(reason=reason, blocked_reason=blocked, receipt=ident, time=now)
    flow.save_state(scheduler.path, dict(state, jobs=updated))
    state["jobs"] = updated


def prepare_stage_repair(scheduler, manifest, owner, repair, ident, reason, *, follow_up=False, resume=False,
                         allow_cancelled=False):
    """Prepare a pinned repair while the caller owns the flow controller lock."""
    require(owner != repair, "repair must be a distinct job")
    require(re.fullmatch(r"[a-f0-9]{32}", ident), "invalid pwq receipt ID")
    require(reason.strip(), "repair reason must be nonempty")
    require(manifest["integration_batch_size"] >= 2, "repair requires integration_batch_size >= 2")
    state = scheduler.state
    root = scheduler.registry.root / "flows"
    batch = state.get("stage_batch")
    if resume:
        require_quiescent(state)
        record = state["jobs"].get(owner, {})
        require(not follow_up and state.get("stage_owner") == owner and record.get("stage_repair")
                and batch and repair in batch["members"], "expected a prepared repair")
    else:
        record = blocked_owner(manifest, state, owner, ident)
        if follow_up:
            require("stage_repair" in record and batch, "follow-up requires a previously repaired integration batch")
            require(len(batch["members"]) < flow.MAX_BATCH_SIZE + 1,
                    "follow-up would exceed the repaired integration batch maximum size")
        else:
            require("stage_repair" not in record, "integration repair is already recorded")
        require(not batch or repair not in batch["members"], "repair job is already an integration batch member")
        require(repairable_failure(state.get("stage_phases"), record.get("phase_index")),
                "repair requires a failed build, test, gate or final verify and a saved build phase")
    revision = record["revision"]
    require(GIT_OBJECT_ID.fullmatch(revision), "failed integration revision must be a full Git commit hash")
    checkout = Path(manifest["integration"])
    receipt = None if resume else failed_stage_receipt(manifest, state, owner, ident, allow_cancelled=allow_cancelled)
    index = record["phase_index"]
    canonical_pwq(manifest)

    candidate = state["jobs"].get(repair)
    require(candidate and (resume or candidate["phase"] == "stage" and candidate["reason"] == "review PASS"),
            "repair must be a staged job with a recorded review PASS")
    job = approved_job(manifest, state, repair, candidate)
    escalation = state.get("escalation", {})
    request = escalation.get("request", {}) if isinstance(escalation, dict) else None
    require(isinstance(request, dict) and request.get("status") != "uncertain",
            "flow has an uncertain escalation")
    with staging_lock(checkout, blocking=False), flow.flow_state_lock(root):
        other = scheduler.other_checkout_owner(manifest, root)
        require(not other, f"integration checkout held by flow {other}")
        branch = flow.integration_branch(manifest)
        flow.validate_reload(manifest, branch, state)
        active, pending, _, _ = flow.admission(scheduler.registry, scheduler.docs, state)
        require(not (active or pending), "flow has an active launch or pending writer")
        _require_quiet(checkout)
        require(_git(checkout, "rev-parse", "HEAD") == revision,
                "integration checkout moved from the failed revision")
        if resume:
            repair_revision(job, candidate, checkout, revision)
            return resume_dependency_block(scheduler, manifest, owner, repair, ident, reason)
        members, base, reviewed = failed_stage_merge_pins(manifest, state, checkout, owner, ident, receipt["state"])
        if follow_up:
            history = follow_up_history(state, record, batch, ident, revision)
        fix = repair_revision(job, candidate, checkout, revision)
        require(flow.read_manifest(scheduler.manifest_path) == manifest, "manifest changed during repair validation")
        require(_git(checkout, "rev-parse", "HEAD") == revision,
                "integration checkout moved from the failed revision")
        if receipt["state"] == "interrupted":
            require(failed_stage_receipt(manifest, state, owner, ident, allow_cancelled=True) == receipt,
                    "cancelled batch test receipt changed during repair validation")

        now = int(time.time())
        evidence = dict(receipt=receipt, blocked_reason=record["reason"], reason=reason,
                        phase_index=index, repair=repair, repair_revision=fix, time=now)
        updated = {**state, "jobs": {**state["jobs"]}}
        for name in members:
            updated["jobs"][name] = dict(state["jobs"][name], phase="verify", reason="", updated=now)
        record = updated["jobs"][owner]
        if batch:
            evidence["batch"] = batch
        else:
            record.update(reviewed_revision=reviewed, merge_revision=revision)
        if follow_up:
            record["stage_repair_history"] = history
        record.update(job_id="", phase_index=0, stage_repair=evidence)
        updated["stage_batch"] = dict(members=[*members, repair], base=base, head=revision,
                                      merged=len(members), checks=[])
        flow.save_state(scheduler.path, updated)
        state.update(updated)


def include_repair(scheduler, manifest, name, head):
    """Recognize a reviewed precursor without fabricating a second merge."""
    from dark_factory.merge_queue import check_batch

    state = scheduler.state
    records = state["jobs"]
    prior = records[name]
    job = approved_job(manifest, state, name, prior)
    owner = job["repair_for"]
    lead = records[owner]
    require(lead["phase"] == "verified" and lead["revision"] == head,
            "owner has not verified the authorized head")
    evidence = lead["stage_repair"]
    repair = evidence["repair"]
    fix = records[repair]
    approved_job(manifest, state, owner, lead)
    require(approved_job(manifest, state, repair, fix).get("repair_for") == owner and repair != name,
            "different repair owner or candidate")
    require(prior["phase"] == "stage" and prior["reason"] == "review PASS"
            and re.fullmatch("[0-9a-f]{32}", prior.get("job_id", "")), "missing reviewed candidate check")
    require(not state.get("stage_owner") and not state.get("stage_batch")
            and all(not row.get("in_flight") and not row.get("uncertain_dispatch")
                    for row in (prior, lead, fix)), "stage or dispatch still active")
    revision = prior["revision"]
    replacement = evidence["repair_revision"]
    require(GIT_OBJECT_ID.fullmatch(revision) and GIT_OBJECT_ID.fullmatch(replacement)
            and revision != replacement and fix["reviewed_revision"] == replacement
            and fix["merge_revision"] == head and fix["revision"] == head and fix["phase"] == "verified"
            and lead["integration_checks"] == fix["integration_checks"], "verified repair pins differ")
    checkout = Path(manifest["integration"])
    with staging_lock(checkout, blocking=False):
        failed = evidence["receipt"]["revision"]
        require(merge_parents(checkout, head) == [failed, replacement], "repair merge parents changed")
        repair_revision(job, prior, checkout, failed)
        _git(checkout, "--no-replace-objects", "merge-base", "--is-ancestor", revision, replacement)
        require(flow.integration_branch(manifest) == state["target"], "integration branch changed")
        tip = _git(checkout, "rev-parse", "HEAD")
        for member in (owner, repair):
            check_batch(checkout, tip, dict(group=state["group"], job=member, revision=head))
        require(flow.read_manifest(scheduler.manifest_path) == manifest, "manifest changed during reconciliation")
        if scheduler.dry_run:
            return
        state.get("leases", {}).pop(name, None)
        scheduler.update(prior, phase="verified", reason="", revision=head, reviewed_revision=revision,
                         included_by=repair, inclusion_revision=replacement, candidate_check_id=prior["job_id"],
                         job_id="", integration_checks=fix["integration_checks"], phase_index=len(fix["integration_checks"]))
