"""One-shot observations for coordinated flow reloads. Never mutates the controller."""
from contextlib import ExitStack
import hashlib
from pathlib import Path
import re
import time
import uuid

import df_actions
import df_flow as flow
import df_recovery as recovery
from dark_factory import channel
from dark_factory.file_events import wake_on_change
from dark_factory.promotion import GIT_OBJECT_ID, _git, _git_layout, _require_quiet
from dark_factory.queue_lanes import current_home, lane_homes
from dark_factory.state import require
from dark_factory.work_queue import JOB_ID, STATES, TERMINAL, durable_json, local_json


ADMISSION_WAITS = (
    "waiting for undeclared Git write scope of ", "waiting for overlapping Git write scope ",
    "waiting for overlapping job paths held by ", "waiting for resource key ", "waiting for line ",
    "waiting for GPU lease held by ", "waiting for lane ", "waiting for GPU capacity ",
    "waiting for cpu capacity ", "waiting for ram_gb capacity ", "waiting for disk_gb capacity ",
    "waiting for vram_gb capacity ", "waiting for gpu_percent capacity ",
)
MAIN_CONFLICT = "local main conflicts with integration; ask the supervisor to reconcile the branches"


def parked_sync(state, manifest, beat):
    sync = state["main_sync"]
    if not beat or beat.get("main_sync") != sync or sync.get("conflict") is not True:
        return False
    head, main = sync.get("head"), sync.get("main")
    if not all(isinstance(pin, str) and GIT_OBJECT_ID.fullmatch(pin) for pin in (head, main)):
        return False
    if sync["reason"] == "resolution ready for an approved stage":
        resolution = manifest.get("sync_resolution")
        return bool(resolution and resolution == sync.get("resolution")
                    and resolution["head"] == head and resolution["main"] == main)
    return sync["reason"] == MAIN_CONFLICT and "resolution" not in sync and "sync_resolution" not in manifest


def matching_wait(job, state, beat):
    waits = beat.get("waiting_jobs", {})
    wait = waits.get(job["name"]) if isinstance(waits, dict) else None
    scheduler = state.get("scheduler")
    saved = scheduler.get("waiting_jobs") if isinstance(scheduler, dict) else None
    if isinstance(wait, dict) and isinstance(saved, dict) and wait == saved.get(job["name"]):
        return wait
    return {}


def parked_job(job, row, state, beat):
    if not beat or not row:
        return False
    wait = matching_wait(job, state, beat)
    reason, since = wait.get("reason"), wait.get("since")
    held = (row["phase"] == "repair" and row["reason"] == "worker launch failed"
            and job.get("blocked") is True and reason == "manifest blocker present")
    if not (isinstance(reason, str) and (held or reason.startswith(ADMISSION_WAITS))
            and type(since) is int and 0 < since <= beat["timestamp"] and row["updated"] <= beat["timestamp"]
            and wait.get("phase") == row["phase"]):
        return False
    # A repair keeps the review decision in the row. Its admission wait lives in the scheduler.
    if row["phase"] == "repair":
        return (held or row["reason"] == "review requested repair") and since >= row["updated"] and row["attempt"] > 0
    return row["phase"] == "ready" and reason == flow.wait_description(job, row["reason"])


def busy_reason(state, manifest, *, beat=None):
    if state.get("stage_owner") or state.get("stage_batch"):
        return "integration stage owned"
    repair = None
    if leases := state.get("leases"):
        if not beat or len(leases) != 1 or state.get("main_sync") or beat.get("main_sync") or beat.get("lane_wait"):
            return "active leases"
        repair = next(iter(leases))
        row = state["jobs"].get(repair, {})
        job = next((j for j in manifest["jobs"] if j["name"] == repair), None)
        if not job or row.get("phase") != "repair" or not parked_job(job, row, state, beat):
            return "active leases"
    if state.get("main_sync") and not parked_sync(state, manifest, beat):
        return "main synchronization pending"
    for name, row in state["jobs"].items():
        if row.get("in_flight") or row.get("uncertain_dispatch"):
            return f"unresolved handoff for {name}"
        if name != repair and row["phase"] not in {"ready", "verified", "blocked"}:
            return f"{name} in {row['phase']}"
    for job in manifest["jobs"]:
        row = state["jobs"].get(job["name"], {})
        if row.get("phase", "ready") == "ready" and job["approved"] and not job.get("blocked"):
            if not parked_job(job, row, state, beat):
                return f"{job['name']} still eligible for admission"
    return ""


def group_receipts(homes, group, *, checkouts=()):
    # A queue worker can outlive its controller's current job_id.
    for home in homes:
        for path in home.glob("*/job.json"):
            if JOB_ID.fullmatch(path.parent.name):
                job = local_json(path)
                if not job:
                    require(not checkouts, f"unable to confirm queue job {path.parent.name}")
                    continue
                if job.get("resource_group") != group and job.get("checkout") not in checkouts:
                    continue
                if not isinstance(job.get("state"), str) or job["state"] not in TERMINAL:
                    yield path.parent.name


def receipts(homes, pins, group):
    pending = []
    for ident in sorted(pins):
        paths = [root / ident / "job.json" for root in homes if (root / ident / "job.json").is_file()]
        require(len(paths) == 1, f"missing or ambiguous queue receipt {ident}")
        job = local_json(paths[0])
        require(job and job.get("id") == ident and job.get("resource_group") in (None, "", group)
                and isinstance(job.get("state"), str) and job["state"] in STATES, f"invalid or unrelated queue receipt {ident}")
        if job["state"] in {"failed", "interrupted"}:
            raise ValueError(f"queue job {ident} {job['state']}")
        if job["state"] not in TERMINAL:
            pending.append(paths[0])
    return pending


def fresh_heartbeat(path, group):
    beat = local_json(path) or {}
    stamp = beat.get("timestamp")
    require(beat.get("group") == group and type(stamp) is int
            and abs(time.time() - stamp) <= 3 * flow.df_heartbeat.INTERVAL, "missing or stale heartbeat")
    require(not str(beat.get("summary", "")).endswith(" | slow scheduler"), "slow scheduler heartbeat")
    return beat


def held_worker_exit(docs, job, row):
    """Prove the held attempt ended, without authorizing another launch."""
    name = df_actions._attempt_name(job, row["attempt"])
    require(row.get("run_name") == name, "held worker attempt changed")
    run = df_actions._existing_run(docs, name)
    require(run is not None, "missing held worker journal")
    path = run / "run" / "events.json"
    require(path.resolve() == path, "unexpected worker journal path")
    evidence = df_actions._events(run)
    launches = [e for e in evidence if "launch" in e]
    require(len(launches) == 2 and all(e.get("task_id") == name and e.get("attempt_id") == f"{name}-attempt-1"
            and isinstance(e["launch"], dict) and e["launch"].get("role") == "worker"
            and e["launch"].get("cwd") == job["cwd"] for e in launches), "ambiguous held worker journal")
    start, end = (e["launch"] for e in launches)
    code = end.get("exit_code")
    require(start.get("phase") == "start" and end.get("phase") == "end"
            and isinstance(start.get("id"), str) and start["id"] and start["id"] == end.get("id")
            and end.get("outcome") == "exited" and end.get("completion") == "failed"
            and type(code) is int and code != 0 and end.get("returncode") == code,
            "missing confirmed failed worker exit")
    return lambda: (df_actions._existing_run(docs, name) == run and path.resolve() == path
                    and df_actions._events(run) == evidence)


def passed_branch_check(homes, state, job, row, *, label):
    checkout = Path(job["cwd"])
    require(row.get("queue_cwd") == str(checkout), f"mismatched {label} checkout")
    ident = row.get("job_id")
    require(isinstance(ident, str) and JOB_ID.fullmatch(ident), f"missing {label} check ID")
    paths = [root / ident / "job.json" for root in homes if (root / ident / "job.json").is_file()]
    require(len(paths) == 1, f"missing or ambiguous {label} check")
    receipt = local_json(paths[0])
    check = dict(id=ident, kind="check", resource_group=state["group"], checkout=str(checkout),
                 revision=row["revision"], state="passed")
    require(isinstance(receipt, dict) and all(receipt.get(key) == value for key, value in check.items()),
            f"{label} check does not match")
    return paths[0], receipt


def require_parked_repair(registry, docs, homes, state, manifest):
    recovery.require_quiescent(state)
    escalation = state.get("escalation", {})
    request = escalation.get("request", {}) if isinstance(escalation, dict) else None
    require(isinstance(request, dict) and request.get("status") != "uncertain", "uncertain escalation")
    name, = state["leases"]
    row = state["jobs"][name]
    if row["reason"] == "worker launch failed":
        job = next((j for j in manifest["jobs"] if j["name"] == name), None)
        require(job and job.get("blocked") is True and job["approved"] and job["independent"]
                and row.get("spec") == flow.identity(job) and job["target"] == state.get("target")
                and not row.get("job_id") and not row.get("retry_reserved") and not row.get("handoff_result_id"),
                "held worker does not match the saved job")
        unchanged = held_worker_exit(docs, job, row)
    else:
        job = recovery.approved_job(manifest, state, name, row)
        path, receipt = passed_branch_check(homes, state, job, row, label="repair")

        def unchanged():
            return local_json(path) == receipt

    checkout = Path(job["cwd"])
    require(flow.write_scope(job), "missing repair write scope")
    expected = flow.worker_lease(job, flow.scope_repository(checkout))
    require(state["leases"][name] == expected, "repair lease does not match the approved job")
    with flow.df_stage.staging_lock(checkout, blocking=False):
        _require_quiet(checkout)
        require(_git(checkout, "rev-parse", "HEAD") == row["revision"], "repair checkout moved")
        require(not flow.active_checkout_run(registry, docs, checkout), "repair checkout in use")
        require(not next(group_receipts(homes, state["group"], checkouts=(str(checkout),)), None),
                "queue job pending for repair group or checkout")
        require(unchanged() and _git(checkout, "rev-parse", "HEAD") == row["revision"],
                "repair evidence or checkout changed")


def observe(registry, folder, manifest, baseline, pins, *, allow_idle_waits=False):
    group = manifest["group"]
    path = folder / "state.json"
    require(path.is_file(), "missing flow state")
    state = flow.load_state(path, group)
    beat = fresh_heartbeat(path.with_name("heartbeat.json"), group)
    stamp = beat["timestamp"]
    for name, row in flow.current_blockers(state, manifest).items():
        if name == state.get("stage_owner") or row != baseline.get(name):
            raise ValueError(f"{name} blocked")
    pins.update(active_checks(state))
    homes = lane_homes(current_home()).values()
    pending = receipts(homes, pins, group)
    reason = busy_reason(state, manifest)
    quiescent = False
    if (allow_idle_waits and reason and state.get("integration") == manifest["integration"]
            and beat.get("manifest_job_ids") == sorted(job["name"] for job in manifest["jobs"])
            and not str(beat.get("summary", "")).endswith((" | invalid manifest", " | outcome pinned"))):
        reason = busy_reason(state, manifest, beat=beat)
        quiescent = not reason
    if not reason and not pending:
        docs = flow.recovery_docs(state)
        if any(sum(flow.occupied_slots(run)) for run in flow.group_runs(registry, docs, group)):
            reason = "unresolved journal launch or handoff"
        else:
            if state.get("leases"):
                try:
                    require_parked_repair(registry, docs, homes, state, manifest)
                except (OSError, RuntimeError, ValueError) as error:
                    return f"unconfirmed repair wait: {error}", [], False
            else:
                pins.update(group_receipts(homes, group))
            pending = receipts(homes, pins, group)
    if pending:
        reason = f"queue job {pending[0].parent.name} pending"
    if not reason and quiescent:
        integration = Path(manifest["integration"])
        try:
            with flow.df_stage.staging_lock(integration, blocking=False) as lock_fd:
                if sync := state.get("main_sync"):
                    branch = state.get("target")
                    if flow.df_stage.local_main_pins(integration, branch) != (sync["head"], sync["main"]):
                        reason = "main synchronization pins changed during reload check"
                    else:
                        flow.df_stage.require_sync_checkout(integration, branch, lock_fd)
        except (OSError, RuntimeError, ValueError):
            reason = "integration checkout unavailable for reload check"
    if not reason and (not path.is_file() or flow.load_state(path, group) != state
                       or quiescent and local_json(folder / "heartbeat.json") != beat
                       or time.time() - stamp > 3 * flow.df_heartbeat.INTERVAL):
        reason = "flow changed during drain check"
    return reason, pending, quiescent


def require_parked_stage(state, manifest, beat, ident):
    require(not state.get("main_sync"), "main synchronization is pending")
    escalation = state.get("escalation", {})
    request = escalation.get("request", {}) if isinstance(escalation, dict) else None
    require(isinstance(request, dict) and request.get("status") != "uncertain",
            "flow has an uncertain escalation")
    members = set(state.get("stage_batch", {}).get("members", [state["stage_owner"]]))
    jobs = {job["name"]: job for job in manifest["jobs"]}
    held = []
    for name in state.get("leases", {}):
        row = state["jobs"].get(name, {})
        if name in members:
            continue
        require(row.get("phase") == "stage" and row.get("reason") == "review PASS"
                and GIT_OBJECT_ID.fullmatch(row["revision"]), f"unconfirmed lease for {name}")
        job = jobs.get(name)
        if not job or job.get("blocked") is not True:
            recovery.approved_job(manifest, state, name, row)
            continue
        require(job.get("repair_for") not in members and name not in manifest.get("included_repairs", {}),
                f"{name}: manifest hold is on a repair for the failed stage or an authorized inclusion")
        require(job["approved"] and job["independent"] and row.get("spec") == flow.identity(job)
                and job["target"] == state.get("target") and row["attempt"] > 0
                and all(state["jobs"].get(dep, {}).get("phase") == "verified" for dep in job["depends_on"]),
                f"{name}: manifest hold does not match an approved independent reviewed job")
        wait = matching_wait(job, state, beat)
        since = wait.get("since")
        require(wait.get("phase") == "stage" and wait.get("reason") == "manifest blocker present"
                and type(since) is int and 0 < since <= beat["timestamp"] and row["updated"] <= since,
                f"{name}: missing or mismatched stage hold wait")
        held.append(job)
    for name, row in state["jobs"].items():
        require(row["phase"] in {"ready", "verified", "blocked", "stage"}, f"{name} in {row['phase']}")
    automatic = flow.authorized_repairs(manifest)
    for job in manifest["jobs"]:
        job = flow.effective_job(job, state)
        name = job["name"]
        row = state["jobs"].get(name, {})
        if row.get("phase") == "stage" and not flow.approval_reason(job):
            require(not (ident and automatic.get(name) == ident and job.get("repair_for") == state["stage_owner"]),
                    f"authorized automatic integration repair {name} is staged")
            require(name not in manifest.get("included_repairs", {}),
                    f"authorized repair inclusion {name} is staged")
        if row.get("phase", "ready") == "ready" and not flow.approval_reason(job):
            require(all(dependency in state["jobs"] for dependency in job["depends_on"]),
                    f"unrecorded dependencies for {name}")
            require(flow.dependency_reason(job, state) or parked_job(job, row, state, beat),
                    f"{name} still eligible for admission")
    return held


def held_stage_checkout(job, state, docs, homes, repository):
    name = job["name"]
    row = state["jobs"][name]
    checkout = Path(job["cwd"])
    git_dir, common = _git_layout(checkout)
    require(git_dir != common and common == repository, f"{name}: expected a linked worktree in the integration repository")
    require(flow.write_scope(job) and state["leases"][name] == flow.worker_lease(job, str(common)),
            f"{name}: held stage lease does not match the approved job scope")
    attempt = row.get("run_name")
    require(attempt == df_actions._attempt_name(job, row["attempt"]), f"{name}: held stage attempt changed")
    run = df_actions._existing_run(docs, attempt)
    require(run is not None, f"{name}: missing held stage journal")
    events = df_actions._events(run)
    require(events, f"{name}: missing held stage journal")
    label = f"{name} held stage"
    path, receipt = passed_branch_check(homes, state, job, row, label=label)
    link = dict(run_dir=str(run / "run"), task_id=attempt, attempt_id=f"{attempt}-attempt-1")
    require(receipt.get("task_link") == link and type(receipt.get("exit_code")) is int and receipt["exit_code"] == 0,
            f"{name}: held stage check does not prove a successful check of the reviewed attempt")

    def confirm():
        _require_quiet(checkout)
        branch = _git(checkout, "branch", "--show-current")
        require(branch and receipt.get("checkout_branch") == branch
                and _git(checkout, "rev-parse", "HEAD") == row["revision"],
                f"{name}: held stage checkout moved from the reviewed branch or revision")
        require(passed_branch_check(homes, state, job, row, label=label) == (path, receipt),
                f"{name}: held stage check changed")
        require(df_actions._events(run) == events, f"{name}: held stage journal changed")

    confirm()
    return confirm


def failed_stage_status(manifest_path):
    """Report a one-time observation while retaining the failed stage and leases."""
    source = manifest_path.read_bytes()
    manifest = flow.read_manifest(manifest_path)
    registry = flow.RunRegistry()
    group, checkout = manifest["group"], Path(manifest["integration"])
    root = registry.root / "flows"
    path = root / group / "state.json"
    beat_path = path.with_name("heartbeat.json")
    state = flow.load_state(path, group)
    owner = state.get("stage_owner")
    record = state["jobs"].get(owner, {})
    require(record.get("phase") == "blocked", "no saved blocked integration stage")
    ident, revision = record.get("job_id", ""), record["revision"]
    report = dict(owner=owner, receipt=ident, revision=revision, phase="blocked", failure=record["reason"],
                  quiescent=False)
    try:
        require(isinstance(ident, str) and JOB_ID.fullmatch(ident), "missing or invalid failed receipt ID")
        require(GIT_OBJECT_ID.fullmatch(revision), "invalid failed integration revision")
        recovery.blocked_owner(manifest, state, owner, ident)
        beat = fresh_heartbeat(beat_path, group)
        issues = str(beat.get("summary", "")).split(" | ")
        require(beat.get("manifest_job_ids") == sorted(job["name"] for job in manifest["jobs"])
                and not {"invalid manifest", "outcome pinned"}.intersection(issues),
                "heartbeat does not confirm the current manifest")
        receipt = recovery.failed_stage_receipt(manifest, state, owner, ident, allow_cancelled=True)
        held = require_parked_stage(state, manifest, beat, ident if receipt["state"] == "failed" else None)
        docs = flow.recovery_docs(state)
        homes = lane_homes(current_home()).values()
        with flow.df_stage.staging_lock(checkout, blocking=False), ExitStack() as locks:
            branch = flow.integration_branch(manifest)
            flow.validate_reload(manifest, branch, state)
            _require_quiet(checkout)
            require(_git(checkout, "rev-parse", "HEAD") == revision,
                    "integration checkout moved from the failed revision")
            _, base, _ = recovery.failed_stage_merge_pins(manifest, state, checkout, owner, ident, receipt["state"])
            require(state.get("stage_base", base) == base, "failed integration merge base does not match the saved pin")
            held_checkouts = [Path(job["cwd"]) for job in held]
            confirmations = []
            if held:
                _, repository = _git_layout(checkout)
                for job, candidate in zip(held, held_checkouts):
                    locks.enter_context(flow.df_stage.staging_lock(candidate, blocking=False))
                    confirmations.append(held_stage_checkout(job, state, docs, homes, repository))
            parked = {key: value for key, value in state.items() if key not in {"stage_owner", "stage_batch"}}
            scheduler = flow.Flow(path, parked, registry, docs, dry_run=True)
            with flow.flow_state_lock(root, create=False):
                require(not (reason := scheduler.checkout_use(manifest, root)), reason)
                if held_checkouts:
                    for peer in flow.peer_checkout_work(scheduler.peer_leases(root)):
                        require(not any(flow.overlaps(peer, source) for source in held_checkouts),
                                f"held stage checkout has active peer flow work: {peer}")
            for run in flow.group_runs(registry, docs, group):
                active, pending = flow.journal_occupancy(run)
                if active:
                    raise ValueError(f"unresolved journal launch for {active[0]['task_id']}")
                if pending:
                    raise ValueError(f"pending journal writer for {pending[0]}")
            checkouts = [checkout, *held_checkouts]
            for writer, workspace in flow.journal_writers(registry, docs, include_reviewers=True):
                require(not flow.overlaps(workspace, checkout), f"integration checkout held by run {writer}")
                require(not any(flow.overlaps(workspace, candidate) for candidate in held_checkouts),
                        f"held stage checkout held by run {writer}")
            pending = next(group_receipts(homes, group, checkouts=[str(path) for path in checkouts]), None)
            require(not pending, f"queue job {pending} pending")
            for confirm in confirmations:
                confirm()
            current_beat = fresh_heartbeat(beat_path, group)
            beat.pop("timestamp")
            current_beat.pop("timestamp")
            require(recovery.failed_stage_receipt(manifest, state, owner, ident, allow_cancelled=True) == receipt
                    and manifest_path.read_bytes() == source and flow.load_state(path, group) == state
                    and _git(checkout, "rev-parse", "HEAD") == revision and current_beat == beat,
                    "flow or its evidence changed during the check")
    except (OSError, RuntimeError, ValueError) as error:
        return report | {"reason": str(error)}
    return report | {"quiescent": True}


def active_checks(state):
    for row in state["jobs"].values():
        if row["phase"] in {"checking", "verifying"}:
            ident = row.get("job_id")
            require(isinstance(ident, str) and JOB_ID.fullmatch(ident), "missing queue job ID")
            yield ident


def notify(path, owner, rollout, timeout, jobs, *, allow_idle_waits=False):
    channel.validate_lane(owner)
    require(owner != "df-maintenance", "choose a rollout owner other than the notification sender")
    require(rollout and re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", rollout), "provide a short --rollout ID")
    require(0 < timeout <= 86400, "drain timeout must be 1 to 86400 seconds")
    require(all(JOB_ID.fullmatch(job) for job in jobs), "invalid --queue-job ID")
    source = path.read_bytes()
    manifest = flow.read_manifest(path)
    group = manifest["group"]
    address = (flow.df_heartbeat.channel_address(group, manifest)[0], "df-maintenance", owner)
    key = "drain-" + hashlib.sha256(f"{group}\0{rollout}".encode()).hexdigest()
    registry = flow.RunRegistry()
    folder = registry.root / "flows" / group
    state_path = folder / "state.json"
    marker = folder / "drain-notice.json"
    require(state_path.is_file(), "no saved controller state")
    request = dict(rollout=rollout, owner=owner, token=uuid.uuid4().hex)
    initial = flow.load_state(state_path, group)
    baseline = flow.current_blockers(initial, manifest)
    pins = set(jobs).union(active_checks(initial))
    with flow.flow_state_lock(folder):
        if channel.prior_notice(*address, key):
            return "already notified"
        require(path.read_bytes() == source, "manifest changed before drain notification was armed")
        durable_json(marker, request)
    deadline = time.monotonic() + timeout

    def superseded():
        return local_json(marker) != request or not path.is_file() or path.read_bytes() != source

    pending = []
    while True:
        # Subscribe before reading. Re-arm when a new receipt becomes relevant.
        with wake_on_change([marker, path, state_path, folder / "heartbeat.json", *pending]) as wake:
            if superseded():
                return "superseded"
            try:
                reason, updated, quiescent = observe(registry, folder, manifest, baseline, pins,
                                                     allow_idle_waits=allow_idle_waits)
            except (OSError, ValueError) as error:
                result = f"Could not confirm drain. {str(error)[:240]}"
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result = f"Drain deadline reached. {reason or 'Recheck current state.'}"
                elif reason:
                    if updated == pending:
                        wake(min(remaining, 3 * flow.df_heartbeat.INTERVAL))
                    pending = updated
                    continue
                else:
                    result = "Controller quiescent for reload." if quiescent else "Controller drained."
            with flow.flow_state_lock(folder):
                if superseded():
                    return "superseded"
                text = (f"{group} rollout {rollout}. {result} "
                        "Recheck live state and coordinate any restart. No assignments or approvals changed.")
                channel.send(*address, text, once=key)
                return result
