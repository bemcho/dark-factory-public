"""Offline end-to-end coverage of df-task, using Git fixtures and a stub worker."""
import fcntl
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]
sys.path[:0] = [str(KIT), str(FACTORY)]

import df_common  # noqa: E402
from dark_factory.state import RunStore  # noqa: E402


class DfTaskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.primary = self.root / "primary repo"
        self.source = self.root / "worktrees" / "task checkout"
        self.target = self.root / "integration checkout"
        self.docs = self.root / "run docs"
        self.brief = self.root / "brief notes.md"
        self.brief.write_text("Fixture worker instructions.\n")
        self.worker_call = self.root / "worker-call.json"
        worker = self.root / "stub-worker"
        worker.write_text("#!/usr/bin/env python3\n" + textwrap.dedent("""\
            import json, os, subprocess, sys
            from pathlib import Path
            Path(os.environ["STUB_CALL"]).write_text(json.dumps({
                "args": sys.argv[1:], "brief": sys.stdin.read(),
                "cwd": os.getcwd(), "pid": os.getpid(),
                "branch": subprocess.check_output(["git", "branch", "--show-current"], text=True).strip(),
            }))
            if not os.environ.get("STUB_SILENT"):
                if "-o" in sys.argv:
                    if not os.environ.get("STUB_MISSING_REPORT"):
                        Path(sys.argv[sys.argv.index("-o") + 1]).write_text("Fixture worker report.\\n")
                    print("Fixture worker output.")
                else:
                    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                      "result": "Fixture worker report."}))
            sys.exit(int(os.environ.get("STUB_EXIT", "0")))
            """))
        worker.chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(
            HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"),
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
            PYTHONDONTWRITEBYTECODE="1", DF_FACTORY=str(FACTORY), DF_PYTHON=sys.executable,
            DF_DOCS=str(self.docs), DF_WT=str(self.source.parent), DF_LAUNCH_CODEX=str(worker),
            DF_LAUNCH_CLAUDE=str(worker), DF_LAUNCH_PI=str(self.root / "unused-pi"),
            DF_LAUNCH_BEAT="0.05", STUB_CALL=str(self.worker_call),
        )
        self.git(self.root, "init", "-b", "main", str(self.primary))
        self.git(self.primary, "config", "user.name", "Fixture")
        self.git(self.primary, "config", "user.email", "fixture@example.invalid")
        self.base = self.commit(self.primary, "base")
        self.git(self.primary, "worktree", "add", "-b", "task/implementation", str(self.source))
        self.git(self.primary, "worktree", "add", "-b", "integration", str(self.target))
        self.source_tip = self.commit(self.source, "source change")
        self.target_tip = self.commit(self.target, "target change")

    def test_receipt_preflight_warns_only_for_divergent_head(self):
        args = ("--dry-run", "--outcome", "Approved under " + "a" * 32)
        result = self.task(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("clearance-start", result.stderr)
        self.assertIn(self.source_tip, result.stderr)
        self.assertIn(self.base, result.stderr)
        self.assertEqual(json.loads(result.stdout)["inputs"]["base_commit"], self.base)
        self.assertNotIn("clearance-start", self.task("--dry-run").stderr)
        self.git(self.source, "switch", "-c", "aligned", self.base)
        aligned = self.task(*args)
        self.assertEqual(aligned.returncode, 0, aligned.stderr)
        self.assertNotIn("clearance-start", aligned.stderr)
        self.assertFalse(self.worker_call.exists())

    def git(self, repo, *args):
        result = subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True,
                                capture_output=True, text=True)
        return result.stdout.strip()

    def commit(self, repo, message):
        self.git(repo, "commit", "--allow-empty", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")

    def command(self, *overrides, name="dispatch", executable=KIT / "df-task", foreground=True):
        return [str(executable), name, "--brief", str(self.brief), "--cwd", str(self.source),
                "--destination", str(self.primary), "--target", "integration", "--group", "Fixture group",
                "--outcome", "Deliver the fixture change.", *(["--foreground"] if foreground else []), *overrides]

    def task(self, *overrides, **options):
        return subprocess.run(self.command(*overrides, **options), env=self.env, cwd=self.root,
                              text=True, capture_output=True, timeout=15)

    def test_foreign_claim_cannot_publish_during_checkout_sync(self):
        directory = self.git(self.source, "rev-parse", "--absolute-git-dir")
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        receipt = self.root / ("handoff-" + "a" * 32 + ".json")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = self.task("--handoff-result", str(receipt))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("source checkout busy", result.stderr)
            self.assertEqual(json.loads(receipt.read_text()), {
                "outcome": "rejected-before-reservation", "name": "dispatch",
                "reason": "source checkout busy with staging or another claim",
                "code": "source-checkout-busy",
            })
            self.assertFalse(list(self.docs.glob("*-factory")))
        finally:
            os.close(fd)

    def test_worker_retry_rejects_moved_head_before_reserving(self):
        receipt = self.root / ("handoff-" + "a" * 32 + ".json")
        flags = ("--allow-temp", "--expected-head", self.source_tip,
                 "--expected-branch", "task/implementation", "--handoff-result", str(receipt))
        self.commit(self.source, "commit between scheduling and handoff")
        result = self.task(*flags)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("worker retry checkout revision or branch changed", result.stderr)
        self.assertEqual(json.loads(receipt.read_text())["outcome"], "rejected-before-reservation")
        self.assertFalse(list(self.docs.glob("*-factory")))
        self.assertFalse(self.worker_call.exists())

    def test_worker_retry_launches_after_the_previous_worker_exits(self):
        first = self.task("--allow-temp")
        self.assertEqual(first.returncode, 0, first.stderr)
        first_journal = self.only_folder() / "run" / "events.json"
        original = first_journal.read_bytes()
        self.worker_call.unlink()

        retry = self.task("--allow-temp", "--expected-head", self.source_tip,
                          "--expected-branch", "task/implementation", name="dispatch-retry-2")

        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(first_journal.read_bytes(), original)
        retry_folder, = self.docs.glob("*-dispatch-retry-2-factory")
        self.assertTrue((retry_folder / "run" / "events.json").is_file())
        worker = json.loads(self.worker_call.read_text())
        self.assertEqual(worker["cwd"], str(self.source))
        self.assertEqual(worker["branch"], "task/implementation")

    def test_claim_is_recorded_under_the_source_lock(self):
        directory = self.git(self.source, "rev-parse", "--absolute-git-dir")
        append = RunStore.append
        probes = []

        def probe(store, event):
            if event["type"] == "claim":
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    probes.append(event["task_id"])
                finally:
                    os.close(fd)
            return append(store, event)

        executable = self.local_launcher("#!/bin/sh\nexit 0\n")
        with (patch.dict(os.environ, self.env, clear=True), patch.object(RunStore, "append", probe),
              patch.object(sys, "argv", self.command(executable=executable)), patch.object(sys, "path", list(sys.path)),
              patch.object(df_common, "DOCS", self.docs), patch.object(df_common, "WT", self.source.parent),
              self.assertRaises(SystemExit) as stopped):
            runpy.run_path(str(executable), run_name="__main__")
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(probes, ["dispatch"])

    def only_folder(self):
        folders = list(self.docs.iterdir())
        self.assertEqual(len(folders), 1)
        return folders[0]

    def journal(self):
        return json.loads((self.only_folder() / "run" / "events.json").read_text())

    def task_status(self):
        run = self.only_folder() / "run"
        result = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir", str(run), "status"],
                                cwd=FACTORY, env=self.env, check=True, capture_output=True, text=True)
        return json.loads(result.stdout)["tasks"]["dispatch"]

    def local_launcher(self, script):
        local_kit = self.root / "fixture-factory" / "integrations" / "roadside"
        local_kit.mkdir(parents=True)
        (local_kit.parents[1] / "dark_factory").symlink_to(FACTORY / "dark_factory", target_is_directory=True)
        for path in KIT.iterdir():
            if path.name not in ("df-task", "df-launch"):
                (local_kit / path.name).symlink_to(path)
        shutil.copy2(KIT / "df-task", local_kit)
        launcher = local_kit / "df-launch"
        launcher.write_text(script)
        launcher.chmod(0o755)
        return local_kit / "df-task"

    def assert_no_setup(self):
        self.assertFalse(self.docs.exists())
        self.assertFalse((self.root / "state").exists())
        self.assertFalse((self.source.parent / "reports").exists())
        self.assertFalse(self.worker_call.exists())

    def test_lane_target_records_numbered_lead_before_claim(self):
        self.git(self.target, "branch", "-m", "integration-agent12")
        result = self.task("--allow-temp", "--target", "integration-agent12", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["tasks"][0]["agent_id"], 12)

    def test_primary_destination_resolves_linked_target_and_launches_exact_claim(self):
        self.env.update(GIT_DIR=str(self.primary / ".git"), GIT_WORK_TREE=str(self.primary))
        extra_dirs = [self.root / "extra cache", self.root / "other output"]
        for directory in extra_dirs:
            directory.mkdir()
        result = self.task("--allow-temp", "--check", "test", "--check", "review",
                           "--add-dir", str(extra_dirs[0]), "--add-dir", str(extra_dirs[1]))
        self.env.pop("GIT_DIR")
        self.env.pop("GIT_WORK_TREE")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        folder = self.only_folder()
        self.assertIn(str(folder / "run"), result.stdout)
        project = json.loads((folder / "project.json").read_text())
        self.assertEqual(project["project_group"], {"id": "Fixture group", "name": "Fixture group"})
        self.assertEqual(project["inputs"], {"base_commit": self.base, "brief": str(self.brief)})
        self.assertEqual(project["budget"], {"paid_calls": 0})
        task, = project["tasks"]
        self.assertEqual(task["checks"], ["test", "review"])
        self.assertEqual(task["delivery"], {
            "adapter": "git", "source": str(self.source), "destination": str(self.target),
            "branch": "task/implementation", "target_branch": "integration", "expected_base": self.base,
        })
        catalog = self.root / "state" / "dark-factory" / "runs.json"
        entry, = json.loads(catalog.read_text())
        self.assertEqual(entry["path"], str(folder / "run"))
        self.assertEqual(entry["project_group"], project["project_group"])
        init, claim, *launches = self.journal()
        self.assertEqual((init["type"], claim["type"]), ("init", "claim"))
        self.assertEqual(claim["task_id"], "dispatch")
        self.assertEqual(claim["attempt_id"], "dispatch-attempt-1")
        self.assertEqual(claim["workspace"], str(self.source))
        self.assertEqual((claim["worker"], claim["runtime"], claim["model"], claim["reasoning_effort"]),
                         ("codex-dispatch", "codex", "gpt-6.2-sol", "high"))
        actual = json.loads(self.worker_call.read_text())
        self.assertEqual(actual["cwd"], str(self.source))
        self.assertEqual(actual["branch"], "task/implementation")
        self.assertTrue(actual["brief"].startswith(self.brief.read_text() + "\n\n"))
        self.assertIn("Dark Factory Git instructions for workers", actual["brief"])
        self.assertIn("gpt-6.2-sol", actual["args"])
        self.assertIn("model_reasoning_effort=high", actual["args"])
        added = [value for option, value in zip(actual["args"], actual["args"][1:]) if option == "--add-dir"]
        self.assertEqual(added[-2:], [str(directory) for directory in extra_dirs])
        report = Path(actual["args"][actual["args"].index("-o") + 1])
        self.assertEqual(report.read_text(), "Fixture worker report.\n")
        start = next(event for event in launches if event.get("launch", {}).get("phase") == "start")
        process = next(event["process"] for event in launches if "process" in event)
        self.assertEqual(process["pid"], actual["pid"])
        self.assertEqual(start["launch"]["id"], launches[-1]["launch"]["id"])
        self.assertEqual(launches[-1]["launch"]["outcome"], "exited")
        self.assertEqual(self.git(self.source, "rev-parse", "HEAD"), self.source_tip)
        self.assertEqual(self.git(self.target, "rev-parse", "HEAD"), self.target_tip)

    def test_accepts_direct_target_and_explicit_runtime_model_and_effort(self):
        result = self.task("--destination", str(self.target), "--runtime", "claude",
                           "--model", "custom-model", "--effort", "medium")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        init, claim, *launches = self.journal()
        self.assertEqual(init["project"]["tasks"][0]["checks"], ["review"])
        self.assertEqual((claim["runtime"], claim["model"], claim["reasoning_effort"]),
                         ("claude", "custom-model", "medium"))
        actual = json.loads(self.worker_call.read_text())
        self.assertEqual(actual["args"][:5], ["-p", "--model", "custom-model", "--effort", "medium"])
        self.assertEqual(launches[-1]["launch"]["runtime"], "claude")
        self.assertFalse((self.root / "state" / "dark-factory" / "runs.json").exists())

    def test_leaves_launcher_in_default_managed_mode(self):
        executable = self.local_launcher("#!/bin/sh\nprintf '%s\\n' \"$@\"\nexit 2\n")
        result = self.task(foreground=False, executable=executable)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--runtime", result.stdout.splitlines())
        self.assertNotIn("--foreground", result.stdout.splitlines())

    def test_api_worker_mode_is_claimed_as_xhigh_and_passes_fixed_cap(self):
        argv_file = self.root / "api-launch-argv"
        launcher = self.local_launcher(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {argv_file}\nexit 0\n")
        result = self.task("--runtime", "claude-api", executable=launcher)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        claim = next(event for event in self.journal() if event["type"] == "claim")
        self.assertEqual((claim["runtime"], claim["model"], claim["reasoning_effort"]),
                         ("claude-api", "claude-sonnet-5-5", "xhigh"))
        argv = argv_file.read_text().splitlines()
        self.assertEqual(argv[argv.index("--runtime") + 1], "claude-api")
        self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
        self.assertEqual(argv[argv.index("--cap") + 1], "5")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(argv[argv.index("--role") + 1], "worker")

    def test_preflight_invalid_inputs_leaves_no_run(self):
        foreign = self.root / "foreign"
        self.git(self.root, "init", "-b", "integration", str(foreign))
        self.git(self.primary, "branch", "no-checkout")
        for options, message in (
                (("--brief", str(self.root / "missing")), "missing"),
                (("--brief", str(self.root)), "--brief must be a regular file"),
                (("--cwd", str(self.primary)), "linked task worktree"),
                (("--destination", str(foreign)), "same Git repository"),
                (("--destination", str(self.source)), "must be on 'integration'"),
                (("--target", "no-checkout"), "exactly one checkout"),
                (("--check", "test", "--check", "test"), "unique"),
                (("--model", ""), "Worker model"),
                (("--group", " "), "Project group"),
                (("--outcome", ""), "--outcome must be nonempty"),
                (("--runtime", "claude-api", "--effort", "high"), "xhigh effort")):
            with self.subTest(options=options):
                result = self.task(*options)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(message, result.stderr)
                self.assert_no_setup()
        for name in ("../escape", "wild*card"):
            result = self.task(name=name)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("NAME must", result.stderr)
            self.assert_no_setup()

    def test_preflight_missing_project_environment_and_detached_source(self):
        wt = self.env.pop("DF_WT")
        result = self.task()
        self.assertIn("set DF_DOCS and DF_WT", result.stderr)
        self.assert_no_setup()
        self.env["DF_WT"] = wt
        self.git(self.source, "switch", "--detach")
        result = self.task()
        self.assertIn("must be on a task branch", result.stderr)
        self.assert_no_setup()

    def test_rejects_output_inside_project_checkout(self):
        self.env["DF_DOCS"] = str(self.source / "runs")
        result = self.task()
        self.assertIn("must be outside the project checkouts", result.stderr)
        self.assertFalse((self.source / "runs").exists())
        self.assert_no_setup()

    def test_concurrent_duplicate_creates_only_one_claim_and_preserves_run(self):
        with subprocess.Popen(self.command(), env=self.env, cwd=self.root, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            second = self.task()
            stdout, stderr = first.communicate(timeout=15)
        self.assertEqual(sorted([first.returncode, second.returncode]), [0, 1],
                         stdout + stderr + second.stdout + second.stderr)
        folder = self.only_folder()
        manifest = (folder / "project.json").read_bytes()
        journal = self.journal()
        self.assertEqual(sum(event["type"] == "claim" for event in journal), 1)
        rejected = self.task("--outcome", "Overwrite this run.")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("conflicts with", rejected.stderr)
        self.assertEqual((folder / "project.json").read_bytes(), manifest)
        self.assertEqual(self.journal(), journal)

    def test_existing_run_name_is_protected_across_dates_and_suffixes(self):
        old = self.docs / "2000-01-01-dispatch-factory"
        old.mkdir(parents=True)
        for name in ("dispatch", "new-dispatch"):
            with self.subTest(name=name):
                result = self.task(name=name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(old), result.stderr)
                self.assertEqual(list(self.docs.iterdir()), [old])
        self.assertFalse(self.worker_call.exists())

    def test_unreadable_scheduler_state_refuses_the_start_before_reserving(self):
        state = self.root / "not-a-directory"
        state.touch()
        self.env["XDG_STATE_HOME"] = str(state)
        result = self.task("--allow-temp")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Not a directory", result.stderr)
        self.assert_no_setup()

    def test_registration_failure_retains_initialized_run_and_skips_claim(self):
        catalog = self.root / "state" / "dark-factory"
        catalog.mkdir(parents=True)
        catalog.chmod(0o500)
        result = self.task("--allow-temp")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("register failed", result.stderr)
        self.assertIn(str(self.only_folder()), result.stderr)
        self.assertEqual([event["type"] for event in self.journal()], ["init"])
        self.assertFalse(self.worker_call.exists())

    def factory_that_appends_through(self, code):
        """Point DF_FACTORY at a copy of the factory whose journal runs `code` before each append."""
        factory = self.root / "configured-factory"
        shutil.copytree(FACTORY / "dark_factory", factory / "dark_factory", dirs_exist_ok=True)
        with (factory / "dark_factory" / "state.py").open("a") as module:
            module.write(textwrap.dedent("""
                def observed(append):
                    def wrapper(store, event):
                %s
                        return append(store, event)
                    return wrapper

                RunStore.append = observed(RunStore.append)
                """) % textwrap.indent(code, " " * 8))
        self.env["DF_FACTORY"] = str(factory)

    def test_whole_setup_uses_the_configured_factory(self):
        seen = self.root / "seen"
        self.factory_that_appends_through(f"open({str(seen)!r}, 'a').write(event['type'] + ' ')")
        result = self.task("--allow-temp", executable=self.local_launcher("#!/bin/sh\nexit 0\n"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen.read_text().split(), ["init", "claim"])

    def test_any_failure_while_claiming_ends_in_one_clean_message(self):
        executable = self.local_launcher("#!/bin/sh\nexit 0\n")
        for error, retained in (("OSError('full')", False), ("RuntimeError('lost')", False), ("KeyError('task')", False),
                                ("TypeError('shape')", False), ("AttributeError('get')", True)):
            with self.subTest(error=error):
                self.factory_that_appends_through(f"if event['type'] == 'claim': raise {error}")
                name = error.split("(")[0].lower()
                result = self.task("--allow-temp", name=name, executable=executable)
                folder, = self.docs.glob(f"*-{name}-factory")
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(f"df-task: setup stopped before launch; run retained at {folder}: claim: record failed",
                              result.stderr)
                self.assertEqual([path.name for path in (folder / "handoffs").glob("*.json*")],
                                 ["01-claim.json.tmp"] if retained else [])
                self.assertEqual("event retained at" in result.stderr, retained)
                journal = json.loads((folder / "run" / "events.json").read_text())
                self.assertEqual([event["type"] for event in journal], ["init"])

    def test_worker_start_failure_interrupts_claim_without_pid(self):
        self.env["DF_LAUNCH_CODEX"] = str(self.root / "missing-worker")
        result = self.task()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        init, claim, *launches, interruption = self.journal()
        self.assertEqual((init["type"], claim["type"]), ("init", "claim"))
        self.assertEqual(launches[-1]["launch"]["outcome"], "did-not-start")
        self.assertEqual(interruption["type"], "interrupt")
        self.assertIs(interruption["confirmed_stopped"], True)
        self.assertTrue(all("process" not in event for event in self.journal()))
        task = self.task_status()
        self.assertEqual(task["status"], "interrupted")
        self.assertFalse(task["writer_pending"])
        self.assertFalse(self.worker_call.exists())

    def test_launcher_exec_failure_records_interruption_without_pid(self):
        executable = self.local_launcher(f"#!{self.root}/missing-interpreter\n")
        result = self.task(executable=executable)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("df-launch could not be executed", result.stderr)
        init, claim, interruption = self.journal()
        self.assertEqual((init["type"], claim["type"], interruption["type"]), ("init", "claim", "interrupt"))
        self.assertIs(interruption["confirmed_stopped"], True)
        self.assertTrue(all("process" not in event for event in self.journal()))
        self.assertFalse(self.worker_call.exists())

    def test_launcher_preflight_failure_interrupts_unstarted_claim(self):
        self.env["DF_LAUNCH_BEAT"] = "invalid"
        result = self.task()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("could not convert string to float", result.stderr)
        self.assertEqual([event["type"] for event in self.journal()], ["init", "claim", "interrupt"])
        self.assertFalse(self.worker_call.exists())

    def test_interrupted_managed_wait_leaves_attempt_for_supervisor(self):
        executable = self.local_launcher("#!/bin/sh\nexit 130\n")
        result = self.task(foreground=False, executable=executable)
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual([event["type"] for event in self.journal()], ["init", "claim"])

    def test_worker_failure_with_report_preserves_the_worker_exit(self):
        self.env["STUB_EXIT"] = "7"
        result = self.task()
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        journal = self.journal()
        self.assertEqual(journal[-1]["launch"]["outcome"], "exited")
        self.assertEqual(journal[-1]["launch"]["exit_code"], 7)
        self.assertNotIn(journal[-1]["launch"].get("completion"), ("reported", "missing-report"))
        self.assertTrue(all(event["type"] in ("init", "claim", "progress") for event in journal))
        actual = json.loads(self.worker_call.read_text())
        report = Path(actual["args"][actual["args"].index("-o") + 1])
        self.assertTrue(report.is_file())
        self.assertEqual(self.task_status()["status"], "running")

    def test_silent_worker_exit_retains_pid_and_is_not_a_preflight_failure(self):
        self.env.update(STUB_EXIT="8", STUB_SILENT="1")
        result = self.task()
        self.assertEqual(result.returncode, 8, result.stdout + result.stderr)
        journal = self.journal()
        self.assertEqual(journal[-1]["launch"]["outcome"], "did-not-start")
        self.assertTrue(any("process" in event for event in journal))
        self.assertTrue(all(event["type"] != "interrupt" for event in journal))

    def test_worker_exit_zero_without_report_fails_dispatch(self):
        self.env["STUB_MISSING_REPORT"] = "1"
        result = self.task()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        end = self.journal()[-1]["launch"]
        self.assertEqual((end["exit_code"], end["returncode"], end["completion"]), (0, 2, "missing-report"))
        self.assertNotIn("report", end)
        task = self.task_status()
        self.assertEqual((task["status"], task["heartbeat"]), ("running", "stopped"))
        self.assertNotIn("awaiting_supervisor", task)


if __name__ == "__main__":
    unittest.main()
