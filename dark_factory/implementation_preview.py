"""Resolve the actual bounded output available for operator feedback."""
import hashlib
import re

from .preview_content import current_revision, preview_content
from .work_queue import WorkQueue, enabled


BINDING_FIELDS = ("kind", "reference", "revision", "digest")
MAX_MEDIA_BYTES = 128 * 1024 * 1024
MAX_MEDIA_PREVIEWS = 20
ACTIVE_STATES = {"running", "review", "revision-required", "awaiting-approval",
                 "accepted", "delivering", "delivered", "blocked", "interrupted"}


def binding(preview):
    return {key: preview[key] for key in BINDING_FIELDS}


def valid_binding(value):
    return (isinstance(value, dict) and set(value) == set(BINDING_FIELDS)
            and all(isinstance(value[k], str) and value[k] for k in BINDING_FIELDS)
            and value["kind"] in ("video", "image", "diff", "text")
            and re.fullmatch(r"[0-9a-f]{64}", value["digest"]) is not None)


def media_previews(store, state, task, revision):
    if not enabled(state):
        return []
    queue = WorkQueue(store)
    previews = []
    for job in queue.list_jobs():
        if (job.get("task_id") != task["spec"]["id"]
                or job.get("attempt_id") != task["current_attempt"]
                or job.get("revision") != revision):
            continue
        media = job.get("media", {})
        options = [media.get("recording"), *(media.get("screenshots") or [])[:MAX_MEDIA_PREVIEWS - 1]]
        for option in options:
            if not option or not option.get("name") or not option.get("url"):
                continue
            asset = queue.media_file(job["request_id"], option["name"])
            if asset is None:
                continue
            source, details = asset
            try:
                with source.open("rb") as handle:
                    if not 0 < details["bytes"] <= MAX_MEDIA_BYTES:
                        continue
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except (OSError, KeyError, ValueError):
                continue
            if details.get("sha256") not in (None, digest):
                continue
            kind = "video" if details["content_type"] == "video/mp4" else "image"
            title = details.get("label") or ("Playtest recording" if kind == "video" else option["name"])
            reference = details["url"]
            previews.append({"kind": kind, "title": title, "reference": reference,
                             "revision": revision, "digest": digest,
                             "url": reference + "?sha256=" + digest})
            if len(previews) >= MAX_MEDIA_PREVIEWS:
                break
        if len(previews) >= MAX_MEDIA_PREVIEWS:
            break
    return sorted(previews, key=lambda item: item["kind"] != "video")


def available_previews(store, state, task_id):
    task = state["tasks"].get(task_id)
    if not task or task["status"] not in ACTIVE_STATES or not task["current_attempt"]:
        return []
    revision = current_revision(store, task)
    if not revision:
        return []
    previews = media_previews(store, state, task, revision)
    if previews:
        return previews if current_revision(store, task) == revision else []
    preview = preview_content(store, task)
    return [preview] if preview and preview["revision"] == revision else []


def verify_preview(store, state, event):
    requested = event.get("preview")
    return valid_binding(requested) and any(
        binding(preview) == requested for preview in available_previews(store, state, event["task_id"]))
