"""Read one local factory journal through a loopback-only HTTP monitor."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
from pathlib import Path
import os
import re
import secrets
import time
from itertools import islice
from urllib.parse import parse_qs, urlsplit

from . import activity, approval_http, channel, clearances, qa_http, verdict_http
from .binary_lanes import AGENT_PROJECT
from .project_files import project_files
from .merge_history import MergeHistory
from .registry import (FLOW_JOB_ID, RunCatalog, RunRegistry, current_heartbeat, ephemeral,
                       confirmed_successors, confirmed_withdrawals, heartbeat_job_ids, retired_flow, retry_guidance)
from .work_queue import FLOW_STATE_LIMIT, JSON_LIMIT as FLOW_JSON_LIMIT, local_json
from .state import RunStore
from .work_summary import commit_page
from .current_jobs import current_jobs


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
    "/monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
    "/roadside.js": ("roadside.js", "text/javascript; charset=utf-8"),
    "/roadside.css": ("roadside.css", "text/css; charset=utf-8"),
    "/frontend.js": ("frontend.js", "text/javascript; charset=utf-8"),
    "/merges.js": ("merges.js", "text/javascript; charset=utf-8"),
    "/ratings.js": ("ratings.js", "text/javascript; charset=utf-8"),
    "/ratings.css": ("ratings.css", "text/css; charset=utf-8"),
    "/lane-panels.js": ("lane-panels.js", "text/javascript; charset=utf-8"),
    "/work.js": ("work.js", "text/javascript; charset=utf-8"),
    "/channel.js": ("channel.js", "text/javascript; charset=utf-8"),
    "/catalog.js": ("catalog.js", "text/javascript; charset=utf-8"),
    "/catalog.css": ("catalog.css", "text/css; charset=utf-8"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon-16.png": ("favicon-16.png", "image/png"),
    "/favicon-32.png": ("favicon-32.png", "image/png"),
    "/qa.js": ("qa.js", "text/javascript; charset=utf-8"),
    "/qa.css": ("qa.css", "text/css; charset=utf-8"),
    "/approvals.js": ("approvals.js", "text/javascript; charset=utf-8"),
    "/approvals.css": ("approvals.css", "text/css; charset=utf-8"),
    "/verdict.js": ("verdict.js", "text/javascript; charset=utf-8"),
    "/verdict.css": ("verdict.css", "text/css; charset=utf-8"),
    "/project-files.css": ("project-files.css", "text/css; charset=utf-8"),
    "/file-renderer.js": ("file-renderer.js", "text/javascript; charset=utf-8"),
    "/project-files.js": ("project-files.js", "text/javascript; charset=utf-8"),
    "/diagram.js": ("diagram.js", "text/javascript; charset=utf-8"),
    "/diagram.html": ("diagram.html", "text/html; charset=utf-8"),
    "/vendor/highlight.min.js": ("vendor/highlight.min.js", "text/javascript; charset=utf-8"),
    "/vendor/julia.min.js": ("vendor/julia.min.js", "text/javascript; charset=utf-8"),
    "/vendor/dockerfile.min.js": ("vendor/dockerfile.min.js", "text/javascript; charset=utf-8"),
    "/vendor/powershell.min.js": ("vendor/powershell.min.js", "text/javascript; charset=utf-8"),
    "/vendor/highlight.css": ("vendor/highlight.css", "text/css; charset=utf-8"),
    "/vendor/mermaid.min.js": ("vendor/mermaid.min.js", "text/javascript; charset=utf-8"),
    "/vendor/markdown-it.min.js": ("vendor/markdown-it.min.js", "text/javascript; charset=utf-8"),
}
STATIC_DIR = Path(__file__).parent / "static"
FLOW_LAUNCH_LIMIT = 50
CHANNEL_LIMIT = 20


def _upstream_edges(record):
    """Expose only the pinned dependency and its observed state."""
    upstream = record.get("upstream")
    if not isinstance(upstream, dict):
        return []
    edges = []
    for name, items in upstream.items():
        job = record["jobs"].get(name)
        if not (isinstance(job, dict) and job.get("phase") == "ready" and isinstance(items, list)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            source, revision, status = (item.get(k) for k in ("source", "revision", "status"))
            if (isinstance(source, str) and re.fullmatch(r"agent[1-9][0-9]*/[A-Za-z0-9][A-Za-z0-9._-]*", source)
                    and isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision)
                    and status in ("ready", "working", "repair", "check", "checking", "review", "reviewing",
                                   "stage", "verify", "verifying", "verified", "blocked", "unavailable",
                                   "missing", "revision mismatch")):
                edges.append(dict(source=source, job=name, revision=revision, status=status))
    return edges


def _mark_wait_cycles(flows):
    """Mark each edge whose upstream job in turn waits on this job."""
    graph = {}
    for flow in flows:
        group = flow["group"]
        if not isinstance(group, str) or not re.fullmatch(r".+-agent[1-9][0-9]*", group):
            continue
        project = group.rsplit("-", 1)[0]
        for edge in flow["upstream"]:
            if edge["status"] == "ready":
                key = (group, edge["job"])
                lane, name = edge["source"].split("/")
                graph.setdefault(key, []).append(((f"{project}-{lane}", name), edge))
    for job, edges in graph.items():
        for source, edge in edges:
            seen, pending = set(), [source]
            while pending:
                node = pending.pop()
                if node == job:
                    edge["cycle"] = True
                    break
                if node not in seen:
                    seen.add(node)
                    pending.extend(peer for peer, _ in graph.get(node, ()))


def pending_schedules(group, cache):
    match = AGENT_PROJECT.fullmatch(group)
    if not match:
        return []
    project, suffix = match.groups()
    if project not in cache:
        try:
            cache[project] = clearances.listing(project, timeout=0)
        except channel.ChannelError:
            cache[project] = []
    return [{"job": row["job"], "acknowledged": bool(row["acknowledged"])}
            for row in cache[project] if row["lane"] == suffix[1:] and isinstance(row["job"], str)
            and FLOW_JOB_ID.fullmatch(row["job"])]


def flow_snapshot():
    """Read df-flow state and bounded Codex progress summaries, never raw messages."""
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    flow_root = state_home / "dark-factory" / "flows"
    default_root = Path(os.environ.get("DF_WT", Path.home() / ".local/share/dark-factory/worktrees"))
    flows = []
    launches = {}
    schedules = {}
    try:
        groups = sorted(flow_root.iterdir())
    except OSError:
        return []
    for group_dir in groups:
        snapshot = local_json(group_dir / "heartbeat.json")
        beat = current_heartbeat(snapshot, group_dir.name)
        record = local_json(group_dir / "state.json", limit=FLOW_STATE_LIMIT)
        unavailable = not record or not isinstance(record.get("jobs"), dict)
        if unavailable:
            if not beat:
                continue
            record = {"jobs": {}}
        if not beat and retired_flow(group_dir, record, snapshot):
            continue
        group = record.get("group", group_dir.name)
        manifest = heartbeat_job_ids(beat) if group == group_dir.name and not unavailable else None
        sync = beat.get("main_sync") if beat and group == group_dir.name else None
        worktree_root = record.get("worktree_root")
        root = Path(worktree_root) if isinstance(worktree_root, str) and worktree_root.isprintable() else (
            default_root if worktree_root is None else None)
        reports = root / "reports" if root is not None and root.is_absolute() else None
        scheduler = record.get("scheduler")
        scheduler = scheduler if isinstance(scheduler, dict) else {}
        waits = scheduler.get("waiting_jobs")
        waits = waits if isinstance(waits, dict) else {}
        lane_wait = scheduler.get("lane_wait")
        lane_wait = lane_wait[:240] if isinstance(lane_wait, str) and lane_wait.isprintable() else ""
        jobs = []
        for name, state in record["jobs"].items():
            if (not isinstance(name, str) or not FLOW_JOB_ID.fullmatch(name)
                    or not isinstance(state, dict)):
                continue
            job = {"name": name, "phase": state.get("phase", "unknown"),
                   "attempt": state.get("attempt", 0), "updated": state.get("updated")}
            wait = waits.get(name)
            if isinstance(wait, dict) and wait.get("phase") == job["phase"]:
                reason = wait.get("reason")
                if isinstance(reason, str) and reason.isprintable():
                    hold = wait.get("hold")
                    if isinstance(hold, dict) and all(isinstance(hold.get(k), str) and hold[k].isprintable()
                                                      for k in ("by", "reason", "until")):
                        reason = f"{reason} · {hold['by']} · {hold['reason']} · until {hold['until']}"
                    elif isinstance(note := wait.get("hold_note"), str) and note.isprintable():
                        reason = f"{reason} · {note}"
                    job["wait_reason"] = reason[:240]
                    since = wait.get("since")
                    if type(since) is int and 0 < since <= time.time():
                        job["wait_since"] = since
            if guidance := retry_guidance(state):
                job["wait_reason"] = guidance
            jobs.append(job)
        jobs.sort(key=lambda job: job["name"])
        completed = sum(job["phase"] == "verified" for job in jobs)
        activity = []
        for job in jobs:
            run = record["jobs"][job["name"]].get("run_name", job["name"])
            if reports is None or not isinstance(run, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", run):
                continue
            pattern = re.compile(rf"launch-{run}-(?:attempt[0-9]+-[0-9]{{6}}|api-fallback)-[A-Za-z0-9_-]+")
            # Several lanes can share thousands of reports. Enumerate once per response.
            if reports not in launches:
                launches[reports] = tuple(reports.glob("launch-*"))
            launch_dirs = (path for path in launches[reports]
                           if pattern.fullmatch(path.name) and path.is_dir())
            for launch_dir in islice(launch_dirs, FLOW_LAUNCH_LIMIT):
                progress = local_json(launch_dir / "progress.json", limit=FLOW_JSON_LIMIT)
                last = progress.get("last_progress") if progress else None
                if (not isinstance(last, dict) or last.get("type") not in {
                        "item.started", "item.completed", "turn.completed"}):
                    continue
                item_type = last.get("item_type")
                if item_type not in {"command_execution", "file_change", "mcp_tool_call",
                                     "web_search", "agent_message"}:
                    item_type = None
                timestamp = progress.get("last_progress_at")
                if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                    activity.append({"job": job["name"], "item_type": item_type,
                                     "timestamp": timestamp})
        latest = max(activity, key=lambda item: item["timestamp"], default=None)
        request = record.get("refill")
        refill = None
        if isinstance(request, dict) and type(request.get("ready")) is int:
            refill = {key: request.get(key) for key in ("ready", "threshold", "status", "created")}
        archived = confirmed_withdrawals(record)
        archived.update(confirmed_successors(record, (beat or {}).get("superseded_by"), manifest))
        assignments = None if manifest is None else [
            job["name"] for job in jobs if job["name"] in manifest and job["name"] not in archived
            and job["phase"] != "verified"]
        flows.append({"group": group, "jobs": jobs, "refill": refill, "assignments": assignments,
                      "controller_heartbeat": beat["timestamp"] if beat and group == group_dir.name else None,
                      "state_unavailable": unavailable,
                      "pending_clearances": pending_schedules(group_dir.name, schedules) if group == group_dir.name else [],
                      "sync_conflict": isinstance(sync, dict) and sync.get("conflict") is True,
                      "throughput": {"verified": completed, "total": len(jobs)},
                      "last_activity": latest, "lane_wait": lane_wait, "upstream": _upstream_edges(record)})
    _mark_wait_cycles(flows)
    return flows


def orchestrator_channel(catalog, run_id):
    """Read project history and, for a confirmed lane run, its unread inbox."""
    from .channel import inbox, recent, unread_count

    result = {"messages": []}
    run = next((row for row in catalog.poll_snapshot()["runs"] if row["id"] == run_id), None)
    if run is None:
        return result

    project = run["project_group"]["id"]
    try:
        messages = recent(project, limit=CHANNEL_LIMIT)
        if isinstance(messages, list):
            result["messages"] = channel_messages(reversed(messages[-CHANNEL_LIMIT:]))
    except (OSError, ValueError, RecursionError):
        pass

    # Only the catalog's confirmed lane grouping binds a run to a project inbox.
    prefix = project + "-"
    flow = run.get("flow_group", "")
    if flow.startswith(prefix):
        lane = flow.removeprefix(prefix)
        try:
            unread = unread_count(project, lane)
            messages = channel_messages(inbox(project, lane, limit=CHANNEL_LIMIT))
        except (OSError, ValueError, RecursionError):
            unread, messages = None, []
        result["inbox"] = {"project": project, "lane": lane, "unread": unread, "messages": messages}
    return result


def channel_messages(messages):
    fields = ("id", "sender", "to", "text")
    history = []
    for message in messages:
        if not isinstance(message, dict) or not all(isinstance(message.get(key), str) for key in fields):
            continue
        created = message.get("created")
        acked_by = message.get("acked_by")
        # Only send timestamps the browser can represent as a Date.
        if (type(created) not in (int, float) or not -8.64e12 <= created <= 8.64e12
                or not isinstance(acked_by, list) or not all(isinstance(lane, str) for lane in acked_by)):
            continue
        history.append({key: message[key] for key in fields} | {"created": created, "acked_by": acked_by})
    return history


def frontend_version() -> str:
    """Content identity, independent of run journal and process restarts."""
    digest = hashlib.sha256()
    for route, (name, _) in sorted(ASSETS.items()):
        contents = (STATIC_DIR / name).read_bytes()
        digest.update(route.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(contents).digest())
    return digest.hexdigest()


class MonitorHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Polling a local journal should not flood the operator's terminal.
        pass

    def respond(self, status, body, content_type, *, version=None, csp=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if version is not None:
            self.send_header("X-Dark-Factory-Frontend", version)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         csp or "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' blob:; media-src 'self'; frame-src 'self'; "
                         "frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'none'")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def json_response(self, status, data, *, version=None):
        self.respond(status, json.dumps(data, ensure_ascii=True).encode("utf-8"),
                     "application/json; charset=utf-8", version=version)

    def select_run(self):
        """Select a registered run for this request, without changing server state."""
        self.run_id = self.server.catalog.default_id
        self.run_store = self.server.store
        self.run_prefix = ""
        self.qa_key = self.server.qa_key
        if not self.path.startswith("/runs/"):
            return self.path
        match = re.fullmatch(r"/runs/([0-9a-f]{64})(/.*)", self.path)
        if not match:
            return None
        ident, route = match.groups()
        path = self.server.catalog.resolve(ident)
        if path is None:
            return None
        self.run_id = ident
        self.run_store = RunStore(path)
        self.run_prefix = f"/runs/{ident}"
        # Private QA authority is explicitly bound to the server's default
        # run, not every other registered project on its origin.
        if ident != self.server.catalog.default_id:
            self.qa_key = None
        return route

    def local_host(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self):
        if not self.local_host():
            self.json_response(403, {"error": "Use the printed local monitor address."})
            return
        route_path = self.select_run()
        if route_path is None:
            self.json_response(404, {"error": "Unknown registered run."})
            return
        if route_path == "/api/approvals" and not self.run_prefix:
            approval_http.inbox(self)
        elif route_path == "/api/runs":
            self.json_response(200, self.server.catalog.poll_snapshot())
        elif urlsplit(route_path).path == "/api/performance":
            from .performance import performance
            try:
                query = parse_qs(urlsplit(route_path).query, strict_parsing=True, max_num_fields=2)
                if set(query) - {"by", "since"} or any(len(values) != 1 for values in query.values()):
                    raise ValueError("Expected by and/or since")
                result = performance(by=query.get("by", ["entity"])[0], since=query.get("since", [None])[0],
                                     run_dir=self.run_store.root if self.run_prefix else None,
                                     registry=self.server.catalog.registry)
                self.json_response(200, result)
            except (ValueError, OSError, KeyError, TypeError) as error:
                self.json_response(400, {"error": str(error)})
        elif urlsplit(route_path).path == "/api/worker-ratings":
            from .performance import board_performance
            try:
                query = parse_qs(urlsplit(route_path).query, strict_parsing=True, max_num_fields=1)
                scope = query.get("scope", ["run"])[0]
                if set(query) - {"scope"} or scope not in ("run", "project"):
                    raise ValueError("Expected scope=run or scope=project")
                self.json_response(200, board_performance(self.server.catalog, self.run_id, scope))
            except (ValueError, OSError, KeyError, TypeError) as error:
                self.json_response(400, {"error": str(error)})
        elif route_path == "/api/current-jobs":
            self.json_response(200, current_jobs(self.server.catalog.poll_snapshot(), run_id=self.run_id))
        elif route_path == "/api/orchestrator-channel":
            self.json_response(200, orchestrator_channel(self.server.catalog, self.run_id))
        elif route_path == "/api/flows":
            self.json_response(200, {"flows": flow_snapshot(), "activity": activity.snapshot()})
        elif urlsplit(route_path).path == "/api/commit-history":
            try:
                query = parse_qs(urlsplit(route_path).query, strict_parsing=True, max_num_fields=3)
                page = commit_page(self.run_snapshot(), query)
                self.json_response(200, page)
            except (OSError, ValueError, KeyError) as error:
                self.json_response(400, {"error": str(error)})
        elif route_path == "/api/status":
            self.status()
        elif route_path == "/api/merges":
            self.merges()
        elif route_path.startswith("/api/pwq-media/"):
            self.playtest_media(route_path)
        elif route_path == "/api/version":
            version = frontend_version()
            self.json_response(200, {"version": version}, version=version)
        elif route_path.startswith("/api/implementation-preview?"):
            try:
                query = parse_qs(urlsplit(route_path).query, strict_parsing=True, max_num_fields=1)
                task_id = query["task"][0]
            except (ValueError, KeyError, IndexError):
                self.json_response(400, {"error": "One task ID required."})
                return
            verdict_http.preview_status(self, task_id)
        elif urlsplit(route_path).path in ("/api/project-files", "/api/project-file", "/api/project-image"):
            project_files(self, route_path)
        elif route_path == "/api/verdict-access":
            self.json_response(200, verdict_http.access_status(self))
        elif route_path == "/api/qa-access":
            self.json_response(200, qa_http.access_status(self))
        else:
            route, _, query = route_path.partition("?")
            # Only explicit fixed favicon cache-busting URLs accept a query.
            versioned_icon = route.startswith("/favicon") and re.fullmatch(r"v=[0-9a-f]{64}", query)
            asset = ASSETS.get(route if versioned_icon else route_path)
            if asset is None:
                self.json_response(404, {"error": "Unknown monitor route."})
                return
            name, content_type = asset
            data = (STATIC_DIR / name).read_bytes()
            version = None
            if route == "/":
                version = frontend_version()
                data = data.replace(b"__FRONTEND_VERSION__", version.encode("ascii"))
                data = data.replace(b"__RUN_PREFIX__", self.run_prefix.encode("ascii"))
                data = data.replace(b"__RUN_ID__", self.run_id.encode("ascii"))
            csp = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                   "frame-ancestors 'self'; sandbox allow-scripts; base-uri 'none'; form-action 'none'"
                   if route == "/diagram.html" else None)
            self.respond(200, data, content_type, version=version, csp=csp)

    def do_POST(self):
        if not self.local_host():
            self.json_response(403, {"error": "Use the printed local monitor address."})
            return
        route = self.select_run()
        if route is None:
            self.json_response(404, {"error": "Unknown registered run."})
        elif route in ("/api/approvals", "/api/questions") and not self.run_prefix:
            approval_http.submit(self, question=route == "/api/questions")
        elif route == "/api/qa":
            qa_http.submit_qa(self)
        elif route == "/api/verdict":
            verdict_http.submit_verdict(self)
        else:
            self.unsupported_method()

    def unsupported_method(self):
        self.json_response(405, {"error": "This route is read-only."})

    do_PUT = do_DELETE = do_PATCH = unsupported_method

    def run_snapshot(self):
        journal = self.run_store.journal
        if not journal.is_file() or journal.resolve() != journal:
            raise ValueError("Run journal is missing.")
        snapshot = self.run_store.snapshot()
        if snapshot["project"] is None:
            raise ValueError("Run journal is not initialized.")
        return snapshot

    def status(self):
        try:
            from .work_queue import with_job_view
            from .watch import with_attention
            snapshot = with_attention(self.run_store, with_job_view(self.run_store, self.run_snapshot()))
            self.json_response(200, snapshot)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.json_response(503, {"error": str(error)})

    def merges(self):
        try:
            view = self.server.merge_histories.setdefault(self.run_id, MergeHistory())
            self.json_response(200, view.describe(self.run_snapshot()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.json_response(503, {"error": str(error)})

    def playtest_media(self, route):
        from .work_queue import WorkQueue, enabled
        try:
            parts = urlsplit(route)
            path = parts.path.split("/")
            if (len(path) != 5 or parts.query and not re.fullmatch(r"(?:frame=\d+|sha256=[0-9a-f]{64})", parts.query)
                    or not enabled(self.run_snapshot())):
                raise ValueError("Unknown playtest media")
            asset = WorkQueue(self.run_store).media_file(path[3], path[4])
            if asset is None:
                raise ValueError("Unknown playtest media")
            source, details = asset
            with source.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if parts.query.startswith("sha256="):
                    from .implementation_preview import MAX_MEDIA_BYTES
                    if size > MAX_MEDIA_BYTES or hashlib.file_digest(handle, "sha256").hexdigest() != parts.query[7:]:
                        raise ValueError("Playtest preview has changed")
                    handle.seek(0)
                try:
                    start, end = requested_range(self.headers.get("Range"), size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = self.headers.get("Range") is not None
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", details["content_type"])
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Accept-Ranges", "bytes")
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                handle.seek(start)
                remaining = end - start + 1
                while remaining:
                    block = handle.read(min(remaining, 64 * 1024))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (KeyError, ValueError, OSError, TypeError):
            self.json_response(404, {"error": "Playtest media unavailable"})


def requested_range(header, size):
    """Single HTTP byte range for native browser video playback and scrubbing."""
    if size <= 0:
        raise ValueError("Empty media")
    if header is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()):
        raise ValueError("Invalid media range")
    first, last = match.groups()
    if not first:
        length = int(last)
        if length <= 0:
            raise ValueError("Invalid suffix length")
        return max(0, size - length), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if not 0 <= start <= end:
        raise ValueError("Range outside media")
    return start, end


def serve(store, port, *, human_qa=False, qa_key_file=None, operator_verdicts=False):
    if not 0 <= port <= 65535:
        raise ValueError("Monitor port must be between 0 and 65535.")
    if qa_key_file is not None and not human_qa:
        raise ValueError("--qa-key-file requires --human-qa")
    with ThreadingHTTPServer(("127.0.0.1", port), MonitorHandler) as server:
        server.store = RunStore(store.root.resolve())
        registry = RunRegistry()
        if not ephemeral(store.root):
            try:
                registry.register(store.root, automatic=True)
                registry.backfill()
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # The assigned run remains readable even if discovery fails.
                pass
        server.catalog = RunCatalog(registry, store.root)
        server.merge_histories = {}
        server.approval_projects = {p.strip() for p in os.getenv("DF_APPROVAL_PROJECTS", "").split(",") if p.strip()}
        for project in server.approval_projects - {"*"}:
            channel._name(project, "approval project")
        server.approval_secret = secrets.token_bytes(32)
        server.verdict_secret = secrets.token_bytes(32) if operator_verdicts else None
        server.qa_key = qa_http.load_qa_key(qa_key_file) if human_qa else None
        address = f"http://127.0.0.1:{server.server_address[1]}/"
        print(address, flush=True)
        if human_qa and qa_key_file is None:
            print(f"Private QA actions URL: {address}#qa={server.qa_key}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
