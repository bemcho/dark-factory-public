import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dark_factory.registry import RunCatalog, RunRegistry
from dark_factory.state import RunStore
from dark_factory.watch import attempt_health, parse_time
from dark_factory.work_queue import with_job_view


PWQ = Path(__file__).resolve().parents[1] / "integrations/roadside/pwq"


class TaskQueueTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.hooksPath", "/dev/null")
        (self.repo / "pwq.json").write_text(json.dumps({"phases": {
            "check": {"run": ['touch "$PWQ_OUT/proof"']},
            "gate": {"run": ["exit 7"]},
        }}))
        self.git("add", "pwq.json")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD")
        self.checkout = self.root / "claimed checkout"
        self.git("worktree", "add", "-qb", "candidate", str(self.checkout))
        subprocess.run(["git", "-C", self.checkout, "commit", "--allow-empty", "-qm", "Candidate"], check=True)
        self.revision = subprocess.check_output(["git", "-C", self.checkout, "rev-parse", "HEAD"], text=True).strip()

        docs = self.root / "docs"
        self.store = RunStore(docs / "2026-12-12-link-factory/run")
        self.store.append({"type": "init", "project": {
            "id": "fixture", "name": "Fixture", "outcome": "Test", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "link", "depends_on": [], "checks": ["test"],
                       "workspace": str(self.checkout), "artifacts": ["pwq.json"],
                       "delivery": {"adapter": "git", "source": str(self.checkout),
                                    "destination": str(self.repo), "branch": "candidate",
                                    "target_branch": "main", "expected_base": base}}],
        }})
        self.store.append({"type": "claim", "task_id": "link", "attempt_id": "link-attempt-1", "worker": "agent"})

        self.home = self.root / "queue"
        self.launch = self.root / "launch.json"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "PWQ_", "ROADSIDE_QUEUE_"))}
        self.env.update(PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                        ROADSIDE_QUEUE_HOME=str(self.home), ROADSIDE_QUEUE_MIN_MEM_GB="0",
                        ROADSIDE_QUEUE_MIN_DISK_GB="0", DF_DOCS=str(docs), FIXTURE_LAUNCH=str(self.launch))
        launcher = bin_dir / "systemd-run"
        launcher.write_text(
            "#!/usr/bin/python3 -B\nimport json, os, pathlib, sys\n"
            "pathlib.Path(os.environ['FIXTURE_LAUNCH']).write_text(json.dumps(sys.argv[1:]))\n"
            "sys.exit(int(os.environ.get('FIXTURE_START_CODE', '0')))\n")
        launcher.chmod(0o755)
        systemctl = bin_dir / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 1\n")
        systemctl.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], text=True).strip()

    def invoke(self, command, *, env, cwd):
        return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=20)

    def cli(self, *args, **env):
        return self.invoke([sys.executable, "-B", PWQ, *args], env=self.env | env, cwd=self.checkout)

    def submit(self, *args, **env):
        result = self.cli(*args, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def detached(self, stage, **env):
        args = json.loads(self.launch.read_text())
        if stage == "_run":
            command = args[-5:]
        else:
            property_arg = next(arg for arg in args if arg.startswith("ExecStopPostEx=:"))
            command = shlex.split(property_arg.removeprefix("ExecStopPostEx=:"))
        self.assertEqual(command[-2], stage)
        self.assertIn(f"--setenv=ROADSIDE_QUEUE_HOME={self.home}", args)
        detached_env = {key: value for key, value in self.env.items() if not key.startswith("DF_")}
        return self.invoke(command, env=detached_env | env, cwd=self.root)

    def events(self):
        events = self.store.snapshot()["events"]
        return [event for event in events if event["type"] == "queue_job"]

    def assert_lifecycle(self, data, *outcomes):
        events = self.events()
        self.assertEqual([event["outcome"] for event in events], list(outcomes))
        for event in events:
            self.assertEqual(event["task_id"], "link")
            self.assertEqual(event["attempt_id"], "link-attempt-1")
            self.assertEqual(event["job_id"], data["id"])
            self.assertEqual(event["phase"], data["kind"])
            self.assertEqual(event["revision"], self.revision)
            self.assertEqual(event["log"], data["log"])
        return events[-1]

    def test_detached_success_keeps_the_original_attempt(self):
        data = self.submit("--task", "link", "check", DF_TASK="wrong")
        self.assert_lifecycle(data, "submitted")
        proof = Path(data["job"]) / "out/proof"
        self.assertFalse(proof.exists())
        self.store.append({"type": "candidate", "task_id": "link", "attempt_id": "link-attempt-1",
                           "identity": self.revision, "evidence": []})
        delivery = self.store.snapshot()["tasks"]["link"]["spec"]["delivery"]
        self.store.append({"type": "review", "task_id": "link", "attempt_id": "link-attempt-1",
                           "identity": self.revision, "delivery": delivery, "reviewer": "reviewer",
                           "decision": "reject", "checks": {"test": "fail"}})
        self.store.append({"type": "claim", "task_id": "link", "attempt_id": "link-attempt-2", "worker": "agent"})
        self.assertEqual(self.detached("_run").returncode, 0)
        self.assertTrue(proof.is_file())
        for _ in range(2):
            self.assertEqual(self.detached("_finish", SERVICE_RESULT="success", EXIT_CODE="exited",
                                           EXIT_STATUS="0").returncode, 0)
        self.assertEqual(self.assert_lifecycle(data, "submitted", "passed")["exit_code"], 0)
        task = self.store.snapshot()["tasks"]["link"]
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["current_attempt"], "link-attempt-2")
        self.assertNotIn("queue_jobs", task["attempts"][1])

    def test_phase_failure_records_exit_code_and_does_not_refresh_worker(self):
        data = self.submit("gate", DF_TASK="link", DF_ATTEMPT="1")
        self.assert_lifecycle(data, "submitted")
        self.assertEqual(self.detached("_run").returncode, 7)
        self.assertEqual(self.detached("_finish", SERVICE_RESULT="exit-code", EXIT_CODE="exited",
                                       EXIT_STATUS="7").returncode, 0)
        self.assertEqual(self.assert_lifecycle(data, "submitted", "failed")["exit_code"], 7)
        snapshot = self.store.snapshot()
        now = parse_time(snapshot["events"][-1]["timestamp"])
        self.assertFalse((self.store.root / "heartbeats").exists())
        self.assertEqual(snapshot["tasks"]["link"]["status"], "running")
        claim_time = parse_time(snapshot["events"][1]["timestamp"])
        stalled, health = attempt_health(self.store, snapshot, now=now,
                                         stale_after=(now - claim_time).total_seconds() / 2)
        self.assertEqual([entry["kind"] for entry in stalled], ["quiet"])
        self.assertEqual(health, {"link": {"heartbeat": "unhealthy"}})

    def test_unit_stop_before_running_and_live_state(self):
        data = self.submit("--task", "link", "--attempt", "1", "check", DF_ATTEMPT="9")
        catalog = RunCatalog(RunRegistry(self.root / "registry"), self.store.root)
        record = Path(data["job"]) / "job.json"
        with patch("dark_factory.task_queue.live_units", return_value={data["unit"]}) as units:
            for state in ("queued", "running", None):
                if state == "running":
                    record.write_text(json.dumps(data | {"state": state}))
                if state is None:
                    units.return_value = {"roadside-queue-unrelated.service"}
                row = catalog.describe()["runs"][0]["tasks"][0]
                task = with_job_view(self.store, self.store.snapshot())["tasks"]["link"]
                jobs = [{"id": data["id"], "attempt_id": "link-attempt-1", "phase": "check",
                         "revision": self.revision, "state": state}] if state else None
                self.assertEqual(row.get("queue_jobs"), jobs)
                self.assertEqual(task.get("queue_jobs"), jobs)
                self.assertNotIn("heartbeat", row)
                self.assertNotIn("heartbeat", task)
        self.assertEqual(self.detached("_finish", SERVICE_RESULT="signal", EXIT_CODE="killed",
                                       EXIT_STATUS="TERM").returncode, 0)
        self.assertIn("TERM", self.assert_lifecycle(data, "submitted", "interrupted")["error"])
        self.assertEqual(json.loads(record.read_text())["state"], "interrupted")

    def test_launcher_failure_is_journaled(self):
        result = self.cli("--task", "link", "check", FIXTURE_START_CODE="4")
        self.assertNotEqual(result.returncode, 0)
        [record] = self.home.glob("*/job.json")
        data = json.loads(record.read_text())
        error = self.assert_lifecycle(data, "submitted", "failed")
        self.assertEqual(error["exit_code"], 4)
        self.assertIn("could not start", error["error"])

    def test_completion_recovery_journals_linked_result_before_callback(self):
        events = self.root / "events.jsonl"
        hook = self.root / "hook"
        hook.write_text(
            "#!/usr/bin/python3 -B\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "payload = json.load(sys.stdin)\n"
            f"journal = json.loads(Path({str(self.store.journal)!r}).read_text())\n"
            "assert any(event.get('job_id') == payload['id'] and event.get('outcome') == 'interrupted'\n"
            "           for event in journal)\n"
            f"with Path({str(events)!r}).open('a') as log:\n"
            "    print(json.dumps(payload), file=log)\n"
        )
        hook.chmod(0o700)
        env = {"PWQ_COMPLETION_HOOK": str(hook), "PWQ_COMPLETION_RETRY": "1"}
        data = self.submit("--task", "link", "check", **env)
        self.assert_lifecycle(data, "submitted")
        (self.root / "bin/systemctl").write_text("#!/bin/sh\necho not-found\n")
        for _ in range(2):
            recovered = self.cli("recover-completion", data["id"], **env)
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assert_lifecycle(data, "submitted", "interrupted")
        self.assertEqual(json.loads(events.read_text())["state"], "interrupted")

    def test_invalid_binding_and_custom_driver_never_launch(self):
        module = self.checkout / "driver.py"
        marker = self.root / "imported"
        module.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        subprocess.run(["git", "-C", self.checkout, "add", "driver.py"], check=True)
        subprocess.run(["git", "-C", self.checkout, "commit", "-qm", "Custom driver"], check=True)
        for args in (("--task", "../link"), ("--task", "missing"), ("--task", "link", "--attempt", "2"),
                     ("--task", "link", "--attempt", "0"), ("-C", str(self.repo), "--task", "link"),
                     ("--attempt", "1"), ("--task", "link", "--driver", str(module))):
            with self.subTest(args=args):
                result = self.cli(*args, "check")
                self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(marker.exists())
        self.assertFalse(self.launch.exists())
        self.assertFalse(self.home.exists())
        self.assertEqual(self.events(), [])

    def test_unlinked_job_uses_the_existing_unit_without_a_hook(self):
        data = self.submit("check")
        args = json.loads(self.launch.read_text())
        self.assertFalse(any(arg.startswith("ExecStopPost") for arg in args))
        self.assertNotIn("task_link", data)
        self.assertEqual(self.events(), [])
