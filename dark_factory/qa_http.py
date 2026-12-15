"""Explicit local browser authority for the human QA endpoint only."""
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
from urllib.parse import quote

from .state import QA_ACTIONS


MAX_REQUEST_BYTES = 16 * 1024
KEY_HEADER = "X-Dark-Factory-QA"
CLAIM_FIELDS = {"type", "task_id", "attempt_id", "identity", "check_id", "claim_id",
                "actor", "promoted_identity"}


def load_qa_key(path):
    if path is None:
        return secrets.token_urlsafe(32)
    # Persistent local services can read an operator-created private key
    # instead of printing it to a terminal or service log.
    with Path(path).open(encoding="ascii") as key_file:
        metadata = os.fstat(key_file.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077):
            raise ValueError("QA key file must be a private regular file owned by this user")
        key = key_file.read(257).strip()
    if not (32 <= len(key) <= 256 and key.isascii() and all(33 <= ord(c) <= 126 for c in key)):
        raise ValueError("QA key file must contain a single private key of 32–256 ASCII characters")
    return key


def open_browser(port, key_path):
    import webbrowser
    if not 0 < port <= 65535:
        raise ValueError("QA browser port must be between 1 and 65535")
    key = load_qa_key(key_path)
    url = f"http://127.0.0.1:{port}/#qa={quote(key, safe='')}"
    if not webbrowser.open_new_tab(url):
        raise ValueError("Could not open the default browser; open the monitor and enable QA actions manually")


def key_matches(handler):
    key = getattr(handler, "qa_key", None)
    supplied = handler.headers.get(KEY_HEADER, "")
    return key is not None and hmac.compare_digest(key.encode(), supplied.encode())


def access_status(handler):
    return {"enabled": getattr(handler, "qa_key", None) is not None,
            "authorized": key_matches(handler)}


def submit_qa(handler):
    if getattr(handler, "qa_key", None) is None:
        handler.json_response(405, {"error": "Human QA actions are disabled."})
        return
    port = handler.server.server_address[1]
    host = handler.headers.get("Host")
    if (host not in (f"127.0.0.1:{port}", f"localhost:{port}")
            or handler.headers.get("Origin") != f"http://{host}"
            or not key_matches(handler)):
        handler.json_response(403, {"error": "Private QA action access required."})
        return
    try:
        size = int(handler.headers.get("Content-Length", ""))
        if not 0 < size <= MAX_REQUEST_BYTES:
            raise ValueError("QA request exceeds the size limit")
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("JSON QA request required")
        handler.connection.settimeout(5)
        event = json.loads(handler.rfile.read(size))
        if not isinstance(event, dict) or event.get("type") not in QA_ACTIONS:
            raise ValueError("Only human QA actions may use this endpoint")
        required = CLAIM_FIELDS | ({"result", "notes", "reference"}
                                  if event["type"] == "qa_result" else set())
        if set(event) != required or any(not isinstance(event[key], str)
                                        for key in required - {"promoted_identity"}):
            raise ValueError("Invalid QA action fields")
        if event["promoted_identity"] is not None and not isinstance(event["promoted_identity"], str):
            raise ValueError("Invalid promoted identity")
    except (ValueError, UnicodeError, OSError) as error:
        handler.json_response(400, {"error": str(error)})
        return
    try:
        journal = handler.run_store.journal
        if not journal.is_file() or journal.resolve() != journal:
            raise ValueError("Run journal unavailable")
        sequence = handler.run_store.append(event)
    except (ValueError, KeyError, TypeError) as error:
        handler.json_response(409, {"error": str(error)})
    except OSError:
        handler.json_response(503, {"error": "Could not save QA event. Refresh before retrying."})
    else:
        handler.json_response(200, {"sequence": sequence})
