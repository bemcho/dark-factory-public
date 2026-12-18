"""Cooperative lane retirement at a controller tick boundary."""
import hashlib
import time
import uuid

import df_drain
import df_flow as flow
from dark_factory import verification_handoff
from dark_factory.file_events import wake_on_change
from dark_factory.registry import current_heartbeat, retired_flow
from dark_factory.state import require
from dark_factory.work_queue import durable_json, local_json


def check(registry, folder, manifest, state, beat):
    """Repeat the preview in the actual controller's queue and journal environment."""
    group = folder.name
    require(current_heartbeat(beat, group), "missing or stale controller heartbeat")
    require(beat.get("retirement_session"), "controller needs a coordinated reload for lane retirement")
    names = sorted(job["name"] for job in manifest["jobs"])
    require(state.get("integration") == manifest["integration"] and beat.get("manifest_job_ids") == names,
            "controller has not loaded this manifest")
    for name in names:
        phase = state["jobs"].get(name, {}).get("phase", "unassigned")
        require(phase == "verified", f"{name} is {phase}. Finish or hand off the job before retiring")
    require(not str(beat.get("summary", "")).endswith((" | invalid manifest", " | outcome pinned")),
            "controller reports an invalid or edited manifest")
    require(not beat.get("blockers") and not beat.get("blocked_stage_id"), "controller still reports blockers")
    require(not state.get("leases"), "active leases")
    project, lane = flow.df_heartbeat.channel_address(group, manifest)
    handoff = verification_handoff.read(verification_handoff.state_path(registry.root, project))
    if handoff and handoff.get("status") == "pending":
        require(lane not in (handoff.get("source"), handoff.get("next_owner")), "pending verification handoff")
    refill = state.get("refill", {})
    for notice in (refill, refill.get("recovery"), state.get("escalation", {}).get("request")):
        require(not notice or notice.get("status") != "uncertain", "unresolved supervisor notification")
    reason, _, _ = df_drain.observe(registry, folder, manifest, {}, set(), allow_idle_waits=True)
    require(not reason, reason)
    require(flow.load_state(folder / "state.json", group) == state, "flow changed during retirement")


def retire(path, *, apply):
    source = path.read_bytes()
    manifest = flow.read_manifest(path)
    group = manifest["group"]
    registry = flow.RunRegistry()
    folder = registry.root / "flows" / group
    require((folder / "state.json").is_file(), "missing flow state")
    state = flow.load_state(folder / "state.json", group)
    beat = local_json(folder / "heartbeat.json")
    report = dict(group=group, jobs=len(manifest["jobs"]), main_sync=state.get("main_sync"))
    if retired_flow(folder, state, beat, allow_fresh=True):
        require(state.get("integration") == manifest["integration"]
                and beat["manifest_job_ids"] == sorted(job["name"] for job in manifest["jobs"]),
                "retired lane has a different manifest. Review before reactivation")
        return dict(report, status="retired")
    require(not (folder / "retired.json").exists(), "retirement record mismatch. Inspect the lane before retrying")
    check(registry, folder, manifest, state, beat)
    require(path.read_bytes() == source, "manifest changed during retirement preview")
    if not apply:
        return dict(report, status="ready")

    mailbox = folder / "retire-request.json"
    request = dict(id=uuid.uuid4().hex, session=beat["retirement_session"], status="pending",
                   manifest=hashlib.sha256(source).hexdigest(), expires=time.time() + 20)
    with flow.flow_state_lock(folder, create=False):
        require(not (folder / "retired.json").exists(), "lane already retired. Repeat the preview")
        prior = local_json(mailbox) or {}
        require(prior.get("status") != "pending" or prior.get("session") != request["session"]
                or prior.get("expires", 0) <= time.time(), "another retirement is pending")
        durable_json(mailbox, request)
    while True:
        with wake_on_change([mailbox]) as wait:
            with flow.flow_state_lock(folder, create=False):
                reply = local_json(mailbox) or {}
                require(reply.get("id") == request["id"], "retirement request superseded")
                if reply.get("status") == "retired":
                    return dict(report, status="retired")
                require(reply == request, reply.get("reason", "unexpected retirement response"))
                remaining = request["expires"] - time.time()
                if remaining <= 0:
                    durable_json(mailbox, dict(request, status="expired"))
                    raise ValueError("retirement timed out. Check controller health and preview again")
            wait(remaining)


def handle_request(controller, stop_publisher):
    """Only the current watch process can accept its exact, short-lived request."""
    folder = controller.path.parent
    mailbox = folder / "retire-request.json"
    with flow.flow_state_lock(folder, create=False):
        request = local_json(mailbox) or {}
        if request.get("status") != "pending" or request.get("session") != controller.retirement_session:
            return False
        path = controller.manifest_path
        try:
            require(0 < request["expires"] - time.time() <= 20, "retirement request expired")
            source = path.read_bytes()
            require(hashlib.sha256(source).hexdigest() == request["manifest"], "manifest changed")
            manifest = flow.read_manifest(path)
            require(manifest["group"] == folder.name, "manifest group changed")
            beat = local_json(folder / "heartbeat.json")
            check(controller.registry, folder, manifest, controller.state, beat)
            require(beat["retirement_session"] == controller.retirement_session, "controller changed")
            require(path.read_bytes() == source and time.time() < request["expires"],
                    "manifest changed or retirement request expired")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            durable_json(mailbox, dict(request, status="rejected", reason=str(error)))
            return False

        # The publisher runs in a separate thread. Pin its final write, not the preview.
        stop_publisher()
        final = local_json(folder / "heartbeat.json")
        require(final and final == dict(beat, timestamp=final.get("timestamp"))
                and current_heartbeat(final, folder.name), "heartbeat changed during shutdown")
        durable_json(folder / "retired.json", dict(group=folder.name, last_heartbeat=final["timestamp"]))
        durable_json(mailbox, dict(request, status="retired"))
        return True
