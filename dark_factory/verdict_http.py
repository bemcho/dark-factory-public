"""Optional local task feedback; separate from QA, approval and delivery."""
import hmac
import json
import os

from .qa_http import MAX_REQUEST_BYTES
from .implementation_preview import available_previews, valid_binding, verify_preview


KEY_HEADER = "X-Dark-Factory-Verdict"
FIELDS = {"task_id", "attempt_id", "identity", "promoted_identity", "task_status",
          "verdict", "notes", "preview"}


def selected_store(handler):
    return getattr(handler, "run_store", handler.server.store)


def same_origin_browser(handler):
    port = handler.server.server_address[1]
    host = handler.headers.get("Host")
    return (host in (f"127.0.0.1:{port}", f"localhost:{port}")
            and handler.headers.get("Sec-Fetch-Site") == "same-origin"
            and handler.headers.get("Sec-Fetch-Dest") == "empty")


def access_token(handler):
    secret = getattr(handler.server, "verdict_secret", None)
    if secret is None or not same_origin_browser(handler):
        return None
    # A token from one selected run cannot be used for another run.
    return hmac.digest(secret, os.fsencode(selected_store(handler).root.resolve()), "sha256").hex()


def access_status(handler):
    token = access_token(handler)
    return {"enabled": token is not None, "token": token}


def submit_verdict(handler):
    if getattr(handler.server, "verdict_secret", None) is None:
        handler.json_response(405, {"error": "Operator verdicts are disabled."})
        return
    token = access_token(handler)
    supplied = handler.headers.get(KEY_HEADER, "")
    if (token is None or handler.headers.get("Origin") != f"http://{handler.headers.get('Host')}"
            or not hmac.compare_digest(token.encode(), supplied.encode())):
        handler.json_response(403, {"error": "Local operator page required."})
        return
    try:
        size = int(handler.headers.get("Content-Length", ""))
        if not 0 < size <= MAX_REQUEST_BYTES or handler.headers.get_content_type() != "application/json":
            raise ValueError("Bounded JSON verdict required")
        handler.connection.settimeout(5)
        event = json.loads(handler.rfile.read(size))
        if not isinstance(event, dict) or set(event) != FIELDS:
            raise ValueError("Invalid verdict fields")
        if any(not isinstance(event[key], str) for key in FIELDS - {"identity", "promoted_identity", "preview"}):
            raise ValueError("Invalid verdict text")
        if not valid_binding(event["preview"]):
            raise ValueError("Exact implementation preview required")
        if any(event[key] is not None and not isinstance(event[key], str)
               for key in ("identity", "promoted_identity")):
            raise ValueError("Invalid verdict identity")
    except (ValueError, UnicodeError, OSError) as error:
        handler.json_response(400, {"error": str(error)})
        return
    store = selected_store(handler)
    try:
        if store.root.resolve() != store.root.absolute() or store.journal.resolve() != store.journal.absolute() or not store.journal.is_file():
            raise ValueError("Run journal unavailable")
        sequence = store.append_preview_verdict({"type": "operator_verdict", **event}, verify_preview)
    except (ValueError, KeyError, TypeError) as error:
        handler.json_response(409, {"error": str(error)})
    except OSError:
        handler.json_response(503, {"error": "Could not save verdict. Refresh before retrying."})
    else:
        handler.json_response(200, {"sequence": sequence})


def preview_status(handler, task_id):
    try:
        state = handler.run_snapshot()
        previews = available_previews(selected_store(handler), state, task_id)
        task = state["tasks"][task_id]
        attempt = task["attempts"][-1] if task["attempts"] else {}
        context = {"task_id": task_id, "attempt_id": task["current_attempt"],
                   "identity": attempt.get("candidate", {}).get("identity"),
                   "promoted_identity": task.get("receipt", {}).get("promoted_identity"),
                   "task_status": task["status"]}
        handler.json_response(200, {"previews": previews, "context": context})
    except (ValueError, KeyError, TypeError, OSError):
        handler.json_response(503, {"error": "Implementation preview unavailable"})
