"""End-to-end proof of df-flow's worker, review, stage and queue lifecycle."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


from dark_factory.state import RunStore


KIT = Path(__file__).resolve().parent
REPO = KIT.parents[1]


class FlowFixture:
    """Isolated linked project, assembled helper kit and fake external CLIs."""

    def __init__(self, test):
        temp = tempfile.TemporaryDirectory()
        test.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(
            HOME=str(self.root),
            XDG_STATE_HOME=str(self.root / "state"),
            PYTHONDONTWRITEBYTECODE="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_AUTHOR_NAME="Flow fixture",
            GIT_AUTHOR_EMAIL="flow-fixture@example.invalid",
            GIT_COMMITTER_NAME="Flow fixture",
            GIT_COMMITTER_EMAIL="flow-fixture@example.invalid",
            PATH=f"{self.root / 'bin'}:{os.environ.get('PATH', '')}",
        )
        self.docs = self.root / "docs"
        self.docs.mkdir()
        self.worktrees = self.root / "worktrees"
        self.worktrees.mkdir()
        self.project = self.root / "project"
        self.integration = self.worktrees / "integration"
        self.cwd = self.worktrees / "implementation"
        self.git(self.root, "init", "-b", "main", str(self.project))
        # Staging strips GIT_* overrides. Keep the fixture identity local.
        self.git(self.project, "config", "user.name", "Flow fixture")
        self.git(self.project, "config", "user.email", "flow-fixture@example.invalid")
        self.git(self.project, "commit", "--allow-empty", "-m", "fixture base")
        self.git(self.project, "worktree", "add", "-b", "integration", str(self.integration))
        self.git(self.project, "worktree", "add", "-b", "flow/implementation", str(self.cwd))
        self.main_before = self.git(self.project, "rev-parse", "main")

        self.kit = self.root / "factory" / "integrations" / "roadside"
        self.kit.mkdir(parents=True)
        for source in (KIT / "df-flow", KIT / "df-pool", *KIT.glob("df_*.py")):
            shutil.copy2(source, self.kit / source.name)
        shutil.copytree(REPO / "dark_factory", self.root / "factory" / "dark_factory",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.calls = self.root / "boundary-calls.jsonl"
        self.env["FLOW_FIXTURE_CALLS"] = str(self.calls)
        self.write_executable(self.kit / "df-task", self.fake_task())
        self.write_executable(self.kit / "df-launch", self.fake_launch())
        self.write_executable(self.kit / "pwq", self.fake_queue())

        self.brief = self.root / "brief.md"
        self.brief.write_text("Implement the fixture result.\n")
        self.manifest = self.root / "flow.json"
        self.manifest.write_text(json.dumps({
            "group": "fixture-group",
            "cap": 1,
            "integration": str(self.integration),
            "pwq": str(self.kit / "pwq"),
            "phases": ["check", "build", "test", "gate", "verify"],
            "jobs": [{
                "name": "implementation",
                "cwd": str(self.cwd),
                "brief": str(self.brief),
                "destination": str(self.integration),
                "target": "integration",
                "outcome": "fixture result",
                "approved": True,
                "independent": True,
            }],
        }))
        self.env.update(DF_DOCS=str(self.docs), DF_WT=str(self.worktrees))
        self.state_path = (Path(self.env["XDG_STATE_HOME"]) / "dark-factory" / "flows"
                           / "fixture-group" / "state.json")

    def git(self, cwd, *args):
        result = subprocess.run(["git", "-C", str(cwd), *args], env=self.env,
                                check=True, capture_output=True, text=True)
        return result.stdout.strip()

    def commit_file(self, cwd, path, content):
        (cwd / path).write_text(content)
        self.git(cwd, "add", path)
        self.git(cwd, "commit", "-m", f"update {path}")
        return self.git(cwd, "rev-parse", "HEAD")

    @staticmethod
    def write_executable(path, source):
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(source).lstrip())
        path.chmod(0o755)

    def fake_task(self):
        return f'''
            import json, os, subprocess, sys
            from datetime import date
            from pathlib import Path
            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            from dark_factory.state import RunStore
            args = sys.argv[1:]
            def value(flag):
                for item in args:
                    if item.startswith(flag + "="): return item.split("=", 1)[1]
                return args[args.index(flag) + 1]
            name, cwd = args[0], Path(value("--cwd"))
            with Path(os.environ["FLOW_FIXTURE_CALLS"]).open("a") as calls:
                calls.write(json.dumps({{"boundary":"worker", "argv":args}}) + "\\n")
            docs = Path(os.environ["DF_DOCS"])
            run = docs / f"{{date.today().isoformat()}}-{{name}}-factory" / "run"
            run.mkdir(parents=True)
            unchanged = (os.environ.get("FLOW_FIXTURE_UNCHANGED_WORKER")
                         or os.environ.get("FLOW_FIXTURE_UNCHANGED_REPAIR") and "-retry-" in name)
            if not unchanged:
                (cwd / "fixture-result.txt").write_text("worker result\\n")
                subprocess.run(["git", "-C", str(cwd), "add", "fixture-result.txt"], check=True)
                subprocess.run(["git", "-C", str(cwd), "commit", "-m", "fixture worker result"], check=True)
            attempt = f"{{name}}-attempt-1"
            base = subprocess.check_output(["git", "-C", str(cwd), "merge-base", "HEAD", "integration"], text=True).strip()
            project = {{"id":"fixture-project", "name":"Flow fixture", "outcome":"fixture result", "revision":"1",
                "inputs":{{}}, "scope":"temporary fixture", "approval_policy":"explicit", "budget":{{}},
                "project_group":{{"id":"fixture-group", "name":"Fixture group"}}, "tasks":[{{"id":name,
                "depends_on":[], "checks":["review"], "workspace":str(cwd), "artifacts":[], "delivery":{{
                "adapter":"git", "source":str(cwd), "destination":value("--destination"), "expected_base":base,
                "branch":"flow/implementation", "target_branch":"integration"}}}}]}}
            store = RunStore(run)
            store.append({{"type":"init", "project":project}})
            store.append({{"type":"claim", "task_id":name, "attempt_id":attempt, "worker":"fixture worker", "workspace":str(cwd)}})
            report = run.parent / "worker-result.md"
            proof = run.parent / "worker-proof.txt"
            proof.write_text("worker proof\\n")
            report.write_text(f"Check pending. Proof: {{proof}}\\n")
            for phase, details in (("start", {{}}), ("end", {{"outcome":"exited", "exit_code":0, "seconds":0, "report":str(report)}})):
                store.append({{"type":"progress", "task_id":name, "attempt_id":attempt, "message":"fixture worker boundary",
                    "launch":{{"id":"worker-1", "phase":phase, "role":"worker", **details}}}})
        '''

    def fake_launch(self):
        return '''
            import json, os, sys
            from pathlib import Path
            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            from dark_factory.state import RunStore
            args = sys.argv[1:]
            def value(prefix): return next((item.split("=", 1)[1] for item in args if item.startswith(prefix)), "")
            name = args[0]
            with Path(os.environ["FLOW_FIXTURE_CALLS"]).open("a") as calls:
                calls.write(json.dumps({"boundary":"reviewer", "argv":args}) + "\\n")
            brief = Path(value("--brief="))
            run = brief.parent / "run"
            label = value("--label=")
            report = run.parent / (brief.stem + "-result.md")
            verdict = os.environ.get("FLOW_FIXTURE_REREVIEW" if label else "FLOW_FIXTURE_VERDICT", "PASS")
            line = "**VERDICT: PASS**" if verdict == "bold" else f"VERDICT: {verdict}"
            report.write_text(f"Fixture feedback for the pinned change.\\n{line}\\n")
            if label and os.environ.get("FLOW_FIXTURE_NO_FRESH_JOURNAL"):
                sys.exit(0)
            sandbox = value("--sandbox=")
            store = RunStore(run)
            for phase, details in (("start", {}), ("end", {"outcome":"exited", "exit_code":0, "seconds":0, "report":str(report)})):
                store.append({"type":"progress", "task_id":name, "attempt_id":f"{name}-attempt-1",
                    "message":"fixture reviewer boundary",
                    "launch":{"id":label or "review-1", "phase":phase, "role":"reviewer",
                              "label":label, "sandbox":sandbox, **details}})
        '''

    def fake_queue(self):
        return '''
            import json, os, subprocess, sys
            from datetime import date
            from pathlib import Path
            args = sys.argv[1:]
            cwd = Path(args[args.index("-C") + 1])
            action = args[args.index("-C") + 2]
            if "--task" in args:
                assert action == "--task"
                action = args[args.index("--task") + 2]
            if action == "check" and "--single" in args:
                sys.exit("check does not support --single")
            calls = Path(os.environ["FLOW_FIXTURE_CALLS"])
            entries = calls.read_text().splitlines() if calls.exists() else []
            requests = [json.loads(line) for line in entries if json.loads(line)["boundary"] == "queue"]
            revision = subprocess.check_output(["git", "-C", str(cwd), "rev-parse", "HEAD"], text=True).strip()
            if action == "status":
                ident = args[args.index("-C") + 3]
                submitted = next(item["response"] for item in requests if item["response"]["id"] == ident)
                response = submitted | {"state":os.environ.get("FLOW_FIXTURE_QUEUE_STATE", "passed"),
                                        "revision":os.environ.get("FLOW_FIXTURE_RESULT_REVISION", submitted["revision"]),
                                        "exit_code":0}
                if os.environ.get("FLOW_FIXTURE_MOVE_ON_STATUS"):
                    subprocess.run(["git", "-C", str(cwd), "commit", "--allow-empty", "-m", "moved head"], check=True,
                                   stdout=subprocess.DEVNULL)
            else:
                key = args[args.index("--submission-key") + 1] if "--submission-key" in args else None
                if proof_path := os.environ.get("FLOW_FIXTURE_BATCH_PROOF"):
                    state = json.loads(Path(proof_path).read_text())
                    lead = state["jobs"][state["stage_owner"]]
                    *completed, submitting = state["stage_batch"]["checks"]
                    assert lead["in_flight"] == "verify" and submitting["phase"] == action
                    assert submitting["submission_key"] == key
                    assert all(check["result"]["state"] == "passed" and
                               check["result"]["revision"] == revision for check in completed)
                ident = key or f"{len(requests) + 1:032x}"
                job = Path(os.environ["HOME"]) / "receipts" / ident
                response = {"id":ident, "state":"queued", "revision":revision, "kind":action, "checkout":str(cwd),
                            "job":str(job), "log":str(job / "run.log"),
                            "driver":"commands", "phases":{"check":{"run":["cargo fmt --all -- --check",
                                "cargo clippy --workspace --all-targets -- -D warnings"]}}}
                if key:
                    response["submission_key"] = key
                if "--task" in args:
                    task = args[args.index("--task") + 1]
                    run = Path(os.environ["DF_DOCS"]) / f"{date.today().isoformat()}-{task}-factory" / "run"
                    response["task_link"] = {"run_dir":str(run), "task_id":task, "attempt_id":f"{task}-attempt-1"}
            with calls.open("a") as stream:
                stream.write(json.dumps({"boundary":"queue", "action":action, "cwd":str(cwd), "response":response}) + "\\n")
            print(json.dumps(response))
        '''

    def tick(self, manifest=None):
        manifest = manifest or self.manifest
        factory = self.root / "factory"
        original_popen = subprocess.Popen

        def inline_popen(args, **kwargs):
            if not kwargs.pop("start_new_session", False):
                return original_popen(args, **kwargs)
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.PIPE
            process = original_popen(args, **kwargs)
            stdout, stderr = process.communicate()
            if process.returncode:
                raise RuntimeError(f"fake CLI failed: {args[0]} ({process.returncode}): "
                                   f"{stdout.decode(errors='replace')}{stderr.decode(errors='replace')}")
            return process

        modules = [path.stem for path in self.kit.glob("df_*.py")]
        saved = {key: sys.modules.pop(key) for key in modules if key in sys.modules}
        original_env = os.environ.copy()
        sys.path[:0] = [str(factory), str(self.kit)]
        os.environ.clear()
        os.environ.update(self.env)
        subprocess.Popen = inline_popen
        try:
            cli = runpy.run_path(str(self.kit / "df-flow"), run_name="flow_cli")
            if cli["main"]([str(manifest), "--once"]):
                raise AssertionError("df-flow returned a failure")
        finally:
            for key in modules:
                sys.modules.pop(key, None)
            sys.modules.update(saved)
            subprocess.Popen = original_popen
            os.environ.clear()
            os.environ.update(original_env)
            sys.path.remove(str(factory))
            sys.path.remove(str(self.kit))
        group = json.loads(manifest.read_text())["group"]
        return json.loads((self.state_path.parents[1] / group / "state.json").read_text())

    def calls_read(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def configure(self, approval=None, **changes):
        manifest = json.loads(self.manifest.read_text())
        manifest.update(changes)
        if approval is not None:
            manifest["jobs"][0]["approved"] = approval
        self.manifest.write_text(json.dumps(manifest))

    def implementation_until(self, phase):
        for _ in range(20):
            record = self.tick()["jobs"]["implementation"]
            if record["phase"] == phase:
                return record
        raise AssertionError(f"expected {phase}, got {record}")

    def reviewed_jobs(self, *paths, limit=2, phases=("build", "test", "gate", "verify")):
        manifest = json.loads(self.manifest.read_text())
        original = manifest["jobs"][0]
        jobs, records = [], {}
        for index, path in enumerate(paths):
            name = f"candidate-{index}"
            cwd = self.worktrees / name
            self.git(self.project, "worktree", "add", "-b", name, str(cwd), self.main_before)
            (cwd / path).write_text(name + "\n")
            self.git(cwd, "add", path)
            self.git(cwd, "commit", "-m", name)
            jobs.append(original | {"name": name, "cwd": str(cwd), "id": name})
            records[name] = dict(phase="stage", reason="review PASS", updated=0, attempt=index + 1,
                                 revision=self.git(cwd, "rev-parse", "HEAD"), job_id=f"check-{index}", run_name=name)
        manifest.update(jobs=jobs, integration_batch_size=limit, phases=list(phases))
        self.manifest.write_text(json.dumps(manifest))
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text(json.dumps({"group": manifest["group"], "jobs": records}))
        return records

    def integration_actions(self):
        return [call["action"] for call in self.calls_read() if call.get("cwd") == str(self.integration)]


class LocalMainSyncTests(unittest.TestCase):
    def test_supervisor_resolution_waits_for_reviewed_stage_and_reverifies(self):
        fx = FlowFixture(self)
        first, second = fx.reviewed_jobs("a.txt", "b.txt")
        lane = fx.commit_file(fx.integration, "shared.txt", "lane\n")
        main = fx.commit_file(fx.project, "shared.txt", "main\n")
        self.assertTrue(fx.tick()["main_sync"]["conflict"])
        tree = fx.git(fx.integration, "rev-parse", "HEAD^{tree}")
        resolved = fx.git(fx.integration, "commit-tree", tree, "-p", lane, "-p", main, "-m", "reviewed")
        pins = dict(head=lane, main=main, revision=resolved)
        for invalid in (dict(main=lane), dict(head=main), dict(revision=lane), dict(revision=main)):
            fx.configure(sync_resolution=pins | invalid)
            self.assertTrue(fx.tick()["main_sync"]["conflict"])
            self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), lane)
        jobs = json.loads(fx.manifest.read_text())["jobs"]
        fx.configure(sync_resolution=pins, jobs=[job | {"blocked": True} for job in jobs])
        fx.tick()
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), lane)
        fx.configure(jobs=jobs)
        state = fx.tick()
        self.assertNotIn("main_sync", state)
        self.assertEqual(state["stage_batch"]["base"], resolved)
        self.assertEqual(state["stage_batch"]["members"], [first, second])
        self.assertEqual(fx.git(fx.project, "rev-parse", "main"), main)
        for _ in range(15):
            state = fx.tick()
            if state["jobs"][first]["phase"] == "verified":
                break
        self.assertEqual(state["jobs"][second]["phase"], "verified")
        self.assertEqual([action for action in fx.integration_actions() if action != "status"],
                         ["build", "test", "gate", "verify"])

    def test_idle_default_and_numbered_lane_follow_only_local_main(self):
        for lane in (None, "agent2"):
            with self.subTest(lane=lane):
                fx = FlowFixture(self)
                fx.configure(jobs=[])
                if lane:
                    fx.integration = fx.worktrees / f"integration-{lane}"
                    fx.git(fx.project, "worktree", "add", "-b", fx.integration.name, str(fx.integration))
                    fx.configure(lane=lane, group=f"fixture-group-{lane}", integration=str(fx.integration),
                                 line_limits={lane: 1})
                head = fx.commit_file(fx.project, "local.txt", "local main\n")
                fx.git(fx.project, "update-ref", "refs/remotes/origin/main", fx.main_before)
                preview = subprocess.run([sys.executable, "-B", str(fx.kit / "df-flow"),
                                          str(fx.manifest), "--dry-run"], cwd=fx.root, env=fx.env,
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), fx.main_before)
                self.assertNotIn("main_sync", fx.tick())
                self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), head)
                self.assertEqual(fx.git(fx.project, "rev-parse", "main"), head)
                self.assertEqual(fx.git(fx.project, "rev-parse", "origin/main"), fx.main_before)
                self.assertEqual(fx.calls_read(), [])

    def test_missing_main_keeps_fixture_compatible(self):
        fx = FlowFixture(self)
        fx.configure(jobs=[])
        fx.git(fx.project, "branch", "-m", "trunk")
        self.assertNotIn("main_sync", fx.tick())
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), fx.main_before)

    def test_clean_divergence_keeps_both_parents_and_is_idempotent(self):
        fx = FlowFixture(self)
        fx.configure(jobs=[])
        lane = fx.commit_file(fx.integration, "lane.txt", "lane change\n")
        main = fx.commit_file(fx.project, "main.txt", "main change\n")
        self.assertNotIn("main_sync", fx.tick())
        merge = fx.git(fx.integration, "rev-parse", "HEAD")
        self.assertEqual(fx.git(fx.integration, "show", "-s", "--format=%P", merge), f"{lane} {main}")
        self.assertEqual((fx.integration / "lane.txt").read_text(), "lane change\n")
        self.assertEqual((fx.integration / "main.txt").read_text(), "main change\n")
        self.assertEqual(fx.git(fx.project, "rev-parse", "main"), main)
        self.assertEqual(fx.git(fx.project, "status", "--porcelain"), "")
        fx.tick()
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), merge)

    def test_conflict_leaves_checkout_and_runs_unrelated_worker(self):
        fx = FlowFixture(self)
        notices = fx.root / "escalations.jsonl"
        hook = fx.root / "notify"
        fx.write_executable(hook, f"""
            import sys
            with open({str(notices)!r}, "a") as stream:
                stream.write(sys.stdin.read() + "\\n")
        """)
        fx.env["DF_ESCALATION_HOOK"] = str(hook)
        fx.commit_file(fx.project, "shared.txt", "base\n")
        fx.configure(approval=False)
        fx.tick()
        self.assertFalse(notices.exists())
        lane = fx.commit_file(fx.integration, "shared.txt", "lane\n")
        main = fx.commit_file(fx.project, "shared.txt", "main\n")
        index = Path(fx.git(fx.integration, "rev-parse", "--absolute-git-dir")) / "index"
        original_index = index.read_bytes()
        fx.configure(approval=True)
        state = fx.tick()
        blocker = state["main_sync"]
        self.assertIn("conflicts", blocker["reason"])
        self.assertEqual((blocker["head"], blocker["main"]), (lane, main))
        self.assertEqual(state["jobs"]["implementation"]["phase"], "working")
        first, = map(json.loads, notices.read_text().splitlines())
        self.assertEqual(first["main_sync"], dict(branch="integration", head=lane, main=main))
        self.assertEqual(first["blockers"], [])
        self.assertEqual(fx.tick()["main_sync"], blocker)
        self.assertEqual(notices.read_text().count("\n"), 1)
        self.assertEqual(index.read_bytes(), original_index)
        self.assertEqual(fx.git(fx.integration, "status", "--porcelain"), "")
        self.assertFalse((index.parent / "MERGE_HEAD").exists())
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), lane)
        new_main = fx.commit_file(fx.project, "other.txt", "still conflicts\n")
        fx.tick()
        _, second = map(json.loads, notices.read_text().splitlines())
        self.assertEqual(second["main_sync"], first["main_sync"] | {"main": new_main})
        self.assertNotEqual(second["id"], first["id"])
        fx.commit_file(fx.project, "shared.txt", "lane\n")
        self.assertNotIn("main_sync", fx.tick())
        self.assertEqual(notices.read_text().count("\n"), 2)

    def test_dirty_and_wrong_branch_block_until_checkout_is_safe(self):
        fx = FlowFixture(self)
        fx.configure(jobs=[])
        main = fx.commit_file(fx.project, "new.txt", "main\n")
        draft = fx.integration / "new.txt"
        draft.write_text("draft\n")
        self.assertIn("clean the integration checkout", fx.tick()["main_sync"]["reason"])
        fx.git(fx.integration, "add", "new.txt")
        self.assertIn("clean the integration checkout", fx.tick()["main_sync"]["reason"])
        self.assertEqual(draft.read_text(), "draft\n")
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), fx.main_before)
        fx.git(fx.integration, "restore", "--staged", "new.txt")
        draft.unlink()
        fx.git(fx.integration, "switch", "-c", "wrong")
        self.assertIn("switch the integration checkout back to integration", fx.tick()["main_sync"]["reason"])
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), fx.main_before)
        fx.git(fx.integration, "switch", "integration")
        self.assertNotIn("main_sync", fx.tick())
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), main)

    def test_single_stage_pins_failed_receipt_through_recovery_and_resync(self):
        fx = FlowFixture(self)
        fx.configure(phases=["test"])
        pinned = fx.implementation_until("verifying")
        revision = pinned["revision"]
        main = fx.commit_file(fx.project, "later.txt", "later main\n")
        fx.env["FLOW_FIXTURE_QUEUE_STATE"] = "failed"
        blocked = fx.tick()
        self.assertEqual(blocked["jobs"]["implementation"]["phase"], "blocked")
        self.assertEqual(blocked["stage_owner"], "implementation")
        self.assertEqual(fx.tick(), blocked)
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), revision)

        # Seed the durable result of an authorized retry in this fixture.
        failed = fx.calls_read()[-1]["response"]
        history = [{"receipt": failed, "reason": "fixture retry", "phase_index": 0}]
        blocked["jobs"]["implementation"].update(phase="verify", job_id="", reason="", verify_retries=history)
        fx.state_path.write_text(json.dumps(blocked))
        del fx.env["FLOW_FIXTURE_QUEUE_STATE"]
        retry = fx.tick()
        self.assertEqual(retry["jobs"]["implementation"]["revision"], revision)
        self.assertNotEqual(retry["jobs"]["implementation"]["job_id"], pinned["job_id"])
        self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), revision)
        verified = fx.tick()
        self.assertNotIn("stage_owner", verified)
        self.assertEqual(verified["jobs"]["implementation"]["phase"], "verified")
        self.assertEqual(verified["jobs"]["implementation"]["revision"], revision)
        self.assertEqual(verified["jobs"]["implementation"]["verify_retries"], history)
        self.assertEqual(fx.git(fx.integration, "show", "-s", "--format=%P", "HEAD"), f"{revision} {main}")
        self.assertEqual({call["response"]["revision"] for call in fx.calls_read()
                          if call.get("cwd") == str(fx.integration)}, {revision})

    def test_new_staging_starts_at_synced_tip_without_consuming_review_early(self):
        fx = FlowFixture(self)
        name, = fx.reviewed_jobs("candidate.txt", limit=1, phases=("test",))
        original = json.loads(fx.state_path.read_text())["jobs"][name]
        main = fx.commit_file(fx.project, "new.txt", "main\n")
        draft = fx.integration / "draft"
        draft.touch()
        waiting = fx.tick()
        self.assertNotIn("stage_owner", waiting)
        self.assertEqual(waiting["jobs"][name], original)
        draft.unlink()
        staged = fx.tick()["jobs"][name]
        self.assertEqual(staged["phase"], "verify")
        self.assertEqual(staged["candidate_check_id"], original["job_id"])
        self.assertEqual(fx.git(fx.integration, "show", "-s", "--format=%P", staged["revision"]),
                         f"{main} {original['revision']}")


class FlowLifecycleTests(unittest.TestCase):
    def test_retire_live_lane(self):
        fx = FlowFixture(self)
        fx.configure(jobs=[])
        command = [str(fx.kit / "df-flow"), str(fx.manifest)]
        folder = fx.state_path.parent
        controller = subprocess.Popen([*command, "--watch"], env=fx.env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, text=True)
        self.addCleanup(controller.stderr.close)
        self.addCleanup(controller.wait, timeout=5)
        self.addCleanup(controller.terminate)
        deadline = time.monotonic() + 10
        while not (fx.state_path.exists() and (folder / "heartbeat.json").exists()):
            if controller.poll() is not None:
                self.fail(controller.stderr.read())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

        def cli(*args, ok=True):
            result = subprocess.run([*command, *args], env=fx.env, capture_output=True, text=True, timeout=25)
            self.assertEqual(result.returncode == 0, ok, result.stderr)
            return json.loads(result.stdout) if ok else result.stderr

        source = fx.manifest.read_bytes()
        self.assertEqual(cli("--retire-lane")["status"], "ready")
        self.assertFalse((folder / "retire-request.json").exists())
        self.assertIsNone(controller.poll())
        self.assertEqual(cli("--retire-lane", "--apply")["status"], "retired")
        self.assertEqual(controller.wait(timeout=5), 0)
        beat = json.loads((folder / "heartbeat.json").read_text())
        marker = json.loads((folder / "retired.json").read_text())
        self.assertEqual(marker, dict(group="fixture-group", last_heartbeat=beat["timestamp"]))
        self.assertEqual(cli("--retire-lane", "--apply")["status"], "retired")
        restarted = subprocess.run([*command, "--once"], env=fx.env, capture_output=True, text=True, timeout=5)
        self.assertIn("retired", restarted.stdout)
        self.assertEqual(fx.manifest.read_bytes(), source)
        self.assertFalse(fx.calls.exists())

    def test_watching_controller_consumes_only_the_authorized_attempt(self):
        fx = FlowFixture(self)
        fx.env["FLOW_FIXTURE_UNCHANGED_WORKER"] = "1"
        fx.implementation_until("blocked")
        beat = fx.state_path.with_name("heartbeat.json")
        beat.unlink(missing_ok=True)
        controller = subprocess.Popen([str(fx.kit / "df-flow"), str(fx.manifest), "--watch"],
                                      env=fx.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(controller.stderr.close)
        self.addCleanup(controller.wait, timeout=20)
        self.addCleanup(fx.manifest.touch)
        self.addCleanup(controller.terminate)

        def until(condition):
            deadline = time.monotonic() + 25
            while not condition():
                if controller.poll() is not None:
                    self.fail(controller.stderr.read())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

        until(beat.exists)
        self.assertEqual(len(fx.calls_read()), 1)
        manifest = json.loads(fx.manifest.read_text())
        manifest["retry_workers"] = {"implementation": 1}
        new = fx.manifest.with_suffix(".new")
        new.write_text(json.dumps(manifest))
        new.replace(fx.manifest)

        def stopped_again():
            job = json.loads(fx.state_path.read_text())["jobs"]["implementation"]
            return job["attempt"] == 2 and job["phase"] == "blocked"

        until(stopped_again)
        stamp = beat.stat().st_mtime_ns
        until(lambda: beat.stat().st_mtime_ns > stamp)
        self.assertEqual([call["argv"][0] for call in fx.calls_read()],
                         ["implementation", "implementation-retry-2"])

    def test_exact_worker_retry_reuses_checkout_and_honors_corrected_scope(self):
        fx = FlowFixture(self)
        fx.env["FLOW_FIXTURE_UNCHANGED_WORKER"] = "1"
        original = fx.implementation_until("blocked")
        self.assertEqual(original["reason"], "worker exited without a new commit")
        self.assertEqual(original["attempt"], 1)

        jobs = json.loads(fx.manifest.read_text())["jobs"]
        corrected = fx.root / "corrected-brief.md"
        corrected.write_text("Corrected brief for the fixture.\n")
        jobs[0].update(brief=str(corrected), paths=["fixture-result.txt"])
        for attempt in (None, 2):
            fx.configure(jobs=jobs, retry_workers={"implementation": attempt} if attempt else {})
            self.assertEqual(fx.tick()["jobs"]["implementation"]["attempt"], 1)

        fx.configure(approval=False, retry_workers={"implementation": 1})
        self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "blocked")
        fx.configure(approval=True)
        fx.configure(jobs=[jobs[0] | {"outcome": "different assignment"}])
        self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "blocked")
        fx.configure(jobs=jobs)

        fx.git(fx.cwd, "commit", "--allow-empty", "-m", "unapproved revision")
        self.assertEqual(fx.tick()["jobs"]["implementation"]["attempt"], 1)
        fx.git(fx.cwd, "reset", "--hard", original["revision"])
        dirty = fx.cwd / "untracked"
        dirty.write_text("unfinished work")
        self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "blocked")
        dirty.unlink()
        fx.git(fx.cwd, "switch", "-c", "different-assignment")
        self.assertEqual(fx.tick()["jobs"]["implementation"]["attempt"], 1)
        fx.git(fx.cwd, "switch", "flow/implementation")

        source_journal, = fx.docs.glob("*-implementation-factory/run")
        source_project = RunStore(source_journal).snapshot()["project"]
        task = source_project["tasks"][0] | {"id": "other-active-worker"}
        overlap = fx.docs / "2000-01-01-other-active-worker-factory"
        store = RunStore(overlap / "run")
        store.append({"type": "init", "project": source_project | {
            "id": "other-project", "project_group": {"id": "other-group", "name": "Other group"}, "tasks": [task]}})
        store.append({"type": "claim", "task_id": task["id"],
                      "attempt_id": "other-active-worker-attempt-1", "worker": "fixture worker"})
        waiting = fx.tick()
        self.assertEqual(waiting["jobs"]["implementation"]["attempt"], 1)
        reason = waiting["scheduler"]["waiting_jobs"]["implementation"]["reason"]
        self.assertIn("worker retry checkout held by run other-active-worker", reason)
        self.assertEqual(len(fx.calls_read()), 1)
        overlap.rename(fx.root / "stopped-fixture-run")

        self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "working")
        retried = fx.implementation_until("blocked")
        self.assertEqual(retried["attempt"], 2)
        self.assertEqual(retried["revision"], original["revision"])
        self.assertEqual(retried["spec"]["paths"], ["fixture-result.txt"])
        self.assertEqual(retried["run_name"], "implementation-retry-2")
        fx.tick()
        first, retry = [call["argv"] for call in fx.calls_read()]
        self.assertEqual(first[0], "implementation")
        self.assertEqual(retry[0], "implementation-retry-2")
        self.assertIn(f"--cwd={fx.cwd}", retry)
        self.assertIn(f"--brief={corrected}", retry)
        self.assertIn(f"--expected-head={original['revision']}", retry)
        self.assertIn("--expected-branch=flow/implementation", retry)
        self.assertEqual(fx.git(fx.cwd, "branch", "--show-current"), "flow/implementation")

    def test_worker_retry_uses_its_own_run_with_a_manifest_alias(self):
        fx = FlowFixture(self)
        fx.env["FLOW_FIXTURE_UNCHANGED_WORKER"] = "1"
        manifest = json.loads(fx.manifest.read_text())
        manifest["jobs"][0]["run_name"] = "named-first-run"
        fx.configure(jobs=manifest["jobs"])

        original = fx.implementation_until("blocked")
        self.assertEqual(original["run_name"], "named-first-run")
        journal, = fx.docs.glob("*-named-first-run-factory/run/events.json")
        original_events = journal.read_bytes()
        for attempt in (1, 2):
            fx.configure(retry_workers={"implementation": attempt})
            self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "working")
            result = fx.implementation_until("blocked")
            self.assertEqual(result["attempt"], attempt + 1)
            self.assertEqual(result["run_name"], f"implementation-retry-{attempt + 1}")

        self.assertEqual(journal.read_bytes(), original_events)
        self.assertEqual([call["argv"][0] for call in fx.calls_read()],
                         ["named-first-run", "implementation-retry-2", "implementation-retry-3"])

    def test_plan_alternative_gets_its_own_check_review_and_verification(self):
        import hashlib
        fx = FlowFixture(self)
        fx.git(fx.cwd, "branch", "-m", "task/implementation")
        worker = fx.kit / "df-task"
        worker.write_text(worker.read_text().replace("flow/implementation", "task/implementation")
                          .replace('"worker result', 'name + " worker result'))
        job, = json.loads(fx.manifest.read_text())["jobs"]
        job.update(write_scope=["fixture-result.txt"],
                   plan_recovery=dict(plan="Test fixture", strategy="Reuse existing helper",
                                      brief_sha256=hashlib.sha256(fx.brief.read_bytes()).hexdigest()))
        fx.configure(jobs=[job], max_attempts=1)
        fx.env["FLOW_FIXTURE_VERDICT"] = "REPAIR"
        fx.implementation_until("reviewing")
        fx.env["FLOW_FIXTURE_VERDICT"] = "PASS"
        final = fx.implementation_until("verified")
        self.assertEqual(final["attempt"], 2)
        self.assertEqual(final["plan_repair"]["run"], "implementation")
        self.assertEqual(final["plan_repair"]["cause"], "review")
        self.assertEqual(final["run_name"], "implementation-retry-2")
        calls = fx.calls_read()
        self.assertEqual(sum(call["boundary"] == "reviewer" for call in calls), 2)
        self.assertEqual(sum(call.get("action") == "check" for call in calls), 3)
        self.assertEqual(fx.git(fx.project, "rev-parse", "main"), fx.main_before)

    def test_worker_review_merge_and_all_queue_phases_reach_verified(self):
        fx = FlowFixture(self)

        state = None
        for _ in range(20):
            state = fx.tick()
            if state["jobs"]["implementation"]["phase"] == "verified":
                break
            time.sleep(0.01)

        self.assertEqual(state["jobs"]["implementation"]["phase"], "verified",
                         fx.calls_read())
        self.assertEqual(state["jobs"]["implementation"]["attempt"], 1)
        self.assertTrue((fx.integration / "fixture-result.txt").is_file())
        merge = fx.git(fx.integration, "rev-parse", "HEAD")
        parents = fx.git(fx.integration, "rev-list", "--parents", "-n", "1", merge).split()
        self.assertEqual(len(parents), 3)
        self.assertEqual(parents[1], fx.main_before)
        self.assertEqual(fx.git(fx.project, "rev-parse", "main"), fx.main_before)
        self.assertEqual(fx.git(fx.project, "status", "--porcelain"), "")

        boundaries = fx.calls_read()
        self.assertEqual([item["boundary"] for item in boundaries],
                         ["worker", "queue", "queue", "queue", "reviewer"] + ["queue"] * 11)
        queue = [item for item in boundaries if item["boundary"] == "queue"]
        self.assertEqual([item["action"] for item in queue],
                         ["check", "status", "status", "status", "check", "status", "build", "status", "test", "status",
                          "gate", "status", "verify", "status"])
        self.assertTrue(all(item["cwd"] == str(fx.integration) for item in queue[4:]))
        self.assertEqual(queue[0]["response"]["revision"], fx.git(fx.cwd, "rev-parse", "HEAD"))
        self.assertEqual(queue[4]["response"]["revision"], merge)
        self.assertEqual(state["jobs"]["implementation"]["candidate_check_id"], queue[0]["response"]["id"])

    def test_claude_roles_reach_both_launchers_without_openai_fallback(self):
        fx = FlowFixture(self)
        jobs = json.loads(fx.manifest.read_text())["jobs"]
        jobs[0]["reviewer_runtime"] = "claude"
        fx.configure(jobs=jobs, worker_runtime="claude", openai_capacity_fallback=True)
        fx.implementation_until("verify")
        calls = {item["boundary"]: item["argv"] for item in fx.calls_read() if item["boundary"] != "queue"}
        for role in ("worker", "reviewer"):
            self.assertIn("--runtime=claude", calls[role])
            self.assertIn("--model=sonnet", calls[role])
            self.assertIn("--effort=high", calls[role])
            self.assertNotIn("--openai-capacity-fallback", calls[role])
        self.assertIn("--reply-only", calls["reviewer"])
        self.assertIn("--sandbox=read-only", calls["reviewer"])

    def test_opus_high_reaches_both_claude_launchers(self):
        fx = FlowFixture(self)
        jobs = json.loads(fx.manifest.read_text())["jobs"]
        jobs[0].update(reviewer_runtime="claude", reviewer_model="opus", reviewer_effort="high")
        fx.configure(jobs=jobs, worker_runtime="claude", worker_model="opus", openai_capacity_fallback=True)
        fx.implementation_until("verify")
        calls = {item["boundary"]: item["argv"] for item in fx.calls_read() if item["boundary"] != "queue"}
        for role in ("worker", "reviewer"):
            self.assertIn("--runtime=claude", calls[role])
            self.assertIn("--model=opus", calls[role])
            self.assertIn("--effort=high", calls[role])
            self.assertNotIn("--openai-capacity-fallback", calls[role])
        self.assertIn("--reply-only", calls["reviewer"])
        self.assertIn("--sandbox=read-only", calls["reviewer"])

    def test_mixed_roles_apply_capacity_fallback_only_to_codex(self):
        fx = FlowFixture(self)
        jobs = json.loads(fx.manifest.read_text())["jobs"]
        jobs[0]["worker_runtime"] = "codex"
        fx.configure(jobs=jobs, worker_runtime="claude", reviewer_runtime="claude", openai_capacity_fallback=True)
        fx.implementation_until("verify")
        calls = {item["boundary"]: item["argv"] for item in fx.calls_read() if item["boundary"] != "queue"}
        self.assertIn("--runtime=codex", calls["worker"])
        self.assertIn("--openai-capacity-fallback", calls["worker"])
        self.assertIn("--runtime=claude", calls["reviewer"])
        self.assertNotIn("--openai-capacity-fallback", calls["reviewer"])

    def test_codex_model_and_effort_reach_both_roles(self):
        for model, effort in (("gpt-6.2-sol", "max"), ("gpt-6.3-astra", "medium")):
            with self.subTest(model=model, effort=effort):
                fx = FlowFixture(self)
                jobs = json.loads(fx.manifest.read_text())["jobs"]
                jobs[0].update(worker_model=model, worker_effort=effort,
                               reviewer_model=model, reviewer_effort=effort)
                fx.configure(jobs=jobs)
                fx.implementation_until("verify")
                calls = {item["boundary"]: item["argv"] for item in fx.calls_read() if item["boundary"] != "queue"}
                for role in ("worker", "reviewer"):
                    self.assertIn(f"--model={model}", calls[role])
                    self.assertIn(f"--effort={effort}", calls[role])
                self.assertIn("--sandbox=read-only", calls["reviewer"])

    def test_role_settings_reach_the_worker_and_read_only_reviewer(self):
        fx = FlowFixture(self)
        jobs = json.loads(fx.manifest.read_text())["jobs"]
        jobs[0].update(worker_model="gpt-6-luna", reviewer_model="gpt-6.2-sol", reviewer_effort="xhigh")
        fx.configure(jobs=jobs)
        fx.implementation_until("verify")
        calls = {item["boundary"]: item["argv"] for item in fx.calls_read() if item["boundary"] != "queue"}
        self.assertIn("--model=gpt-6-luna", calls["worker"])
        self.assertIn("--effort=high", calls["worker"])
        self.assertIn("--model=gpt-6.2-sol", calls["reviewer"])
        self.assertIn("--effort=xhigh", calls["reviewer"])
        self.assertIn("--sandbox=read-only", calls["reviewer"])

    def test_bold_pass_requires_one_authorized_fresh_review(self):
        fx = FlowFixture(self)
        fx.env["FLOW_FIXTURE_VERDICT"] = "bold"
        blocked = fx.implementation_until("blocked")
        self.assertIn("without a structured PASS", blocked["reason"])
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        fx.configure(rereview_candidates={"implementation": 1})
        prior = Path(blocked["reason"].split(" verdict in ")[1]) / "flow-review-result.md"
        original = prior.read_text()
        prior.write_text("VERDICT: REPAIR\n" + original)
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        prior.write_text(original)
        staged = fx.implementation_until("verify")
        self.assertEqual(fx.git(fx.integration, "rev-parse", staged["revision"] + "^2"), blocked["revision"])
        reviewers = [call["argv"] for call in fx.calls_read() if call["boundary"] == "reviewer"]
        self.assertEqual(len(reviewers), 2)
        self.assertIn("--label=flow-evidence-review-1", reviewers[1])

    def test_evidence_rereview_at_repair_limit_requires_approval_and_new_read_only_pass(self):
        fx = FlowFixture(self)
        fx.configure(max_attempts=1)
        fx.env["FLOW_FIXTURE_VERDICT"] = "REPAIR"
        blocked = fx.implementation_until("blocked")
        self.assertEqual(blocked["reason"], "review requested repair; retry limit reached")
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        no_launches = len(fx.calls_read())
        fx.configure(approval=False, rereview_candidates={"implementation": 1})
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        self.assertEqual(len(fx.calls_read()), no_launches)

        fx.configure(approval=True)
        dispatched = fx.implementation_until("reviewing")
        self.assertEqual(dispatched["rereviewed_attempt"], 1)
        self.assertEqual(fx.integration_actions(), [])
        reviewers = [call["argv"] for call in fx.calls_read() if call["boundary"] == "reviewer"]
        self.assertEqual(len(reviewers), 2)
        self.assertIn("--label=flow-evidence-review-1", reviewers[1])
        self.assertIn("--sandbox=read-only", reviewers[1])
        brief = next(Path(arg.split("=", 1)[1]) for arg in reviewers[1] if arg.startswith("--brief="))
        for item in (blocked["feedback"], blocked["job_id"], blocked["revision"], "worker-result.md",
                     "cargo clippy --workspace --all-targets -- -D warnings"):
            self.assertIn(item, brief.read_text())
        self.assertTrue(Path(blocked["feedback"]).is_file())
        fx.configure(approval=False)
        self.assertEqual(fx.implementation_until("stage")["attempt"], 1)
        self.assertEqual(fx.tick()["jobs"]["implementation"]["phase"], "stage")
        self.assertEqual(fx.integration_actions(), [])
        fx.configure(approval=True)
        verified = fx.implementation_until("verified")
        self.assertEqual(verified["candidate_check_id"], blocked["job_id"])
        self.assertEqual(verified["attempt"], 1)
        self.assertEqual(fx.git(fx.cwd, "rev-parse", "HEAD"), blocked["revision"])
        self.assertEqual(sum(call["boundary"] == "worker" for call in fx.calls_read()), 1)
        self.assertEqual(sum(call["boundary"] == "reviewer" for call in fx.calls_read()), 2)

    def test_unchanged_repair_rereview_uses_original_receipt_and_fresh_repair_stays_blocked(self):
        fx = FlowFixture(self)
        fx.env.update(FLOW_FIXTURE_UNCHANGED_REPAIR="1", FLOW_FIXTURE_VERDICT="REPAIR", FLOW_FIXTURE_REREVIEW="REPAIR")
        blocked = fx.implementation_until("blocked")
        self.assertEqual((blocked["reason"], blocked["attempt"], blocked["run_name"]),
                         ("worker exited without a new commit", 2, "implementation-retry-2"))
        fx.configure(rereview_candidates={"implementation": 1})
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        fx.configure(rereview_candidates={"implementation": 2})
        fx.implementation_until("reviewing")
        fresh = fx.implementation_until("blocked")
        self.assertEqual((fresh["reason"], fresh["attempt"], fresh["rereviewed_attempt"]),
                         ("evidence re-review requested repair", 2, 2))
        self.assertNotEqual(fresh["feedback"], blocked["feedback"])
        reviewers = [call["argv"] for call in fx.calls_read() if call["boundary"] == "reviewer"]
        brief = next(Path(arg.split("=", 1)[1]) for arg in reviewers[-1] if arg.startswith("--brief="))
        for item in (blocked["feedback"], blocked["job_id"], blocked["revision"], "worker-result.md"):
            self.assertIn(item, brief.read_text())
        self.assertEqual(fx.tick()["jobs"]["implementation"], fresh)
        self.assertEqual(sum(call["boundary"] == "worker" for call in fx.calls_read()), 2)
        self.assertEqual(sum(call["boundary"] == "reviewer" for call in fx.calls_read()), 2)
        self.assertEqual(fx.git(fx.cwd, "rev-parse", "HEAD"), blocked["revision"])
        self.assertEqual(fx.integration_actions(), [])

    def test_pair_pass_does_not_replace_repair_feedback_or_the_fresh_review(self):
        fx = FlowFixture(self)
        fx.env.update(FLOW_FIXTURE_UNCHANGED_REPAIR="1", FLOW_FIXTURE_VERDICT="REPAIR")
        blocked = fx.implementation_until("blocked")
        self.assertEqual(blocked["reason"], "worker exited without a new commit")
        original = Path(blocked["feedback"])
        store = RunStore(original.parent / "run")
        pair = original.with_name("pair.md")
        pair.write_text("Pair only.\nVERDICT: PASS\n")
        end = {"outcome": "exited", "exit_code": 0, "seconds": 0, "report": str(pair)}
        for phase, details in (("start", {}), ("end", end)):
            store.append({"type": "progress", "task_id": "implementation", "attempt_id": "implementation-attempt-1",
                          "message": "additional pair review",
                          "launch": {"id": "pair", "phase": phase, "role": "reviewer", "label": "pair review",
                                     "sandbox": "read-only", **details}})

        fx.configure(rereview_candidates={"implementation": 2})
        rejection = original.read_text()
        original.write_text("Different outcome.\nVERDICT: PASS\n")
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        original.write_text(rejection)
        reviewing = fx.implementation_until("reviewing")
        self.assertEqual(reviewing["rereviewed_attempt"], 2)
        self.assertEqual(fx.integration_actions(), [])
        reviewers = [call["argv"] for call in fx.calls_read() if call["boundary"] == "reviewer"]
        self.assertEqual(len(reviewers), 2)
        self.assertIn("--label=flow-evidence-review-2", reviewers[-1])
        brief = next(Path(arg.split("=", 1)[1]) for arg in reviewers[-1] if arg.startswith("--brief="))
        self.assertIn(str(original), brief.read_text())
        self.assertNotIn(str(pair), brief.read_text())
        staged = fx.implementation_until("verify")
        self.assertEqual(fx.git(fx.integration, "rev-parse", staged["revision"] + "^2"), blocked["revision"])

    def test_rereview_fails_closed_for_invalid_evidence_and_unconfirmed_fresh_review(self):
        fx = FlowFixture(self)
        fx.configure(max_attempts=1)
        fx.env["FLOW_FIXTURE_VERDICT"] = "REPAIR"
        blocked = fx.implementation_until("blocked")
        fx.configure(rereview_candidates={"implementation": 1})
        (fx.cwd / "dirty.txt").write_text("dirty")
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        (fx.cwd / "dirty.txt").unlink()
        fx.env["FLOW_FIXTURE_RESULT_REVISION"] = "f" * 40
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        del fx.env["FLOW_FIXTURE_RESULT_REVISION"]
        prior = Path(blocked["feedback"])
        original_feedback = prior.read_text()
        prior.write_text("VERDICT: REPAIR\n")
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        prior.write_text(original_feedback)
        fx.configure(pwq="/usr/bin/true")
        self.assertEqual(fx.tick()["jobs"]["implementation"], blocked)
        fx.configure(pwq=str(fx.kit / "pwq"))
        self.assertEqual(sum(call["boundary"] == "reviewer" for call in fx.calls_read()), 1)

        fx.env["FLOW_FIXTURE_NO_FRESH_JOURNAL"] = "1"
        fx.implementation_until("reviewing")
        prior.write_text("VERDICT: PASS\n")
        state = fx.tick()
        record = state["jobs"]["implementation"]
        self.assertEqual(record["phase"], "reviewing")
        record["updated"] = 1
        fx.state_path.write_text(json.dumps(state))
        failed = fx.implementation_until("blocked")
        self.assertIn("reviewer handoff timed out", failed["reason"])
        self.assertEqual(fx.tick()["jobs"]["implementation"], failed)
        self.assertEqual(sum(call["boundary"] == "reviewer" for call in fx.calls_read()), 2)
        self.assertEqual(fx.integration_actions(), [])

    def test_batch_cap_flushes_tail_and_keeps_each_review_and_shared_proof(self):
        fx = FlowFixture(self)
        reviewed = fx.reviewed_jobs("a.txt", "b.txt", "c.txt")
        fx.env["FLOW_FIXTURE_BATCH_PROOF"] = str(fx.state_path)
        first, second, third = reviewed
        state = fx.tick()
        self.assertEqual(state["stage_batch"]["members"], [first, second])
        prefix = fx.git(fx.integration, "rev-parse", "HEAD")
        self.assertEqual(state["stage_batch"]["head"], prefix)
        self.assertEqual(fx.integration_actions(), [])
        self.assertEqual(state["jobs"][third]["phase"], "stage")
        fx.tick()
        self.assertEqual(fx.integration_actions(), ["build"])
        state = fx.tick()
        self.assertEqual(fx.integration_actions(), ["build", "status", "test"])
        self.assertEqual(state["jobs"][first]["phase"], "verifying")
        previous, current = state["stage_batch"]["checks"]
        self.assertEqual(previous["result"]["state"], "passed")
        self.assertEqual(current["submission"]["revision"], prefix)
        for _ in range(3):
            state = fx.tick()
        records = state["jobs"]
        phases = ["build", "status", "test", "status", "gate", "status", "verify", "status"]
        self.assertEqual(fx.integration_actions(), phases)
        self.assertEqual(records[first]["integration_checks"], records[second]["integration_checks"])
        self.assertEqual([item["result"]["revision"] for item in records[first]["integration_checks"]], [prefix] * 4)
        previous = fx.main_before
        for name in (first, second):
            record = records[name]
            self.assertEqual(record["phase"], "verified")
            self.assertEqual(record["revision"], prefix)
            self.assertEqual(record["reviewed_revision"], reviewed[name]["revision"])
            self.assertEqual(record["attempt"], reviewed[name]["attempt"])
            self.assertEqual(record["run_name"], reviewed[name]["run_name"])
            self.assertEqual(record["candidate_check_id"], reviewed[name]["job_id"])
            merge = record["merge_revision"]
            self.assertEqual(fx.git(fx.integration, "rev-list", "--parents", "-n", "1", merge).split(),
                             [merge, previous, record["reviewed_revision"]])
            previous = merge
        self.assertNotIn("stage_owner", state)
        self.assertEqual(fx.tick()["stage_batch"]["members"], [third])
        for _ in range(5):
            state = fx.tick()
        self.assertEqual(state["jobs"][third]["phase"], "verified")
        self.assertEqual(fx.integration_actions(), phases * 2)

    def test_other_group_waits_for_checkout_owner_across_restarts(self):
        for result in ("passed", "failed"):
            with self.subTest(result=result):
                fx = FlowFixture(self)
                first, second, waiting = fx.reviewed_jobs("a.txt", "b.txt", "c.txt", phases=("check",))
                manifest = json.loads(fx.manifest.read_text())
                owner_jobs = manifest["jobs"][:2]
                other = fx.root / "other.json"
                other_config = manifest | {"group": "other", "jobs": manifest["jobs"][2:]}
                fx.manifest.write_text(json.dumps(manifest | {"jobs": owner_jobs}))
                state = json.loads(fx.state_path.read_text())
                record = state["jobs"].pop(waiting)
                fx.state_path.write_text(json.dumps(state))
                other_state = fx.state_path.parents[1] / "other" / "state.json"
                other_state.parent.mkdir()
                other_state.write_text(json.dumps({"group": "other", "jobs": {waiting: record}}))
                fx.tick()
                state = fx.tick()
                self.assertEqual(state["jobs"][first]["phase"], "verifying")
                head = state["stage_batch"]["head"]
                main = fx.commit_file(fx.project, "latest.txt", "latest local main\n")

                for limit in (1, 2):
                    other.write_text(json.dumps(other_config | {"integration_batch_size": limit}))
                    state = fx.tick(other)
                    self.assertNotIn("stage_owner", state)
                    self.assertEqual(state["jobs"][waiting]["phase"], "stage")
                    self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), head)

                fx.env["FLOW_FIXTURE_QUEUE_STATE"] = result
                state = fx.tick()
                expected = "verified" if result == "passed" else "blocked"
                self.assertTrue(all(state["jobs"][name]["phase"] == expected for name in (first, second)))
                state = fx.tick(other)
                if result == "passed":
                    self.assertEqual(state["stage_owner"], waiting)
                    self.assertEqual(state["jobs"][waiting]["phase"], "verify")
                    self.assertEqual(fx.git(fx.integration, "show", "-s", "--format=%P", "HEAD^1"), f"{head} {main}")
                else:
                    self.assertNotIn("stage_owner", state)
                    self.assertEqual(state["jobs"][waiting]["phase"], "stage")
                    self.assertEqual(fx.git(fx.integration, "rev-parse", "HEAD"), head)

    def test_conflict_verifies_only_clean_prefix_and_leaves_tail_eligible(self):
        fx = FlowFixture(self)
        first, conflict, remaining = fx.reviewed_jobs("same.txt", "same.txt", "other.txt",
                                                     limit=3, phases=("test",))
        state = fx.tick()
        self.assertEqual(state["stage_batch"]["members"], [first])
        self.assertEqual(state["jobs"][first]["phase"], "verify")
        self.assertEqual(state["jobs"][conflict]["phase"], "blocked")
        self.assertEqual(state["jobs"][remaining]["phase"], "stage")
        self.assertEqual(fx.git(fx.integration, "status", "--porcelain"), "")
        fx.tick()
        state = fx.tick()
        self.assertEqual(state["jobs"][first]["phase"], "verified")
        self.assertNotIn("stage_owner", state)
        self.assertEqual(fx.integration_actions(), ["test", "status"])
        self.assertEqual(fx.tick()["stage_batch"]["members"], [remaining])

    def test_failed_or_stale_final_receipt_preserves_batch_owner_and_evidence(self):
        for failure, override, reason in (
                ("failed", {"FLOW_FIXTURE_QUEUE_STATE": "failed"}, "pwq failed"),
                ("stale", {"FLOW_FIXTURE_MOVE_ON_STATUS": "1"}, "checkout moved"),
                ("wrong pin", {"FLOW_FIXTURE_RESULT_REVISION": "other"}, "different pinned revision")):
            with self.subTest(failure=failure):
                fx = FlowFixture(self)
                first, second, remaining = fx.reviewed_jobs("a.txt", "b.txt", "c.txt", phases=("test",))
                fx.tick()
                state = fx.tick()
                pin = state["stage_batch"]["head"]
                queue_id = state["jobs"][first]["job_id"]
                fx.env.update(override)
                state = fx.tick()
                self.assertEqual(state["stage_owner"], first)
                for name in (first, second):
                    self.assertEqual(state["jobs"][name]["phase"], "blocked")
                    self.assertIn(reason, state["jobs"][name]["reason"])
                self.assertEqual(state["jobs"][remaining]["phase"], "stage")
                receipt = state["stage_batch"]["checks"][0]
                self.assertEqual(receipt["submission"]["id"], queue_id)
                self.assertEqual(receipt["result"]["revision"], "other" if failure == "wrong pin" else pin)
                self.assertEqual(receipt["result"]["state"], "failed" if failure == "failed" else "passed")
                fx.tick()
                self.assertEqual(fx.integration_actions(), ["test", "status"])

    def test_batch_checks_each_members_current_approval_before_finalizing(self):
        fx = FlowFixture(self)
        first, second = fx.reviewed_jobs("a.txt", "b.txt", phases=("test",))
        fx.tick()
        fx.tick()
        manifest = json.loads(fx.manifest.read_text())
        manifest["jobs"][1]["approved"] = False
        manifest["todo"] = str(fx.integration / "todo.md")
        fx.manifest.write_text(json.dumps(manifest))
        state = fx.tick()
        self.assertEqual(state["stage_owner"], first)
        self.assertTrue(all(state["jobs"][name]["phase"] == "blocked" for name in (first, second)))
        self.assertIn(second, state["jobs"][first]["reason"])
        self.assertEqual(fx.integration_actions(), ["test"])


if __name__ == "__main__":
    unittest.main()
