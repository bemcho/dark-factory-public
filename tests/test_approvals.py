"""Owner scope requests through the real channel and an isolated monitor."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dark_factory import approvals, channel

CLI = Path(__file__).resolve().parents[1] / "integrations/roadside/df-channel"


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(root), XDG_STATE_HOME=str(root / "state")))
        self.args = ["demo", "df-maintenance", "agent4", "hud", "repair", "a" * 40, ["src/hud.rs"], "Repair labels."]

    def start(self, projects="demo"):
        (Path.home() / "run").mkdir()
        (Path.home() / "run/events.json").write_text("[]")
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "dark_factory", "--run-dir", str(Path.home() / "run"),
             "monitor", "--port", "0"], env={**os.environ, "DF_APPROVAL_PROJECTS": projects},
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(process.terminate)
        origin = process.stdout.readline().strip().rstrip("/")
        self.assertTrue(origin.startswith("http://127.0.0.1:"), origin)
        self.url = origin + "/api/approvals"
        self.headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "empty"}

    def fetch(self, body=None, token="", **headers):
        request = Request(self.url, data=json.dumps(body).encode() if body is not None else None,
                          headers={**self.headers, "Content-Type": "application/json",
                                   "X-Dark-Factory-Approval": token, **headers})
        try:
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def cli(self, *args):
        return json.loads(subprocess.check_output(
            [str(CLI), "--project", "demo", "--lane", "agent4", *args, "--json"]))

    def test_request_retry_scope_and_withdrawal(self):
        args = ("request-approval", "--job", "hud", "--key", "fix", "--path", "src/hud.rs",
                "--revision", "a" * 40, "Repair labels.")
        row = self.cli(*args)
        self.assertEqual(row, self.cli(*args))
        self.assertEqual([row], self.cli("approvals"))
        with self.assertRaises(channel.ChannelError):
            approvals.request(*self.args)
        with self.assertRaises(channel.ChannelError):
            approvals.request("demo", "agent4", *self.args[2:4], "fix", "b" * 40, ["file"], "different")
        with self.assertRaises(channel.ChannelError):
            approvals.finish("demo", row["id"], "withdrawn", "stale", actor="agent3")
        with self.assertRaises(channel.ChannelError):
            approvals.finish("demo", row["id"], "approved", "", actor="agent4")
        self.cli("approval-withdraw", row["id"], "pin moved")
        self.assertEqual([], self.cli("approvals"))
        self.assertEqual("withdrawn", self.cli("approvals", "--id", row["id"])[0]["status"])
        self.assertEqual([], channel.recent("demo"))

    def test_exact_paths_pin_and_scope_required(self):
        for path in ["", "/tmp/file", "a/../b", "src/*", "x\ny", "a\u202eb", "a\\b"]:
            with self.assertRaises(channel.ChannelError):
                approvals.request(*self.args[:6], [path], "fix")
        with self.assertRaises(channel.ChannelError):
            approvals.request(*self.args[:5], "main", ["file"], "fix")
        with self.assertRaises(channel.ChannelError):
            approvals.request(*self.args[:7], " ")

    def test_large_exact_path_receipt(self):
        self.start("*")
        paths = [f"fixtures/{i:02}/" + "x" * 200 + ".json" for i in range(44)]
        with self.assertRaisesRegex(channel.ChannelError, "bytes"):
            approvals.request(*self.args[:6], ["é" * 8192], "fix")
        row = approvals.request(*self.args[:6], paths, "s" * 1500)
        first, = self.fetch()[1]["requests"]
        self.assertEqual(paths, first["paths"])
        body = {"id": row["id"], "project": "demo", "status": "approved", "note": "n" * 500}
        self.assertEqual(200, self.fetch(body, first["token"])[0])
        receipt, = self.cli("approvals", "--id", row["id"])
        self.assertEqual(paths, receipt["paths"])
        self.assertEqual("approved", receipt["status"])
        notices = channel.recent("demo")
        self.assertEqual(2, len(notices))
        for notice in notices:
            self.assertLessEqual(len(notice["text"].encode()), channel.MAX_TEXT_BYTES)
            self.assertIn(row["id"], notice["text"])
            self.assertIn("44 exact paths", notice["text"])

    def test_disabled(self):
        self.start("")
        approvals.request(*self.args)
        self.assertFalse(self.fetch()[1]["enabled"])
        self.assertEqual(405, self.fetch({})[0])

    def test_all_projects_discovered_live_and_isolated(self):
        self.start("*")
        self.assertEqual([], self.fetch()[1]["requests"])
        self.assertFalse((channel._state_home() / "dark-factory/channels").exists())
        first = approvals.request(*self.args)
        self.assertEqual(["demo"], [r["project"] for r in self.fetch()[1]["requests"]])
        other = approvals.request("future", *self.args[1:])
        channels = channel._state_home() / "dark-factory/channels"
        (channels / "broken.sqlite3").symlink_to(channels / "demo.sqlite3")
        feed = self.fetch()[1]
        self.assertEqual(["broken"], feed["unavailable"])
        a, b = feed["requests"]
        self.assertEqual([first["id"], other["id"]], [a["id"], b["id"]])
        body = {"id": other["id"], "project": "future", "status": "approved", "note": ""}
        self.assertEqual(403, self.fetch(body, a["token"])[0])
        self.assertEqual(200, self.fetch(body, b["token"])[0])
        self.assertEqual([], channel.recent("demo"))
        self.assertEqual(2, len(channel.recent("future")))
        self.assertEqual([first], approvals.listing("demo"))

    def test_access_scope_and_stale_tabs(self):
        self.start()
        row = approvals.request(*self.args)
        approvals.request("other", *self.args[1:])
        self.assertFalse(self.fetch(**{"Sec-Fetch-Site": "cross-site"})[1]["enabled"])
        first, = self.fetch()[1]["requests"]
        token = first["token"]
        body = {"id": row["id"], "project": "demo", "status": "approved", "note": ""}
        self.assertEqual(403, self.fetch(body)[0])
        self.assertEqual(403, self.fetch(body, token, Origin="https://elsewhere.invalid")[0])
        self.assertEqual(400, self.fetch({**body, "project": "other"}, token)[0])
        self.assertEqual(400, self.fetch({**body, "paths": []}, token)[0])
        self.assertEqual(400, self.fetch({**body, "status": "withdrawn"}, token)[0])
        self.assertEqual(400, self.fetch({**body, "note": "x"*501}, token)[0])
        second = approvals.request(*self.args[:3], "other", "ask", *self.args[5:])
        self.assertEqual(403, self.fetch({**body, "id": second["id"]}, token)[0])
        approvals.finish("demo", row["id"], "withdrawn", "stale", actor="agent4")
        self.assertEqual(409, self.fetch(body, token)[0])
        self.assertEqual([], channel.recent("demo"))

    def test_two_tabs_one_decision_two_receipts(self):
        self.start()
        row = approvals.request(*self.args)
        token = self.fetch()[1]["requests"][0]["token"]
        def post(status):
            return self.fetch({"id": row["id"], "project": "demo", "status": status, "note": "only this"}, token)
        with ThreadPoolExecutor(2) as pool:
            outcomes = sorted(pool.map(post, ["approved", "declined"]))
        self.assertEqual([200, 409], [code for code, _ in outcomes])
        winner = outcomes[0][1]
        self.assertEqual([winner], self.cli("approvals", "--id", row["id"]))
        self.assertEqual([winner], self.fetch()[1]["history"])
        self.assertEqual([], self.fetch()[1]["requests"])
        self.assertEqual(2, len(channel.recent("demo")))
        for lane in ["agent4", channel.PROJECT_OWNER]:
            notice, = channel.inbox("demo", lane)
            self.assertEqual("df-dashboard", notice["sender"])
            for part in (row["id"], row["revision"], winner["status"], "only this", "src/hud.rs"):
                self.assertIn(part, notice["text"])
        self.assertEqual(winner, approvals.request(*self.args))

    def test_notification_failure_rolls_back_decision(self):
        row = approvals.request(*self.args)
        with channel._connection("demo", write=True) as db:
            db.execute("""CREATE TRIGGER reject_notice BEFORE INSERT ON messages
                          BEGIN SELECT RAISE(ABORT, 'no room'); END""")
        with self.assertRaises(channel.ChannelError):
            approvals.finish("demo", row["id"], "approved", "", expected=row)
        self.assertEqual([row], approvals.listing("demo"))
        self.assertEqual([], channel.recent("demo"))

    def test_bound_cli_question_reaches_monitor_and_clears(self):
        self.start("*")
        existing = self.cli("ask", "--key", "keep", "Separate question?")
        transcript = Path.home() / "bound.jsonl"
        transcript.touch()
        process = subprocess.Popen(
            [str(CLI), "--project", "future", "--lane", "other", "question-watch",
             "--claude-transcript", str(transcript)], text=True, stdout=subprocess.PIPE)
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(process.terminate)
        self.assertIn("Watching", process.stdout.readline())

        def append(kind, block, count, **extra):
            row = dict(sessionId="bound", isSidechain=False, type=kind, message=dict(content=[block]), **extra)
            with transcript.open("a") as stream:
                print(json.dumps(row), file=stream)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                feed = self.fetch()[1]
                self.assertEqual([], feed["requests"])
                self.assertEqual([], feed["unavailable"])
                if len(feed["questions"]) == count:
                    return feed["questions"]
                time.sleep(.025)
            self.fail("Question count did not converge")

        prompt = dict(question="Continue?", options=[dict(label="Yes"), dict(label="No (Recommended)")])
        _, mirrored = append("assistant", dict(type="tool_use", id="tool_1", name="AskUserQuestion",
                                             input=dict(questions=[prompt])), 2)
        self.assertEqual(("future", "other", [2]), (mirrored["project"], mirrored["sender"], mirrored["recommended"]))
        remaining, = append("user", dict(type="tool_result", tool_use_id="tool_1"), 1,
                            toolUseResult=dict(answers={"Continue?": "Yes"}))
        self.assertEqual(existing["id"], remaining["id"])

    def test_questions_cli_sync_and_withdrawal(self):
        self.start("*")
        self.assertEqual([], self.fetch()[1]["questions"])
        args = ("ask", "--key", "palette", "Which colour?")
        row = self.cli(*args)
        self.assertEqual(row, self.cli(*args))
        from dark_factory import questions
        with self.assertRaises(channel.ChannelError):
            questions.ask("demo", "agent4", "palette", "Changed?")
        with self.assertRaises(channel.ChannelError):
            questions.finish("demo", row["id"], "answered", "blue", actor="agent3")
        other = questions.ask("future", "agent4", "palette", "Which colour?")
        a, b = self.fetch()[1]["questions"]
        self.assertEqual([row["id"], other["id"]], [a["id"], b["id"]])
        reply = self.cli("answer", a["id"], "Зелено")
        self.assertEqual("cli/agent4", reply["source"])
        self.assertEqual([reply], self.cli("questions", "--id", a["id"]))
        self.assertEqual(reply, self.cli(*args))
        self.assertEqual([b], self.fetch()[1]["questions"])
        self.assertEqual([], self.cli("questions"))
        self.assertEqual([], channel.recent("future"))
        notice, = channel.inbox("demo", "agent4")
        self.assertIn("Зелено", notice["text"])
        self.assertIn(a["id"], notice["text"])
        second = self.cli("ask", "--key", "later", "Again?")
        self.cli("question-withdraw", second["id"], "Obsolete.")
        self.assertEqual([b], self.fetch()[1]["questions"])
        self.assertEqual(1, len(channel.recent("demo")))

    def test_question_and_approval_actions_are_separate(self):
        self.start()
        approval = approvals.request(*self.args)
        self.cli("ask", "--key", "pick", "A or B?")
        feed = self.fetch()[1]
        q, = feed["questions"]
        reply = {"project": "demo", "id": q["id"], "status": "answered", "note": "B"}
        self.assertEqual(400, self.fetch(reply, q["token"])[0])
        self.url = self.url.replace("/approvals", "/questions")
        self.assertEqual(400, self.fetch({**reply, "status": "approved"}, q["token"])[0])
        self.assertEqual(403, self.fetch(reply, feed["requests"][0]["token"])[0])
        self.assertEqual(403, self.fetch(reply, q["token"], Origin="https://elsewhere.invalid")[0])
        for note in ("  ", "x" * 2001):
            self.assertEqual(400, self.fetch({**reply, "note": note}, q["token"])[0])
        status, receipt = self.fetch(reply, q["token"])
        self.assertEqual(200, status)
        self.assertEqual("dashboard", receipt["source"])
        self.assertEqual([receipt], self.cli("questions", "--all"))
        self.assertEqual(409, self.fetch(reply, q["token"])[0])
        self.assertEqual([approval], approvals.listing("demo"))
        self.assertEqual(1, len(channel.recent("demo")))

    def test_question_cli_race_and_failed_delivery(self):
        from dark_factory import questions
        self.start()
        self.cli("ask", "--key", "one", "Choose?")
        row, = self.fetch()[1]["questions"]
        self.url = self.url.replace("/approvals", "/questions")
        reply = {"project": "demo", "id": row["id"], "status": "answered", "note": "A"}
        with channel._connection("demo", write=True) as db:
            db.execute("""CREATE TRIGGER reject_notice BEFORE INSERT ON messages
                          BEGIN SELECT RAISE(ABORT, 'no room'); END""")
        self.assertEqual(400, self.fetch(reply, row["token"])[0])
        self.assertEqual("pending", questions.listing("demo")[0]["status"])
        with channel._connection("demo", write=True) as db:
            db.execute("DROP TRIGGER reject_notice")
        with ThreadPoolExecutor(2) as pool:
            result = pool.submit(self.fetch, reply, row["token"])
            try:
                winner = questions.finish("demo", row["id"], "answered", "B", actor="owner")
            except approvals.Conflict:
                code, winner = result.result()
                self.assertEqual(200, code)
            else:
                self.assertEqual(409, result.result()[0])
        self.assertEqual([winner], questions.listing("demo", True))
        self.assertEqual([], questions.listing("demo"))
        self.assertEqual(1, len(channel.recent("demo")))

    def test_choice_cli_recommendations_and_legacy_questions(self):
        from dark_factory import questions
        original = self.cli("ask", "--key", "free", "Old question?")
        with channel._connection("demo", write=True) as db:
            db.execute("ALTER TABLE questions DROP COLUMN choices")
        self.assertEqual([original], self.cli("questions"))
        args = ("ask", "--key", "palette", "--option", "Light", "--option", "Dark",
                "--option", "Blue", "--multiple", "--recommend", "3", "--recommend", "1", "Themes?")
        q = self.cli(*args)
        self.assertEqual(q, self.cli(*args))
        self.assertEqual(q["recommended"], [1, 3])
        self.assertEqual(q["options"], ["Light", "Dark", "Blue"])
        self.assertTrue(q["multiple"])
        self.assertEqual([original, q], self.cli("questions"))
        with self.assertRaises(channel.ChannelError):
            questions.ask("demo", "agent4", "palette", "Themes?", options=q["options"], multiple=True)
        for picks in ([0], [1, 1], [4]):
            with self.assertRaises(channel.ChannelError):
                questions.finish("demo", q["id"], "answered", "", actor="owner", picks=picks)
        receipt = self.cli("answer", q["id"], "--pick", "3", "--pick", "2")
        self.assertEqual("Dark\nBlue", receipt["note"])
        self.assertEqual([receipt], self.cli("questions", "--id", q["id"]))
        self.assertEqual("OK", self.cli("answer", original["id"], "OK")["note"])
        self.assertEqual([], self.cli("questions"))

    def test_choices_validated_for_cli_and_dashboard(self):
        from dark_factory import questions
        self.start("*")
        for options, multiple, recommended in [
                ([], True, []), (["A"], False, []), (["A", "A"], False, []),
                (["A\nB", "C"], True, []), (["A", "B"], False, [1, 2]),
                (["A", "B"], True, [1, 1]), (["A", "B"], True, [3])]:
            with self.assertRaises(channel.ChannelError):
                questions.ask("demo", "agent4", "bad", "Pick?", options=options,
                              multiple=multiple, recommended=recommended)
        self.cli("ask", "--key", "single", "--option", "A", "--option", "B", "--recommend", "2", "Pick?")
        self.cli("ask", "--key", "multi", "--option", "A", "--option", "B", "--multiple", "Pick?")
        single, multi = self.fetch()[1]["questions"]
        self.assertEqual(single["recommended"], [2])
        self.assertFalse(single["multiple"])
        self.url = self.url.replace("/approvals", "/questions")
        def submit(q, note):
            body = {"project": "demo", "id": q["id"], "status": "answered", "note": note}
            return self.fetch(body, q["token"])[0]
        for note in ("A\nB", "Z", "", "2"):
            self.assertEqual(400, submit(single, note))
        for note in ("A\nA", "A\nC"):
            self.assertEqual(400, submit(multi, note))
        self.assertEqual(200, submit(single, "A"))
        self.assertEqual(200, submit(multi, "A\nB"))
        self.assertEqual([], self.cli("questions"))
        self.assertEqual(2, len(channel.recent("demo")))
