"""Declared write scopes of standalone runs, with real Git, journals and locks in a private state home."""
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]
sys.path[:0] = [str(KIT), str(FACTORY)]

import df_actions  # noqa: E402
import df_flow as flow  # noqa: E402
import df_resources  # noqa: E402
import df_write_scope  # noqa: E402
from dark_factory.registry import RunRegistry  # noqa: E402
from dark_factory.state import RunStore  # noqa: E402
from dark_factory.watch import stalled_attempts, write_heartbeat  # noqa: E402


class WriteScopeFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.docs = self.root / "docs"
        self.brief = self.root / "brief.md"
        self.brief.write_text("Fixture brief.\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("DF_", "GIT_", "XDG_", "PYTHON"))}
        self.env.update(HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE="1",
                        DF_FACTORY=str(FACTORY), DF_PYTHON=sys.executable,
                        DF_DOCS=str(self.docs), DF_WT=str(self.root / "wt"),
                        ROADSIDE_QUEUE_HOME=str(self.root / "queue"))
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.kit = self.kit_with_idle_launcher()
        self.registry = RunRegistry()
        self.repo = self.repository("repo")
        self.manual = self.worktree("manual")
        self.managed = self.worktree("managed")

    def kit_with_idle_launcher(self):
        """The real commands, with a launcher that leaves each claim as an open writer."""
        kit = self.root / "factory" / "integrations" / "roadside"
        kit.mkdir(parents=True)
        (kit.parents[1] / "dark_factory").symlink_to(FACTORY / "dark_factory", target_is_directory=True)
        for path in KIT.iterdir():
            if path.name not in ("df-task", "df-launch"):
                (kit / path.name).symlink_to(path)
        shutil.copy2(KIT / "df-task", kit)
        launcher = kit / "df-launch"
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(0o755)
        return kit

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                              capture_output=True).stdout.strip()

    def repository(self, name):
        repo = self.root / name
        self.git(self.root, "init", "-q", "-b", "main", str(repo))
        self.git(repo, "config", "user.name", "Fixture")
        self.git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "src").mkdir()
        for file in ("src/manual.txt", "src/managed.txt", "other.txt"):
            (repo / file).write_text("base\n")
        (repo / ".gitignore").write_text("ignored.txt\n")
        self.commit(repo, "base")
        return repo

    def worktree(self, name, repo=None):
        path = self.root / "wt" / name
        self.git(repo or self.repo, "worktree", "add", "-q", "-b", f"task/{name}", str(path))
        return path

    def commit(self, cwd, message):
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-q", "-m", message)

    def task_command(self, name, checkout, *scope, group="manual-group", repo=None):
        return [str(self.kit / "df-task"), name, "--brief", str(self.brief), "--cwd", str(checkout),
                "--destination", str(repo or self.repo), "--target", "main", "--group", group,
                "--outcome", "Fixture outcome.", "--foreground", "--allow-temp",
                *(value for path in scope for value in ("--write-scope", path))]

    def run_command(self, command):
        return subprocess.run(command, cwd=self.root, text=True, capture_output=True, timeout=60)

    def start(self, name, checkout, *scope, **options):
        result = self.run_command(self.task_command(name, checkout, *scope, **options))
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.store(name)

    def assert_start_refused(self, message, name, checkout, *scope, **options):
        result = self.run_command(self.task_command(name, checkout, *scope, **options))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertFalse(list(self.docs.glob(f"*-{name}-factory")))

    def run_printed_command(self, message):
        """Run the `python3 -m dark_factory` command that a refusal prints, exactly as it is printed."""
        command, = re.findall(r"`python3 -m dark_factory ([^`]+)`", message)
        result = subprocess.run([sys.executable, "-m", "dark_factory", *shlex.split(command)], cwd=FACTORY,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_start_after_printed_command(self, name, checkout, *scope):
        refused = self.run_command(self.task_command(name, checkout, *scope))
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.run_printed_command(refused.stderr)
        self.start(name, checkout, *scope)

    def declare_command(self, name, *scope, attempt=1, options=("--apply",)):
        return [sys.executable, str(KIT / "df-note"), name, "Scope agreed with the other lanes",
                "--attempt", str(attempt), *(value for path in scope for value in ("--write-scope", path)), *options]

    def declare(self, name, *scope, **options):
        return self.run_command(self.declare_command(name, *scope, **options))

    def assert_declared(self, name, *scope, **options):
        result = self.declare(name, *scope, **options)
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_declaration_refused(self, message, name, *scope, **options):
        journal = self.store(name).journal
        before = journal.read_bytes()
        result = self.declare(name, *scope, **options)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertEqual(journal.read_bytes(), before)

    def store(self, name):
        folder, = self.docs.glob(f"*-{name}-factory")
        return RunStore(folder / "run")

    def controller(self):
        """A controller as it is after a restart: everything it knows comes from disk."""
        path = self.registry.root / "flows" / "lane" / "state.json"
        return flow.Flow(path, flow.load_state(path, "lane"), self.registry, self.docs)

    def admission(self, *scope, claim=False, **changes):
        job = dict(name="managed-job", cwd=str(self.managed), resources={}, write_scope=list(scope)) | changes
        controller = self.controller()
        controller.state["jobs"].setdefault(job["name"], flow.new_job())
        return controller.worker_admission({"group": "lane"}, job, claim=claim)

    def undeclared_admission(self):
        job = dict(name="managed-job", cwd=str(self.managed), resources={})
        controller = self.controller()
        controller.state["jobs"]["managed-job"] = flow.new_job()
        return controller.worker_admission({"group": "lane"}, job, claim=False)

    def undeclared(self, name="manual", checkout=None):
        return f"waiting for undeclared Git write scope of {name} in {checkout or self.manual}"


class AdmissionTests(WriteScopeFixture):
    def test_disjoint_declaration_lets_the_flow_job_start(self):
        store = self.start("manual", self.manual, "src/manual.txt", "docs")
        claim = store.snapshot()["events"][1]
        self.assertEqual((claim["type"], claim["write_scope"]), ("claim", ["src/manual.txt", "docs"]))
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")

    def test_overlapping_declaration_waits_and_names_the_file_and_the_run(self):
        self.start("manual", self.manual, "src")
        self.assertEqual(self.admission("other.txt", "src/managed.txt"),
                         f"waiting for overlapping Git write scope src/managed.txt held by manual in {self.manual}")

    def test_run_without_a_declaration_waits_as_before(self):
        self.start("manual", self.manual)
        self.assertEqual(self.admission("src/managed.txt"), self.undeclared())

    def test_flow_job_without_a_scope_waits_for_a_declared_run_as_for_a_flow_lease(self):
        self.start("manual", self.manual, "src/manual.txt")
        self.assertEqual(self.undeclared_admission(), "waiting for undeclared Git write scope of requesting job "
                                                      f"(declared scope held by manual in {self.manual})")

    def test_flow_job_without_a_scope_ignores_an_undeclared_run_as_before(self):
        self.start("manual", self.manual)
        self.assertEqual(self.undeclared_admission(), "")

    def test_declaration_ends_with_its_attempt(self):
        store = self.start("manual", self.manual, "src/manual.txt")
        first = dict(task_id="manual", attempt_id="manual-attempt-1", confirmed_stopped=True)
        store.append(first | dict(type="interrupt", reason="Stopped"))
        store.append(first | dict(type="resume"))
        store.append(dict(type="claim", task_id="manual", attempt_id="manual-attempt-2", worker="fixture"))
        self.assertEqual(self.admission("src/managed.txt"), self.undeclared())
        self.assert_declaration_refused("manual-attempt-2", "manual", "src/manual.txt", attempt=1)
        self.assert_declared("manual", "src/manual.txt", attempt=2)
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_unfinished_worker_of_a_rejected_attempt_is_not_covered(self):
        store = self.start("manual", self.manual)
        first = dict(task_id="manual", attempt_id="manual-attempt-1")
        launch = dict(id="lost", role="worker", phase="start", cwd=str(self.manual))
        store.append(first | dict(type="progress", message="Started", launch=launch))
        head = self.git(self.manual, "rev-parse", "HEAD")
        delivery = store.snapshot()["tasks"]["manual"]["spec"]["delivery"]
        store.append(first | dict(type="candidate", identity=head, evidence=[]))
        store.append(first | dict(type="review", identity=head, reviewer="reviewer", delivery=delivery,
                                  decision="reject", checks={}))
        store.append(dict(type="claim", task_id="manual", attempt_id="manual-attempt-2", worker="fixture",
                          write_scope=["src/manual.txt"]))
        self.assertEqual(self.admission("src/managed.txt"), self.undeclared())

    def test_each_kind_of_change_outside_the_scope_makes_the_declaration_worthless(self):
        def committed():
            (self.manual / "other.txt").write_text("changed\n")
            self.commit(self.manual, "outside")

        def staged():
            (self.manual / "other.txt").write_text("changed\n")
            self.git(self.manual, "add", "other.txt")
            (self.manual / "other.txt").write_text("base\n")

        def unstaged():
            (self.manual / "other.txt").write_text("changed\n")

        def untracked():
            (self.manual / "new.txt").write_text("new\n")

        self.start("manual", self.manual, "src/manual.txt")
        clean = self.git(self.manual, "rev-parse", "HEAD")
        for change, file in ((committed, "other.txt"), (staged, "other.txt"), (unstaged, "other.txt"),
                             (untracked, "new.txt")):
            with self.subTest(change=change.__name__):
                self.assertEqual(self.admission("src/managed.txt"), "")
                change()
                self.assertEqual(self.admission("src/managed.txt"), self.undeclared() +
                                 f" (declaration not proven: {file} lies outside the declared scope)")
                self.git(self.manual, "reset", "-q", "--hard", clean)
                self.git(self.manual, "clean", "-q", "-f")

    def test_rename_and_deletion_name_the_file_outside_the_scope(self):
        def renamed_away():
            self.git(self.manual, "mv", "other.txt", "src/other.txt")

        def renamed_out():
            self.git(self.manual, "mv", "src/managed.txt", "moved.txt")

        def deleted():
            (self.manual / "other.txt").unlink()

        self.start("manual", self.manual, "src")
        for change, file in ((renamed_away, "other.txt"), (renamed_out, "moved.txt"), (deleted, "other.txt")):
            with self.subTest(change=change.__name__):
                self.assertEqual(self.admission("unrelated.txt"), "")
                change()
                self.assertIn(f"(declaration not proven: {file} lies outside", self.admission("unrelated.txt"))
                self.git(self.manual, "reset", "-q", "--hard")

    def test_unusual_file_names_are_compared_as_they_are(self):
        self.start("manual", self.manual, "src")
        for name in ("two  words\u00e9.txt", " src", "line\nbreak", '"quoted"', "-option", "src\\escaped"):
            with self.subTest(name=name):
                inside, outside = self.manual / "src" / name, self.manual / name
                inside.write_text("inside\n")
                self.assertEqual(self.admission("unrelated.txt"), "")
                outside.write_text("outside\n")
                shown = " ".join(name.split())
                self.assertIn(f"(declaration not proven: {shown} lies outside", self.admission("unrelated.txt"))
                self.git(self.manual, "clean", "-q", "-f", "-d")

    def test_checkout_replaced_by_a_link_is_not_the_claimed_one(self):
        store = self.start("manual", self.manual, "src/manual.txt")
        state = flow.group_runs(self.registry, self.registry.root, None)
        declaration, = [writer.declaration for run in state for writer in flow.run_scope_writers(run)]
        moved = self.root / "moved"
        self.manual.rename(moved)
        self.manual.symlink_to(moved, target_is_directory=True)
        repository = str(self.repo / ".git")
        with self.assertRaisesRegex(ValueError, "replaced by a link"):
            df_resources.proven_scope(declaration, repository)
        self.assertNotEqual(self.admission("src/managed.txt"), "")
        self.assert_declaration_refused("cannot read the Git repository of manual", "manual", "src/manual.txt")
        self.assertEqual(store.snapshot()["tasks"]["manual"]["status"], "running")

    def test_changes_inside_the_scope_and_ignored_files_keep_the_proof(self):
        self.start("manual", self.manual, "src/manual.txt")
        (self.manual / "src/manual.txt").write_text("committed\n")
        self.commit(self.manual, "inside")
        (self.manual / "src/manual.txt").write_text("unstaged\n")
        (self.manual / "ignored.txt").write_text("ignored\n")
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_work_merged_from_the_target_is_not_the_runs_own(self):
        self.start("manual", self.manual, "src/manual.txt")
        (self.repo / "other.txt").write_text("target moved\n")
        self.commit(self.repo, "target")
        self.git(self.manual, "merge", "-q", "--no-edit", "main")
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_uncertain_checkouts_keep_the_wait(self):
        self.start("manual", self.manual, "src/manual.txt")
        git_dir = Path(self.git(self.manual, "rev-parse", "--absolute-git-dir"))

        def assert_unproven(reason):
            wait = self.admission("src/managed.txt")
            self.assertTrue(wait.startswith(self.undeclared() + " (declaration not proven: "), wait)
            self.assertIn(reason, wait)

        (git_dir / "MERGE_HEAD").touch()
        assert_unproven("unfinished Git operation")
        (git_dir / "MERGE_HEAD").unlink()
        self.git(self.manual, "update-index", "--assume-unchanged", "other.txt")
        assert_unproven("hides changes")
        self.git(self.manual, "update-index", "--no-assume-unchanged", "other.txt")
        self.git(self.manual, "update-index", "--skip-worktree", "other.txt")
        assert_unproven("hides changes")
        self.git(self.manual, "update-index", "--no-skip-worktree", "other.txt")
        self.git(self.manual, "switch", "-q", "-c", "elsewhere")
        assert_unproven("not on its claimed branch")
        self.git(self.manual, "switch", "-q", "task/manual")
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_ambiguous_merge_base_keeps_the_wait(self):
        self.start("manual", self.manual, "src/manual.txt")
        (self.manual / "src/manual.txt").write_text("manual\n")
        self.commit(self.manual, "manual")
        (self.repo / "other.txt").write_text("target\n")
        self.commit(self.repo, "target")
        manual, target = (self.git(path, "rev-parse", "HEAD") for path in (self.manual, self.repo))
        self.git(self.manual, "merge", "-q", "--no-edit", target)
        self.git(self.repo, "merge", "-q", "--no-edit", manual)
        self.assertIn("declaration not proven: no single merge base", self.admission("src/managed.txt"))

    def test_malformed_declaration_keeps_the_wait(self):
        store = self.start("manual", self.manual)
        store.append(dict(type="progress", task_id="manual", attempt_id="manual-attempt-1", message="By hand",
                          write_scope=["../elsewhere"]))
        self.assertIn(f"{self.undeclared()} (declaration not proven: ", self.admission("src/managed.txt"))

    def test_unreadable_checkout_keeps_the_wait(self):
        self.start("manual", self.manual, "src/manual.txt")
        self.manual.rename(self.root / "moved")
        self.assertEqual(self.admission("src/managed.txt"), "waiting for Git write scope ownership of "
                                                            f"manual in {self.manual} (repository unavailable)")

    def test_another_repository_never_conflicts(self):
        foreign = self.repository("foreign")
        checkout = self.worktree("foreign-task", foreign)
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        self.start("foreign-task", checkout, "src/managed.txt", repo=foreign)
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_worker_launched_in_another_checkout_is_not_covered(self):
        store = self.start("manual", self.manual, "src/manual.txt")
        second = self.worktree("second")
        launch = dict(id="writer", role="worker", phase="start", cwd=str(second))
        store.append(dict(type="progress", task_id="manual", attempt_id="manual-attempt-1", message="Started",
                          launch=launch))
        self.assertIn(self.undeclared(checkout=second), self.admission("src/managed.txt"))

    def test_restarted_controller_reads_the_same_declaration(self):
        self.start("manual", self.manual, "src/manual.txt")
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        restarted = self.controller()
        self.assertEqual(restarted.state["leases"]["managed-job"]["write_scope"], ["src/managed.txt"])
        self.assertIn("overlapping Git write scope src/manual.txt held by manual",
                      self.admission("src/manual.txt", name="later-job"))


class DeclarationTests(WriteScopeFixture):
    def test_open_run_declares_later_and_previews_by_default(self):
        store = self.start("manual", self.manual)
        before = store.journal.read_bytes()
        preview = self.declare("manual", "src/manual.txt", options=())
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("--apply", preview.stdout)
        self.assertEqual(store.journal.read_bytes(), before)
        self.assertEqual(self.admission("src/managed.txt"), self.undeclared())
        self.assert_declared("manual", "src/manual.txt")
        self.assertEqual(self.admission("src/managed.txt"), "")

    def test_declaration_does_not_acknowledge_the_exit_of_the_worker(self):
        store = self.start("manual", self.manual)
        write_heartbeat(store, "manual-attempt-1", task_id="manual", runtime="codex", exit_code=3)
        exited, = stalled_attempts(store)
        self.assertEqual(exited["kind"], "exited")
        self.assert_declared("manual", "src/manual.txt")
        self.assertEqual([attempt["kind"] for attempt in stalled_attempts(store)], ["exited"])
        note = self.run_command([sys.executable, str(KIT / "df-note"), "manual", "Report collected"])
        self.assertEqual(note.returncode, 0, note.stderr)
        self.assertEqual(stalled_attempts(store), [])

    def test_only_the_newest_declaration_counts(self):
        self.start("manual", self.manual, "src")
        self.assert_declared("manual", "src/manual.txt")
        self.assertEqual(self.admission("src/managed.txt"), "")
        self.assert_declared("manual", "src/manual.txt", "src/managed.txt")
        self.assertIn("overlapping Git write scope src/managed.txt", self.admission("src/managed.txt"))

    def test_widening_over_a_flow_lease_is_refused_and_the_old_scope_stays(self):
        self.start("manual", self.manual, "src/manual.txt")
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        self.assert_declaration_refused("overlapping Git write scope src held by lane/managed-job", "manual", "src")
        self.assert_declared("manual", "src/manual.txt", "other.txt")
        self.assertIn("overlapping Git write scope other.txt", self.admission("other.txt", name="later-job"))

    def test_open_run_that_overlaps_a_flow_lease_stays_undeclared(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        store = RunStore(self.docs / "2026-01-01-manual-factory" / "run")
        (store.root.parent / "handoffs").mkdir(parents=True)
        delivery = dict(adapter="git", source=str(self.manual), destination=str(self.repo), branch="task/manual",
                        target_branch="main", expected_base=self.git(self.repo, "rev-parse", "HEAD"))
        store.append(dict(type="init", project=dict(
            id="manual", name="manual", outcome="Fixture", revision="1", inputs={}, scope="local", budget={},
            approval_policy="explicit", project_group=dict(id="manual-group", name="manual-group"),
            tasks=[dict(id="manual", depends_on=[], checks=["test"], workspace=str(self.manual), artifacts=["."],
                        delivery=delivery)])))
        store.append(dict(type="claim", task_id="manual", attempt_id="manual-attempt-1", worker="fixture"))
        self.registry.register(store.root)
        self.assert_declaration_refused("held by lane/managed-job", "manual", "src")
        self.assertEqual(self.admission("other.txt", name="later-job"), self.undeclared())

    def test_declaration_over_another_declared_run_is_refused(self):
        second = self.worktree("second")
        self.start("manual", self.manual)
        self.start("second", second)
        self.assert_declared("second", "src/managed.txt")
        self.assert_declaration_refused(f"held by second in {second}", "manual", "src")
        self.assert_declared("manual", "src/manual.txt")

    def test_declaration_that_misses_a_changed_file_is_refused(self):
        self.start("manual", self.manual)
        (self.manual / "other.txt").write_text("changed\n")
        self.assert_declaration_refused("other.txt lies outside", "manual", "src/manual.txt")

    def test_closed_run_cannot_declare(self):
        store = self.start("manual", self.manual)
        store.append(dict(type="cancel", task_id="manual", attempt_id="manual-attempt-1", confirmed_stopped=True))
        self.assert_declaration_refused("no open claim", "manual", "src/manual.txt")

    def test_run_outside_the_catalog_cannot_declare_until_it_is_registered(self):
        store = self.start("manual", self.manual)
        self.registry.unregister(store.root)
        for options in ((), ("--apply",)):
            self.assert_declaration_refused("manual is not in the run catalog", "manual", "src", options=options)
        self.run_printed_command(self.declare("manual", "src").stderr)
        self.assert_declared("manual", "src")
        self.assert_start_refused("held by manual in ", "second", self.worktree("second"), "src/managed.txt")

    def test_options_that_do_not_belong_together_are_refused(self):
        self.start("manual", self.manual)
        self.assertIn("--apply requires --write-scope", self.declare("manual").stderr)
        self.assert_declaration_refused("separately", "manual", "src", options=("--verdict", "accept", "--apply"))


class StartTests(WriteScopeFixture):
    def start_under_lease(self, name):
        return self.run_command([*self.task_command(name, self.managed, group="lane"), "--flow-job", "managed-job"])

    def test_start_is_refused_over_a_flow_lease(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        self.assert_start_refused("overlapping Git write scope src held by lane/managed-job; leave that path out or "
                                  "wait until its owner has ended", "manual", self.manual, "src")
        self.assert_start_refused(
            "undeclared Git write scope of requesting job (declared scope held by lane/managed-job); "
            "declare its files with --write-scope", "manual", self.manual)
        self.start("manual", self.manual, "src/manual.txt")

    def test_unscoped_flow_lease_refuses_only_a_declared_start_and_says_why(self):
        controller = self.controller()
        controller.state["jobs"]["managed-job"] = flow.new_job()
        job = dict(name="managed-job", cwd=str(self.managed), resources={})
        self.assertEqual(controller.worker_admission({"group": "lane"}, job, claim=True), "")
        self.assert_start_refused("undeclared Git write scope of lane/managed-job; that job has no write_scope to "
                                  "compare with, so leave out --write-scope or wait until it has ended",
                                  "manual", self.manual, "src/manual.txt")
        self.start("manual", self.manual)

    def test_unusable_declaration_is_refused_with_its_run_and_the_replacement(self):
        store = self.start("second", self.worktree("second"))
        store.append(dict(type="progress", task_id="second", attempt_id="second-attempt-1", message="By hand",
                          write_scope="src"))
        self.assert_start_refused("second in ", "manual", self.manual, "other.txt")
        self.assert_start_refused("replace it with `df-note second REASON --write-scope PATH --apply`",
                                  "manual", self.manual, "other.txt")
        self.assert_declared("second", "src/managed.txt")
        self.start("manual", self.manual, "other.txt")

    def test_launch_without_its_request_is_refused_with_its_run(self):
        store = self.start("second", self.worktree("second"))
        launch = dict(id="writer", role="worker", phase="start", log=str(self.root / "lost" / "output.txt"))
        store.append(dict(type="progress", task_id="second", attempt_id="second-attempt-1", message="Started",
                          launch=launch))
        self.assert_start_refused(str(store.root), "manual", self.manual, "other.txt")
        self.assert_start_after_printed_command("manual", self.manual, "other.txt")

    def test_start_that_could_not_be_registered_does_not_record_its_declaration(self):
        command = self.task_command("manual", self.manual, "src")
        command.remove("--allow-temp")  # `register` then skips this temporary run.
        result = self.run_command(command)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("manual is not in the run catalog", result.stderr)
        self.assertEqual(self.store("manual").snapshot()["tasks"]["manual"]["status"], "ready")

    def test_unreadable_flow_state_is_refused_with_its_flow(self):
        state = self.registry.root / "flows" / "lane" / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text("{")
        self.assert_start_refused("cannot read the leases of flow lane: ", "manual", self.manual)
        self.assert_start_refused(f"restore {state}", "manual", self.manual)

    def test_start_is_refused_over_a_declared_run(self):
        second = self.worktree("second")
        self.start("manual", self.manual, "src/manual.txt")
        self.assert_start_refused(f"held by manual in {self.manual}", "second", second, "src")
        self.assert_start_refused(f"held by manual in {self.manual}", "second", second)
        self.start("second", second, "src/managed.txt")

    def test_undeclared_runs_still_start_beside_each_other(self):
        self.start("manual", self.manual)
        self.start("second", self.worktree("second"))

    def test_abandoned_run_folder_without_a_journal_does_not_stop_a_start(self):
        (self.docs / "2026-01-01-abandoned-factory").mkdir(parents=True)
        self.start("manual", self.manual, "src/manual.txt")

    def test_malformed_declaration_in_another_repository_does_not_stop_a_start(self):
        foreign = self.repository("foreign")
        store = self.start("foreign-task", self.worktree("foreign-task", foreign), repo=foreign)
        store.append(dict(type="progress", task_id="foreign-task", attempt_id="foreign-task-attempt-1",
                          message="By hand", write_scope="src"))
        self.start("manual", self.manual, "src/manual.txt")

    def test_dry_run_reports_the_conflict(self):
        self.assertEqual(self.admission("src", claim=True), "")
        result = self.run_command([*self.task_command("manual", self.manual, "src/manual.txt"), "--dry-run"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("held by lane/managed-job", result.stderr)

    def test_start_with_an_invalid_or_insufficient_scope_is_refused(self):
        self.assert_start_refused("write_scope path", "manual", self.manual, "../elsewhere")
        (self.manual / "other.txt").write_text("changed\n")
        self.assert_start_refused("cannot prove the write scope of manual: other.txt lies outside the declared scope; "
                                  f"correct the scope or the checkout {self.manual}", "manual", self.manual, "src")

    def test_flow_launch_is_covered_by_its_own_lease(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        self.assert_start_refused("held by lane/managed-job", "managed-job", self.manual, group="lane")
        self.start("managed-job", self.managed, group="lane")

    def test_flow_launch_does_not_need_the_journals_of_other_runs(self):
        other = self.start("manual", self.manual)
        self.assertEqual(self.admission(claim=True), "")
        other.journal.write_text("[{")
        self.assert_start_refused(str(other.root), "by-hand", self.worktree("by-hand"))
        self.start("managed-job", self.managed, group="lane")

    def test_flow_lease_covers_no_second_writer_in_its_checkout(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        first = self.start("managed-job", self.managed, group="lane")
        result = self.start_under_lease("by-hand")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"managed-job already writes in {self.managed}", result.stderr)
        self.assertFalse(list(self.docs.glob("*-by-hand-factory")))
        first.append(dict(type="interrupt", task_id="managed-job", attempt_id="managed-job-attempt-1",
                          confirmed_stopped=True, reason="Stopped"))
        self.assertEqual(self.start_under_lease("by-hand").returncode, 0)

    def test_flow_starts_its_next_attempt_once_the_end_of_the_first_worker_is_recorded(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        first = self.start("managed-job", self.managed, group="lane")
        event = dict(type="progress", task_id="managed-job", attempt_id="managed-job-attempt-1")
        launch = dict(id="worker", role="worker", cwd=str(self.managed))
        first.append(event | dict(message="Started", launch=launch | dict(phase="start")))
        self.assertNotEqual(self.start_under_lease("managed-job-retry-2").returncode, 0)
        ended = dict(phase="end", outcome="exited", exit_code=1, seconds=1)
        first.append(event | dict(message="Ended", launch=launch | ended))
        self.assertTrue(first.snapshot()["tasks"]["managed-job"]["writer_pending"])
        result = self.start_under_lease("managed-job-retry-2")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_damaged_journal_of_the_leased_checkout_stops_a_flow_launch_until_it_is_unregistered(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        first = self.start("managed-job", self.managed, group="lane")
        first.journal.write_text("[{")
        result = self.start_under_lease("managed-job-retry-2")
        self.assertIn(str(first.root), result.stderr)
        self.run_printed_command(result.stderr)
        self.assertEqual(self.start_under_lease("managed-job-retry-2").returncode, 0)

    def test_flow_launch_under_a_manifest_alias_is_covered_by_its_own_lease(self):
        alias = "named-first-run"
        self.assertEqual(self.admission("src/managed.txt", claim=True, run_name=alias), "")
        job = dict(name="managed-job", run_name=alias, cwd=str(self.managed), brief=str(self.brief),
                   destination=str(self.repo), target="main", outcome="Fixture outcome.")
        command = df_actions._worker_command({"group": "lane"}, job, alias, "gpt-6.2-sol")
        self.assertEqual(Path(command[1]), KIT / "df-task")
        command[1] = str(self.kit / "df-task")
        command[command.index("--detach")] = "--foreground"
        result = self.run_command([*command, "--allow-temp"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.store(alias).snapshot()["tasks"][alias]["status"], "running")

    def test_alias_launch_is_not_covered_by_the_lease_of_another_job(self):
        self.assertEqual(self.admission("src/managed.txt", claim=True), "")
        command = self.task_command("named-first-run", self.managed, group="lane")
        result = self.run_command([*command, "--flow-job", "other-job"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("held by lane/managed-job", result.stderr)

    def test_two_overlapping_starts_at_once_have_one_winner(self):
        second = self.worktree("second")
        contenders = (("manual", self.manual, "src"), ("second", second, "src/managed.txt"))
        with self.registry.locked():
            processes = [subprocess.Popen(self.task_command(*contender), cwd=self.root, text=True,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) for contender in contenders]
            # Both have passed their first check once their runs are initialized. The claims wait for the lock.
            deadline = time.monotonic() + 30
            while len(list(self.docs.glob("*-factory/run/events.json"))) < 2 and time.monotonic() < deadline:
                os.sched_yield()
        errors = [process.communicate(timeout=60)[1] for process in processes]
        self.assertEqual(sorted(process.returncode for process in processes), [0, 1], errors)
        claimed = [name for name, _, _ in contenders
                   if self.store(name).snapshot()["tasks"][name]["status"] == "running"]
        self.assertEqual(len(claimed), 1)
        self.assertIn("overlapping Git write scope", "".join(errors))

    def test_check_and_record_share_the_scheduler_locks(self):
        self.start("manual", self.manual)
        folder = self.store("manual").root.parent
        writer = df_write_scope.open_writer(folder, "manual", "manual-attempt-1", ["src/manual.txt"])
        with df_write_scope.admitted(self.registry, writer):
            for path, flags in ((self.registry.root / "registry.lock", os.O_RDWR),
                                (self.registry.root / "flows", os.O_RDONLY | os.O_DIRECTORY)):
                descriptor = os.open(path, flags)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(descriptor)

    def test_claim_keeps_its_handoff_file(self):
        store = self.start("manual", self.manual, "src/manual.txt")
        handoff, = (store.root.parent / "handoffs").glob("*.json")
        self.assertEqual(handoff.name, "01-claim.json")
        self.assertEqual(json.loads(handoff.read_text())["write_scope"], ["src/manual.txt"])


class OtherRepositoryTests(WriteScopeFixture):
    """What the registration of a run in another repository settles when its files no longer can."""

    def setUp(self):
        super().setUp()
        self.foreign = self.repository("foreign")
        self.foreign_checkout = self.worktree("foreign-task", self.foreign)
        self.foreign_store = self.start("foreign-task", self.foreign_checkout, "src", repo=self.foreign)

    def forget_registered_repository(self):
        records = self.registry.records()
        del records[0]["task_scope"]
        self.registry.write(records)

    def test_damaged_journal_stops_neither_a_start_nor_an_unscoped_flow_job(self):
        self.foreign_store.journal.write_text("[{")
        self.assertEqual(self.undeclared_admission(), "")
        self.start("manual", self.manual, "src/manual.txt")

    def test_damaged_journal_still_holds_back_a_scoped_flow_job(self):
        self.foreign_store.journal.write_text("[{")
        self.assertIn(f"waiting for journal write scope ownership (cannot determine pool occupancy for "
                      f"{self.foreign_store.root}", self.admission("src/managed.txt"))

    def test_vanished_checkout_does_not_stop_a_start(self):
        self.git(self.foreign, "worktree", "remove", "--force", str(self.foreign_checkout))
        self.start("manual", self.manual, "src/manual.txt")
        self.start("second", self.worktree("second"), "src/managed.txt")

    def test_vanished_checkout_holds_back_scoped_flow_jobs_only(self):
        self.git(self.foreign, "worktree", "remove", "--force", str(self.foreign_checkout))
        wait = f"waiting for Git write scope ownership of foreign-task in {self.foreign_checkout} " \
               "(repository unavailable)"
        self.assertEqual(self.admission("src/managed.txt"), wait)
        self.forget_registered_repository()
        self.assertEqual(self.admission("src/managed.txt"), wait)
        self.assertEqual(self.undeclared_admission(), "")

    def test_vanished_checkout_of_an_unknown_repository_stops_a_start_until_it_is_unregistered(self):
        self.forget_registered_repository()
        self.foreign_checkout.rename(self.root / "moved")
        for scope in ((), ("other.txt",)):
            self.assert_start_refused(f"foreign-task in {self.foreign_checkout}", "manual", self.manual, *scope)
        self.assert_start_after_printed_command("manual", self.manual, "other.txt")

    def test_damaged_journal_of_an_unknown_repository_stops_a_start(self):
        self.forget_registered_repository()
        self.foreign_store.journal.write_text("[{")
        self.assert_start_after_printed_command("manual", self.manual, "other.txt")

    def test_damaged_journal_of_this_repository_stops_a_start(self):
        store = self.start("manual", self.manual, "src/manual.txt")
        second = self.worktree("second")
        for damage in ("[{", '["no event"]'):
            store.journal.write_text(damage)
            self.assert_start_refused(str(store.root), "second", second, "other.txt")
        self.assert_start_after_printed_command("second", second, "other.txt")

    def test_vanished_checkout_of_this_repository_is_compared_by_its_declared_files(self):
        self.start("manual", self.manual, "src/manual.txt")
        self.manual.rename(self.root / "moved")
        second = self.worktree("second")
        self.assert_start_refused(f"overlapping Git write scope src held by manual in {self.manual}",
                                  "second", second, "src")
        self.start("second", second, "src/managed.txt")

    def test_registration_under_the_former_path_of_a_repository_settles_nothing(self):
        self.start("manual", self.manual, "src/manual.txt")
        moved = self.root / "moved-repo"
        self.repo.rename(moved)
        self.git(moved, "worktree", "repair", str(self.manual), str(self.managed))
        self.assert_start_refused(f"overlapping Git write scope src held by manual in {self.manual}",
                                  "second", self.worktree("second", moved), "src", repo=moved)


class LockOrderTests(WriteScopeFixture):
    """Recording a launch start and applying a declaration on the same run must both finish."""
    TIME_LIMIT = 30

    def setUp(self):
        super().setUp()
        self.folder = self.start("manual", self.manual).root.parent
        self.record_lock = self.folder / "handoffs" / ".record.lock"
        self.catalog_lock = self.registry.root / "registry.lock"
        self.flow_lock = self.registry.root / "flows"

    def background(self, command):
        process = subprocess.Popen(command, cwd=self.root, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()

    def launch_start(self):
        """Record a worker start exactly as df-launch, through `df.record` and `dark_factory record`."""
        launch = dict(id="worker", role="worker", phase="start", cwd=str(self.manual))
        event = dict(type="progress", task_id="manual", attempt_id="manual-attempt-1", message="Started", launch=launch)
        return self.background([sys.executable, "-c", "import json, sys; from pathlib import Path; "
                                f"sys.path.insert(0, {str(KIT)!r}); import df_common as df; "
                                "df.record(Path(sys.argv[1]), 'launch-start', json.loads(sys.argv[2]))",
                                str(self.folder), json.dumps(event)])

    def declaration(self):
        return self.background(self.declare_command("manual", "src/manual.txt"))

    def wait_for_blocked_requests(self, count):
        """Return once the kernel lists this many blocked requests on the three locks together."""
        inodes = {path.stat().st_ino for path in (self.record_lock, self.catalog_lock, self.flow_lock)}
        deadline = time.monotonic() + self.TIME_LIMIT
        while time.monotonic() < deadline:
            requests = [line.split() for line in Path("/proc/locks").read_text().splitlines() if " -> " in line]
            if sum(int(fields[6].rsplit(":", 1)[1]) in inodes for fields in requests) >= count:
                return
            time.sleep(0.01)
        self.fail(f"fewer than {count} processes wait for a lock")

    def assert_both_recorded(self, *processes):
        for process in processes:
            try:
                _, errors = process.communicate(timeout=self.TIME_LIMIT)
            except subprocess.TimeoutExpired:
                self.fail("deadlock: the launch start and the declaration wait for each other")
            self.assertEqual(process.returncode, 0, errors)
        events = self.store("manual").snapshot()["events"]
        self.assertEqual(sum("write_scope" in event for event in events), 1)
        self.assertEqual(sum("launch" in event for event in events), 1)

    def test_launch_start_that_follows_a_declaration(self):
        with flow.flow_state_lock(self.flow_lock):
            declaration = self.declaration()
            self.wait_for_blocked_requests(1)
            launch = self.launch_start()
            self.wait_for_blocked_requests(2)
        self.assert_both_recorded(declaration, launch)

    def test_declaration_that_follows_a_launch_start(self):
        with self.registry.locked():
            launch = self.launch_start()
            self.wait_for_blocked_requests(1)
            declaration = self.declaration()
            self.wait_for_blocked_requests(2)
        self.assert_both_recorded(launch, declaration)


if __name__ == "__main__":
    unittest.main()
