"""Mirror only active, bound Claude questions into isolated DF channels."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import channel, claude_questions, questions


class ClaudeQuestions(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")))
        self.path = root / "session.jsonl"
        self.path.touch()
        self.prompt = dict(question="Stop on timeout?", multiSelect=False, options=[
            dict(label="Yes, stop (Recommended)", description="Keep the card."),
            dict(label="No")])

    def bind(self):
        return claude_questions.Watcher("demo", "agent2", self.path)

    def event(self, *prompts, tool="toolu_1", reply=None, error=False, **fields):
        if reply is None:
            block = dict(type="tool_use", id=tool, name="AskUserQuestion",
                         input=dict(questions=prompts or [self.prompt]))
            row = dict(type="assistant")
        else:
            block = dict(type="tool_result", tool_use_id=tool, is_error=error)
            row = dict(type="user", toolUseResult=dict(answers=reply))
        row.update(sessionId="session", isSidechain=False, message=dict(content=[block]))
        return json.dumps({**row, **fields}) + "\n"

    def append(self, text):
        with self.path.open("a") as out:
            out.write(text)

    def test_partial_lines_history_isolation_and_restart(self):
        self.append(self.event(tool="old"))
        watcher = self.bind()
        self.append(self.event(isSidechain=True) + self.event(sessionId="foreign") +
                    self.event(message=dict(content="ordinary CLI conversation")) +
                    self.event(dict(self.prompt, options=[None])) + "garbage\n" + self.event()[:-1])
        watcher.read()
        self.assertEqual([], questions.listing("demo"))
        self.append("\n")
        watcher.read()
        row, = questions.listing("demo")
        self.assertEqual(["Yes, stop", "No"], row["options"])
        self.assertEqual([1], row["recommended"])
        self.assertIn("Keep the card.", row["question"])
        self.assertEqual("agent2", row["sender"])
        self.assertEqual([], questions.listing("other"))
        self.append(self.event(tool="other", reply={}) + self.event(reply={}, isSidechain=True))
        self.bind().read()
        self.assertEqual([row], questions.listing("demo"))
        self.append(self.event(reply={"Stop on timeout?": "Yes, stop (Recommended)"}))
        self.bind().read()
        self.assertEqual([], questions.listing("demo"))
        self.bind().read()
        closed, = questions.listing("demo", True)
        self.assertEqual("answered", closed["status"])
        self.assertEqual("Yes, stop", closed["note"])

    def test_dashboard_wins_and_multiple_cli_picks(self):
        watcher = self.bind()
        self.append(self.event(self.prompt, dict(self.prompt, question="Which?", multiSelect=True)))
        watcher.read()
        single, multi = questions.listing("demo")
        self.assertTrue(multi["multiple"])
        winner = questions.finish("demo", single["id"], "answered", "No", expected=single)
        self.append(self.event(reply={"Stop on timeout?": "Yes, stop (Recommended)",
                                      "Which?": "Yes, stop (Recommended), No"}))
        watcher.read()
        first, second = questions.listing("demo", True)
        self.assertEqual(winner, first)
        self.assertEqual("Yes, stop\nNo", second["note"])
        self.assertEqual([], questions.listing("demo"))

    def test_cancel_and_unlisted_replies_clear_only_matching_prompts(self):
        watcher = self.bind()
        other = questions.ask("demo", "agent2", "manual", "Stop on timeout?")
        self.append(self.event() + self.event(tool="toolu_2"))
        watcher.read()
        self.append(self.event(reply={}, error=True) +
                    self.event(tool="toolu_2", reply={"Stop on timeout?": "private other answer"}))
        watcher.read()
        self.assertEqual([other], questions.listing("demo"))
        self.assertNotIn("private other answer", str(questions.listing("demo", True)))

    def test_replacement_does_not_import_another_session(self):
        watcher = self.bind()
        self.path.rename(self.path.with_suffix(".old"))
        self.append(self.event())
        with self.assertRaises(channel.ChannelError):
            watcher.read()
        with self.assertRaises(channel.ChannelError):
            self.bind()
        self.assertEqual([], questions.listing("demo"))

    def test_reject_invalid_bindings(self):
        for path in (Path("relative.jsonl"), self.path.parent, self.path.with_suffix(".missing")):
            with self.assertRaises(channel.ChannelError):
                claude_questions.Watcher("demo", "agent2", path)
