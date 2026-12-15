"""Measure blocked work without changing approvals, dependencies or verification."""
from datetime import datetime
import json
import re
import time


def peer_waiters(root, project, lane, sources, now):
    """Only fresh, same-project waits contribute. A peer can never authorize release."""
    prefix = f"waiting for overlapping job paths held by {project}-"
    try:
        folders = list(root.iterdir())
    except OSError:
        return
    for folder in folders:
        peer = folder.name.removeprefix(project + "-")
        if (folder.name == project + "-" + lane or folder.name == peer
                or not re.fullmatch(r"agent[1-9][0-9]*", peer)):
            continue
        try:
            beat = json.loads((folder / "heartbeat.json").read_text())
            if (beat["group"] != folder.name or beat["event"] != "heartbeat"
                    or "slow scheduler" in beat.get("summary", "")
                    or not 0 <= now - beat["timestamp"] <= 90):
                continue
            for name, wait in beat["waiting_jobs"].items():
                if (name not in beat["manifest_job_ids"] or wait["phase"] != "ready"
                        or wait.get("hold")):
                    continue
                reason = wait["reason"]
                if reason.startswith("awaiting verified dependencies: "):
                    if any(edge["source"] in sources and edge["status"] in {"ready", "stage", "blocked", "verify", "verifying"}
                           for edge in beat["upstream"].get(name, [])):
                        yield peer, name
                elif reason.startswith(prefix) and reason[len(prefix):] in sources:
                    yield peer, name
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue


def assess(manifest, state, root, name, now=None):
    now = int(time.time()) if now is None else now
    lane = manifest.get("lane", manifest["group"])
    jobs = {j["name"]: j for j in manifest["jobs"]}
    job = jobs[name]
    affected = {name}
    if state.get("stage_owner") == name:
        for other, wait in state.get("scheduler", {}).get("waiting_jobs", {}).items():
            if other in jobs and wait["reason"] in (f"integration slot held by {name}",
                                                   f"waiting for batch verification by {name}"):
                affected.add(other)
    path_prefix = "waiting for overlapping job paths held by "
    waits = state.get("scheduler", {}).get("waiting_jobs", {})
    path_owners = {key: wait["reason"].removeprefix(path_prefix)
                   for key, wait in waits.items() if wait.get("phase") == "ready"
                   and wait.get("reason", "").startswith(path_prefix)}
    # A diamond contributes one job. Ignore work independently held or already running.
    while True:
        holders = affected.intersection(state.get("leases", {}))
        extra = {key for key, row in jobs.items() if key not in affected
                 and row["approved"] and row["independent"] and not row.get("blocked")
                 and state["jobs"].get(key, {}).get("phase", "ready") == "ready"
                 and (affected.intersection(row["depends_on"]) or path_owners.get(key) in holders)}
        if not extra:
            break
        affected.update(extra)
    peers = set()
    if "lane" in manifest:
        project = manifest["group"].removesuffix("-" + lane)
        peers.update(peer_waiters(root, project, lane, {f"{lane}/{key}" for key in affected}, now))
    lanes = sorted({peer for peer, _ in peers})
    waiting = sorted([f"{lane}/{key}" for key in affected - {name}] +
                     [f"{peer}/{key}" for peer, key in peers])
    hold = job.get("blocked")
    age = max(0, now - int(datetime.fromisoformat(hold["since"]).timestamp())) if isinstance(hold, dict) else 0
    score = len(waiting) + 2 * len(lanes) + min(2, age // 600)
    return dict(job=name, waiting=waiting, other_lanes=lanes, age_seconds=age, score=score,
                priority="high" if score >= 3 else "normal")
