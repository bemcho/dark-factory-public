"""Exercise the ordered delivery queue with real journals and Git worktrees."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class MergeQueueTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.root / "state"))
        self.destination = self.root / "integration"
        self.destination.mkdir()
        self.target_branch = "pilot-integration"
        self.git(self.destination, "init", "-b", self.target_branch)
        self.git(self.destination, "config", "user.name", "Pilot")
        self.git(self.destination, "config", "user.email", "pilot@example.invalid")
        self.git(self.destination, "commit", "--allow-empty", "-m", "Base")
        self.base = self.head()
        self.event_file = self.root / "event.json"
        self.queue_file = self.root / "queue.json"

    def git(self, path, *args):
        return subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, text=True, timeout=15,
        ).stdout.strip()

    def head(self):
        return self.git(self.destination, "rev-parse", "HEAD")

    def cli(self, *args, expected_exit=0):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "dark_factory", *args],
            env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        return json.loads(result.stdout)

    def event(self, run, command, event):
        self.event_file.write_text(json.dumps(event))
        return self.cli("--run-dir", str(run), command, str(self.event_file))

    def candidate(self, name, *, approved=True):
        base = self.head()
        source = self.root / name
        branch = f"task/{name}"
        run = self.root / f"{name}-run"
        self.git(self.destination, "worktree", "add", "-b", branch, str(source))
        (source / name).write_text(f"{name} candidate\n")
        self.git(source, "add", name)
        self.git(source, "commit", "-m", f"Add {name}")
        identity = self.git(source, "rev-parse", "HEAD")
        spec = {"adapter": "git", "source": str(source), "destination": str(self.destination),
                "expected_base": base, "branch": branch, "target_branch": self.target_branch}
        self.event(run, "init", {
            "id": name, "name": name, "revision": "1", "outcome": f"Deliver {name}",
            "scope": "local fixture", "inputs": {}, "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "change", "depends_on": [], "checks": ["artifact"],
                       "workspace": str(source), "artifacts": [name], "delivery": spec}],
        })
        context = {"task_id": "change", "attempt_id": "first"}
        events = [
            {"type": "claim", "worker": "worker"},
            {"type": "candidate", "identity": identity, "evidence": [
                {"check_id": "artifact", "candidate_identity": identity, "method": "inspection",
                 "result": "pass", "reference": name, "source": "worker",
                 "timestamp": "2026-12-05T00:00:00Z"}]},
            {"type": "review", "identity": identity, "reviewer": "reviewer",
             "decision": "accept", "checks": {"artifact": "pass"}, "delivery": spec},
        ]
        if approved:
            events.append({"type": "approve", "identity": identity, "approver": "operator", "delivery": spec})
        for event in events:
            self.event(run, "record", context | event)
        return {"run": str(run), "task": "change", "identity": identity, "expected_base": base}

    def queue(self, *entries, apply=False, expected_exit=0):
        self.queue_file.write_text(json.dumps({
            "destination": str(self.destination), "target_branch": self.target_branch, "entries": entries,
        }))
        flags = ("--apply",) if apply else ()
        return self.cli("merge-queue", str(self.queue_file), *flags, expected_exit=expected_exit)

    def test_project_supervisor_delivers_only_approved_head(self):
        first = self.candidate("first")
        self.queue(first)
        cmd = [sys.executable, "-B", "-m", "dark_factory.supervisor", "demo", "one",
               "--once", "--apply-plan", str(self.queue_file), "--merge-owner", "one"]
        def cycle():
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)["merge"]["status"]
        self.assertEqual(cycle(), "delivered")
        self.assertEqual(self.git(self.destination, "rev-parse", "HEAD^2"), first["identity"])
        self.assertEqual(cycle(), "drained")
        before = self.head()
        self.queue(self.candidate("second", approved=False), expected_exit=1)
        self.assertEqual(cycle(), "waiting")
        self.assertEqual(self.head(), before)

    def test_preview_and_apply_only_the_pending_head(self):
        first = self.candidate("first")
        second = self.candidate("second")
        events = Path(first["run"]) / "events.json"
        before = events.read_bytes()

        self.assertEqual(self.queue(first, second)["status"], "ready")
        self.assertEqual(self.head(), self.base)
        self.assertEqual(events.read_bytes(), before)
        self.assertEqual(self.queue(first, second, apply=True)["status"], "delivered")
        self.assertEqual(self.git(self.destination, "rev-parse", "HEAD^1", "HEAD^2").splitlines(),
                         [self.base, first["identity"]])
        self.assertEqual((self.destination / "first").read_text(), "first candidate\n")
        self.assertFalse((self.destination / "second").exists())
        merged = self.head()
        self.assertEqual(self.queue(first, second, apply=True, expected_exit=1)["status"], "blocked")
        self.assertEqual(self.head(), merged)

    def test_skips_verified_deliveries_and_drains_idempotently(self):
        first = self.candidate("first")
        self.cli("--run-dir", first["run"], "deliver", "change")
        second = self.candidate("second")

        self.assertEqual(self.queue(first, second)["status"], "ready")
        self.assertEqual(self.queue(first, second, apply=True)["status"], "delivered")
        merged = self.head()
        self.assertEqual(self.git(self.destination, "rev-parse", "HEAD^1", "HEAD^2").splitlines(),
                         [second["expected_base"], second["identity"]])
        self.assertEqual(self.queue(first, second, apply=True)["status"], "drained")
        self.assertEqual(self.head(), merged)

    def test_unapproved_head_blocks_a_ready_later_candidate(self):
        first = self.candidate("first", approved=False)
        second = self.candidate("second")
        self.assertEqual(self.queue(second)["status"], "ready")

        for apply in (False, True):
            with self.subTest(apply=apply):
                self.assertEqual(self.queue(first, second, apply=apply, expected_exit=1)["status"],
                                 "blocked")
                self.assertEqual(self.head(), self.base)
                self.assertFalse((self.destination / "second").exists())

    def test_refuses_entry_that_differs_from_the_approved_identity(self):
        entry = self.candidate("candidate") | {"identity": self.base}
        self.assertEqual(self.queue(entry, apply=True, expected_exit=1)["status"], "blocked")
        self.assertEqual(self.head(), self.base)

    def test_recovers_a_merge_that_preceded_its_delivery_receipt(self):
        entry = self.candidate("candidate")
        self.git(self.destination, "merge", "--no-ff", "--no-edit", entry["identity"])
        merged = self.head()
        events = Path(entry["run"]) / "events.json"
        before = events.read_bytes()

        preview = self.queue(entry)
        self.assertEqual(preview["status"], "ready")
        self.assertEqual(preview["operation"], "reconcile")
        self.assertEqual(events.read_bytes(), before)
        self.assertEqual(self.queue(entry, apply=True)["status"], "delivered")
        self.assertEqual(self.head(), merged)
        self.assertEqual(self.queue(entry)["status"], "drained")

    def test_does_not_skip_a_delivery_no_longer_in_target_history(self):
        first = self.candidate("first")
        self.cli("--run-dir", first["run"], "deliver", "change")
        self.git(self.destination, "reset", "--hard", self.base)
        second = self.candidate("second")
        self.assertEqual(self.queue(second)["status"], "ready")

        blocked = self.queue(first, second, apply=True, expected_exit=1)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(blocked["index"], 0)
        self.assertEqual(self.head(), self.base)

    def watcher(self, entry):
        import select
        self.queue(entry, expected_exit=1)
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "dark_factory", "merge-queue", str(self.queue_file),
             "--apply", "--watch", "--notify", "fixture", "lead"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(process.kill)
        self.assertTrue(select.select([process.stdout], [], [], 10)[0])
        self.assertEqual(json.loads(process.stdout.readline())["status"], "waiting")
        return process

    def test_watch_wakes_on_approval_and_drains_one_pinned_plan(self):
        from dark_factory.registry import read_run
        entry = self.candidate("first", approved=False)
        process = self.watcher(entry)
        duplicate = subprocess.run(
            [sys.executable, "-B", "-m", "dark_factory", "merge-queue", str(self.queue_file),
             "--apply", "--watch"], env=self.env, capture_output=True, text=True, timeout=5)
        self.assertIn("another merge controller", duplicate.stderr)
        self.assertEqual(self.head(), self.base)
        root = Path(entry["run"])
        spec = read_run(root)["tasks"]["change"]["spec"]["delivery"]
        self.event(root, "record", dict(type="approve", task_id="change", attempt_id="first",
                                       approver="operator", identity=entry["identity"], delivery=spec))
        output, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error)
        self.assertEqual([json.loads(line)["status"] for line in output.splitlines()], ["delivered", "drained"])
        self.assertEqual(self.git(self.destination, "rev-parse", "HEAD^2"), entry["identity"])

    def test_watch_stops_on_replaced_plan(self):
        first = self.candidate("first", approved=False)
        second = self.candidate("second")
        process = self.watcher(first)
        replacement = self.queue_file.with_suffix(".tmp")
        plan = json.loads(self.queue_file.read_text())
        replacement.write_text(json.dumps(plan | {"entries": [second]}))
        replacement.replace(self.queue_file)
        _, error = process.communicate(timeout=10)
        self.assertIn("merge plan changed", error)
        self.assertEqual(self.head(), self.base)

    def test_stale_base_escalates_once_across_controller_restarts(self):
        entry = self.candidate("first")
        self.git(self.destination, "commit", "--allow-empty", "-m", "Concurrent delivery")
        target = self.head()
        self.queue(entry, expected_exit=1)
        args = ("merge-queue", str(self.queue_file), "--apply", "--watch", "--notify", "fixture", "lead")
        blocked = self.cli(*args, expected_exit=1)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(self.cli(*args, expected_exit=1)["notice"], blocked["notice"])
        channel = Path(__file__).resolve().parents[1] / "integrations/roadside/df-channel"
        inbox = json.loads(subprocess.check_output(
            [channel, "--project", "fixture", "--lane", "lead", "inbox", "--json"], env=self.env))
        self.assertEqual([message["id"] for message in inbox], [blocked["notice"]])
        self.assertIn(entry["identity"], inbox[0]["text"])
        self.assertEqual(self.head(), target)

    def test_batch_proof_gates_new_writes_only(self):
        entry = self.candidate("batch")
        path = self.root / "state/dark-factory/flows/lane/state.json"
        path.parent.mkdir(parents=True)
        batch = {"group": "lane", "job": "item", "revision": entry["identity"]}
        entry["verified_batches"] = [batch]
        checks = []
        job = dict(phase="verified", revision=batch["revision"], integration_checks=checks)
        state = dict(group="lane", jobs={"item": job}, leases={})

        def blocked():
            path.write_text(json.dumps(state))
            self.assertEqual(self.queue(entry, apply=True, expected_exit=1)["status"], "blocked")
            self.assertEqual(self.head(), self.base)

        blocked()
        for index, phase in enumerate(("build", "test", "gate", "verify")):
            proof = dict(id=str(index) * 32, revision=batch["revision"])
            checks.append(dict(phase=phase, submission=dict(proof, state="queued"),
                               result=dict(proof, state="passed")))
        state["leases"]["item"] = {}
        blocked()
        state["leases"].clear()
        checks[-1]["result"]["id"] = "0" * 32
        blocked()
        checks[-1]["result"]["id"] = "3" * 32
        other = self.candidate("unrelated")["identity"]
        for revision in (other, entry["identity"]):
            batch["revision"] = job["revision"] = revision
            for check in checks:
                check["submission"]["revision"] = check["result"]["revision"] = revision
            if revision == other:
                blocked()
        path.write_text(json.dumps(state))
        self.assertEqual(self.queue(entry, apply=True)["status"], "delivered")
        path.unlink()
        self.assertEqual(self.queue(entry, apply=True)["status"], "drained")
