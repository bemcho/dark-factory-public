"""Exercise the tooling request lifecycle through the packaged channel CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


CLI = Path(__file__).with_name("df-channel")
MAINTENANCE = "df-maintenance"


class ToolingRequestTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = os.environ | {"XDG_STATE_HOME": str(self.home / "state")}

    def cli(self, lane, *command, project="test-project", succeeds=True):
        result = subprocess.run(
            [str(CLI), "--project", project, "--lane", lane, "--json", *command],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=15,
        )
        if succeeds:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def test_designated_agent_is_discoverable_even_when_offline(self):
        import shlex
        contact = self.cli("agent3", "df-agent")
        self.assertEqual(contact["maintenance"], MAINTENANCE)
        self.assertFalse(contact["maintenance_bound"])
        self.assertEqual(contact["orchestrator"], "DF-orc-1")
        self.assertFalse(contact["connected"])
        subprocess.run(shlex.split(contact["message"]), env=self.env, check=True, capture_output=True, timeout=10)
        message, = self.cli("DF-orc-1", "inbox")
        self.assertEqual(message["sender"], "agent3")
        command = shlex.split(contact["request"])
        subprocess.run(command, env=self.env, check=True, capture_output=True, timeout=10)
        notice, = self.cli(MAINTENANCE, "inbox")
        self.assertEqual(notice["sender"], "agent3")

    def test_request_persists_and_notifies_maintenance(self):
        description = "T107 needs a bounded RSS verification step"
        request = self.cli("agent2", "request", "extend", description, "--blocking")
        self.assertRegex(request["id"], r"^[0-9a-f]{32}$")
        self.assertEqual(request["lane"], "agent2")
        self.assertEqual(request["kind"], "extend")
        self.assertEqual(request["text"], description)
        self.assertTrue(request["blocking"])
        self.assertEqual(request["status"], "open")
        self.assertEqual(self.cli("agent1", "requests"), [request])
        self.assertEqual(self.cli("agent2", "requests", project="other-project"), [])
        self.assertEqual(self.cli("agent1", "inbox"), [])
        notice, = self.cli(MAINTENANCE, "inbox")
        self.assertEqual(notice["sender"], "agent2")
        self.assertIn(request["id"], notice["text"])
        self.assertIn(description, notice["text"])
        self.cli(MAINTENANCE, "ack", notice["id"])
        self.assertEqual(self.cli(MAINTENANCE, "requests"), [request])

    def test_blockers_escalate_once_with_independent_acknowledgements(self):
        owner = "DF-orc-1"
        command = ("request", "fix", "Verification stalled", "--blocking")
        request = self.cli("agent2", *command)
        self.assertEqual(self.cli("agent2", *command), request)
        notice, = self.cli(owner, "inbox")
        self.assertIn(request["id"], notice["text"])
        self.assertNotEqual(request["id"], notice["id"])
        self.cli(owner, "ack", notice["id"])
        self.assertEqual(self.cli(MAINTENANCE, "inbox")[0]["id"], request["id"])
        self.cli(MAINTENANCE, "request-update", request["id"], "working", "Checking")
        self.assertEqual(self.cli(owner, "inbox"), [])
        update = ("request-update", request["id"], "blocked", "Needs coordination")
        self.cli(MAINTENANCE, *update)
        self.cli(MAINTENANCE, *update)
        blocked, = self.cli(owner, "inbox")
        self.assertIn("Needs coordination", blocked["text"])
        self.assertEqual(len(self.cli("agent2", "inbox")), 2)

    def test_project_owner_does_not_receive_its_own_escalation_twice(self):
        owner = "DF-orc-1"
        request = self.cli(owner, "request", "fix", "Stalled", "--blocking")
        self.assertEqual(self.cli(owner, "inbox"), [])
        self.cli(MAINTENANCE, "request-update", request["id"], "blocked", "Missing evidence")
        self.assertEqual(len(self.cli(owner, "inbox")), 1)

    def test_concurrent_retries_keep_one_request_and_notice(self):
        command = ("request", "fix", "Repair the dashboard", "--key", "dashboard")
        with ThreadPoolExecutor(max_workers=4) as pool:
            attempts = list(pool.map(lambda _: self.cli("agent2", *command), range(6)))
        request = attempts[0]
        self.assertEqual(attempts, [request] * len(attempts))
        self.cli("agent2", "request", "fix", "Changed details", "--key", "dashboard",
                 succeeds=False)
        self.assertEqual(self.cli(MAINTENANCE, "requests"), [request])
        self.assertEqual(len(self.cli(MAINTENANCE, "inbox")), 1)
        other = self.cli("agent3", *command)
        self.assertNotEqual(other["id"], request["id"])

    def test_exact_unkeyed_retry_keeps_one_request_and_notice(self):
        command = ("request", "test", "Exercise the launch failure")
        self.assertEqual(self.cli("agent1", *command), self.cli("agent1", *command))
        self.assertEqual(len(self.cli(MAINTENANCE, "requests")), 1)
        self.assertEqual(len(self.cli(MAINTENANCE, "inbox")), 1)

    def test_status_notices_and_terminal_state(self):
        request = self.cli("agent4", "request", "investigate", "Timing drift")
        ident = request["id"]
        self.cli("agent4", "request-update", ident, "working", "Unowned",
                 succeeds=False)
        self.assertEqual(self.cli("agent4", "requests"), [request])
        self.assertEqual(self.cli("agent4", "inbox"), [])

        update = ("request-update", ident, "working", "Reproduced the drift")
        working = self.cli(MAINTENANCE, *update)
        self.assertEqual(self.cli(MAINTENANCE, *update), working)
        self.assertEqual(working["status"], "working")
        self.assertEqual(working["note"], update[-1])
        self.assertEqual(self.cli("agent4", "requests"), [working])
        self.assertEqual(len(self.cli("agent4", "inbox")), 1)

        blocked = self.cli(MAINTENANCE, "request-update", ident, "blocked", "Needs a sample")
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.cli("agent4", "requests"), [blocked])

        done = self.cli(MAINTENANCE, "request-update", ident, "done", "Fixed and tested")
        self.assertEqual(done["status"], "done")
        self.assertEqual(self.cli("agent4", "requests"), [])
        self.assertEqual(self.cli("agent4", "requests", "--all"), [done])
        self.cli(MAINTENANCE, "request-update", ident, "working", "Reopen", succeeds=False)
        self.cli(MAINTENANCE, "request-update", ident, "declined", "Change result", succeeds=False)
        self.assertEqual(self.cli("agent4", "requests", "--all"), [done])
        notices = self.cli("agent4", "inbox")
        self.assertEqual(len(notices), 3)
        for notice in notices:
            self.assertEqual(notice["sender"], MAINTENANCE)
            self.assertIn(ident, notice["text"])
        self.assertEqual(self.cli("agent2", "inbox"), [])

    def test_request_listener_recovers_existing_requests_and_skips_broadcasts(self):
        from unittest.mock import patch
        from dark_factory import channel_relay as relay
        project = "test-project"
        self.cli("agent1", "send", "--to", "all", "broadcast")
        request = self.cli("agent2", "request", "test", "untrusted description")
        with patch.dict(os.environ, self.env):
            relay.subscribe(project, MAINTENANCE, requests_only=True)
            _, event = relay.claim(project, MAINTENANCE, requests_only=True)
            self.assertEqual(event, dict(event="tooling-request", project=project, lane=MAINTENANCE,
                                         id=request["id"], count=1))
            self.cli(MAINTENANCE, "ack", request["id"])
            self.cli("agent2", "send", "--to", MAINTENANCE, "unrelated")
            self.assertIsNone(relay.claim(project, MAINTENANCE, requests_only=True))

    def test_notice_failure_rolls_back_request_or_update(self):
        too_large = "x" * 4096
        self.cli("agent1", "request", "fix", too_large, succeeds=False)
        self.assertEqual(self.cli(MAINTENANCE, "requests"), [])
        item = self.cli("agent1", "request", "fix", "Broken fixture")
        self.cli(MAINTENANCE, "request-update", item["id"], "done", too_large, succeeds=False)
        self.assertEqual(self.cli(MAINTENANCE, "requests"), [item])
        self.assertEqual(self.cli("agent1", "inbox"), [])
