"""Track meaningful Codex work separately from df-launch heartbeats."""
import json
import re
from pathlib import Path
import time


STALL_AFTER = 120
CAPACITY = re.compile(r"capacity|overload|rate.?limit|too many requests|\b429\b|\b529\b|server busy|resource_exhausted", re.I)
RETRY = re.compile(r"retry|try again|temporar|backoff|attempt \d+", re.I)
WORK_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search", "agent_message"}
STARTED_WORK_ITEMS = {"command_execution", "file_change", "mcp_tool_call", "web_search"}


def _strings(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(child, str):
                yield child
            else:
                yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _summary(event, item):
    for key in ("command", "path", "title", "text", "message", "name"):
        value = item.get(key) if isinstance(item, dict) else None
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:240]
    for key in ("message", "error"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:240]
    return "Codex completed work"


class CodexProgress:
    """Incrementally consume Codex JSONL and atomically publish progress.json."""

    def __init__(self, events_path, progress_path, *, started_at=None, stall_after=STALL_AFTER):
        self.events_path = Path(events_path)
        self.progress_path = Path(progress_path)
        self.started_at = time.time() if started_at is None else started_at
        self.stall_after = stall_after
        self.offset = 0
        self.pending = b""
        self.last_progress_at = None
        self.last_progress = None
        self.retry_reason = None
        self.retry_count = 0

    def _consume(self, raw, now):
        try:
            event = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(event, dict):
            return

        strings = " ".join(_strings(event))
        if CAPACITY.search(strings) and (RETRY.search(strings) or event.get("type") in ("error", "turn.failed")):
            self.retry_count += 1
            self.retry_reason = " ".join(strings.split())[:240] or "Codex capacity retry"
            return

        item = event.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        kind = event.get("type")
        is_work = ((kind == "item.completed" and item_type in WORK_ITEMS)
                   or (kind == "item.started" and item_type in STARTED_WORK_ITEMS)
                   or kind == "turn.completed")
        if is_work:
            self.last_progress_at = now
            self.last_progress = {"type": kind, "item_type": item_type,
                                  "summary": _summary(event, item if isinstance(item, dict) else {})}
            self.retry_reason = None
            self.retry_count = 0

    def update(self, now=None):
        now = time.time() if now is None else now
        if self.events_path.is_file():
            with self.events_path.open("rb") as stream:
                stream.seek(self.offset)
                chunk = stream.read()
                self.offset = stream.tell()
            lines = (self.pending + chunk).split(b"\n")
            self.pending = lines.pop()
            for line in lines:
                if line.strip():
                    self._consume(line, now)

        reference = self.last_progress_at if self.last_progress_at is not None else self.started_at
        data = {
            "schema": 1,
            "runtime": "codex",
            "updated_at": now,
            "last_progress_at": self.last_progress_at,
            "last_progress": self.last_progress,
            "stalled": now - reference >= self.stall_after,
            "retry_reason": self.retry_reason,
            "retry_count": self.retry_count,
        }
        self._save(data)
        return data

    def _save(self, data):
        import df_launch_service

        self.progress_path.parent.mkdir(parents=True, exist_ok=True)
        df_launch_service.save(self.progress_path, data)
