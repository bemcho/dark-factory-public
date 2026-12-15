"""Read the state of journal-linked native queue jobs."""
from pathlib import Path
import subprocess

from .current_jobs import live_units
from .work_queue import local_json


def pending_jobs(tasks):
    return [job for task in tasks.values() for attempt in task["attempts"]
            for job in attempt.get("queue_jobs", {}).values() if job["outcome"] == "submitted"]


def queue_units():
    try:
        return live_units()
    except (OSError, subprocess.SubprocessError):
        return set()


def live_jobs(run_dir, submissions, get_units=None):
    candidates = []
    for submission in submissions:
        ident = submission["job_id"]
        unit = f"roadside-queue-{ident}.service"
        task = submission["task_id"]
        attempt = submission["attempt_id"]
        link = {"run_dir": str(run_dir), "task_id": task, "attempt_id": attempt}
        job = local_json(Path(submission["log"]).with_name("job.json"))
        if (job and job.get("id") == ident and job.get("unit") == unit and job.get("task_link") == link
                and job.get("state") in ("queued", "running", "walking")
                and job.get("kind") == submission["phase"]
                and all(job.get(key) == submission[key] for key in ("revision", "checkout", "log"))):
            candidates.append((unit, task, {"id": ident, "state": job["state"], "attempt_id": attempt,
                                            "phase": job["kind"], "revision": job["revision"]}))
    live = {}
    if candidates:
        units = (get_units or queue_units)()
        for unit, task, job in candidates:
            if unit in units:
                live.setdefault(task, []).append(job)
    return live
