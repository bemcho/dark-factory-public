"""Channel and heartbeat tests using isolated state and fresh CLI processes."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import runpy
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from dark_factory import channel
import df_heartbeat
from df_heartbeat import snapshot


CLI = Path(__file__).with_name("df-channel")


class ChannelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = root / "state"
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.home)))
        self.directory = self.home / "dark-factory" / "channels"
        self.database = self.directory / "demogame.sqlite3"

    def cli(self, lane, *command, project="demogame", check=True, json_mode=True):
        flags = ["--json"] if json_mode else []
        result = subprocess.run([str(CLI), "--project", project, "--lane", lane, *flags, *command],
                                cwd=self.home.parent, text=True, capture_output=True, timeout=15)
        if not check:
            return result
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if json_mode else result.stdout

    def heartbeat(self, group="demogame-agent1", **manifest):
        return snapshot({"group": group, "jobs": {}}, {"cap": 4, "jobs": [], **manifest}, {})

    def test_activity_commands_report_and_clear_only_the_calling_lane(self):
        key = ("--owner", "artist", "--task", "courtyard")
        report = self.cli("lead", "activity", *key, "--status", "blocked",
                          "--ttl-minutes", "90", "Waiting for a model")
        self.assertEqual(report["expires"] - report["updated"], 5400)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["project"], "demogame")
        self.assertEqual(report["lane"], "lead")
        self.assertEqual(report["owner"], "artist")
        self.assertEqual(report["note"], "Waiting for a model")
        self.assertEqual(self.cli("artist", "inbox"), [])
        self.assertEqual(self.cli("artist", "activity-clear", *key), {"cleared": False})
        self.assertEqual(self.cli("lead", "activity-clear", *key), {"cleared": True})
        self.assertEqual(self.cli("lead", "activity-clear", *key, json_mode=False),
                         "No matching activity report from this lane.\n")
        denied = self.cli("lead", "activity", *key, "--status", "done", "--ttl-minutes", "481",
                          "Finished", check=False)
        self.assertEqual(denied.returncode, 2)

    @unittest.skipUnless(importlib.util.find_spec("rich"), "optional terminal renderer")
    def test_terminal_cards_are_literal_and_separated(self):
        class Terminal(io.StringIO):
            encoding = "utf-8"

            def isatty(self):
                return True

        first = self.cli("agent1", "send", "--to", "all", "[bold]plan\n\x1b[2J\u202e")
        self.cli("agent2", "ack", first["id"])
        self.cli("agent1", "send", "--to", "agent2", "Ready")
        render = runpy.run_path(str(CLI))["print_cards"]
        output = Terminal()
        with patch("sys.stdout", output), patch.dict(os.environ, TERM="xterm", COLUMNS="72"):
            self.assertTrue(render(channel.recent("demogame")))
        cards = output.getvalue()
        self.assertEqual(cards.count("╭"), 2)
        self.assertIn("Broadcast", cards)
        self.assertIn("Acknowledged by  agent2", cards)
        self.assertIn("[bold]plan", cards)
        self.assertIn(r"\x1b[2J\u202e", cards)
        self.assertNotIn("\x1b[2J", cards)
        self.assertIn(first["id"], cards)

    def test_clearance_ack_is_not_execution(self):
        lead = channel.PROJECT_OWNER
        args = ("clearance", "--to", "agent4", "--job", "tide", "--key", "slot1", "Check scope")
        self.assertEqual(self.cli(lead, "clearances"), [])
        self.assertNotEqual(self.cli("agent3", *args, check=False).returncode, 0)
        first = self.cli(lead, *args)
        self.cli("agent4", "ack", first["id"])
        self.assertEqual(self.cli(lead, *args)["id"], first["id"])
        self.assertNotEqual(self.cli(lead, *args[:-1], "Different", check=False).returncode, 0)
        row, = self.cli("agent4", "clearances")
        self.assertTrue(row["acknowledged"])
        self.assertEqual(row["status"], "pending")
        close = ("clearance-close", row["id"], "Scope missing")
        self.assertNotEqual(self.cli("agent3", *close, check=False).returncode, 0)
        self.cli("agent4", *close)
        self.cli("agent4", *close)
        self.assertFalse(self.cli(lead, "clearances"))
        self.assertEqual(self.cli(lead, "clearances", "--all")[0]["status"], "closed")
        notice, = self.cli(lead, "inbox")
        self.assertIn("Scope missing", notice["text"])
        self.assertEqual(len(self.cli(lead, "history")), 2)

    def test_once_is_atomic_across_senders_retries_and_acknowledgements(self):
        def send(_):
            return self.cli("maintenance", "send", "--once", "rollout-7", "--to", "all", "Reload")
        with ThreadPoolExecutor(max_workers=4) as pool:
            messages = list(pool.map(send, range(4)))
        self.assertEqual(len({message["id"] for message in messages}), 1)
        self.cli("agent1", "ack", messages[0]["id"])
        self.assertEqual(send(None)["acked_by"], ["agent1"])
        self.assertEqual(self.cli("agent1", "inbox"), [])
        self.assertEqual(len(self.cli("agent2", "inbox")), 1)
        changed = self.cli("maintenance", "send", "--once", "rollout-7", "--to", "all", "New", check=False)
        self.assertNotEqual(changed.returncode, 0)
        direct = self.cli("maintenance", "send", "--once", "rollout-7", "--to", "agent1", "Reload")
        self.assertNotEqual(direct["id"], messages[0]["id"])

    def test_empty_reads_and_unknown_ack_create_no_store(self):
        self.assertEqual(channel.recent("demogame"), [])
        self.assertEqual(self.cli("agent1", "inbox"), [])
        self.assertEqual(self.cli("agent1", "history", "--json", json_mode=False), "[]\n")
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        result = self.cli("agent1", "ack", "0" * 32, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr), {"error": "unknown message ID"})
        self.assertFalse(self.home.exists())

    def test_restart_targeted_and_broadcast_ack(self):
        direct = self.cli("agent1", "send", "--to", "agent2", "direct")
        broadcast = self.cli("demogame", "send", "--to", "all", "announcement")
        self.assertEqual(set(direct), {"id", "sender", "to", "text", "created", "acked_by"})
        self.assertRegex(direct["id"], r"^[a-f0-9]{32}$")
        self.assertIsInstance(direct["created"], int)
        self.assertEqual(self.cli("agent2", "inbox"), [direct, broadcast])
        self.assertEqual(self.cli("agent1", "inbox"), [broadcast])
        self.assertEqual(self.cli("demogame", "inbox"), [])
        for lane, message in (("agent3", direct), ("agent1", direct), ("demogame", broadcast)):
            result = self.cli(lane, "ack", message["id"], check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("only a receiving lane", json.loads(result.stderr)["error"])
        after = self.cli("agent2", "ack", direct["id"])
        self.assertEqual(after, direct | {"acked_by": ["agent2"]})
        self.assertEqual(self.cli("agent2", "ack", direct["id"]), after)
        self.assertEqual(self.cli("agent2", "inbox"), [broadcast])
        self.cli("agent2", "ack", broadcast["id"])
        self.assertEqual(self.cli("agent1", "inbox")[0]["acked_by"], ["agent2"])
        self.assertEqual(self.cli("agent1", "ack", broadcast["id"])["acked_by"], ["agent1", "agent2"])
        self.assertEqual(self.cli("agent2", "inbox"), [])
        self.assertEqual(self.cli("agent1", "history", "--limit", "1"),
                         [broadcast | {"acked_by": ["agent1", "agent2"]}])
        self.assertEqual(channel.recent("demogame", limit=0), [])
        self.assertEqual(channel.recent("demogame")[0], after)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.database.stat().st_mode), 0o600)

    def test_unsafe_store_reports_only_file_class_and_recovers_after_removal(self):
        message = channel.send("demogame", "agent2", "agent1", "ready")
        for suffix, label in (("-journal", "rollback journal"), ("-wal", "WAL"),
                              ("-shm", "shared memory"), ("", "database")):
            with self.subTest(suffix=suffix):
                path = self.database.with_name(self.database.name + suffix)
                if suffix:
                    path.symlink_to(self.database)
                else:
                    path.chmod(0o644)
                with self.assertRaises(channel.ChannelError) as caught:
                    channel.inbox("demogame", "agent1")
                self.assertIn(f"({label})", str(caught.exception))
                self.assertNotIn("demogame", str(caught.exception))
                if suffix:
                    path.unlink()
                else:
                    path.chmod(0o600)
                self.assertEqual(channel.inbox("demogame", "agent1"), [message])

    def test_journal_disappears_during_stat_or_is_replaced(self):
        message = channel.send("demogame", "agent2", "agent1", "ready")
        journal = self.database.with_name(self.database.name + "-journal")
        journal.touch(mode=0o600)
        with journal.open() as handle:
            journal.unlink()
            unlinked = os.fstat(handle.fileno())
        self.assertEqual(unlinked.st_nlink, 0)
        real_stat = os.stat

        def race(path, *args, **kwargs):
            if path == journal.name and stale:
                return stale.pop()
            return real_stat(path, *args, **kwargs)

        with patch.object(channel.os, "stat", side_effect=race):
            stale = [unlinked]
            self.assertEqual(channel.inbox("demogame", "agent1"), [message])
            journal.symlink_to(self.database)
            stale = [unlinked]
            with self.assertRaisesRegex(channel.ChannelError, "private regular files"):
                channel.inbox("demogame", "agent1")

    def test_concurrent_processes_lose_no_sends_or_acknowledgements(self):
        def send(index):
            return self.cli(f"agent{index}", "send", "--to", "all", f"message {index}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            sent = list(pool.map(send, range(1, 25)))
            broadcast_id = sent[0]["id"]
            lanes = [f"agent{index}" for index in range(2, 25)]
            list(pool.map(lambda lane: self.cli(lane, "ack", broadcast_id), lanes))
        history = channel.recent("demogame", limit=100)
        self.assertEqual(len(history), len(sent))
        self.assertCountEqual([row["id"] for row in history], [row["id"] for row in sent])
        self.assertEqual(next(row for row in history if row["id"] == broadcast_id)["acked_by"],
                         sorted(lanes))
        self.assertEqual(channel.unread_count("observer", "agent99"), 0)
        self.assertEqual(channel.unread_count("demogame", "agent99"), len(sent))
        self.assertEqual(channel.inbox("demogame", "agent99", limit=2), history[:2])
        self.assertEqual(channel.recent("demogame", limit=2), history[-2:])

    def test_project_isolation_and_exact_manifest_suffix(self):
        message = channel.send("demogame", "agent2", "agent1", "private plan")
        channel.send("demogame-agent10", "agent2", "agent1", "keep unmatched group")
        channel.send("demogame-legacy", "agent2", "demogame-legacy", "legacy message")
        channel.send("demogame-agent1-agent1", "agent2", "agent1", "wrong project for this test")
        for _ in range(2):
            event = self.heartbeat(lane="agent1")
            self.assertTrue(event["summary"].endswith(" | 1 unread"))
            self.assertNotIn("private plan", json.dumps(event))
        self.assertEqual(channel.recent("another-project"), [])
        with self.assertRaisesRegex(channel.ChannelError, "unknown message"):
            channel.ack("demogame-agent10", "agent1", message["id"])
        channel.ack("demogame", "agent1", message["id"])
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        self.assertIn("1 unread", self.heartbeat("demogame-agent10", lane="agent1")["summary"])
        self.assertIn("1 unread", self.heartbeat("demogame-legacy")["summary"])

    def test_untrusted_text_and_input_limits(self):
        text = '-$(touch should-not-exist) "\n\x1b[2J☕'
        message = self.cli("agent1", "send", "--to", "agent2", "--", text)
        self.assertEqual(self.cli("agent2", "inbox")[0]["text"], text)
        plain = self.cli("agent2", "inbox", json_mode=False)
        self.assertIn(json.dumps(text), plain)
        self.assertEqual(plain.count("\n"), 1)
        self.assertFalse((self.home.parent / "should-not-exist").exists())
        self.assertEqual(self.cli("../elsewhere", "inbox", check=False).returncode, 2)
        self.assertEqual(self.cli("agent1", "history", project="../escape", check=False).returncode, 2)
        self.assertEqual(self.cli("agent1", "ack", "../../wrong", check=False).returncode, 2)
        self.assertEqual(self.cli("agent1", "history", "--limit", "101", check=False).returncode, 2)
        for text in (" ", "☕" * 1366, "a\x00b", "\udcff"):
            with self.subTest(text=repr(text)[:20]), self.assertRaises(channel.ChannelError):
                channel.send("demogame", "agent1", "all", text)

    def test_full_store_preserves_committed_messages(self):
        stored = []
        with patch.object(channel, "MAX_STORE_BYTES", 32 * 1024):
            with self.assertRaisesRegex(channel.ChannelError, "full"):
                for _ in range(10):
                    stored.append(channel.send("demogame", "agent1", "all", "x" * channel.MAX_TEXT_BYTES))
        self.assertGreater(len(stored), 0)
        self.assertEqual(channel.recent("demogame"), stored)
        self.assertLessEqual(self.database.stat().st_size, 32 * 1024)

    def test_unread_ignored_for_malformed_oversized_and_unsafe_store(self):
        channel.send("demogame", "agent2", "agent1", "before corruption")
        self.database.write_bytes(b"malformed SQLite")
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        self.assertEqual(self.cli("agent1", "inbox", check=False).returncode, 2)
        with self.database.open("wb") as file:
            file.truncate(channel.MAX_STORE_BYTES + 1)
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        self.database.unlink()
        os.mkfifo(self.database, mode=0o600)
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        self.database.unlink()
        outside = self.home.parent / "outside"
        outside.write_text("untouched")
        self.database.symlink_to(outside)
        self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        self.assertEqual(self.cli("agent1", "send", "--to", "all", "text", check=False).returncode, 2)
        self.assertEqual(outside.read_text(), "untouched")

    def test_mailbox_edit_during_directory_sync_is_not_cached(self):
        path = self.home.parent / "heartbeat.json"
        event = {"summary": "original"}

        def edit_mailbox(directory):
            path.write_text("{")

        def edit_same_size(directory):
            timestamp = path.stat().st_mtime_ns + 1_000_000_000
            path.write_text(path.read_text().replace("original", "tampered"))
            os.utime(path, ns=(timestamp, timestamp))

        def replace_mailbox(directory):
            replacement = directory / "other"
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)

        for change in (edit_mailbox, edit_same_size, replace_mailbox):
            with self.subTest(change=change.__name__), patch(
                    "dark_factory.work_queue.sync_directory", side_effect=change):
                identity = df_heartbeat.deliver(path, event, None)
                self.assertNotEqual(identity, df_heartbeat.mailbox_identity(path))
        identity = df_heartbeat.deliver(path, event, None)
        self.assertEqual(identity, df_heartbeat.mailbox_identity(path))

    def test_controller_rechecks_mailbox_on_events_without_replaying_hook(self):
        path = self.home.parent / "heartbeat.json"
        event = self.heartbeat(lane="agent1")
        with patch.object(df_heartbeat, "INTERVAL", 30), patch.dict(os.environ, DF_HEARTBEAT_HOOK="/fake"), \
                patch.object(df_heartbeat.subprocess, "run") as hook, df_heartbeat.publisher(path, event) as update:
            self.wait_snapshot(path, event["summary"])
            path.write_text("{")
            update(event)
            self.wait_snapshot(path, event["summary"])
            path.write_text(path.read_text().replace("demogame-agent1", "demogame-agent2"))
            update(event)
            self.wait_snapshot(path, event["summary"])
            update(event | {"summary": "new scheduler state"})
            self.wait_snapshot(path, "new scheduler state")
            hook.assert_called_once()

    def test_controller_timer_recovers_deleted_mailbox_without_events(self):
        path = self.home.parent / "heartbeat.json"
        event = self.heartbeat(lane="agent1")
        with patch.object(df_heartbeat, "INTERVAL", 0.1), patch.dict(os.environ, DF_HEARTBEAT_HOOK=""), \
                df_heartbeat.publisher(path, event):
            self.wait_snapshot(path, event["summary"])
            path.unlink()
            self.wait_snapshot(path, event["summary"])

    def wait_snapshot(self, path, summary):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                beat = json.loads(path.read_text())
                if beat["summary"].startswith(summary) and beat["group"] == "demogame-agent1":
                    return
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(0.01)
        self.fail(f"missing controller snapshot for {summary}")

    def test_heartbeat_ignores_locked_store_and_recovers(self):
        channel.send("demogame", "agent2", "agent1", "after lock")
        db = sqlite3.connect(self.database)
        try:
            db.execute("BEGIN EXCLUSIVE")
            self.assertNotIn("unread", self.heartbeat(lane="agent1")["summary"])
        finally:
            db.close()
        self.assertIn("1 unread", self.heartbeat(lane="agent1")["summary"])
