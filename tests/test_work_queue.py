"""The optional adapter uses the actual queue command/receipt contract."""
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

from dark_factory.state import RunStore


class WorkQueueTests(unittest.TestCase):
    def git(self, repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / "main"
        self.target.mkdir()
        self.git(self.target, "init", "-b", "integration")
        self.git(self.target, "config", "user.name", "Fixture")
        self.git(self.target, "config", "user.email", "fixture@example.invalid")
        (self.target / "file").write_text("Base")
        self.git(self.target, "add", "file")
        self.git(self.target, "commit", "-m", "Base")
        self.base = self.git(self.target, "rev-parse", "HEAD")
        self.worker = self.root / "worker"
        self.git(self.target, "worktree", "add", "-b", "worker", str(self.worker))
        (self.worker / "file").write_text("Candidate")
        self.git(self.worker, "commit", "-am", "Candidate")
        self.revision = self.git(self.worker, "rev-parse", "HEAD")
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.count = self.queue / "count"
        self.cli = self.root / "pwq"
        self.cli.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, subprocess, sys, time
root = pathlib.Path(os.environ["ROADSIDE_QUEUE_HOME"])
args = sys.argv[1:]
if args[0] == "status":
    print((root / args[1] / "job.json").read_text())
    sys.exit(0)
assert args[0] == "-C"
checkout, kind = args[1:3]
count = root / "count"
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
ident = f"{n:032x}"
job = root / ident
job.mkdir()
log = job / "run.log"
log.write_text("real fixture output")
revision = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True).strip()
data = dict(id=ident, revision=revision, kind=kind, checkout=checkout,
            job=str(job), log=str(log), state="queued", profile="playtest")
(job / "job.json").write_text(json.dumps(data))
time.sleep(.15)
if os.getenv("FIXTURE_DROP_RECEIPT"):
    sys.exit(7)
print(json.dumps(data))
''')
        self.cli.chmod(0o700)
        self.store = RunStore(self.root / "run")
        self.store.append({"type": "init", "project": {
            "id": "fixture", "name": "Fixture", "outcome": "Test", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "integrations": {"roadside_queue": True},
            "tasks": [{"id": "task", "depends_on": [], "checks": ["test"],
                       "workspace": str(self.worker), "artifacts": ["file"],
                       "delivery": {"adapter": "git", "source": str(self.worker),
                                    "destination": str(self.target), "branch": "worker",
                                    "target_branch": "integration", "expected_base": self.base}}],
        }})
        self.store.append({"type": "claim", "task_id": "task", "attempt_id": "attempt",
                           "worker": "agent"})

    def adapter(self):
        from dark_factory.work_queue import WorkQueue
        return WorkQueue(self.store, cli=self.cli, queue_root=self.queue)

    def test_the_new_and_the_first_manifest_key_both_opt_in(self):
        from dark_factory.work_queue import enabled
        self.assertTrue(enabled({"project": {"integrations": {"work_queue": True}}}))
        self.assertTrue(enabled({"project": {"integrations": {"roadside_queue": True}}}), "earlier runs' manifests")
        self.assertFalse(enabled({"project": {"integrations": {"work_queue": "yes"}}}))
        self.assertFalse(enabled({"project": {}}))

    def test_default_cli_is_the_queue_shipped_in_this_repository(self):
        from dark_factory.work_queue import WorkQueue
        store = self.store
        with patch.dict(os.environ, {"WORK_QUEUE_CLI": ""}):
            bundled = WorkQueue(store).cli
        self.assertEqual(bundled, Path(__file__).resolve().parents[1] / "queue/pwq")
        self.assertTrue(os.access(bundled, os.X_OK))
        with patch.dict(os.environ, {"WORK_QUEUE_CLI": str(self.cli)}):
            self.assertEqual(WorkQueue(store).cli, self.cli)

    def submit(self, request="focused", args=("test", "proof")):
        return self.adapter().submit("task", "attempt", request, list(args))

    def test_check_and_verify_are_supported_operations(self):
        for phase in ("check", "verify"):
            result = self.submit(request=phase, args=(phase,))
            self.assertEqual(result["job"]["kind"], phase)
            self.assertEqual(result["job"]["revision"], self.revision)

    def test_restart_refreshes_job_and_retains_terminal_output_without_resubmission(self):
        before = self.store.snapshot()
        result = self.submit()
        self.assertEqual(result["job"]["revision"], self.revision)
        self.assertEqual(result["job"]["state"], "queued")
        self.assertEqual(self.store.snapshot(), before)
        job = Path(result["job"]["job"])
        data = result["job"] | {"state": "passed", "exit_code": 0}
        (job / "job.json").write_text(json.dumps(data))
        self.assertEqual(self.adapter().list_jobs()[0]["job"]["state"], "passed")
        repeated = self.submit()
        self.assertEqual(repeated["job"]["id"], result["job"]["id"])
        self.assertEqual(self.count.read_text(), "1")
        status = self.adapter().status("focused")
        self.assertEqual(status["job"]["exit_code"], 0)
        self.assertEqual(Path(status["retained_log"]).read_text(), "real fixture output")
        (job / "job.json").unlink()
        retained = self.adapter().list_jobs()[0]
        self.assertEqual(retained["job"]["state"], "passed")
        self.assertFalse(retained["available"])
        self.assertEqual(self.store.snapshot(), before)

    def test_duplicate_submission_and_conflicting_request(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.submit(), range(2)))
        self.assertEqual(results[0]["job"]["id"], results[1]["job"]["id"])
        self.assertEqual(self.count.read_text(), "1")
        with self.assertRaises(ValueError):
            self.submit(args=("build",))

    def test_uncertain_external_submission_never_repeats(self):
        with patch.dict(os.environ, {"FIXTURE_DROP_RECEIPT": "1"}):
            result = self.submit()
        self.assertEqual(result["submission"], "uncertain")
        again = self.submit()
        self.assertEqual(again["submission"], "uncertain")
        self.assertEqual(self.count.read_text(), "1")

    def test_dirty_or_inactive_claim_refuses_before_queue_contact(self):
        (self.worker / "file").write_text("Uncommitted")
        with self.assertRaises(ValueError):
            self.submit()
        self.git(self.worker, "restore", "file")
        with self.assertRaises(ValueError):
            self.adapter().submit("task", "wrong-attempt", "old", ["test", "proof"])
        self.store.append({"type": "cancel", "task_id": "task",
                           "attempt_id": "attempt", "confirmed_stopped": True})
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.count.exists())

    def test_partial_live_snapshot_is_unavailable_not_terminal(self):
        result = self.submit()
        job = Path(result["job"]["job"])
        (job / "job.json").write_text("{partial")
        snapshot = self.adapter().list_jobs()[0]
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["job"]["state"], "queued")
        self.assertEqual(self.count.read_text(), "1")

    def test_claim_cannot_change_during_external_submission(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            started = pool.submit(self.submit)
            deadline = time.monotonic() + 3
            while not self.count.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(self.count.exists())
            stopped = pool.submit(self.store.append, {"type": "cancel", "task_id": "task",
                                 "attempt_id": "attempt", "confirmed_stopped": True})
            result = started.result(timeout=5)
            stopped.result(timeout=5)
        self.assertEqual(result["job"]["revision"], self.revision)
        self.assertEqual(self.store.snapshot()["tasks"]["task"]["status"], "cancelled")
        with self.assertRaises(ValueError):
            self.submit(request="new")

    def test_watch_media_only_from_known_walk_job(self):
        result = self.submit(request="watch", args=("walk", "--watch", "--video"))
        job = result["job"]
        root = Path(job["job"]) / "walk"
        root.mkdir()
        (root / "watch.jpg").write_bytes(b"\xff\xd8\xfffixture")
        (root / f"{job['id']}.mp4").write_bytes(b"\x00\x00\x00\x18ftypfixture")
        (root / f"{job['id']}-before.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        (root / "other.png").write_bytes(b"\x89PNG\r\n\x1a\nnot requested")
        live = job | {"state": "walking", "watch": True, "video": True,
                      "named_shots": ["before"], "shots": 0, "walk_output": str(root)}
        (root.parent / "job.json").write_text(json.dumps(live))
        view = self.adapter().list_jobs()[0]
        self.assertEqual(view["job"]["state"], "walking")
        self.assertIn("watch.jpg", view["media"]["latest"]["url"])
        self.assertEqual(len(view["media"]["screenshots"]), 1)
        self.assertIsNone(view["media"]["recording"])
        self.assertIsNone(self.adapter().media_file("watch", "other.png"))
        self.assertIsNone(self.adapter().media_file("watch", "../run.log"))
        self.assertIsNone(self.adapter().media_file("watch", f"{job['id']}.mp4"))
        (root.parent / "job.json").write_text(json.dumps(live | {"state": "passed", "exit_code": 0}))
        view = self.adapter().list_jobs()[0]
        self.assertTrue(view["media"]["recording"])
        self.assertEqual(self.adapter().media_file("watch", f"{job['id']}.mp4")[0],
                         root / f"{job['id']}.mp4")
        (root / "watch.jpg").unlink()
        (root / "watch.jpg").symlink_to(root.parent / "run.log")
        self.assertIsNone(self.adapter().media_file("watch", "watch.jpg"))
        (root / "watch.jpg").unlink()
        (root / "watch.jpg").write_bytes(b"\xff\xd8\xfffixture")
        self.adapter().status("watch")
        captured = self.adapter().media_file("watch", "watch.jpg")[1]["captured_at"]
        import shutil
        shutil.rmtree(root.parent)
        retained, metadata = self.adapter().media_file("watch", "watch.jpg")
        self.assertTrue(retained.is_file())
        self.assertIn("roadside-queue/watch/media", str(retained))
        self.assertEqual(metadata["captured_at"], captured)
