"""Reconcile against a real Git landing and a retained retry journal."""
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import df_flow_reconcile as recovery


class VerifiedClose(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        repo, source = root / "repo", root / "candidate"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-C", repo, "-c", "user.name=Test",
                                            "-c", "user.email=test@example.org", *args], text=True).strip()

        git("init", "-q", "-b", "integration")
        git("commit", "-qm", "base", "--allow-empty")
        self.base = git("rev-parse", "HEAD")
        git("worktree", "add", "-q", "-b", "candidate", source)
        git("-C", source, "commit", "-qm", "reviewed", "--allow-empty")
        self.sha = git("rev-parse", "candidate")
        git("switch", "-qc", "stage")
        git("merge", "-q", "--no-ff", "candidate", "-m", "stage")
        merge = git("rev-parse", "HEAD")
        git("switch", "-q", "integration")
        git("merge", "-q", "--no-ff", "stage", "-m", "sync")
        job = dict(name="task", destination=str(repo), target="integration", checks=["review"],
                   approved=True, independent=True, cwd=str(source))
        manifest = dict(integration=str(repo), group="group", jobs=[job], phases=["build"])
        receipt = dict(id="c"*32, revision=merge, state="passed")
        self.record = dict(phase="verified", spec="spec", reviewed_revision=self.sha,
                           merge_revision=merge, revision=merge, candidate_check_id="b"*32,
                           run_name="task-retry-2", attempt=2, integration_checks=[
                               dict(phase="build", submission=receipt | dict(state="queued"), result=receipt)])
        self.state = dict(jobs={"task": self.record}, integration=str(repo), target="integration")
        delivery = dict(adapter="git", source=str(source), destination=str(repo), branch="candidate",
                        target_branch="integration", expected_base=self.base)
        self.task = dict(status="running", current_attempt="task-retry-2-attempt-1", writer_pending=True,
                         spec=dict(workspace=str(source), delivery=delivery, checks=["review"]))
        (root / "run").mkdir()
        (root / "brief").write_text(f"Review the committed worker result for task at exact revision {self.sha}.")
        (root / "report").write_text("VERDICT: PASS\n")
        self.request = dict(id="reviewer", run=str(root), options=dict(
            name="task-retry-2", role="reviewer", brief=str(root / "brief")))
        self.request_path = root / "request.json"
        self.request_path.write_text(json.dumps(self.request))
        self.events = [dict(task_id="task-retry-2", attempt_id=self.task["current_attempt"],
                            launch=dict(id=role, role=role, phase=phase, sandbox="read-only",
                                        log=str(root / "log"), report=str(root / "report"),
                                        outcome="exited", exit_code=0))
                       for role in ("worker", "reviewer") for phase in ("start", "end")]
        self.events_path = root / "run/events.json"
        self.events_path.write_text(json.dumps(self.events))

        def mock(obj, name, value):
            context = patch.object(obj, name, return_value=value)
            context.start()
            self.addCleanup(context.stop)

        mock(recovery, "RunRegistry", SimpleNamespace(root=root))
        mock(recovery.df_flow, "read_manifest", manifest)
        mock(recovery.df_flow, "load_state", self.state)
        mock(recovery.df_flow, "identity", "spec")
        mock(recovery.df_flow, "integration_branch", "integration")
        mock(recovery.df_actions, "_paths", ("task-retry-2", root))
        mock(recovery.df_stage, "canonical_pwq", "pwq")
        mock(recovery.df_stage, "candidate_check", dict(job=str(root)))
        mock(recovery.df_stage, "_queue", receipt | dict(kind="build", checkout=str(repo), exit_code=0,
                                                        job=str(root), log=str(root / "build.log")))
        mock(recovery.df, "run_folder", root)
        self.packet = SimpleNamespace()
        mock(recovery.df, "factory", self.packet)
        self.landing = runpy.run_path(str(Path(__file__).with_name("df-close")))["landing_commit"]

    def close(self, authority="standing permission"):
        self.packet.stdout = json.dumps(dict(task=self.task))
        return recovery.reconcile_spec("manifest", "task", "owner", authority, self.landing)

    def test_synchronized_retry_and_existing_approval(self):
        sha, spec, name = self.close()
        self.assertEqual((sha, spec["landing_base"], name), (self.sha, self.base, "task-retry-2"))
        self.task.update(status="accepted", attempts=[dict(approval=dict(
            identity=sha, delivery=self.task["spec"]["delivery"]))])
        self.assertIsNone(self.close()[1])
        self.task["attempts"][0]["approval"]["identity"] = self.base
        with self.assertRaisesRegex(ValueError, "matching approval"):
            self.close()

    def test_requires_authority_idle_worker_and_intact_receipts(self):
        with self.assertRaisesRegex(ValueError, "authority"):
            self.close("")
        self.state["leases"] = {"task": {}}
        with self.assertRaisesRegex(ValueError, "lease"):
            self.close()
        self.state.pop("leases")
        self.record["integration_checks"][0]["result"]["state"] = "failed"
        with self.assertRaisesRegex(ValueError, "passing receipt"):
            self.close()
        self.events_path.write_text(json.dumps(self.events[:-1]))
        with self.assertRaisesRegex(ValueError, "launch still pending"):
            self.close()

    def test_request_must_belong_to_this_run(self):
        self.request_path.write_text(json.dumps(self.request | dict(run="another")))
        with self.assertRaisesRegex(ValueError, "brief"):
            self.close()
