"""Loopback-only inbox for questions and project scope decisions on a trusted workstation."""
import hmac
import json

from . import approvals, channel, questions
from .qa_http import MAX_REQUEST_BYTES
from .verdict_http import same_origin_browser


def _token(server, record):
    data = json.dumps(record, sort_keys=True).encode()
    return hmac.digest(server.approval_secret, data, "sha256").hex()


def inbox(handler):
    projects = getattr(handler.server, "approval_projects", ())
    if not projects or not same_origin_browser(handler):
        handler.json_response(200, {"enabled": False, "requests": []})
        return
    if "*" in projects:
        try:
            projects = channel.projects()
        except channel.ChannelError:
            handler.json_response(503, {"error": "Approval inbox unavailable. Retrying."})
            return
    pending, history, unavailable, prompts = [], [], [], []
    for project in projects:
        try:
            rows = approvals.listing(project, include_closed=True, timeout=.25)
            prompts.extend({**row, "token": _token(handler.server, row)}
                           for row in questions.listing(project, timeout=.25))
        except channel.ChannelError:
            unavailable.append(project)
            continue
        for row in rows:
            if row["status"] == "pending":
                pending.append({**row, "token": _token(handler.server, row)})
            else:
                history.append(row)
    prompts.sort(key=lambda row: row["issued"])
    pending.sort(key=lambda row: row["issued"])
    history.sort(key=lambda row: row["decided"], reverse=True)
    handler.json_response(200, {"enabled": True, "requests": pending, "history": history[:10],
                                "questions": prompts, "unavailable": unavailable})


def submit(handler, *, question=False):
    store = questions if question else approvals
    statuses = ("answered",) if question else ("approved", "declined")
    projects = getattr(handler.server, "approval_projects", ())
    if not projects:
        handler.json_response(405, {"error": "Operator inbox disabled."})
        return
    if (not same_origin_browser(handler) or handler.headers.get("Origin") != f"http://{handler.headers.get('Host')}"):
        handler.json_response(403, {"error": "Local operator page required."})
        return
    try:
        size = int(handler.headers.get("Content-Length", ""))
        if not 0 < size <= MAX_REQUEST_BYTES or handler.headers.get_content_type() != "application/json":
            raise ValueError
        handler.connection.settimeout(5)
        body = json.loads(handler.rfile.read(size))
        if (not isinstance(body, dict) or set(body) != {"project", "id", "status", "note"}
                or not all(isinstance(value, str) for value in body.values())
                or ("*" not in projects and body["project"] not in projects)
                or not channel._NAME.fullmatch(body["project"]) or not channel._ID.fullmatch(body["id"])
                or body["status"] not in statuses):
            raise ValueError
    except (ValueError, RecursionError, OSError):
        handler.json_response(400, {"error": "Invalid inbox response."})
        return
    try:
        rows = store.listing(body["project"], ident=body["id"])
        if not rows or rows[0]["status"] != "pending":
            raise approvals.Conflict("This request is no longer pending. Reopen the inbox.")
        supplied = handler.headers.get("X-Dark-Factory-Approval", "")
        if not hmac.compare_digest(_token(handler.server, rows[0]).encode(), supplied.encode()):
            handler.json_response(403, {"error": "Request changed or page expired. Reopen the inbox."})
            return
        result = store.finish(body["project"], body["id"], body["status"], body["note"],
                              expected=rows[0])
    except approvals.Conflict as error:
        handler.json_response(409, {"error": str(error)})
    except channel.ChannelError as error:
        handler.json_response(400, {"error": str(error)})
    else:
        handler.json_response(200, result)
