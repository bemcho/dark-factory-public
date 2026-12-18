"""Reproduce the pre-journal handoff failure in disposable linked worktrees."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import fcntl
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))
import df_flow as flow
import df_actions as actions
from dark_factory.state import RunStore


class HandoffRecoveryTests(unittest.TestCase):
    name = "fixture-resize"
    peer = "fixture-facades"
    owner = "fixture-stage"
    group = "fixture-agent1"
    branch = "integration-agent1"
    reason = "Confirmed both detached launchers exited before creating a run"
    pid = 1234
    boot = "a" * 32
    invocation = "b" * 32

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.source = self.root / self.name
        self.peer_checkout = self.root / self.peer
        self.integration = self.root / self.branch
        self.docs = self.root / "docs"
        self.reports = self.root / "reports"
        self.docs.mkdir()
        self.reports.mkdir()
        self.registry = flow.RunRegistry(self.root / "state" / "dark-factory")
        self.state_path = self.registry.root / "flows" / self.group / "state.json"
        self.manifest_path = self.root / "flow.json"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON", "ROADSIDE_QUEUE_"))}
        self.env.update(HOME=str(self.root), PATH=os.defpath, XDG_STATE_HOME=str(self.registry.root.parent),
                        DF_DOCS=str(self.docs), DF_WT=str(self.root), DF_PYTHON=sys.executable,
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git(self.root, "init", "-b", "main", str(self.repo))
        self.git(self.repo, "config", "user.name", "Handoff fixture")
        self.git(self.repo, "config", "user.email", "handoff@example.invalid")
        self.git(self.repo, "commit", "--allow-empty", "-m", "root")
        self.git(self.repo, "worktree", "add", "-b", self.name, str(self.source))
        self.git(self.repo, "worktree", "add", "-b", self.branch, str(self.integration))
        self.left = self.commit(self.source, "source.txt")
        self.right = self.commit(self.integration, "target.txt")
        self.git(self.source, "merge", "--no-ff", "--no-edit", self.right)
        self.git(self.integration, "merge", "--no-ff", "--no-edit", self.left)
        self.git(self.repo, "worktree", "add", "-b", self.peer, str(self.peer_checkout), self.head(self.source))
        self.integration_head = self.head(self.integration)
        self.phases = ["build", "test"]
        jobs = [self.job(name) for name in (self.name, self.peer, self.owner)]
        self.write(self.manifest_path, dict(group=self.group, cap=3, lane="agent1", line_limits={"agent1": 3},
                                            integration=str(self.integration), phases=self.phases,
                                            openai_capacity_fallback=True, jobs=jobs, refill_at=None))
        self.manifest = flow.read_manifest(self.manifest_path)
        self.state = dict(
            group=self.group, integration=str(self.integration), target=self.branch,
            jobs={job["name"]: self.record(job) for job in self.manifest["jobs"][:2]},
            leases={self.name: {"line": "agent1"}, self.peer: {"line": "agent1"}},
            stage_owner=self.owner, stage_phases=self.phases,
            stage_batch=dict(members=[self.owner], base=self.right, head=self.integration_head, merged=1,
                             checks=[{"phase": "test", "result": {"state": "failed", "id": "a" * 32}}]),
            escalation={"request": {"status": "delivered", "id": "keep-this"}})
        self.state["jobs"][self.owner] = dict(
            phase="blocked", reason="fixture-stage: pwq failed: tests failed", attempt=1,
            revision=self.integration_head, updated=2, job_id="a" * 32, phase_index=1, run_name=self.owner,
            spec=flow.identity(self.manifest["jobs"][2]))
        self.save()
        self.make_sibling_evidence()
        self.namespace = runpy.run_path(str(KIT / "df-recover-handoff"))
        self.proc = self.root / "proc"
        self.controller = self.proc / str(self.pid)
        self.controller.mkdir(parents=True)
        (self.controller / "cwd").symlink_to(self.root)
        (self.controller / "stat").write_text(f"{self.pid} (df-supervise) S " + "0 " * 18 + "75\n")
        boot_path = self.proc / "sys/kernel/random/boot_id"
        boot_path.parent.mkdir(parents=True)
        boot_path.write_text(self.boot + "\n")
        self.controller_env = self.env | {"INVOCATION_ID": self.invocation, "DF_ESCALATION_HOOK": "/kit/hook"}
        self.controller_args = ["/usr/bin/python3", "/kit/df-supervise", str(self.manifest_path),
                                "--hook", "/kit/hook"]
        self.write_controller()
        self.journal = []
        self.journal_reads = 0
        self.proofs = {}
        for name in (self.name, self.peer):
            self.journal.extend((
                self.journal_event(name, "working", 500_000),
                self.journal_event(name, f"blocked ({actions.HANDOFF_TIMEOUT_REASON})", 1_100_000),
            ))
            result = self.capture(name)
            self.assertEqual(result.returncode, 0, result.stderr)
            proof_path = self.root / f"{name}-proof.json"
            proof_path.write_text(result.stdout)
            self.proofs[name] = proof_path

    def make_sibling_evidence(self):
        run = self.docs / f"2000-01-01-{self.owner}-factory" / "run"
        self.sibling_journal = run / "events.json"
        self.sibling_log = self.reports / f"launch-{self.owner}-attempt1-121001-kept" / "events.jsonl"
        self.sibling_log.parent.mkdir()
        self.sibling_log.write_text('{"type":"thread.started"}\n')
        store = RunStore(run)
        job = self.manifest["jobs"][2]
        delivery = {"adapter": "git", "source": job["cwd"], "destination": str(self.integration),
                    "branch": self.owner, "target_branch": self.branch, "expected_base": self.right}
        store.append({"type": "init", "project": {
            "id": f"{self.group}-{self.owner}", "name": self.owner, "outcome": job["outcome"], "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "project_group": {"id": self.group, "name": self.group},
            "tasks": [{"id": self.owner, "depends_on": [], "checks": ["review"],
                       "workspace": job["cwd"], "artifacts": ["."], "delivery": delivery}],
        }})
        attempt = {"task_id": self.owner, "attempt_id": f"{self.owner}-attempt-1"}
        store.append(attempt | {"type": "claim", "worker": "fixture"})
        launch = {"id": "fixture-launch", "role": "worker", "log": str(self.sibling_log)}
        store.append(attempt | {"type": "progress", "message": "started", "launch": launch | {"phase": "start"}})
        store.append(attempt | {"type": "progress", "message": "exited", "launch": launch | {
            "phase": "end", "outcome": "exited", "exit_code": 0, "seconds": 1}})
        self.registry.register(run)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              text=True, capture_output=True).stdout.strip()

    def head(self, cwd):
        return self.git(cwd, "rev-parse", "HEAD")

    def commit(self, cwd, name):
        (cwd / name).write_text(name + "\n")
        self.git(cwd, "add", name)
        self.git(cwd, "commit", "-m", name)
        return self.head(cwd)

    def job(self, name):
        brief = self.root / f"{name}.md"
        brief.write_text("Fixture brief.\n")
        return dict(name=name, cwd=str(self.root / name), destination=str(self.repo), brief=str(brief),
                    line="agent1", target=self.branch, outcome="Make the fixture change.",
                    approved=True, independent=True)

    def record(self, job):
        return dict(phase="blocked", reason=actions.HANDOFF_TIMEOUT_REASON, attempt=1, updated=1,
                    revision=self.head(job["cwd"]), run_name=job["name"], uncertain_dispatch=True,
                    spec=flow.identity(job))

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def save(self):
        self.write(self.state_path, self.state)

    def write_controller(self):
        (self.controller / "environ").write_bytes(
            b"\0".join(os.fsencode(f"{key}={value}") for key, value in self.controller_env.items()) + b"\0")
        (self.controller / "cmdline").write_bytes(b"\0".join(map(os.fsencode, self.controller_args)) + b"\0")

    def journal_event(self, name, transition, timestamp, **fields):
        return {"_PID": str(self.pid), "_BOOT_ID": self.boot, "_SYSTEMD_INVOCATION_ID": self.invocation,
                "__CURSOR": f"{name}-{timestamp}", "__REALTIME_TIMESTAMP": str(timestamp),
                "MESSAGE": f"{name} advanced to {transition}"} | fields

    def invoke(self, argv):
        run = subprocess.run

        def fake_journal(command, **kwargs):
            if command[0] != "journalctl":
                return run(command, **kwargs)
            self.assertEqual(command, ["journalctl", "--user", f"_PID={self.pid}", "-o", "json", "--no-pager"])
            self.journal_reads += 1
            return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, self.journal)), "")

        stdout, stderr = StringIO(), StringIO()
        main = self.namespace["main"]
        with (patch.dict(os.environ, self.env, clear=True), patch.object(actions, "PYTHON", sys.executable),
              patch.dict(main.__globals__, PROC=self.proc), patch.object(subprocess, "run", side_effect=fake_journal),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                status = main(argv)
            except SystemExit as error:
                status = error.code
        return subprocess.CompletedProcess(argv, status, stdout.getvalue(), stderr.getvalue())

    def capture(self, name=None):
        return self.invoke([str(self.manifest_path), "--job", name or self.name,
                            "--capture-controller-pid", str(self.pid)])

    def cli(self, name=None, *, confirm=True, reason=None, with_proof=True):
        name = name or self.name
        return self.invoke([str(self.manifest_path), "--job", name,
                            "--reason", self.reason if reason is None else reason,
                            *(["--controller-proof", str(self.proofs[name])] if with_proof else []),
                            *(["--confirm-no-launcher"] if confirm else [])])

    def rejected(self, message, **args):
        before = self.state_path.read_bytes()
        result = self.cli(**args)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)

    def delayed_legacy_fixture(self):
        record = self.state["jobs"][self.name]
        record["updated"] = 1797180292
        for name in (self.peer, self.owner):
            self.state["jobs"][name].update(phase="verified", reason="")
            self.state["jobs"][name].pop("uncertain_dispatch", None)
        self.state["leases"].pop(self.peer)
        for key in ("stage_owner", "stage_batch", "stage_phases"):
            self.state.pop(key)
        # Build the persisted fingerprint using the old controller's field order.
        fields = ["worker_launch", record["reason"], 1, record["revision"], None, None, record["run_name"], None, None]
        fingerprint = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        request = dict(id="255308b6caf1c55e4501614617243200", created=1797180293, status="delivered", count=1)
        self.state["escalation"] = {"covered": {self.name: fingerprint}, "request": request}
        self.save()
        self.journal = [self.journal_event(self.name, "working", 1797180100000000)]
        messages = (
            f"{self.group}: 2 active, 1 pending writers, cap 3",
            f"{self.name} advanced to blocked ({record['reason']})",
            "Wait b030-ping-pair (awaiting verified dependencies: b030-contact-frame)",
            f"Wait agent4-sampler-claim (awaiting verified dependencies: {self.name})",
            f"Supervisor escalation {request['id']} (delivered, 1 blockers)",
            "Next batch requested: 0 ready (threshold 1, delivered)",
        )
        self.journal.extend(self.journal_event(self.name, "", 1797180294654515 + index, MESSAGE=message,
                                               _STREAM_ID="stream")
                            for index, message in enumerate(messages))

    def admission_fixture(self, *, sync=True):
        self.registry.root.parent.chmod(0o700)
        self.registry.root.chmod(0o700)
        from dark_factory import approvals
        with patch.dict(os.environ, self.env, clear=True):
            receipt = approvals.request("fixture", "agent1", "agent1", self.name, "first",
                                        self.head(self.source), ["source.txt"], "One worker.")
            self.approval = receipt["id"]
            approvals.finish("fixture", self.approval, "approved", "", expected=receipt)
        raw = json.loads(self.manifest_path.read_text())
        raw["jobs"][0].update(paths=["source.txt"], write_scope=["source.txt"],
                              outcome=f"Make the fixture change (DF approval {self.approval[:8]})")
        self.write(self.manifest_path, raw)
        self.manifest = flow.read_manifest(self.manifest_path)
        self.state.update(docs_root=str(self.docs), worktree_root=str(self.root), leases={})
        self.state["jobs"].pop(self.peer)
        self.state["jobs"][self.name] = flow.new_job() | dict(
            phase="blocked", reason=actions.ambiguous_worker_base(self.name, self.branch),
            spec=flow.identity(self.manifest["jobs"][0]))
        self.save()
        if sync:
            self.git(self.integration, "merge", "--no-ff", "--no-edit", self.name)

    def readmit(self, project="fixture", *, apply=True):
        args = [str(self.manifest_path), "--job", self.name, "--project", project,
                "--readmit-approval", self.approval]
        if apply:
            args.extend(["--apply", "--confirm-no-launcher", "--reason", "Integration synchronized"])
        return self.invoke(args)

    def test_readmit_only_first_dispatch_and_pin_launch(self):
        self.admission_fixture()
        before = self.state_path.read_bytes()
        preview = self.readmit(apply=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(before, self.state_path.read_bytes())
        result = self.readmit()
        self.assertEqual(result.returncode, 0, result.stderr)
        after = flow.load_state(self.state_path, self.group)
        record = after["jobs"][self.name]
        self.assertEqual((record["phase"], record["attempt"], record["revision"]),
                         ("ready", 0, self.head(self.source)))
        self.assertEqual(record["admission_recovery"]["blocked_reason"], self.state["jobs"][self.name]["reason"])
        self.assertEqual(after["stage_batch"], self.state["stage_batch"])
        self.assertNotEqual(self.readmit().returncode, 0)
        job = self.manifest["jobs"][0]
        with patch.dict(os.environ, self.env, clear=True), patch.object(actions, "launch_process") as launch:
            result = actions._start_worker(self.manifest, job, record, 1)
            self.assertEqual(result["attempt"], 1)
            launch.assert_called_once()
            self.assertIn(f"--expected-head={record['revision']}", launch.call_args.args[0])
            self.assertIn(f"--expected-branch={self.name}", launch.call_args.args[0])
            self.commit(self.source, "moved")
            with self.assertRaisesRegex((ValueError, RuntimeError), "revision"):
                actions._start_worker(self.manifest, job, record, 1)
            launch.assert_called_once()

    def test_readmit_revalidates_receipt_brief_and_run_at_dispatch(self):
        from dark_factory import approvals
        self.admission_fixture()
        self.assertEqual(self.readmit().returncode, 0)
        after = flow.load_state(self.state_path, self.group)
        job = self.manifest["jobs"][0]
        changed = deepcopy(self.manifest)
        changed["jobs"][0]["outcome"] = "changed"
        with self.assertRaisesRegex(ValueError, "execution fields"):
            flow.validate_reload(changed, self.branch, after)
        with patch.dict(os.environ, self.env, clear=True), patch.object(actions, "launch_process") as launch:
            brief = Path(job["brief"])
            original = brief.read_text()
            brief.write_text("changed")
            with self.assertRaisesRegex(ValueError, "brief changed"):
                actions.advance(self.manifest, job, after)
            brief.write_text(original)
            journal = self.docs / f"2000-01-01-{self.name}-factory" / "run" / "events.json"
            self.write(journal, [])
            with self.assertRaisesRegex(RuntimeError, "run reservation"):
                actions.advance(self.manifest, job, after)
            approvals.request("fixture", "agent1", "agent1", self.name, "new",
                              self.head(self.source), ["other.txt"], "New request")
            with self.assertRaisesRegex(ValueError, "current owner approval"):
                actions.advance(self.manifest, job, after)
            launch.assert_not_called()

    def test_readmit_refuses_different_approval_with_same_files_and_pin(self):
        from dark_factory import approvals
        self.admission_fixture()
        with patch.dict(os.environ, self.env, clear=True):
            receipt = approvals.request("fixture", "agent1", "agent1", self.name, "new",
                                        self.head(self.source), ["source.txt"], "Different work.")
            self.approval = receipt["id"]
            approvals.finish("fixture", self.approval, "approved", "", expected=receipt)
        self.assertIn("exact DF approval", self.readmit().stderr)

    def test_readmit_checks_approval_scope_and_attestation(self):
        self.admission_fixture()
        args = [str(self.manifest_path), "--job", self.name, "--project", "fixture",
                "--readmit-approval", self.approval, "--apply"]
        self.assertIn("confirm-no-launcher", self.invoke(args).stderr)
        raw = json.loads(self.manifest_path.read_text())
        raw["jobs"][0].update(paths=["other.txt"], write_scope=["other.txt"])
        self.write(self.manifest_path, raw)
        self.state["jobs"][self.name]["spec"] = flow.identity(flow.read_manifest(self.manifest_path)["jobs"][0])
        self.save()
        self.assertIn("write scope", self.readmit().stderr)

    def test_readmit_rejects_ambiguous_dirty_or_unapproved_checkout(self):
        self.admission_fixture(sync=False)
        before = self.state_path.read_bytes()
        self.assertIn("merge base", self.readmit().stderr)
        self.git(self.integration, "merge", "--no-ff", "--no-edit", self.name)
        self.assertNotEqual(self.readmit("another").returncode, 0)
        with flow.controller_lock(self.registry, self.group):
            self.assertNotEqual(self.readmit().returncode, 0)
        (self.source / "dirty").touch()
        self.assertIn("not clean", self.readmit().stderr)
        self.assertEqual(before, self.state_path.read_bytes())

    def test_readmit_refuses_dispatch_evidence_lease_or_changed_job(self):
        self.admission_fixture()
        record = self.state["jobs"][self.name]
        for extra in (dict(attempt=1), dict(uncertain_dispatch=True), dict(handoff_result_id="f" * 32),
                      dict(reason="other failure"), dict(spec=record["spec"] | {"outcome": "changed"})):
            with self.subTest(extra=extra):
                self.state["jobs"][self.name] = record | extra
                self.save()
                before = self.state_path.read_bytes()
                self.assertNotEqual(self.readmit().returncode, 0)
                self.assertEqual(before, self.state_path.read_bytes())
        self.state["jobs"][self.name] = record
        self.state["leases"][self.name] = {"line": "agent1"}
        self.save()
        self.assertIn("lease", self.readmit().stderr)
        self.state["leases"].clear()
        self.save()
        (self.docs / f"2000-01-01-{self.name}-factory").mkdir()
        self.assertIn("reservation", self.readmit().stderr)

    def test_release_one_at_a_time_and_preserve_failed_stage_and_approvals(self):
        original_manifest = self.manifest_path.read_bytes()
        original_artifacts = {path: path.read_bytes()
                              for path in (self.registry.path, self.sibling_journal, self.sibling_log)}
        first = self.cli()
        self.assertEqual(first.returncode, 0, first)
        after = flow.load_state(self.state_path, self.group)
        self.assertEqual(flow.admission(self.registry, self.docs, after)[:2], (0, 1))
        recovered = deepcopy(after)
        evidence = recovered["jobs"][self.name].pop("handoff_recovery")
        expected = deepcopy(self.state)
        del expected["jobs"][self.name]["uncertain_dispatch"]
        del expected["leases"][self.name]
        self.assertEqual(recovered, expected)
        self.assertEqual(evidence["released_lease"], {"line": "agent1"})
        self.assertEqual(evidence["blocked_reason"], actions.HANDOFF_TIMEOUT_REASON)
        self.assertEqual(evidence["reason"], self.reason)
        self.assertIs(evidence["confirmed_no_launcher"], True)
        self.assertEqual(evidence["revision"], self.head(self.source))
        self.assertEqual(evidence["integration_revision"], self.integration_head)
        self.assertCountEqual(evidence["merge_bases"], [self.left, self.right])
        self.assertEqual(evidence["docs"], str(self.docs))
        self.assertEqual(evidence["reports"], str(self.reports))
        self.assertEqual(evidence["registry"], str(self.registry.path))
        self.assertEqual(evidence["controller_proof"], flow.read_json(self.proofs[self.name]))
        self.assertEqual(evidence["sibling_evidence"], [
            {"journal": str(self.sibling_journal), "worker_logs": [str(self.sibling_log)]},
        ])
        with patch.object(actions, "PYTHON", sys.executable):
            self.assertEqual(evidence["dry_run"]["argv"], [
                *actions._worker_command(self.manifest, self.manifest["jobs"][0], self.name, actions.SOL),
                "--dry-run",
            ])
        self.assertEqual(evidence["dry_run"]["exit_code"], 1)
        self.assertIn("must have one unambiguous merge base", evidence["dry_run"]["stderr"])
        self.rejected("uncertain first-attempt")
        second = self.cli(name=self.peer)
        self.assertEqual(second.returncode, 0, second)
        final = flow.load_state(self.state_path, self.group)
        self.assertEqual(final["jobs"][self.name], after["jobs"][self.name])
        self.assertEqual(final["jobs"][self.peer]["phase"], "blocked")
        self.assertEqual(final["jobs"][self.owner], self.state["jobs"][self.owner])
        self.assertEqual(final["leases"], {})
        self.assertEqual(flow.admission(self.registry, self.docs, final)[:2], (0, 0))
        self.assertEqual(self.manifest_path.read_bytes(), original_manifest)
        self.assertEqual(self.head(self.integration), self.integration_head)
        self.assertEqual(list(self.docs.iterdir()), [self.sibling_journal.parents[1]])
        self.assertEqual(list(self.reports.iterdir()), [self.sibling_log.parent])
        self.assertEqual({path: path.read_bytes() for path in original_artifacts}, original_artifacts)

    def test_requires_attestation_and_reason(self):
        self.rejected("explicitly confirm", confirm=False)
        self.rejected("reason must be nonempty", reason="  ")

    def test_requires_proof_and_rejects_missing_file(self):
        before = self.state_path.read_bytes()
        missing = self.cli(with_proof=False)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--controller-proof", missing.stderr)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.proofs[self.name].unlink()
        self.rejected("No such file")

    def test_capture_is_read_only_while_controller_lock_is_held(self):
        before = self.state_path.read_bytes()
        self.controller_args = ["python3", "/kit/df-flow", self.manifest_path.name, "--watch"]
        self.write_controller()
        with (flow.controller_lock(self.registry, self.group),
              patch.object(flow, "flow_state_lock", side_effect=AssertionError("capture must not lock state")),
              patch.object(flow, "save_state", side_effect=AssertionError("capture must not write state"))):
            captured = self.capture()
        self.assertEqual(captured.returncode, 0, captured.stderr)
        proof = json.loads(captured.stdout)
        self.assertEqual(proof, flow.read_json(self.proofs[self.name]))
        self.assertEqual(proof["binding"]["version"], 1)
        self.assertEqual(proof["binding"]["job"], self.name)
        self.assertEqual(proof["binding"]["attempt"], 1)
        self.assertEqual(proof["binding"]["docs"], str(self.docs))
        self.assertEqual([entry["cursor"] for entry in proof["journal"]],
                         [f"{self.name}-500000", f"{self.name}-1100000"])
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_capture_rejects_wrong_controller_roots_and_manifest(self):
        for key in ("DF_DOCS", "DF_WT", "XDG_STATE_HOME"):
            with self.subTest(key=key):
                original = self.controller_env[key]
                self.controller_env[key] = str(self.integration)
                self.write_controller()
                captured = self.capture()
                self.assertEqual(captured.returncode, 1, captured)
                self.assertIn("does not match", captured.stderr)
                self.controller_env[key] = original
        self.controller_args[2] += ".other"
        self.write_controller()
        self.assertIn("controller manifest does not match", self.capture().stderr)
        self.controller_args[1:3] = ["/kit/other", str(self.manifest_path)]
        self.write_controller()
        self.assertIn("PID is not running df-supervise", self.capture().stderr)

    def test_capture_rejects_relative_controller_roots(self):
        reservation = self.integration / self.docs.name / f"2020-01-01-{self.name}-factory"
        reservation.mkdir(parents=True)
        for key, relative in (("DF_DOCS", self.docs.name), ("DF_WT", ".")):
            with self.subTest(key=key), patch.dict(self.controller_env, {key: relative}):
                self.write_controller()
                captured = self.capture()
                self.assertEqual(captured.returncode, 1, captured)
                self.assertIn(f"controller {key} must be an absolute path", captured.stderr)
                self.assertEqual(captured.stdout, "")

    def test_capture_requires_same_boot_invocation_and_order(self):
        for field in ("_PID", "_BOOT_ID", "_SYSTEMD_INVOCATION_ID"):
            with self.subTest(field=field):
                blocked = self.journal[1]
                self.journal[1] = blocked | {field: "2000000"}
                captured = self.capture()
                self.assertEqual(captured.returncode, 1, captured)
                self.assertIn("working-to-timeout transition", captured.stderr)
                self.journal[1] = blocked
        self.journal.reverse()
        self.assertIn("working-to-timeout transition", self.capture().stderr)

    def test_capture_and_offline_refuse_ambiguous_or_late_journal_timeouts(self):
        working, blocked, *peer_entries = self.journal
        for entries, error in (
            ([working, blocked | {"__REALTIME_TIMESTAMP": "2000000"}], "saved handoff timestamp"),
            ([working | {"__REALTIME_TIMESTAMP": blocked["__REALTIME_TIMESTAMP"]}, blocked],
             "saved handoff timestamp"),
            ([working, blocked, blocked | {"__CURSOR": "second-timeout", "__REALTIME_TIMESTAMP": "1200000"}],
             "working-to-timeout transition"),
        ):
            with self.subTest(entries=entries):
                self.journal = entries + peer_entries
                captured = self.capture()
                self.assertEqual(captured.returncode, 1, captured)
                self.assertIn(error, captured.stderr)
                self.rejected(error)

    def test_delayed_transition_id_captures_and_recovers_without_escalation(self):
        ident = "c" * 32
        self.state["jobs"][self.name]["handoff_transition_id"] = ident
        self.save()
        self.journal[1]["MESSAGE"] += f" [handoff transition {ident}]"
        self.journal[1]["__REALTIME_TIMESTAMP"] = "3654516"
        captured = self.capture()
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.proofs[self.name].write_text(captured.stdout)
        self.assertNotIn("legacy_escalation", json.loads(captured.stdout))
        self.controller.rename(self.proc / "exited")
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.rejected("uncertain first-attempt worker handoff timeout")

    def test_transition_id_rejects_missing_mismatched_and_replayed_entries(self):
        ident = "c" * 32
        self.state["jobs"][self.name]["handoff_transition_id"] = ident
        self.save()
        working, blocked, *peer_entries = self.journal
        tagged = blocked | {"MESSAGE": blocked["MESSAGE"] + f" [handoff transition {ident}]"}
        for entries in (
            [blocked],
            [tagged | {"MESSAGE": tagged["MESSAGE"].replace(ident, "d" * 32)}],
            [tagged | {"_SYSTEMD_INVOCATION_ID": "e" * 32}],
            [tagged, blocked],
            [tagged, tagged | {"__CURSOR": "replay"}],
            [tagged, tagged | {"MESSAGE": tagged["MESSAGE"].replace(self.name, self.peer)}],
        ):
            with self.subTest(entries=entries):
                self.journal = [working, *entries, *peer_entries]
                self.assertIn("one unambiguous working-to-timeout transition", self.capture().stderr)

    def test_delayed_legacy_capture_and_recovery_bind_retained_escalation(self):
        self.delayed_legacy_fixture()
        captured = self.capture()
        self.assertEqual(captured.returncode, 0, captured.stderr)
        proof = json.loads(captured.stdout)
        escalation = self.state["escalation"]
        self.assertEqual(proof["legacy_escalation"], dict(id=escalation["request"]["id"], created=1797180293,
                                                        fingerprint=escalation["covered"][self.name]))
        self.assertEqual([entry["message"] for entry in proof["journal"]],
                         [event["MESSAGE"] for event in self.journal[:-1]])
        self.proofs[self.name].write_text(captured.stdout)
        self.controller.rename(self.proc / "exited")

        escalation["request"]["created"] += 1
        self.save()
        self.rejected("does not match the retained journal entries or saved escalation evidence")
        escalation["request"]["created"] -= 1
        self.save()
        notice = self.journal[5]
        self.journal[5] = notice | {"__CURSOR": "replaced-escalation"}
        self.rejected("does not match the retained journal entries")
        self.journal[5] = notice
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_delayed_legacy_rejects_inexact_saved_escalation(self):
        self.delayed_legacy_fixture()
        original = deepcopy(self.state)
        for section, key, value in (
            ("request", "id", "not-unique"),
            ("request", "id", "d" * 32),
            ("request", "created", 1797180292),
            ("request", "created", 1797180295),
            ("request", "status", "uncertain"),
            ("request", "count", 2),
            ("covered", self.name, "0" * 64),
            ("covered", self.peer, "0" * 64),
        ):
            with self.subTest(section=section, key=key, value=value):
                self.state = deepcopy(original)
                self.state["escalation"][section][key] = value
                self.save()
                self.assertIn("saved handoff timestamp", self.capture().stderr)
        self.state = original
        self.state["jobs"][self.peer].update(phase="blocked", reason="fixture peer blocker")
        self.save()
        self.assertIn("sole blocker", self.capture().stderr)

    def test_delayed_legacy_rejects_split_or_replayed_tick(self):
        self.delayed_legacy_fixture()
        working, summary, timeout, wait1, wait2, notice, refill = self.journal
        for tick in (
            [summary, timeout, wait1, wait2],
            [summary, timeout, wait1, wait2, summary, notice],
            [summary, notice, timeout, wait1, wait2],
            [summary, timeout, wait1, wait2, notice, refill, notice | {"__CURSOR": "replay"}],
            [summary, timeout, wait1, wait2, notice | {"MESSAGE": "Last " + notice["MESSAGE"]}],
            [summary, timeout, wait1, wait2, notice | {"MESSAGE": notice["MESSAGE"].replace("delivered", "retry")}],
            [summary, timeout, wait1, wait2, notice | {"__CURSOR": timeout["__CURSOR"]}],
            [summary, timeout, wait1, wait2, notice | {"_SYSTEMD_INVOCATION_ID": "d" * 32}],
            [summary, timeout, wait1, wait2, notice | {"_STREAM_ID": "different"}],
        ):
            with self.subTest(tick=tick):
                self.journal = [working, *tick]
                self.assertIn("same journal tick", self.capture().stderr)

    def test_offline_refuses_unversioned_controller_proof(self):
        path = self.proofs[self.name]
        proof = flow.read_json(path)
        proof["binding"].pop("version", None)
        self.write(path, proof)
        reads = self.journal_reads
        self.controller.rename(self.proc / "exited")
        self.rejected("controller proof does not match the required format")
        self.assertEqual(self.journal_reads, reads)

    def test_offline_corroborates_exact_journal_without_proc(self):
        self.controller.rename(self.proc / "exited")
        self.journal[1]["__CURSOR"] = "different-cursor"
        reads = self.journal_reads
        self.rejected("does not match the retained journal entries")
        self.assertEqual(self.journal_reads, reads + 1)
        self.journal[1]["__CURSOR"] = f"{self.name}-1100000"
        result = self.cli()
        self.assertEqual(result.returncode, 0, result)

    def test_offline_refuses_different_job_manifest_or_saved_record(self):
        proof = self.proofs[self.name]
        self.proofs[self.name] = self.proofs[self.peer]
        self.rejected("controller proof does not match")
        self.proofs[self.name] = proof
        original = self.manifest_path
        self.manifest_path = self.root / "other.json"
        self.manifest_path.write_bytes(original.read_bytes())
        self.rejected("controller proof does not match")
        self.manifest_path = original
        self.write(original, self.manifest | {"cap": 4})
        self.rejected("controller proof does not match")
        self.write(original, self.manifest)
        self.state["jobs"][self.name]["updated"] += 1
        self.save()
        self.rejected("controller proof does not match")

    def test_refuses_live_controller(self):
        with flow.controller_lock(self.registry, self.group):
            self.rejected("another controller is running")

    def test_state_update_holds_controller_and_flow_state_locks(self):
        original_save = flow.save_state

        def verify_locks(path, value):
            with self.assertRaisesRegex(ValueError, "another controller"):
                with flow.controller_lock(self.registry, self.group):
                    self.fail("controller lock was released")
            fd = os.open(path.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            original_save(path, value)

        with patch.object(flow, "save_state", verify_locks):
            result = self.cli()
        self.assertEqual(result.returncode, 0, result)

    def test_refuses_unapproved_or_edited_job(self):
        altered = deepcopy(self.manifest)
        altered["jobs"][0]["approved"] = False
        self.write(self.manifest_path, altered)
        self.rejected("requires approval")
        altered["jobs"][0].update(approved=True, outcome="Different scope")
        self.write(self.manifest_path, altered)
        self.rejected("saved execution spec")

    def test_refuses_other_attempt_reason_or_lease(self):
        for key, value, message in (
            ("attempt", 2, "uncertain first-attempt"),
            ("reason", "worker launch timed out without an end event", "uncertain first-attempt"),
            ("uncertain_dispatch", 1, "uncertain first-attempt"),
            ("job_id", "queue-evidence", "additional or missing handoff evidence"),
        ):
            with self.subTest(key=key):
                original = self.state["jobs"][self.name].copy()
                try:
                    self.state["jobs"][self.name][key] = value
                    self.save()
                    self.rejected(message)
                finally:
                    self.state["jobs"][self.name] = original
        self.state["leases"].pop(self.name)
        self.save()
        self.rejected("original resource lease")

    def test_refuses_any_in_flight_or_other_uncertain_operation(self):
        record = self.state["jobs"][self.peer]
        record.update(phase="ready", in_flight="ready", uncertain_dispatch=False)
        self.save()
        self.rejected("job in flight")
        record.pop("in_flight")
        record.update(phase="working")
        self.save()
        self.rejected("job in flight")
        record.update(phase="blocked", uncertain_dispatch=True, reason="unexplained launch")
        self.save()
        self.rejected("another uncertain operation")

    def test_refuses_dirty_or_moved_source_checkout(self):
        draft = self.source / "draft"
        draft.write_text("uncommitted")
        self.rejected("checkout is not clean")
        draft.unlink()
        self.commit(self.source, "later.txt")
        self.rejected("moved from the saved handoff HEAD")

    def test_refuses_run_reservation_or_launch_evidence(self):
        reservation = self.docs / f"2020-01-01-{self.name}-factory"
        reservation.mkdir()
        self.rejected("run reservation or journal")
        reservation.rmdir()
        reservation.symlink_to(self.root / "missing")
        self.rejected("run reservation or journal")
        reservation.unlink()
        report = self.reports / f"launch-{self.name}-attempt1-121001-unused"
        report.mkdir()
        self.rejected("launch report evidence")
        report.rmdir()
        self.write(self.registry.path, self.registry.records() + [
            dict(path=str(self.root / "elsewhere" / "run"), project_id=f"{self.group}-{self.name}"),
        ])
        self.rejected("registered run evidence")

    def test_refuses_substitute_docs_with_reservation_in_original_root(self):
        (self.docs / f"2020-01-01-{self.name}-factory").mkdir()
        other_docs = self.root / "sibling-docs"
        other_docs.mkdir()
        sibling = self.sibling_journal.parents[1]
        sibling.rename(other_docs / sibling.name)
        records = self.registry.records()
        records[0]["path"] = str(other_docs / sibling.name / "run")
        self.write(self.registry.path, records)
        self.env["DF_DOCS"] = str(other_docs)
        sibling_evidence = self.namespace["validate_run_evidence"](
            self.registry, other_docs, self.reports, self.state, self.manifest["jobs"][0], self.name)
        self.assertEqual(sibling_evidence[0]["journal"], str(other_docs / sibling.name / "run" / "events.json"))
        self.rejected("controller proof does not match")

    def test_refuses_substitute_worktree_parent_with_report_in_original_root(self):
        (self.reports / f"launch-{self.name}-attempt1-121001-kept").mkdir()
        empty_wt = self.root / "empty-worktrees"
        (empty_wt / "reports").mkdir(parents=True)
        self.env["DF_WT"] = str(empty_wt)
        self.rejected("DF_WT does not match the saved job checkout parent")

    def test_refuses_reports_redirected_away_from_journaled_log(self):
        original_reports = self.root / "original-reports"
        self.reports.rename(original_reports)
        empty_reports = self.root / "empty-reports"
        empty_reports.mkdir()
        self.reports.symlink_to(empty_reports)
        self.rejected("controller proof does not match")

    def test_refuses_missing_docs_or_reports(self):
        for root in (self.docs, self.reports):
            with self.subTest(root=root):
                renamed = root.with_suffix(".missing")
                root.rename(renamed)
                try:
                    self.rejected(f"evidence directory is unavailable: {root}")
                finally:
                    renamed.rename(root)

    def test_refuses_missing_registry_or_worker_log(self):
        registry_bytes = self.registry.path.read_bytes()
        self.registry.path.unlink()
        self.rejected("run registry is unavailable")
        self.registry.path.write_bytes(registry_bytes)
        self.sibling_log.unlink()
        self.rejected("no registered sibling journal with an existing worker log")

    def test_refuses_same_group_run_without_matching_flow_assignment(self):
        self.state["jobs"][self.owner].pop("run_name")
        self.save()
        self.rejected("no registered sibling journal")

    def test_refuses_sibling_journal_for_different_checkout(self):
        self.state["jobs"][self.owner]["spec"]["cwd"] = str(self.root / "different-sibling")
        self.save()
        self.rejected("journal does not match the saved sibling checkout and integration target")

    def test_refuses_a_different_df_task_dry_run_error(self):
        Path(self.manifest["jobs"][0]["brief"]).write_text("")
        self.rejected("dry run did not reproduce")

    def test_refuses_pending_writer_in_a_journal(self):
        store = RunStore(self.docs / "2000-01-01-other-factory" / "run")
        delivery = {"adapter": "files", "source": str(self.root / "other"),
                    "destination": str(self.root / "output"), "expected_base": None}
        store.append({"type": "init", "project": {
            "id": "other", "name": "other", "outcome": "fixture", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "project_group": {"id": self.group, "name": self.group},
            "tasks": [{"id": "other", "depends_on": [], "checks": ["test"],
                       "workspace": str(self.root / "other"), "artifacts": ["result"], "delivery": delivery}],
        }})
        store.append({"type": "claim", "task_id": "other", "attempt_id": "first", "worker": "fixture"})
        self.rejected("active launch or pending writer")

    def test_refuses_recovery_when_git_has_one_base(self):
        self.git(self.integration, "merge", "--no-ff", "--no-edit", self.head(self.source))
        self.rejected("do not have multiple merge bases")

    def test_preflight_blocks_before_dispatch_and_keeps_run_adoption(self):
        job = self.manifest["jobs"][0]
        record = flow.new_job()
        self.state["jobs"][self.name] = record | {"in_flight": "ready", "spec": flow.identity(job)}
        scheduler = flow.Flow(self.state_path, self.state, self.registry, self.docs)
        with patch.dict(os.environ, self.env, clear=True), patch.object(actions, "launch_process") as launch:
            self.assertTrue(scheduler.advance(self.manifest, job))
            blocked = flow.load_state(self.state_path, self.group)
            update = blocked["jobs"][self.name]
            self.assertEqual(update["phase"], "blocked")
            self.assertEqual(update["attempt"], 0)
            self.assertIn("must have one unambiguous merge base", update["reason"])
            self.assertNotIn("uncertain_dispatch", update)
            self.assertNotIn("in_flight", update)
            self.assertNotIn(self.name, blocked["leases"])
            launch.assert_not_called()
            journal = self.docs / f"2020-01-01-{self.name}-factory" / "run" / "events.json"
            self.write(journal, [])
            result = actions.advance(self.manifest, job, record)
            self.assertEqual(result["reason"], "adopted existing worker run")
            launch.assert_not_called()

    def test_preflight_allows_valid_linked_job(self):
        self.git(self.integration, "merge", "--no-ff", "--no-edit", self.head(self.source))
        job = self.manifest["jobs"][0]
        with patch.dict(os.environ, self.env, clear=True), patch.object(actions, "launch_process") as launch:
            result = actions.advance(self.manifest, job, flow.new_job())
            launch.assert_called_once()
            self.assertEqual(result["phase"], "working")
            self.assertEqual(result["attempt"], 1)


if __name__ == "__main__":
    unittest.main()
