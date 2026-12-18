"""Mirror AskUserQuestion events from one explicitly bound Claude session."""
from itertools import permutations
import json
import os
from pathlib import Path
import sys

from . import approvals, channel, questions
from .file_events import wake_on_change


def _choices(prompt):
    options = prompt["options"]
    multiple = prompt.get("multiSelect", False)
    if type(multiple) is not bool or not isinstance(options, list) or not 2 <= len(options) <= 4:
        raise ValueError
    labels = [option["label"] for option in options]
    names = [label.removesuffix(" (Recommended)") for label in labels]
    recommended = [i for i, label in enumerate(labels, 1) if label != names[i - 1]]
    text = prompt["question"]
    approvals._literal(text, 2000)
    details = [f"{name} — {option['description']}" for name, option in zip(names, options)
               if isinstance(option.get("description"), str) and option["description"]]
    if details:
        extended = text + "\n\n" + "\n".join(details)
        try:
            approvals._literal(extended, 2000)
        except channel.ChannelError:
            pass  # Keep a valid question even when optional descriptions do not fit.
        else:
            text = extended
    return text, labels, dict(options=names, multiple=multiple, recommended=recommended)


def _picks(labels, answer, multiple):
    # Claude can join multiple selections with commas, which also occur in labels.
    if isinstance(answer, list):
        if (len(answer) > 1 and not multiple) or not all(item in labels for item in answer):
            return ()
        return tuple(labels.index(item) + 1 for item in answer) if len(set(answer)) == len(answer) else ()
    matches = [indexes for count in range(1, (len(labels) if multiple else 1) + 1)
               for indexes in permutations(range(1, len(labels) + 1), count)
               if ", ".join(labels[i - 1] for i in indexes) == answer]
    return matches[0] if len(matches) == 1 else ()


class Watcher:
    def __init__(self, project, lane, transcript):
        path = Path(transcript)
        if not path.is_absolute() or path.suffix != ".jsonl" or path.is_symlink() or not path.is_file():
            raise channel.ChannelError("expected an absolute Claude session JSONL path")
        channel.validate_lane(lane)
        self.project, self.lane, self.path = project, lane, path
        self.pending = {}
        # Remember the first binding boundary. Replaying only that suffix recovers
        # pending tool IDs after a restart without importing earlier conversations.
        stat = path.stat()
        self.file_id = (stat.st_dev, stat.st_ino)
        binding = channel._notice_id(project, lane, "claude", str(path))
        with channel._connection(project, write=True, create=True) as db:
            for statement in channel._SCHEMA:
                db.execute(statement)
            db.execute("""CREATE TABLE IF NOT EXISTS question_watches (
                       id TEXT PRIMARY KEY, device INTEGER, inode INTEGER, start INTEGER)""")
            db.execute("INSERT OR IGNORE INTO question_watches VALUES(?,?,?,?)",
                       (binding, *self.file_id, stat.st_size))
            device, inode, self.offset = db.execute(
                "SELECT device,inode,start FROM question_watches WHERE id=?", (binding,)).fetchone()
            self._check_file(stat, (device, inode))

    def _check_file(self, stat, expected):
        if (stat.st_dev, stat.st_ino) != expected or stat.st_size < self.offset:
            raise channel.ChannelError("bound Claude transcript replaced or truncated")

    def read(self):
        with self.path.open("rb") as stream:
            self._check_file(os.fstat(stream.fileno()), self.file_id)
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                if b'AskUserQuestion' not in line and not (self.pending and b'tool_result' in line):
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                self._observe(event)

    def _observe(self, event):
        if (not isinstance(event, dict) or event.get("sessionId") != self.path.stem
                or event.get("isSidechain") is not False):
            return
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if (event.get("type") == "assistant" and block.get("type") == "tool_use"
                    and block.get("name") == "AskUserQuestion"):
                self._ask(block.get("id"), block.get("input"))
            elif event.get("type") == "user" and block.get("type") == "tool_result":
                tool = block.get("tool_use_id")
                if isinstance(tool, str) and tool in self.pending:
                    result = event.get("toolUseResult")
                    answers = result.get("answers") if isinstance(result, dict) else None
                    self._close(tool, {} if block.get("is_error") or not isinstance(answers, dict) else answers)

    def _ask(self, tool, payload):
        prompts = payload.get("questions") if isinstance(payload, dict) else None
        if (not isinstance(tool, str) or not channel._NAME.fullmatch(tool) or tool in self.pending
                or not isinstance(prompts, list) or not 1 <= len(prompts) <= 4):
            return
        for index, prompt in enumerate(prompts):
            key = channel._notice_id(self.project, self.lane, self.path.stem, f"{tool}/{index}")
            try:
                text, labels, choices = _choices(prompt)
                questions._choices(**choices)
            except (KeyError, TypeError, AttributeError, ValueError):
                print("Skipping unsupported Claude question", file=sys.stderr)
                continue
            row = questions.ask(self.project, self.lane, "claude-" + key, text, **choices)
            if row["status"] == "pending":
                self.pending.setdefault(tool, []).append((row, prompt["question"], labels))

    def _close(self, tool, answers):
        for row, text, labels in self.pending.pop(tool):
            picks = _picks(labels, answers.get(text), row["multiple"])
            try:
                if picks:
                    questions.finish(self.project, row["id"], "answered", "", actor=self.lane, picks=picks)
                else:
                    reason = "Answered privately in Claude CLI" if text in answers else "Claude prompt closed"
                    questions.finish(self.project, row["id"], "withdrawn", reason, actor=self.lane)
            except approvals.Conflict:
                pass  # The dashboard or another CLI already closed it.


def watch(project, lane, transcript):
    watcher = Watcher(project, lane, transcript)
    print("Watching bound Claude session for new questions", flush=True)
    while True:
        with wake_on_change([watcher.path]) as wait:
            watcher.read()
            wait(30)
