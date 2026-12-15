"""Monitor HTTP contract, exercised through the public CLI."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock, call, patch

from dark_factory.state import RunStore
from dark_factory.watch import BEAT_LATE, heartbeat_file, write_heartbeat


class MonitorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        # Exercise only this fixture. A live catalog can contain hundreds of
        # unrelated journals and exceed the HTTP deadline on the first scan.
        self.enterContext(patch.dict(os.environ, HOME=str(root), XDG_STATE_HOME=str(root / "state")))
        self.run = root / "run"
        self.store = RunStore(self.run)
        self.store.append({"type": "init", "project": {
            "id": "report", "name": "<report>", "outcome": "Summarize data",
            "revision": "1", "inputs": {}, "scope": "local",
            "approval_policy": "explicit", "budget": {},
            "tasks": [{
                "id": "report", "workspace": str(root / "work"),
                "artifacts": ["report.md"], "checks": ["totals"], "depends_on": [],
                "delivery": {"adapter": "files", "source": str(root / "draft"),
                             "destination": str(root / "published"), "expected_base": None},
            }],
        }})
        self.process = subprocess.Popen(
            [sys.executable, "-m", "dark_factory", "--run-dir", str(self.run),
             "monitor", "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_server)
        url = self.process.stdout.readline().strip()
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/$",
                         f"Expected a loopback monitor URL, got {url!r}")
        self.url = url

    def stop_server(self):
        if self.process.poll() is None:
            self.process.terminate()
        self.process.communicate(timeout=5)

    def get(self, path, **kwargs):
        with urlopen(Request(self.url + path, **kwargs), timeout=5) as response:
            return response.read(), response.headers

    def test_browser_disconnect_during_response(self):
        from dark_factory.monitor import MonitorHandler
        for error in (BrokenPipeError, ConnectionResetError):
            handler = Mock()
            handler.wfile.write.side_effect = error
            MonitorHandler.respond(handler, 200, b"{}", "application/json")
            self.assertIs(handler.close_connection, True)

    def test_performance_api_matches_cli(self):
        from dark_factory.registry import run_identity
        self.store.append({"type": "claim", "task_id": "report",
                           "attempt_id": "first", "worker": "writer", "model": "fixture"})
        path = f"runs/{run_identity(self.run)}/api/performance?by=kind"
        response, _ = self.get(path)
        expected = subprocess.check_output([sys.executable, "-m", "dark_factory",
                                           "--run-dir", str(self.run), "performance", "--by", "kind", "--json"])
        self.assertEqual(json.loads(response), json.loads(expected))

    def test_board_and_live_state(self):
        page, headers = self.get("")
        self.assertIn(b"Dark Factory", page)
        self.assertIn("text/html", headers["Content-Type"])
        script, _ = self.get("monitor.js")
        self.assertIn(b"api/status", script)
        before = (self.run / "events.json").read_bytes()
        snapshot, headers = self.get("api/status")
        self.assertEqual(json.loads(snapshot)["tasks"]["report"]["status"], "ready")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(before, (self.run / "events.json").read_bytes())
        self.store.append({"type": "claim", "task_id": "report",
                           "attempt_id": "first", "worker": "writer"})
        snapshot, _ = self.get("api/status")
        self.assertEqual(json.loads(snapshot), self.store.snapshot())
        handoff = self.run.parent / "progress.json"
        handoff.write_text(json.dumps({"type": "progress", "task_id": "report",
                                      "attempt_id": "first", "message": "Checking results"}))
        result = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir",
                                 str(self.run), "record", str(handoff)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        latest, _ = self.get("api/status")
        self.assertEqual(json.loads(latest)["events"][-1]["message"], "Checking results")
        self.assertEqual(json.loads(latest)["tasks"], json.loads(snapshot)["tasks"])

    def test_worker_heartbeat_updates_status_and_cached_catalog_without_journal_writes(self):
        def hearts(health=None, stalled=None, lifecycle="running", awaiting=None):
            status = json.loads(self.get("api/status")[0])
            task = status["tasks"]["report"]
            self.assertEqual(task.get("heartbeat"), health)
            self.assertIs(task.get("awaiting_supervisor"), awaiting)
            self.assertEqual(task["status"], lifecycle)
            attention = status.get("attention", [])
            self.assertEqual([entry["kind"] for entry in attention], [stalled] if stalled else [])
            catalog = json.loads(self.get("api/runs")[0])
            run = next(run for run in catalog["runs"] if run["default"])
            card = run["tasks"][0]
            self.assertEqual(card.get("heartbeat"), health)
            self.assertIs(card.get("awaiting_supervisor"), awaiting)
            self.assertEqual(card["status"], lifecycle)
            self.assertEqual(card.get("stall_reason"), attention[0]["reason"] if stalled else None)
            expected_run_state = ("history" if lifecycle == "cancelled" else
                                  "waiting" if health == "stopped" else "active")
            self.assertEqual(run["state"], expected_run_state)

        self.store.append({"type": "claim", "task_id": "report", "attempt_id": "first", "worker": "writer",
                           "process": {"pid": os.getpid()}})
        journal = self.store.journal.read_bytes()
        hearts()
        beat = write_heartbeat(self.store, "first", task_id="report", pid=os.getpid())
        hearts("healthy")
        path = heartbeat_file(self.store, "first")
        now = datetime.now(timezone.utc)
        late = (now - timedelta(seconds=BEAT_LATE + 1)).isoformat()
        inactive = (now - timedelta(minutes=16)).isoformat()
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=5)
        for fields, health, verdict in [
            ({"beat": late}, "unhealthy", "silent"),
            ({"activity_at": inactive}, "unhealthy", "hung"),
            ({"exit_code": 0}, "stopped", "exited"),
            ({"pid": child.pid}, "stopped", "gone"),
            ({"beat": "invalid"}, None, None),
            ({"task_id": "another-task"}, None, None),
        ]:
            path.write_text(json.dumps(beat | fields))
            hearts(health, verdict)
        self.assertEqual(self.store.journal.read_bytes(), journal)
        path.write_text(json.dumps(beat | {"exit_code": 1}))
        hearts("stopped", "exited")
        self.store.append({"type": "progress", "task_id": "report", "attempt_id": "first",
                           "message": "Exit acknowledged"})
        acknowledged = self.store.journal.read_bytes()
        hearts("stopped", awaiting=True)
        self.assertTrue(self.store.snapshot()["tasks"]["report"]["writer_pending"])
        self.assertEqual(self.store.journal.read_bytes(), acknowledged)
        write_heartbeat(self.store, "first", task_id="report", pid=self.process.pid)
        hearts("healthy")
        self.store.append({"type": "cancel", "task_id": "report", "attempt_id": "first",
                           "reason": "Stopped", "confirmed_stopped": True})
        hearts(lifecycle="cancelled")

    def test_theme_bootstrap_is_versioned_and_csp_compatible(self):
        page, headers = self.get("")
        script_tag = b'<script src="/theme.js"></script>'
        self.assertIn(script_tag, page)
        self.assertLess(page.index(script_tag), page.index(b'href="/monitor.css"'))
        self.assertIn(b'<label for="theme">Theme</label>', page)
        for preference in (b'system', b'light', b'dark'):
            self.assertIn(b'<option value="' + preference + b'">', page)
        script, script_headers = self.get("theme.js")
        self.assertIn(b"localStorage", script)
        self.assertIn("text/javascript", script_headers["Content-Type"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        from dark_factory.monitor import ASSETS
        self.assertIn("/theme.js", ASSETS)

    def test_favicon_and_frontend_version(self):
        import re
        page, headers = self.get("")
        match = re.search(rb'name="dark-factory-frontend-version" content="([0-9a-f]{64})"', page)
        self.assertIsNotNone(match, "initial HTML identifies loaded frontend")
        version = match[1].decode()
        self.assertEqual(headers["X-Dark-Factory-Frontend"], version)
        result, version_headers = self.get("api/version")
        self.assertEqual(json.loads(result), {"version": version})
        self.assertEqual(version_headers["X-Dark-Factory-Frontend"], version)
        self.assertIn(f'/favicon.ico?v={version}'.encode(), page)
        ico, ico_headers = self.get("favicon.ico")
        self.assertEqual(ico[:4], b"\0\0\1\0")
        self.assertGreater(len(ico), 100)
        self.assertIn("image/x-icon", ico_headers["Content-Type"])
        for size in (16, 32):
            png, png_headers = self.get(f"favicon-{size}.png?v={version}")
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(int.from_bytes(png[16:20], "big"), size)
            self.assertEqual(int.from_bytes(png[20:24], "big"), size)
            self.assertIn("image/png", png_headers["Content-Type"])
        script, _ = self.get("frontend.js")
        self.assertIn(b"api/version", script)
        self.assertIn(b'toLocaleDateString("en-GB")', script)
        self.assertIn(b'toLocaleString("en-GB")', script)
        before = (self.run / "events.json").read_bytes()
        self.store.append({"type":"claim", "task_id":"report",
                           "attempt_id":"test", "worker":"writer"})
        updated, _ = self.get("api/version")
        self.assertEqual(json.loads(updated), {"version": version},
                         "journal changes must not trigger page reload")
        self.assertNotEqual(before, (self.run / "events.json").read_bytes())

    def test_worker_ratings_assets_and_read_only_route(self):
        from dark_factory.monitor import ASSETS
        page, _ = self.get("")
        self.assertIn(b"Worker ratings", page)
        for route in ("/ratings.js", "/ratings.css"):
            self.assertIn(route, ASSETS)
            self.assertIn(route.encode(), page)
            self.assertTrue(self.get(route[1:])[0])
        before = self.store.journal.read_bytes()
        data = json.loads(self.get("api/worker-ratings")[0])
        self.assertEqual(data["runs_read"], 1)
        self.assertIn("report", data["details"])
        with self.assertRaises(HTTPError) as error:
            self.get("api/worker-ratings", method="POST", data=b"{}")
        self.assertEqual(error.exception.code, 405)
        self.assertEqual(before, self.store.journal.read_bytes())

    def test_merge_history_endpoint_distinguishes_pending_tasks(self):
        body, headers = self.get("api/merges")
        self.assertEqual(json.loads(body), {"merged_main": [], "other_git": [],
                                           "unverified": [], "non_git": []})
        self.assertEqual(headers["Cache-Control"], "no-store")
        script, _ = self.get("merges.js")
        self.assertIn(b"api/merges", script)
        page, _ = self.get("")
        self.assertIn(b"Merged into main", page)

    def test_only_explicit_read_routes(self):
        before = (self.run / "events.json").read_bytes()
        for path, kwargs, code in [
            ("api/status", {"method": "POST", "data": b"{}"}, 405),
            ("api/pwq-media/unknown/watch.jpg", {}, 404),
            ("events.json", {}, 404),
            ("../events.json", {}, 404),
            ("api/status?run=/tmp/another", {}, 404),
            ("api/merges?destination=/tmp/another", {}, 404),
            ("api/status", {"headers": {"Host": "example.invalid"}}, 403),
        ]:
            with self.subTest(path=path, kwargs=kwargs):
                with self.assertRaises(HTTPError) as error:
                    self.get(path, **kwargs)
                with error.exception as response:
                    self.assertEqual(response.code, code)
        self.assertEqual(before, (self.run / "events.json").read_bytes())

    def test_missing_and_invalid_journal(self):
        journal = self.run / "events.json"
        journal.write_text("not JSON")
        with self.assertRaises(HTTPError) as error:
            self.get("api/status")
        with error.exception as response:
            self.assertEqual(response.code, 503)
            self.assertIn("error", json.loads(response.read()))
        journal.unlink()
        with self.assertRaises(HTTPError) as error:
            self.get("api/status")
        with error.exception as response:
            self.assertEqual(response.code, 503)
        self.assertFalse(journal.exists())

    def test_media_ranges(self):
        from dark_factory.monitor import requested_range
        self.assertEqual(requested_range(None, 100), (0, 99))
        self.assertEqual(requested_range("bytes=5-20", 100), (5, 20))
        self.assertEqual(requested_range("bytes=90-", 100), (90, 99))
        self.assertEqual(requested_range("bytes=-8", 100), (92, 99))
        for header in ("bytes=100-", "bytes=9-2", "bytes=-0", "bytes=1-2,4-5"):
            with self.assertRaises(ValueError):
                requested_range(header, 100)


class ChannelMonitorTests(unittest.TestCase):
    route = "/api/orchestrator-channel"

    def setUp(self):
        from dark_factory.monitor import MonitorHandler
        from dark_factory.registry import RunCatalog, RunRegistry

        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        root = Path(area.name)
        registry = RunRegistry(root / "registry")
        destination = root / "git-destination"

        def register(run, group, branch):
            store = RunStore(root / run)
            store.append({"type": "init", "project": {
                "id": run, "name": run, "outcome": "Fixture", "revision": "1",
                "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
                "project_group": {"id": group, "name": "Common label"},
                "tasks": [{"id": "task", "depends_on": [], "checks": ["test"], "artifacts": ["file"],
                           "workspace": str(root / run / "work"), "delivery": {
                               "adapter": "git", "source": str(root / run / "source"),
                               "destination": str(destination), "expected_base": "0" * 40,
                               "branch": "task", "target_branch": branch,
                           }}],
            }})
            return registry.register(store.root)

        self.parent = register("parent-run", "suite", "integration")
        self.lane = register("lane-run", "suite-agent2", "integration-agent2")
        self.other = register("other-run", "other-suite", "integration")
        self.enterContext(patch("dark_factory.current_jobs.repository_common", return_value=str(destination)))
        from dark_factory import channel

        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")}))
        self.channel = channel
        self.reader = Mock(wraps=channel.recent)
        self.enterContext(patch.object(channel, "recent", self.reader))
        self.handler = MonitorHandler.__new__(MonitorHandler)
        self.handler.local_host = Mock(return_value=True)
        self.handler.respond = Mock()
        self.handler.server = SimpleNamespace(catalog=RunCatalog(registry, root / "parent-run"),
                                              store=RunStore(root / "parent-run"), qa_key=None)

    def request(self, route, method="GET"):
        self.handler.respond.reset_mock()
        self.handler.path = route
        getattr(self.handler, "do_" + method)()
        self.handler.respond.assert_called_once()
        status, body, content_type = self.handler.respond.call_args.args
        self.assertEqual(content_type, "application/json; charset=utf-8")
        return status, json.loads(body)

    @staticmethod
    def message(id, created=1797177600, **overrides):
        return {"id": id, "sender": 'lead "A"', "to": "lane <2>", "text": '<b>1 < 2 & "yes"</b>\nNext',
                "created": created, "acked_by": ["lane-1", "lane-2"]} | overrides

    def test_concurrent_dashboard_polls_share_scan_but_actions_and_updates_are_fresh(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        catalog = self.handler.server.catalog
        with patch.object(catalog, "describe", wraps=catalog.describe) as scan, \
                patch("dark_factory.registry.time.monotonic", return_value=10) as clock:
            self.assertEqual(self.request("/api/runs")[0], 200)
            with ThreadPoolExecutor(max_workers=4) as pool:
                views = list(pool.map(lambda _: catalog.poll_snapshot(), range(8)))
            self.assertTrue(all(view is views[0] for view in views))
            self.assertEqual(self.request(self.route)[0], 200)
            self.assertEqual(self.request("/api/current-jobs")[0], 200)
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(self.request("/api/runs")[0], 200)
            self.assertEqual(scan.call_count, 1)
            self.assertIsNot(catalog.describe(), views[0])
            self.assertEqual(scan.call_count, 2)
            clock.return_value += 1
            catalog.poll_snapshot()
            self.assertEqual(scan.call_count, 3)
            catalog.registry.write([])
            self.assertEqual(len(catalog.poll_snapshot()["runs"]), 1)
            self.assertEqual(scan.call_count, 4)

    def test_channel_follows_grouped_project_across_runs(self):
        self.assertEqual((200, {"messages": []}), self.request(self.route))
        self.reader.reset_mock()
        first = self.message("first", acked_by=[])
        newest = self.message("newest")
        other = self.message("hidden")
        messages = {"suite": [first, newest | {"unrelated": "internal"}],
                    "suite-agent2": [self.message("wrong lane")], "other-suite": [other]}
        self.reader.side_effect = lambda project, *, limit: messages[project]
        grouped = {run["id"]: run for run in self.handler.server.catalog.describe()["runs"]}
        self.assertEqual(grouped[self.lane]["project_group"]["id"], "suite")
        self.assertEqual(grouped[self.lane]["flow_group"], "suite-agent2")
        for route in (self.route, f"/runs/{self.parent}{self.route}"):
            self.assertEqual(self.request(route), (200, {"messages": [newest, first]}))
        self.assertEqual(self.request(f"/runs/{self.lane}{self.route}"), (200, {
            "messages": [newest, first],
            "inbox": {"project": "suite", "lane": "agent2", "unread": 0, "messages": []},
        }))
        self.assertEqual(self.request(f"/runs/{self.other}{self.route}"), (200, {"messages": [other]}))
        self.assertEqual(self.reader.call_args_list, [call("suite", limit=20)] * 3 + [call("other-suite", limit=20)])

    def test_lane_inbox_keeps_older_targeted_messages_and_broadcasts_until_ack(self):
        older = self.channel.send("suite", "agent1", "agent2", "Oldest")
        broadcast = self.channel.send("suite", "agent1", "all", "Broadcast")
        self.channel.send("suite", "agent2", "all", "Sent by recipient")
        self.channel.send("other-suite", "agent1", "agent2", "Wrong project")
        for index in range(20):
            self.channel.send("suite", "agent1", "agent3", str(index))
        route = f"/runs/{self.lane}{self.route}"
        for _ in range(2):
            status, body = self.request(route)
            self.assertEqual(status, 200)
            self.assertEqual(body["inbox"], {
                "project": "suite", "lane": "agent2", "unread": 2, "messages": [older, broadcast],
            })
            self.assertNotIn(older["id"], {message["id"] for message in body["messages"]})
        self.channel.ack("suite", "agent2", older["id"])
        self.assertEqual(self.request(route)[1]["inbox"]["messages"], [broadcast])

    def test_channel_rejects_writes_and_client_project_overrides(self):
        for route in (self.route, f"/runs/{self.lane}{self.route}"):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                self.assertEqual(self.request(route, method)[0], 405)
            self.assertEqual(self.request(route + "?project=other-suite")[0], 404)
        self.assertEqual(self.request(f"/runs/{'0' * 64}{self.route}")[0], 404)
        self.reader.assert_not_called()

    def test_missing_and_malformed_channel_data_stay_safe(self):
        for payload in (None, {}, []):
            self.reader.return_value = payload
            self.assertEqual(self.request(self.route), (200, {"messages": []}))
        for error in (OSError("unreadable"), ValueError("bad JSON")):
            self.reader.side_effect = error
            self.assertEqual(self.request(self.route), (200, {"messages": []}))
        self.reader.side_effect = None
        valid = self.message("valid")
        self.reader.return_value = [False, {}, valid, valid | {"created": float("nan")},
                                    valid | {"created": 10**20}, valid | {"text": ["wrong type"]},
                                    valid | {"acked_by": [None]}]
        self.assertEqual(self.request(self.route), (200, {"messages": [valid]}))
        self.reader.return_value = [self.message(str(i), created=i) for i in range(25)]
        status, body = self.request(self.route)
        self.assertEqual(status, 200)
        self.assertEqual([message["id"] for message in body["messages"]], [str(i) for i in range(24, 4, -1)])


class RatingAssetTests(unittest.TestCase):
    def test_rating_assets_participate_in_frontend_version_without_socket(self):
        from unittest.mock import Mock, patch
        from dark_factory.monitor import ASSETS, MonitorHandler, frontend_version

        handler = MonitorHandler.__new__(MonitorHandler)
        handler.local_host = Mock(return_value=True)
        handler.select_run = Mock(return_value="/")
        handler.run_prefix = ""
        handler.run_id = "a" * 64
        handler.respond = Mock()
        handler.do_GET()
        status, page, _ = handler.respond.call_args.args
        self.assertEqual(status, 200)
        baseline = frontend_version()
        self.assertEqual(handler.respond.call_args.kwargs["version"], baseline)
        original = Path.read_bytes
        for route in ("/ratings.js", "/ratings.css"):
            self.assertIn(route.encode(), page)
            filename, _ = ASSETS[route]

            def changed(path):
                content = original(path)
                return content + b" " if path.name == filename else content

            with patch.object(Path, "read_bytes", changed):
                self.assertNotEqual(frontend_version(), baseline)
            handler.select_run.return_value = route
            handler.do_GET()
            self.assertEqual(handler.respond.call_args.args[0], 200)
            self.assertTrue(handler.respond.call_args.args[1])
        handler.select_run.return_value = "/api/worker-ratings"
        handler.json_response = Mock()
        handler.do_POST()
        self.assertEqual(handler.json_response.call_args.args[0], 405)


class RunFilterTests(unittest.TestCase):
    def test_monitor_serves_flow_filters_with_active_as_default(self):
        from unittest.mock import Mock
        from dark_factory.monitor import MonitorHandler

        static = Path(__file__).resolve().parent.parent / "dark_factory" / "static"
        handler = MonitorHandler.__new__(MonitorHandler)
        handler.local_host = Mock(return_value=True)
        handler.select_run = Mock(return_value="/")
        handler.run_prefix = ""
        handler.run_id = "a" * 64
        handler.respond = Mock()
        handler.do_GET()
        status, page, _ = handler.respond.call_args.args
        self.assertEqual(status, 200)
        buttons = re.findall(r'<button[^>]*data-run-filter="(\w+)" aria-pressed="(\w+)"',
                             page.decode())
        self.assertEqual(buttons, [("active", "true"), ("waiting", "false"), ("managed", "false"),
                                   ("outside", "false"), ("all", "false"), ("history", "false"),
                                   ("unavailable", "false")])
        self.assertIn('data-run-filter="outside" aria-pressed="false">Outside flow</button>', page.decode())
        self.assertIn('let selectedFilter = "active";', (static / "catalog.js").read_text())
