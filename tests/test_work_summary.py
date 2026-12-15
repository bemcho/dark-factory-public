import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dark_factory.current_jobs import completed_jobs, current_jobs
from dark_factory.promotion import _git
from dark_factory.queue_lanes import CHECKS_ONLY_MARKER
from dark_factory.registry import run_identity
from dark_factory.work_summary import commit_page, rework_reasons, task_summary


class FeedbackTests(unittest.TestCase):
    def test_review_persists_through_new_attempt_until_accepted(self):
        review = {"decision": "reject", "reviewer": "Iris", "checks": {"walk": "fail"},
                  "note": "The left foot slides", "timestamp": "t1", "reference": "walk.mp4"}
        retry = {}
        task = {"status": "running", "attempts": [{"review": review}, retry]}
        issue, = rework_reasons(task)
        self.assertEqual((issue["reason"], issue["actor"], issue["reference"]),
                         ("The left foot slides", "Iris", "walk.mp4"))
        del review["note"]
        self.assertIn("walk", rework_reasons(task)[0]["reason"])
        retry["review"] = dict(review, decision="accept")
        self.assertEqual(rework_reasons(task), [])

    def test_completed_file_delivery_keeps_evidence_and_current_feedback(self):
        candidate = {"identity": "artifact", "evidence": [
            {"check_id": "layout", "method": "visual review", "result": "pass"}]}
        verdict = {"verdict": "needs-rework", "identity": "artifact", "notes": "Wrong caption",
                   "promoted_identity": "receipt", "timestamp": "t2"}
        result = {"identity": "artifact", "result": "fail", "check_id": "accuracy",
                  "promoted_identity": "receipt", "actor": "Lee", "timestamp": "t3",
                  "notes": "Wrong total", "reference": "table.txt"}
        attempt = {"candidate": candidate, "operator_verdicts": [verdict], "qa": [{"result": result}]}
        task = {"status": "delivered", "receipt": {"promoted_identity": "receipt"},
                "attempts": [attempt], "spec": {"delivery": {"adapter": "files"}}}
        summary = task_summary(task, "t1")
        self.assertEqual([item["reason"] for item in summary["rework"]], ["Wrong caption", "Wrong total"])
        self.assertEqual(summary["completed"], {"adapter": "files", "time": "t1", "identity": "receipt",
                         "checks": [{"name": "layout", "method": "visual review"}]})
        attempt["operator_verdicts"].append(dict(verdict, verdict="ok"))
        attempt["qa"].append({"result": dict(result, result="pass")})
        self.assertEqual(rework_reasons(task), [])
        task["status"] = "cancelled"
        self.assertNotIn("completed", task_summary(task, None))


class LiveJobsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Factory")
        self.git("config", "user.email", "factory@example.invalid")
        self.base = self.commit("Base")
        self.delivery = {"destination": str(self.repo), "target_branch": "main", "expected_base": self.base}
        self.queue = self.repo / "queue"
        self.state_home = self.repo / "state"
        env = patch.dict(os.environ, XDG_STATE_HOME=str(self.state_home))
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, title):
        self.git("commit", "--allow-empty", "-m", title)
        return self.git("rev-parse", "HEAD")

    def test_current_jobs_match_each_pin_and_exclude_stale_workers(self):
        common = str(self.repo / ".git")
        units = set()
        def job(digit, revision, kind, state, live=True):
            ident = digit * 32
            unit = "roadside-queue-" + ident + ".service"
            path = self.queue / ident
            path.mkdir(parents=True)
            (path / "job.json").write_text(json.dumps(dict(id=ident, unit=unit, common=common,
                revision=revision, state=state, kind=kind)))
            if live:
                units.add(unit)

        self.git("switch", "-c", "a")
        first = self.commit("First part")
        self.git("switch", "-c", "bulk")
        self.git("switch", "-c", "b", "main")
        second = self.commit("Second task")
        self.git("switch", "bulk")
        self.git("merge", "--no-ff", "b", "-m", "Bulk")
        bulk = self.git("rev-parse", "HEAD")
        self.git("switch", "a")
        latest = self.commit("Finished first task")
        self.git("switch", "-c", "c", "main")
        unrelated = self.commit("Unrelated")
        def task(branch, candidate):
            return dict(id=branch, name=branch, status="running",
                        git=dict(self.delivery, branch=branch, candidate=candidate))
        tasks = [task("a", latest), task("b", second), task("c", unrelated)]
        contributors = {"/root/first": {"model": "Model A", "reasoning_effort": "high"},
                        "/root/second": {"model": "Model B", "reasoning_effort": "medium"}}
        tasks[0]["contributors"] = contributors
        catalog = {"runs": [{"id": "run", "tasks": tasks}]}
        job("1", bulk, "gate", "running")
        job("2", first, "walk", "walking")
        job("3", unrelated, "walk", "walking", live=False)
        job("4", unrelated, "walk", "queued")
        job("5", unrelated, "build", "passed")
        view = current_jobs(catalog, self.queue, lambda: units)
        build, = view["build"]
        playtest, = view["playtest"]
        self.assertEqual(build["tasks"], [])
        self.assertEqual([(t["task"], t["kind"], t["commit"]) for t in build["inherited_tasks"]],
                         [("a", "Earlier task revision", first), ("b", "Candidate", second)])
        self.assertEqual(playtest["tasks"], [])
        self.assertEqual([t["task"] for t in playtest["inherited_tasks"]], ["a"])
        self.assertEqual(build["inherited_tasks"][0]["contributors"], contributors)
        self.assertEqual(build["inherited_tasks"][1]["contributors"], {})
        self.assertEqual(playtest["inherited_tasks"][0]["contributors"], contributors)
        waiting, = view["waiting"]
        self.assertEqual([t["task"] for t in waiting["tasks"]], ["c"])
        self.assertEqual(waiting["inherited_tasks"], [])
        self.assertEqual((build["revision"], playtest["revision"]), (bulk, first))
        self.git("switch", "main")
        self.git("merge", "--no-ff", "a", "-m", "Deliver first task")
        tasks[0].update(status="delivered", completed={"identity": self.git("rev-parse", "HEAD")})
        self.git("branch", "-d", "a")
        retired = current_jobs(catalog, self.queue, lambda: units)
        item, = retired["playtest"][0]["inherited_tasks"]
        self.assertEqual((item["kind"], item["commit"]), ("Earlier task revision", first))
        job("6", tasks[0]["completed"]["identity"], "gate", "running")
        integrated = current_jobs(catalog, self.queue, lambda: units)["build"][-1]
        self.assertEqual(integrated["tasks"][0]["kind"], "Delivered in this revision")

    def test_monitor_groups_live_and_waiting_jobs_across_homes(self):
        default = self.repo / "roadside-queue"
        second = self.repo / "roadside-queue-b"
        reserved = self.repo / "roadside-queue-e"
        second.mkdir()
        (second / "lane.lock").touch()
        reserved.mkdir(mode=0o700)
        (reserved / "lane.lock").touch(mode=0o600)
        (reserved / CHECKS_ONLY_MARKER).touch(mode=0o600)
        units = set()
        for digit, home, state in [("1", default, "running"), ("2", second, "walking"),
                                   ("3", second, "queued"), ("4", default, "queued"),
                                   ("5", reserved, "queued")]:
            ident = digit * 32
            unit = f"roadside-queue-{ident}.service"
            units.add(unit)
            folder = home / ident
            folder.mkdir(parents=True)
            data = dict(id=ident, common=str(self.repo / ".git"), state=state, unit=unit,
                        kind="walk" if digit == "2" else "check", revision=self.base)
            if digit == "1":
                data["execution_home"] = str(reserved)
            (folder / "job.json").write_text(json.dumps(data))
        view = current_jobs({"runs": []}, second, lambda: units)
        self.assertEqual([job["lane"] for job in view["build"]], ["e"])
        self.assertEqual([job["lane"] for job in view["playtest"]], ["b"])
        self.assertEqual([(job["lane"], job["id"]) for job in view["waiting"]],
                         [("a", "4" * 32), ("b", "3" * 32), ("e", "5" * 32)])

    def test_waiting_jobs_reuse_pinned_git_walks_and_refresh_moving_refs(self):
        self.git("switch", "-c", "a")
        first = self.commit("First task tip")
        units = set()
        for digit in "12345":
            ident = digit * 32
            unit = f"roadside-queue-{ident}.service"
            units.add(unit)
            folder = self.queue / ident
            folder.mkdir(parents=True)
            (folder / "job.json").write_text(json.dumps(dict(id=ident, unit=unit,
                common=str(self.repo / ".git"), revision=first, state="queued", kind="check")))
        task = dict(id="a", name="a", status="running",
                    git=dict(self.delivery, branch="a", candidate=None))
        catalog = {"runs": [{"id": "run", "tasks": [task]}]}
        with patch("dark_factory.current_jobs._git", wraps=_git) as git:
            for revision_type, expected_walks in (("Task branch", 1), ("Task branch", 0),
                                                  ("Earlier task revision", 1)):
                git.reset_mock()
                view = current_jobs(catalog, self.queue, lambda: units)
                self.assertEqual(len(view["waiting"]), 5)
                lane = "tasks" if revision_type == "Task branch" else "inherited_tasks"
                for job in view["waiting"]:
                    match, = job[lane]
                    self.assertEqual((match["kind"], match["commit"]), (revision_type, first))
                self.assertEqual(sum(call.args[1] == "for-each-ref" for call in git.call_args_list), 1)
                self.assertEqual(sum("--first-parent" in call.args for call in git.call_args_list), expected_walks)
                if expected_walks == 0:
                    self.commit("New task tip")
            self.git("branch", "-f", "main", first)
            git.reset_mock()
            view = current_jobs(catalog, self.queue, lambda: units)
            self.assertTrue(all(not job["tasks"] and not job["inherited_tasks"] for job in view["waiting"]))
            self.assertFalse(any("--first-parent" in call.args for call in git.call_args_list))

    def test_flow_owners_follow_the_batch_pin_across_queue_states(self):
        self.git("switch", "-c", "old-branch")
        old = self.commit("Older inherited branch")
        self.git("switch", "-c", "integration")
        pinned = self.commit("Integration pin")
        task = dict(id="old-branch", name="Old branch", status="running",
                    git=dict(self.delivery, branch="old-branch", candidate=None))
        member = dict(task, id="demo-start-retry-2", name="Demo City", git=dict(task["git"], candidate=old))
        run = dict(id="game", project_group={"id": "demogame"}, tasks=[task, member])
        other = dict(run, id="other", project_group={"id": "other"})
        catalog = {"runs": [run, other]}
        ident = "5" * 32
        unit = f"roadside-queue-{ident}.service"
        path = self.queue / ident / "job.json"
        path.parent.mkdir(parents=True)
        job = dict(id=ident, unit=unit, common=str(self.repo / ".git"), revision=pinned)
        pin = dict(phase="verifying", job_id=ident, revision=pinned, run_name="demo-start-retry-2")
        jobs = {"demo-start": pin, "roundtrip": {"phase": "verify", "revision": old},
                "past": dict(pin, phase="verified"), "wrong-revision": dict(pin, revision=old)}
        stage_batch = dict(members=["demo-start", "roundtrip"], head=pinned, merged=2)
        folder = self.state_home / "dark-factory" / "flows"
        state = folder / "demogame" / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps(dict(group="demogame", jobs=jobs, stage_owner="demo-start",
                                         stage_batch=stage_batch, history='x' * (1024 * 1024))))
        wrong_project = folder / "other" / "state.json"
        wrong_project.parent.mkdir()
        wrong_project.write_text(json.dumps(dict(group="other", jobs={"foreign": pin})))
        for lane, operation, status, extra in [
                ("waiting", "test", "queued", {}), ("build", "test", "running", {}),
                ("playtest", "verify", "running", {"phases": {"verify": {"run": ["bash walk.sh"]}}})]:
            with self.subTest(lane=lane):
                path.write_text(json.dumps(dict(job, kind=operation, state=status) | extra))
                view = current_jobs(catalog, self.queue, lambda: {unit}, run_id="game")
                summary, = view[lane]
                self.assertEqual(summary["flow_task"], "demo-start")
                self.assertEqual([(row["name"], row.get("task"), row.get("run"), row["kind"])
                                  for row in summary["tasks"]], [
                    ("demo-start", "demo-start-retry-2", "game", "DF batch member"),
                    ("roundtrip", None, None, "DF batch member")])
                self.assertEqual([(row["task"], row["kind"]) for row in summary["inherited_tasks"]],
                                 [("old-branch", "Task branch")])
        for invalid_batch in (dict(stage_batch, merged=1), dict(stage_batch, head=old)):
            state.write_text(json.dumps(dict(group="demogame", jobs=jobs, stage_owner="demo-start",
                                             stage_batch=invalid_batch)))
            summary, = current_jobs(catalog, self.queue, lambda: {unit}, run_id="game")["playtest"]
            self.assertEqual([(row["name"], row["kind"]) for row in summary["tasks"]],
                             [("demo-start", "DF task")])
        pin["revision"] = old
        state.write_text(json.dumps(dict(group="demogame", jobs=jobs)))
        summary, = current_jobs(catalog, self.queue, lambda: {unit}, run_id="game")["playtest"]
        self.assertNotIn("flow_task", summary)
        self.assertEqual(summary["tasks"], [])
        self.assertFalse(current_jobs(catalog, self.queue, lambda: set(), run_id="game")["playtest"])

    def test_standalone_task_link_takes_precedence_and_stays_in_its_project(self):
        pinned = self.commit("Pinned revision")
        owner_dir = self.repo / "run"
        owner_run = run_identity(owner_dir)
        task = dict(id="owner", name="Owner", status="running",
                    git=dict(self.delivery, branch="owner", candidate=None))
        exact = dict(task, id="same-revision", git=dict(task["git"], candidate=pinned))
        catalog = {"runs": [{"id": owner_run, "project_group": {"id": "game"}, "tasks": [task, exact]},
                            {"id": "other", "project_group": {"id": "other"}, "tasks": [exact]}]}
        ident = "5" * 32
        unit = f"roadside-queue-{ident}.service"
        path = self.queue / ident / "job.json"
        path.parent.mkdir(parents=True)
        link = dict(run_dir=str(owner_dir), task_id="owner", attempt_id="owner-attempt-1")
        path.write_text(json.dumps(dict(id=ident, unit=unit, common=str(self.repo / ".git"),
                                        revision=pinned, state="running", kind="check", task_link=link)))
        summary, = current_jobs(catalog, self.queue, lambda: {unit}, run_id=owner_run)["build"]
        self.assertEqual([(row["task"], row["run"]) for row in summary["tasks"]], [("owner", owner_run)])
        self.assertEqual([row["task"] for row in summary["inherited_tasks"]], ["same-revision"])
        self.assertEqual(current_jobs(catalog, self.queue, lambda: {unit}, run_id="other")["build"], [])

    def test_verify_walk_shows_live_and_last_playtest(self):
        ident = "5" * 32
        unit = f"roadside-queue-{ident}.service"
        folder = self.queue / ident
        folder.mkdir(parents=True)
        job = dict(id=ident, common=str(self.repo / ".git"), state="running", unit=unit,
                   kind="verify", revision=self.base, phases={"verify": {"run": ["bash walk.sh"]}})
        path = folder / "job.json"
        path.write_text(json.dumps(job))
        view = current_jobs({"runs": []}, self.queue, lambda: {unit})
        self.assertEqual(view["build"], [])
        self.assertEqual(view["playtest"][0]["id"], ident)
        path.write_text(json.dumps(job | dict(state="passed", ended=123)))
        view = current_jobs({"runs": []}, self.queue, lambda: set())
        self.assertEqual(view["latest"]["playtest"]["id"], ident)

    def test_isolated_verify_switches_from_build_to_playtest(self):
        ident = "5" * 32
        unit = f"roadside-queue-{ident}.service"
        path = self.queue / ident / "job.json"
        path.parent.mkdir(parents=True)
        job = dict(id=ident, common=str(self.repo / ".git"), state="running", unit=unit,
                   kind="verify", revision=self.base, driver="commands", isolated_walks=True)
        for command in ("bash walk.sh", "bash run-scene"):
            verify = dict(needs="build", run=[command], walk_groups=[[0, 0]], gpu_target=90, walk_slots=1)
            for flags, lane, other in [({}, "build", "playtest"),
                                       ({"playtest_active": False}, "build", "playtest"),
                                       ({"playtest_active": True}, "playtest", "build")]:
                with self.subTest(command=command, flags=flags):
                    path.write_text(json.dumps(dict(job, phases={"verify": verify}) | flags))
                    view = current_jobs({"runs": []}, self.queue, lambda: {unit})
                    self.assertEqual([(row["id"], row["operation"]) for row in view[lane]], [(ident, "verify")])
                    self.assertEqual(view[other], [])

    def test_same_physical_lane_shows_build_and_all_isolated_walks(self):
        branch = "integration-agent1"
        self.git("branch", branch)
        catalog = {"runs": [self.binary_run()]}
        units = set()
        for digit, kind in [("1", "build"), ("2", "verify"), ("3", "verify")]:
            unit = f"roadside-queue-{digit * 32}.service"
            units.add(unit)
            extra = dict(isolated_walks=True, playtest_active=True) if kind == "verify" else {}
            self.binary_job(digit, None, state="running", unit=unit, kind=kind,
                            checkout_branch=branch, resource_group="demogame-agent1", **extra)

        global_view = current_jobs(catalog, self.queue, lambda: units)
        project_view = current_jobs(catalog, self.queue, lambda: units, run_id="game")
        panel, = project_view["lanes"]
        self.assertEqual(panel["branch"], branch)
        self.assertEqual(project_view["build"] + project_view["playtest"], [])
        for view in (global_view, panel):
            self.assertEqual([(row["id"], row["lane"]) for row in view["build"]], [("1" * 32, "a")])
            self.assertEqual([(row["id"], row["lane"]) for row in view["playtest"]],
                             [("2" * 32, "a"), ("3" * 32, "a")])

    def test_idle_lanes_keep_last_successful_artifacts_by_finish_time(self):
        for idx, kind, ended, extra in [
                (1, "walk", 10, {"walk_output": "walk", "binary_sha256": "sha"}),
                (2, "build", 20, {"binary_sha256": "sha"}),
                (3, "gate", 30, {}),
                (4, "walk", 40, {"state": "failed", "walk_output": "incomplete"})]:
            ident = str(idx) * 32
            folder = self.queue / ident
            folder.mkdir(parents=True)
            data = dict(id=ident, common=str(self.repo / ".git"), state="passed",
                        kind=kind, ended=ended, revision=self.base)
            (folder / "job.json").write_text(json.dumps(data | extra))
        view = current_jobs({"runs": []}, self.queue, lambda: set())
        self.assertEqual(view["build"], [])
        self.assertEqual(view["playtest"], [])
        self.assertEqual(view["latest"]["build"]["id"], "2" * 32)
        self.assertEqual(view["latest"]["playtest"]["id"], "1" * 32)

    def binary_run(self, ident="game", repo=None, group="demogame"):
        return {"id": ident, "project_group": {"id": group, "name": "DemoGame"}, "tasks": [
            {"status": "ready", "git": {"destination": str(repo or self.repo)}}]}

    def binary_job(self, digit, ended, *, repo=None, home=None, keep=None, **fields):
        folder = (home or self.queue) / (digit * 32)
        folder.mkdir(parents=True)
        if keep is None:
            keep = ["target/playtest/demo-headless", "target/playtest/demogame"]
        data = dict(id=folder.name, common=str((repo or self.repo) / ".git"), revision=self.base,
                    state="passed", ended=ended, kind="build", driver="commands",
                    phases={"build": {"keep": keep, "run": ["unexpected command from metadata"]}})
        (folder / "job.json").write_text(json.dumps(data | fields))
        return folder / "out/target/playtest/demogame"

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture binary")
        path.chmod(0o755)

    def test_numbered_assignment_routes_manual_checks_but_keeps_shared_builds(self):
        from dark_factory.registry import project_lanes

        for number in [1, 2]:
            self.git("branch", f"integration-agent{number}")
        manual = self.binary_run(run_identity(self.repo))
        manual["tasks"][0].update(id="manual", agent_id=2, name="Manual")
        manual["tasks"][0]["git"]["target_branch"] = "main"
        managed = self.binary_run("managed", group="demogame-agent1")
        managed["tasks"][0].update(id="managed", name="Managed")
        managed["tasks"][0]["git"]["target_branch"] = "integration-agent1"
        unrelated = self.binary_run("other", group="demogame-agent3")
        rows = list(project_lanes([manual, managed, unrelated]))
        self.assertEqual(rows[1]["project_group"], manual["project_group"])
        self.assertEqual(rows[1]["flow_group"], "demogame-agent1")
        self.assertEqual(rows[2], unrelated)
        link = dict(run_dir=str(self.repo), task_id="manual")
        units = set()
        for digit, branch in [("1", "task/manual"), ("2", "integration")]:
            unit = "roadside-queue-" + digit * 32 + ".service"
            units.add(unit)
            self.binary_job(digit, None, state="queued", unit=unit, checkout_branch=branch, task_link=link)
        for selected in (manual["id"], "managed"):
            result = current_jobs({"runs": rows}, self.queue, lambda: units, run_id=selected)
            self.assertFalse(result["agent_view"])
            first, second = result["lanes"]
            self.assertEqual(first["runs"], [rows[1]])
            self.assertEqual(second["runs"], [manual])
            self.assertEqual([j["id"] for j in second["waiting"]], ["1" * 32])
            self.assertEqual([j["id"] for j in result["waiting"]], ["2" * 32])

    def test_integration_panels_keep_idle_lanes_and_isolate_receipts(self):
        for number in [10, 2, 1]:
            self.git("branch", f"integration-agent{number}")
        run = self.binary_run("agent", group="demogame-agent1")
        run["tasks"][0]["git"]["target_branch"] = "integration-agent1"
        catalog = {"runs": [self.binary_run(), run]}
        pin = dict(checkout_branch="integration-agent1", resource_group="demogame-agent1")
        self.executable(self.binary_job("1", 10, **pin))
        self.binary_job("2", 12, kind="verify", **pin)
        self.executable(self.binary_job("3", 15, checkout_branch="integration-agent2", resource_group="foreign"))
        unit = "roadside-queue-" + "4" * 32 + ".service"
        self.binary_job("4", None, state="queued", unit=unit,
                        checkout_branch="integration-agent2", resource_group="demogame-agent2")
        with patch("dark_factory.current_jobs.completed_jobs", wraps=completed_jobs) as history:
            result = current_jobs(catalog, self.queue, lambda: {unit}, run_id="game")
            history.assert_called_once()
        self.assertIsNone(result["latest_binary"])
        self.assertEqual(result["waiting"], [])
        first, second, tenth = result["lanes"]
        self.assertEqual([first["label"], second["label"], tenth["label"]], ["Agent 1", "Agent 2", "Agent 10"])
        self.assertEqual(first["runs"], [run])
        self.assertTrue(first["latest_binary"]["verified"])
        self.assertEqual(second["runs"], [])
        self.assertEqual(second["waiting"][0]["id"], "4" * 32)
        self.assertEqual(first["waiting"], [])
        self.assertIsNone(second["latest_binary"])

    def test_lane_latest_binary_uses_a_newer_ungrouped_verify_artifact(self):
        for number in [1, 2]:
            self.git("branch", f"integration-agent{number}")
        pin = dict(checkout_branch="integration-agent2", resource_group="demogame-agent2")
        self.executable(self.binary_job("1", 10, **pin))
        self.binary_job("2", 12, kind="verify", **pin)
        verified = self.binary_job("3", 20, kind="verify", checkout_branch="integration-agent2",
                                   checkout=str(self.repo / "integration-agent2"), revision="3" * 40,
                                   resource_group=None)
        self.executable(verified)
        self.executable(self.binary_job("4", 30, revision="4" * 40, **pin))
        self.executable(self.binary_job("5", 15, revision="3" * 40, checkout_branch="integration",
                                        resource_group="demogame"))
        catalog = {"runs": [self.binary_run()]}

        view = current_jobs(catalog, self.queue, set, run_id="game")
        first, second = view["lanes"]
        self.assertIsNone(first["latest_binary"])
        shared = view["latest_binary"]
        self.assertEqual((shared["id"], shared["verified"]), ("5" * 32, False))
        binary = second["latest_binary"]
        self.assertEqual((shared["ended"], binary["ended"]), (15, 20))
        self.assertEqual((binary["id"], binary["revision"], binary["verified"]), ("3" * 32, "3" * 40, True))
        self.assertEqual(shlex.split(binary["command"])[4:],
                         [str(self.repo / ".git"), "3" * 40, str(verified), "",
                          str(self.repo / "integration-agent2"), str(self.repo)])
        verified.unlink()
        view = current_jobs(catalog, self.queue, set, run_id="game")
        self.assertEqual(view["lanes"][1]["latest_binary"]["id"], "1" * 32)

    def test_lane_latest_binary_uses_original_build_for_a_matching_verify(self):
        self.git("branch", "integration-agent2")
        pin = dict(checkout_branch="integration-agent2", resource_group="demogame-agent2")
        build = self.binary_job("1", 10, **pin)
        verify = self.binary_job("2", 20, kind="verify", **pin)
        self.executable(build)
        self.executable(verify)
        catalog = {"runs": [self.binary_run()]}

        def latest():
            view = current_jobs(catalog, self.queue, set, run_id="game")
            binary = view["lanes"][0]["latest_binary"]
            return binary["id"], binary["verified"]

        self.assertEqual(latest(), ("1" * 32, True))
        build.unlink()
        self.assertEqual(latest(), ("2" * 32, True))

    def test_lane_latest_binary_rejects_conflicting_or_unscoped_artifacts(self):
        for number in [1, 2]:
            self.git("branch", f"integration-agent{number}")
        other = self.repo / "other-repo"
        self.git("clone", "--shared", str(self.repo), str(other))
        run = self.binary_run(run_identity(self.repo))
        run["tasks"][0].update(id="first", name="First")
        run["tasks"][0]["git"]["target_branch"] = "integration-agent1"
        catalog = {"runs": [run]}
        lane = dict(checkout_branch="integration-agent2")
        for digit, fields in [
            ("1", dict(repo=other)),
            ("2", dict(resource_group="demogame-agent1")),
            ("3", dict(resource_group="foreign")),
            ("4", dict(task_link=dict(run_dir=str(self.repo), task_id="first"),
                       resource_group="demogame-agent2")),
            ("5", dict(checkout_branch=None, checkout=str(self.repo / "integration-agent2"))),
            ("6", dict(state="failed")),
            ("7", dict(kind="build")),
        ]:
            self.executable(self.binary_job(digit, 20, **(dict(kind="verify") | lane | fields)))
        escaping = self.binary_job("8", 20, kind="verify", **lane)
        escaping.parent.mkdir(parents=True)
        escaping.symlink_to(self.queue / ("7" * 32) / "out/target/playtest/demogame")

        def assert_no_binaries():
            view = current_jobs(catalog, self.queue, set, run_id=run["id"])
            self.assertIsNone(view["latest_binary"])
            self.assertEqual([row["latest_binary"] for row in view["lanes"]], [None, None])

        assert_no_binaries()
        # A same-project second repository still needs its own exact branch.
        catalog["runs"].append(self.binary_run("second-repo", other))
        assert_no_binaries()
        catalog["runs"].append(self.binary_run("other-project", group="other-project"))
        self.executable(self.binary_job("9", 20, kind="verify", **lane))
        assert_no_binaries()

    def test_shared_dashboard_can_launch_the_only_retained_verify_copy(self):
        catalog = {"runs": [self.binary_run()]}
        self.executable(self.binary_job("1", 10, kind="verify", checkout_branch="integration"))
        binary = current_jobs(catalog, self.queue, set, run_id="game")["latest_binary"]
        self.assertEqual((binary["id"], binary["verified"]), ("1" * 32, True))

    def test_latest_binary_prefers_newest_verified_retained_build_across_lanes(self):
        repo = self.repo / "game's $source"
        self.git("clone", "--shared", str(self.repo), str(repo))
        queue_parent = self.repo / "queue's $state"
        self.queue = queue_parent / "roadside-queue"
        second = queue_parent / "roadside-queue-b"
        second.mkdir(parents=True)
        (second / "lane.lock").touch()
        catalog = {"runs": [self.binary_run(repo=repo, group="game-suite")]}
        old = self.binary_job("1", 10, repo=repo)
        verified = self.binary_job("2", 30, repo=repo, home=second, revision="2" * 40)
        newer = self.binary_job("3", 40, repo=repo, revision="3" * 40)
        failed = self.binary_job("4", 50, repo=repo, state="failed")
        for binary in (old, verified, newer, failed, verified.with_name("demo-headless")):
            self.executable(binary)
        self.binary_job("5", 60, repo=repo, kind="verify")
        self.binary_job("6", 55, repo=repo, kind="verify", revision="2" * 40)
        self.binary_job("7", 70, repo=repo, kind="verify", revision="3" * 40, state="failed")
        build_unit = f"roadside-queue-{'8' * 32}.service"
        playtest_unit = f"roadside-queue-{'9' * 32}.service"
        self.binary_job("8", None, repo=repo, state="running", unit=build_unit)
        self.binary_job("9", None, repo=repo, state="walking", unit=playtest_unit, kind="walk")

        def view():
            return current_jobs(catalog, self.queue, lambda: {build_unit, playtest_unit}, run_id="game")

        jobs = view()
        self.assertTrue(jobs["build"] and jobs["playtest"])
        binary = jobs["latest_binary"]
        self.assertEqual((binary["id"], binary["revision"], binary["verified"]), ("2" * 32, "2" * 40, True))
        self.assertIn('BEVY_ASSET_ROOT="$PWD"', binary["command"])
        self.assertEqual(shlex.split(binary["command"])[4:],
                         [str(repo / ".git"), "2" * 40, str(verified), "", str(repo)])
        verified.unlink()
        self.assertEqual(view()["latest_binary"]["id"], "1" * 32)
        old.unlink()
        fallback = view()["latest_binary"]
        self.assertEqual((fallback["id"], fallback["verified"]), ("3" * 32, False))
        newer.unlink()
        self.assertIsNone(view()["latest_binary"])

    def test_launch_checks_the_leased_executable_against_the_receipt(self):
        payload = b"#!/bin/sh\necho original\n"
        key = "target/playtest/demogame"
        path = self.binary_job("1", 10, executable_sha256={key: hashlib.sha256(payload).hexdigest()})
        self.executable(path)
        path.write_bytes(payload)
        catalog = {"runs": [self.binary_run()]}
        binary = current_jobs(catalog, self.queue, set, run_id="game")["latest_binary"]
        self.assertTrue(binary["digest_available"])
        command = shlex.split(binary["command"])
        self.assertEqual(subprocess.check_output(command, text=True), "original\n")
        path.write_text("#!/bin/sh\necho replaced\n")
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("SHA-256", result.stderr)
        path.unlink()
        for digit, digests in enumerate([None, {}, {key: "corrupt"}], 2):
            self.executable(self.binary_job(str(digit), 20, executable_sha256=digests))
        self.assertIsNone(current_jobs(catalog, self.queue, set, run_id="game")["latest_binary"])

    def test_launch_command_requires_matching_clean_tracked_assets(self):
        checkout = self.repo / "lane's checkout"
        self.git("worktree", "add", "-b", "integration-agent2", str(checkout))
        asset = checkout / "asset.txt"
        asset.write_text("verified assets")
        subprocess.run(["git", "-C", checkout, "add", "asset.txt"], check=True)
        subprocess.run(["git", "-C", checkout, "commit", "-m", "New assets"],
                       check=True, capture_output=True)
        revision = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True).strip()
        artifact = self.binary_job("1", 10, revision=revision, checkout=str(checkout),
                                   checkout_branch="integration-agent2", resource_group="demogame-agent2")
        self.executable(artifact)
        artifact.write_text('#!/bin/sh\nflock -xn -E 42 "$0" true\ntest "$?" -eq 42 || exit 97\n'
                            'cat "$BEVY_ASSET_ROOT/asset.txt"\n')
        view = current_jobs({"runs": [self.binary_run()]}, self.queue, set, run_id="game")
        command = shlex.split(view["lanes"][0]["latest_binary"]["command"])
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (0, "verified assets"))
        asset.write_text("uncommitted assets")
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn(revision, result.stderr)
        subprocess.run(["git", "-C", checkout, "reset", "--hard", self.base],
                       check=True, capture_output=True)
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn(revision, result.stderr)

    def test_reusable_command_follows_verified_lane_with_private_assets(self):
        self.git("branch", "integration-agent2")
        pin = dict(checkout_branch="integration-agent2", resource_group="demogame-agent2")
        asset = self.repo / "asset.txt"
        asset.write_text("first")
        self.git("add", "asset.txt")
        self.git("commit", "-m", "assets")
        first = self.git("rev-parse", "HEAD")
        payload = b'#!/bin/sh\nflock -xn -E 42 "$0" true; test "$?" -eq 42 || exit 97\ncat "$BEVY_ASSET_ROOT/asset.txt"\n'
        digests = {"target/playtest/demogame": hashlib.sha256(payload).hexdigest()}

        def install(digit, revision, **kwargs):
            path = self.binary_job(digit, int(digit), revision=revision, kind="verify",
                                   executable_sha256=digests, **(pin | kwargs))
            self.executable(path)
            path.write_bytes(payload)
            return path

        original = install("1", first)
        asset.write_text("second")
        self.git("commit", "-am", "move on")
        second = self.git("rev-parse", "HEAD")
        install("2", second, state="failed")
        install("3", second, resource_group="another-project")
        install("4", second, checkout_branch="integration-agent3")
        asset.write_text("local edits")
        catalog = {"runs": [self.binary_run()]}
        binary = current_jobs(catalog, self.queue, set, run_id="game")["lanes"][0]["latest_binary"]
        self.assertTrue(binary["reusable"])
        command = shlex.split(binary["command"])
        self.assertNotIn(str(original), command)
        self.assertEqual(subprocess.check_output(command, text=True), "first")
        replacement = install("5", second)
        original.unlink()
        self.assertEqual(subprocess.check_output(command, text=True), "second")
        self.assertEqual(asset.read_text(), "local edits")
        replacement.write_text("#!/bin/sh\necho tampered\n")
        failed = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("SHA-256", failed.stderr)
        replacement.unlink()
        failed = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("No retained verified", failed.stderr)

    def test_latest_binary_verification_requires_the_same_repository_and_project(self):
        other = self.repo / "other-repo"
        self.git("clone", "--shared", str(self.repo), str(other))
        catalog = {"runs": [self.binary_run(), self.binary_run("other-repo", other),
                            self.binary_run("other-project", group="other-project")]}
        ambiguous = self.binary_job("1", 90)
        build = self.binary_job("2", 10, resource_group="demogame")
        foreign = self.binary_job("3", 80, resource_group="other-project")
        for path in (ambiguous, build, foreign):
            self.executable(path)
        self.binary_job("4", 30, kind="verify", repo=other, resource_group="demogame")
        self.binary_job("5", 40, kind="verify", resource_group="other-project")
        self.binary_job("6", 50, kind="verify")
        view = current_jobs(catalog, self.queue, lambda: set(), run_id="game")["latest_binary"]
        self.assertEqual((view["id"], view["verified"]), ("2" * 32, False))
        self.assertIsNone(current_jobs(catalog, self.queue, lambda: set())["latest_binary"])

    def test_latest_binary_rejects_unusable_or_escaping_retention_paths(self):
        catalog = {"runs": [self.binary_run()]}
        outside = self.repo / "target/playtest/demogame"
        self.executable(outside)
        self.binary_job("1", 10, keep=[str(outside)])
        self.binary_job("2", 20, keep=["../../../target/playtest/demogame"])
        symlink = self.binary_job("3", 30)
        symlink.parent.mkdir(parents=True)
        symlink.symlink_to(outside)
        linked_out = self.binary_job("4", 40).parents[2]
        linked_out.symlink_to(self.repo, target_is_directory=True)
        nonexecutable = self.binary_job("5", 50)
        self.executable(nonexecutable)
        nonexecutable.chmod(0o644)
        self.binary_job("6", 60).mkdir(parents=True)
        self.binary_job("7", 70, keep=["target/playtest/demo-headless"])
        self.executable(self.queue / ("7" * 32) / "out/target/playtest/demo-headless")
        self.binary_job("8", 80, out=str(self.repo), binary=str(outside))
        self.assertIsNone(current_jobs(catalog, self.queue, lambda: set(), run_id="game")["latest_binary"])

    def test_project_jobs_span_its_repositories_and_ignore_other_projects(self):
        def repo(name):
            path = self.repo / name
            self.git("init", "-b", "main", str(path))
            return path

        def run(ident, group, path):
            return {"id": ident, "project_group": {"id": group}, "tasks": [
                {"status": "ready", "git": {"destination": str(path)}}]}

        assets = repo("assets")
        other = repo("other")
        catalog = {"runs": [run("game", "roadside", self.repo),
                            run("assets", "roadside", assets), run("other", "other", other)]}
        running = set()

        def job(digit, path, kind, state, ended=None):
            ident = digit * 32
            unit = "roadside-queue-" + ident + ".service"
            folder = self.queue / ident
            folder.mkdir(parents=True)
            data = dict(id=ident, unit=unit, common=str(path / ".git"), revision=self.base,
                        state=state, kind=kind, ended=ended, walk_output="walk")
            (folder / "job.json").write_text(json.dumps(data))
            if ended is None:
                running.add(unit)
            return ident

        build = job("1", assets, "build", "running")
        playtest = job("2", self.repo, "walk", "passed", 10)
        job("3", other, "walk", "walking")
        job("4", other, "walk", "passed", 20)
        verify = job("5", assets, "verify", "running")
        view = current_jobs(catalog, self.queue, lambda: running, run_id="game")
        self.assertEqual([item["id"] for item in view["build"]], [build, verify])
        self.assertFalse(view["playtest"])
        self.assertEqual(view["latest"]["playtest"]["id"], playtest)

    def test_older_git_pages_are_complete_and_detect_a_moving_target(self):
        for i in range(26):
            self.commit("Change " + str(i))
        snapshot = {"tasks": {"a": {"spec": {"delivery": dict(self.delivery, adapter="git")}}}}
        query = {"task": ["a"]}
        first = commit_page(snapshot, query)
        self.assertTrue(first["more"])
        next_query = dict(query, tip=[first["tip"]], page=["1"])
        last = commit_page(snapshot, next_query)
        self.assertFalse(last["more"])
        subjects = [item["subject"] for item in first["commits"] + last["commits"]]
        self.assertEqual(subjects, ["Change " + str(i) for i in reversed(range(26))] + ["Base"])
        self.commit("New change")
        with self.assertRaisesRegex(ValueError, "branch changed"):
            commit_page(snapshot, next_query)
