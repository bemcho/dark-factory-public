"""One project owner for lane wakeups and explicitly authorized Git delivery."""
import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import json
from pathlib import Path
import re
import select
import time
from uuid import uuid4

from . import channel, channel_relay, clearances, credit_wait, merge_queue, tooling_requests, verification_handoff
from .__main__ import deliver, read_object
from .file_events import changes
from .registry import (FLOW_JOB_ID, HEARTBEAT_MAX_AGE, RunRegistry, heartbeat_job_ids, read_run,
                       retired_flow, retry_guidance)
from .state import launch_observation
from .watch import parse_time
from .work_queue import FLOW_STATE_LIMIT, durable_json, local_json

OWNER = verification_handoff.OWNER
GRACE = 600
QUEUE_EVENTS = 0x00000E00  # IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF


def diagnose(path, group, now, *, waits=None, pressure=None):
    """Ignore heartbeat timestamps and unread counts when measuring progress."""
    try:
        beat = read_object(path)
        if beat["group"] != group or beat["event"] != "heartbeat":
            raise ValueError
        if not 0 <= now - beat["timestamp"] <= 90:
            return "stale controller heartbeat"
        counts = beat["counts"]
        if not isinstance(counts, dict) or any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError
        if waits is not None:
            waits.update(aged_waits(beat, now))
        if beat.get("capacity_stalled_jobs"):
            return "worker capacity stalled"
        sync = beat.get("main_sync")
        if sync:
            return f"main sync blocked at {sync.get('head', '?')} against {sync.get('main', '?')}"
        if any(counts.get(k) for k in ("working", "reviewing", "checking", "verifying")):
            return None
        stage_id = beat.get("blocked_stage_id")
        if (counts.get("blocked") and isinstance(stage_id, str) and re.fullmatch(r"[a-f0-9]{32}", stage_id)
                and not any(n for phase, n in counts.items() if phase not in {"verified", "blocked", "stage", "ready"})):
            report = beat.get("stage_impact")
            if (pressure is not None and isinstance(report, dict)
                    and type(report.get("score")) is int and report["score"] >= 3
                    and isinstance(report.get("waiting"), list) and report["waiting"]):
                pressure[group] = f"Impact {report['score']} · {len(report['waiting'])} waiting. "
            return {"blocked_stage_id": stage_id}
        refill_id = beat.get("idle_refill_id")
        if isinstance(refill_id, str) and re.fullmatch(r"[a-f0-9]{32}", refill_id) and not any(
                n for phase, n in counts.items() if phase not in {"verified", "blocked", "ready"}):
            return {"idle_refill_id": refill_id}
        if not any(n for k, n in counts.items() if k != "verified"):
            return None
        waiting = beat.get("waiting_jobs", {})
        if waiting and len(waiting) == sum(n for k, n in counts.items() if k != "verified") and all(
                w["reason"] == "manifest blocker present" for w in waiting.values()):
            staged = sorted(name for name, wait in waiting.items() if wait.get("phase") == "stage")
            return {"held_stage": staged} if staged else None
        jobs = sorted(beat["manifest_job_ids"])
        reasons = {name: row["reason"] for name, row in sorted(waiting.items())}
        return dict(counts=counts, jobs=jobs, waiting=reasons, reason=beat.get("lane_wait"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "missing or invalid controller heartbeat"


def aged_waits(beat, now):
    """Track continuous waits even while other work runs in the same lane."""
    result = {}
    for name, wait in beat.get("waiting_jobs", {}).items():
        since = wait.get("since")
        if (type(since) is not int or not 0 < since <= now - GRACE
                or name not in beat["manifest_job_ids"] or not beat["counts"].get(wait.get("phase"))):
            continue
        if not isinstance(wait["reason"], str) or "\x00" in wait["reason"] + name:
            raise ValueError
        pins = beat.get("upstream", {}).get(name, [])
        if not all(isinstance(edge[k], str) and "\x00" not in edge[k]
                   for edge in pins for k in ("status", "source", "revision")):
            raise ValueError
        hold = wait.get("hold")
        if hold is not None and (not isinstance(hold, dict) or not all(
                isinstance(hold.get(k), str) and hold[k].isprintable()
                for k in ("by", "since", "reason", "until"))):
            raise ValueError
        result[name] = dict(wait, pins=pins)
    return result


def remind_lease_owners(project, lanes):
    """Corroborate cross-lane path waits with the owner's own staged wait."""
    blocked = {}
    prefix = f"waiting for overlapping job paths held by {project}-"
    for lane, waits in lanes.items():
        for name, wait in waits.items():
            if wait["phase"] != "ready" or not wait["reason"].startswith(prefix):
                continue
            owner, _, job = wait["reason"][len(prefix):].partition("/")
            stage = lanes.get(owner, {}).get(job)
            if owner != lane and stage and stage["phase"] == "stage":
                blocked.setdefault((owner, job), []).append(f"{lane}/{name}")
    for (owner, job), jobs in blocked.items():
        stage = lanes[owner][job]
        key = reminder_key("lease", owner, job, stage["since"])
        if channel.prior_notice(project, OWNER, owner, key):
            continue
        text = (f"{owner}/{job[:120]} • {stage['reason'][:200]}. "
                f"Path lease blocking {', '.join(sorted(jobs))[:400]}. "
                "Check the next authorized staging step or report the blocker and wake condition. "
                "Keep leases and approvals intact.")
        channel.send(project, OWNER, owner, text, once=key)


def reminder_key(kind, lane, name, since):
    return kind + "-" + hashlib.sha256(f"{lane}/{name}/{since}".encode()).hexdigest()


def remind_holds(project, lane, waits, now, lead_waiting):
    for name, wait in waits.items():
        if wait["phase"] != "ready" or wait["reason"] != "manifest blocker present":
            continue
        pins = wait["pins"]
        if not wait.get("dependencies_met", True) or any(edge["status"] != "verified" for edge in pins):
            continue
        sources = ", ".join(f'{e["source"]}@{e["revision"][:10]}' for e in pins)
        key = reminder_key("hold", lane, name, wait["since"])
        detail = ""
        if sources:
            detail = (f" Verified dispatch pins met ({sources[:320]}). "
                      "These pins do not require a main merge.")
        age = (now - wait["since"]) // 60
        if wait.get("dependencies_met") is True:
            detail += " Approval, independence and dependency checks pass. Only the manual manifest hold remains before admission checks."
        if hold := wait.get("hold"):
            detail += (f" Held by {hold['by'][:32]} since {hold['since'][:35]} ({age} min)"
                       f" • {hold['reason'][:80]} • until {hold['until'][:60]}.")
            action = ("Check who set it and whether the original reservation still applies. "
                      "If you own the hold and are authorized, clear it once its condition is met. "
                      "Otherwise report the owner and exact wake condition.")
        else:
            detail += (f" Legacy blocked: true observed for {age} min with no recorded owner, reason or release "
                       "condition.")
            action = ("Check the work plan or ask the project orchestrator to identify who set the hold. "
                      "Record the confirmed owner, reason and release condition. "
                      "If those details cannot be verified, keep the hold in place and request an authorized review.")
        text = (f"{lane} • {name[:160]} has an explicit manifest hold.{detail} "
                f"{action} This reminder grants no approval or release.")
        prior = channel.prior_notice(project, OWNER, lane, key)
        if not prior:
            channel.send(project, OWNER, lane, text, once=key)
        elif (not lead_waiting and now - prior["created"] >= GRACE
              and not channel.prior_notice(project, OWNER, channel.PROJECT_OWNER, key)):
            channel.send(project, OWNER, channel.PROJECT_OWNER,
                         "Still held after the lane reminder. " + text, once=key)


def worker_started(state, job, issued, now):
    """A reserved run can still fail before spawning a worker."""
    run, docs = job.get("run_name"), state.get("docs_root")
    if (not isinstance(run, str) or not FLOW_JOB_ID.fullmatch(run)
            or not isinstance(docs, str) or not Path(docs).is_absolute()):
        return False
    try:
        folder, = Path(docs).glob(f"????-??-??-{run}-factory")
        journal = read_run(folder / "run")
        if journal["project"]["project_group"]["id"] != state["group"]:
            return False
        launches = set()
        for event in journal["events"]:
            if event.get("type") != "progress" or event.get("task_id") != run:
                continue
            launch = launch_observation(event)
            if launch.get("role") == "worker" and launch["phase"] == "start":
                if issued < parse_time(event["timestamp"]).timestamp() <= now:
                    launches.add(launch["id"])
            process = event.get("process")
            if (isinstance(process, dict) and process.get("launch_id") in launches
                    and type(process.get("pid")) is int and process["pid"] > 0):
                return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        pass
    return False


def check_clearances(project, folder, notices, now, lead_waiting):
    """Only a live manifest and matching post-notice execution count as a start."""
    beat = local_json(folder / "heartbeat.json") or {}
    stamp = beat.get("timestamp")
    if (beat.get("group") != folder.name or beat.get("event") != "heartbeat"
            or type(stamp) is not int or not 0 <= now - stamp <= HEARTBEAT_MAX_AGE):
        return
    names = heartbeat_job_ids(beat)
    if names is None:
        return
    state = local_json(folder / "state.json", limit=FLOW_STATE_LIMIT) or {}
    jobs = state.get("jobs") if state.get("group") == folder.name else None
    for row in notices:
        ident, name, lane = row["id"], row["job"], row["lane"]
        job = jobs.get(name) if isinstance(jobs, dict) else None
        if (name in names and isinstance(job, dict) and type(job.get("attempt")) is int
                and job["attempt"] > 0 and job.get("run_name") and not job.get("uncertain_dispatch")
                and type(job.get("updated")) is int and row["created"] <= job["updated"] <= now
                and job.get("phase") in ("working", "check", "checking", "review", "reviewing",
                                         "repair", "stage", "verify", "verifying", "verified", "blocked")
                and worker_started(state, job, row["issued"], now)):
            clearances.finish(project, ident, f"Observed {job['phase']} on attempt {job['attempt']}")
            continue
        if now - row["created"] < GRACE:
            continue
        key = f"clearance-{ident}"
        prior = channel.prior_notice(project, OWNER, lane, key)
        action = (f"{lane}/{name} has no confirmed start after scheduling clearance {ident}. "
                  "Check the live scope and file leases. Preserve holds and retry limits. "
                  f"If blocked, report the owner and wake condition with clearance-close {ident} REASON.")
        if not prior:
            channel.send(project, OWNER, lane, action, once=key)
        elif not lead_waiting and now - prior["created"] >= GRACE:
            if not channel.prior_notice(project, OWNER, channel.PROJECT_OWNER, key):
                channel.send(project, OWNER, channel.PROJECT_OWNER, action, once=key)


def retry_details(folder):
    beat = local_json(folder / "heartbeat.json") or {}
    state = local_json(folder / "state.json", limit=FLOW_STATE_LIMIT) or {}
    if beat.get("group") != folder.name or state.get("group") != folder.name or not isinstance(state.get("jobs"), dict):
        return ""
    rows = []
    for name in sorted(heartbeat_job_ids(beat) or ()):
        if guidance := retry_guidance(state["jobs"].get(name)):
            rows.append(f"{name[:128]} • {guidance}")
    return " ".join(rows[:3]) + (" " if rows else "")


def stage_followup(project, lane, folder, receipt, now):
    """A later lead decision can stall even after the original failure alert was handled."""
    state = local_json(folder / "state.json", limit=FLOW_STATE_LIMIT) or {}
    beat = local_json(folder / "heartbeat.json") or {}
    names = heartbeat_job_ids(beat) or set()
    jobs, owner = state.get("jobs"), state.get("stage_owner")
    if (state.get("group") != folder.name or beat.get("group") != folder.name
            or beat.get("blocked_stage_id") != receipt or not isinstance(jobs, dict)
            or not isinstance(owner, str) or owner not in names):
        return None
    job = jobs.get(owner)
    if (not isinstance(job, dict) or job.get("phase") != "blocked" or job.get("job_id") != receipt
            or job.get("uncertain_dispatch") or type(job.get("updated")) is not int):
        return None
    since = job["updated"]
    pins = {receipt}
    journal = state.get("escalation")
    if isinstance(journal, dict) and isinstance(journal.get("covered"), dict) and owner in journal["covered"]:
        request = journal.get("request")
        if (isinstance(request, dict) and request.get("status") == "delivered"
                and isinstance(request.get("id"), str) and type(request.get("created")) is int
                and since <= request["created"] <= now):
            pins.add(request["id"])
    retry = ""
    for name in sorted(names):
        repair = jobs.get(name)
        if (not isinstance(repair, dict) or not isinstance(repair.get("spec"), dict)
                or repair["spec"].get("repair_for") != owner):
            continue
        if (repair.get("uncertain_dispatch") or repair.get("in_flight")
                or type(repair.get("updated")) is not int
                or repair.get("phase") not in {"blocked", "ready", "verified", "stage"}):
            return None
        since = max(since, repair["updated"])
        if (repair.get("phase") == "blocked" and repair.get("reason") == "worker exited without a new commit"
                and not repair.get("feedback") and type(repair.get("attempt")) is int):
            retry = (f"Check retry_workers for {name[:128]} attempt {repair['attempt']}. "
                     "The controller automatically retries an eligible authorized attempt. ")
    notice = channel_relay.stage_notice(project, lane, pins, since)
    if not notice or now - notice["created"] < GRACE:
        return None
    key = "stage-notice-" + notice["id"]
    prior = channel.prior_notice(project, OWNER, channel.PROJECT_OWNER, key)
    if prior:
        return prior["id"]
    status = "acknowledged" if notice["acknowledged"] else "relay cursor advanced without acknowledgement"
    text = (f"{lane}/{owner[:128]} remains blocked on receipt {receipt} ten minutes after lead notice "
            f"{notice['id']} ({status}). {retry}Check the required authorization or record the blocker "
            "and wake condition. Preserve holds, review and retry limits.")
    return channel.send(project, OWNER, channel.PROJECT_OWNER, text, once=key)["id"]


def supervise_lanes(project, lanes, root, state, now):
    """Escalate unchanged lane incidents with durable notification keys."""
    credit_wait.process(project)
    old = read_object(state) if state.exists() else {}
    current = {}
    available = []
    lane_waits = {}
    pressure = {}
    pending = {}
    for notice in clearances.listing(project):
        pending.setdefault(notice["lane"], []).append(notice)
    lead_waiting = any(row["scope"] == "supervisor" for row in credit_wait.status(project, channel.PROJECT_OWNER))
    if channel_relay.status(project, channel.PROJECT_OWNER)["bound"] and not lead_waiting:
        available.append(channel.PROJECT_OWNER)
    for lane in lanes:
        group = f"{project}-{lane}"
        folder = root / "flows" / group
        if (folder / "retired.json").is_file() and retired_flow(
                folder, local_json(folder / "state.json", limit=FLOW_STATE_LIMIT) or {},
                local_json(folder / "heartbeat.json")):
            continue
        waits = {}
        issue = diagnose(folder / "heartbeat.json", group, now, waits=waits, pressure=pressure)
        if any(row["scope"] == "supervisor" for row in credit_wait.status(project, lane)):
            # Reset notices and backup delivery are already durable in credit_wait.
            continue
        if not channel_relay.status(project, lane)["bound"]:
            issue = "disconnected lane listener"
        else:
            if lane in pending:
                check_clearances(project, folder, pending[lane], now, lead_waiting)
            lane_waits[lane] = waits
            remind_holds(project, lane, waits, now, lead_waiting)
            if not issue:
                available.append(lane)
        if issue:
            previous = old.get(lane, {})
            current[lane] = previous if previous.get("issue") == issue else dict(
                issue=issue, since=now, key=uuid4().hex)
    remind_lease_owners(project, lane_waits)
    # Persist notice keys before publishing so a crash cannot duplicate a wakeup.
    if current != old:
        durable_json(state, current)
    for lane, incident in current.items():
        age = now - incident["since"]
        urgency = pressure.get(f"{project}-{lane}", "")
        if age < (60 if urgency else GRACE):
            continue
        issue = incident["issue"]
        refill_id = issue.get("idle_refill_id") if isinstance(issue, dict) else None
        stage_id = issue.get("blocked_stage_id") if isinstance(issue, dict) else None
        if isinstance(issue, dict) and "held_stage" in issue:
            if "lead" not in incident and not lead_waiting:
                jobs = ", ".join(issue["held_stage"])[:500]
                text = (f"{lane} has staged work held by the manifest for ten minutes: {jobs}. "
                        "Check the reservation and coordinate release with the owner when clear. "
                        "This notice does not release a hold or grant approval.")
                incident["lead"] = channel.send(project, OWNER, channel.PROJECT_OWNER, text,
                                                once=incident["key"])["id"]
                durable_json(state, current)
            continue
        guidance = ""
        if isinstance(issue, dict) and not stage_id and "followup" not in incident and "backup" not in incident:
            guidance = retry_details(root / "flows" / f"{project}-{lane}")
        if refill_id or stage_id:
            if lead_waiting:
                continue
            key = f"stage-{stage_id}" if stage_id else f"refill-{refill_id}"
            if "lead" not in incident:
                reason = (f"blocked on verification {stage_id}" if stage_id else
                          f"idle after delivered refill {refill_id}")
                action = "coordinate the next approved verification step" if stage_id else "add eligible work"
                text = (f"{urgency}{lane} is {reason}. {guidance}Check the current heartbeat and "
                        f"manifest. Work with the lane supervisor to {action} or record the "
                        "blocker and wake condition. Keep manifest holds, ownership and approvals intact. "
                        "Acknowledge this notice.")
                prior = channel.prior_notice(project, OWNER, channel.PROJECT_OWNER, key)
                if prior:
                    # An old delivery is evidence, never authority to replay a wake.
                    incident["lead"] = prior["id"]
                else:
                    incident["lead"] = channel.send(project, OWNER, channel.PROJECT_OWNER, text,
                                                    once=key)["id"]
                    incident["wake_at"] = now
                durable_json(state, current)
            elif stage_id and (notice := stage_followup(
                    project, lane, root / "flows" / f"{project}-{lane}", stage_id, now)):
                if "followup" not in incident:
                    incident["followup"] = notice
                    durable_json(state, current)
            elif "followup" not in incident and now - incident.get("wake_at", incident["since"]) >= GRACE:
                # Delivery and acknowledgement are not evidence of lane progress.
                # Never extend the controller wake window or replay its hook.
                text = (f"{lane} is still idle ten minutes after escalation for {key}. {guidance}"
                        "Check the actual queue, leases and repair or refill status. "
                        "Coordinate the next authorized action or record the owner and wake condition. "
                        "Preserve holds and approvals.")
                followup = f"unresolved-{key}"
                prior = channel.prior_notice(project, OWNER, channel.PROJECT_OWNER, followup)
                incident["followup"] = (prior or channel.send(
                    project, OWNER, channel.PROJECT_OWNER, text, once=followup))["id"]
                durable_json(state, current)
            continue
        label = "unfinished work with no active execution" if isinstance(issue, dict) else issue
        if isinstance(issue, dict) and issue.get("waiting"):
            details = [f"{name} — {reason}" for name, reason in issue["waiting"].items()
                       if reason != "manifest blocker present"]
            if details:
                label += " • " + " | ".join(details)[:600].replace("\x00", "?")
        if "owner" not in incident:
            text = (f"{lane} needs attention • {label}. {guidance}Check the current heartbeat and pinned evidence. "
                    "Resume the next approved action or record the blocker and wake condition. "
                    "Keep ownership and approvals intact. Acknowledge this notice.")
            incident["owner"] = channel.send(project, OWNER, lane, text, once=incident["key"])["id"]
            incident["sent"] = now
            durable_json(state, current)
        if "backup" in incident or now - incident["sent"] < GRACE:
            continue
        if label in {"stale controller heartbeat", "missing or invalid controller heartbeat",
                     "disconnected lane listener"}:
            request = tooling_requests.submit(project, OWNER, "investigate",
                f"{lane} • {label}. Check the controller and listener before coordinating recovery.",
                key=incident["key"], blocking=True)
            incident["backup"] = request["id"]
            incident["backup_lane"] = tooling_requests.OWNER
            durable_json(state, current)
            continue
        backup = next((other for other in available if other != lane), None)
        if backup:
            text = (f"{lane} still needs attention • {label}. {guidance}Coordinate recovery with the owner. "
                    "Check current progress and leases first. No transfer or new approval is implied.")
            incident["backup"] = channel.send(project, OWNER, backup, text, once=incident["key"])["id"]
            incident["backup_lane"] = backup
            durable_json(state, current)
    return current


def run(project, lanes, plan_path=None, merge_owner=None, *, once=False):
    channel._name(project, "project")
    for lane in lanes:
        channel.validate_lane(lane)
    reserved = {OWNER, channel.PROJECT_OWNER, tooling_requests.OWNER, "df-merge"}
    if not lanes or reserved.intersection(lanes) or len(set(lanes)) != len(lanes):
        raise ValueError("specify distinct project lanes")
    if plan_path and merge_owner not in [*lanes, channel.PROJECT_OWNER]:
        raise ValueError("select the project orchestrator or a supervised lane as merge owner")
    root = RunRegistry().root
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    directory = root / "supervisors"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = directory / f"{project}.json"
    handoff_dir = verification_handoff.state_path(root, project).parent
    handoff_dir.mkdir(mode=0o700, exist_ok=True)
    with ExitStack() as stack:
        lock = stack.enter_context(state.with_suffix(".lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if plan_path:
            plan = read_object(plan_path)
            delivery = stack.enter_context(ExitStack())
            check, pinned = delivery.enter_context(merge_queue.locked_plan(plan_path, plan, deliver))
        previous = None
        watch = None
        while True:
            with ExitStack() as events:
                ready_fds = []
                if not once:
                    paths = [handoff_dir, watch] if watch else [handoff_dir]
                    try:
                        ready_fds.append(events.enter_context(changes(paths, mask=QUEUE_EVENTS)))
                    except (AttributeError, OSError):
                        pass  # The regular supervisor cadence also covers lost watches.
                incidents = supervise_lanes(project, lanes, root, state, int(time.time()))
                try:
                    handoff, next_watch = verification_handoff.process(root, project)
                except (KeyError, OSError, TypeError, ValueError) as error:
                    handoff, next_watch = dict(status="unavailable", error=str(error)), None
                result = None
                if plan_path:
                    check()
                    result = merge_queue.advance(plan, True, pinned, watch=True)
                    if result["status"] == "blocked":
                        merge_queue.escalate(plan, result, (project, merge_owner))
                    if result["status"] in {"blocked", "drained"}:
                        delivery.close()
                        plan_path = None
                report = dict(incidents=incidents, merge=result)
                if handoff:
                    report["handoff"] = handoff
                if report != previous:
                    print(json.dumps(report), flush=True)
                    previous = report
                if once:
                    return
                if next_watch != watch:
                    # Install the new watch before rechecking the queue.
                    watch = next_watch
                    continue
                if result and result["status"] == "delivered":
                    continue
                delay = 30
                if handoff and handoff["status"] == "pending":
                    left = handoff["expires"] - time.time()
                    if left > 0:
                        delay = min(delay, left)
                if plan_path and result["status"] == "waiting":
                    journal = Path(result["run"]) / "events.json"
                    with changes([plan_path, journal]) as fd:
                        check()
                        if merge_queue.advance(plan, False, pinned, watch=True) == result:
                            select.select([fd, *ready_fds], [], [], delay)
                else:
                    select.select(ready_fds, [], [], delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("lanes", nargs="*")
    parser.add_argument("--apply-plan", type=Path)
    parser.add_argument("--merge-owner")
    parser.add_argument("--once", action="store_true", help="run one live cycle")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--arm-handoff", metavar="FULL_PWQ_ID", help="reserve one quiet verification handoff")
    modes.add_argument("--handoff-status", action="store_true", help="show the stored handoff and notice ID")
    parser.add_argument("--from-lane", metavar="SOURCE")
    parser.add_argument("--next-owner", metavar="LANE")
    parser.add_argument("--until", metavar="ISO8601", help="handoff expiry with a UTC offset")
    args = parser.parse_args(argv)
    if args.arm_handoff or args.handoff_status:
        if args.lanes or args.apply_plan or args.merge_owner or args.once:
            parser.error("handoff commands do not start a supervisor cycle")
        root = RunRegistry().root
        try:
            if args.arm_handoff:
                if not (args.from_lane and args.next_owner and args.until):
                    parser.error("--arm-handoff requires --from-lane, --next-owner and --until")
                row = verification_handoff.arm(root, args.project, args.arm_handoff, args.from_lane,
                                               args.next_owner, args.until)
            else:
                if args.from_lane or args.next_owner or args.until:
                    parser.error("--from-lane, --next-owner and --until require --arm-handoff")
                row = verification_handoff.read(verification_handoff.state_path(root, args.project))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(row))
    else:
        if args.from_lane or args.next_owner or args.until:
            parser.error("--from-lane, --next-owner and --until require --arm-handoff")
        if not args.lanes:
            parser.error("specify project lanes")
        run(args.project, args.lanes, args.apply_plan, args.merge_owner, once=args.once)


if __name__ == "__main__":
    main()
