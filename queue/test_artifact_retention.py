"""Exercise receipt-based retention without touching an installed work queue."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import artifact_retention as retention
import test_lane


class ArtifactRetentionTest(unittest.TestCase):
    relative = "target/playtest/game"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "roadside-queue"
        self.sibling = self.root / "roadside-queue-b"
        self.sibling.mkdir()
        (self.sibling / "submit.lock").touch()
        self.now = time.time()

    def receipt(self, number, *, days=4, home=None, binary=True, **fields):
        ident = f"{number:032x}"
        entry = (home or self.home) / ident
        entry.mkdir(parents=True)
        job = dict(id=ident, driver="commands", state="passed", exit_code=0, kind="build",
                   ended=self.now - days * 86400, checkout_branch="integration",
                   common=str(self.root / "repository/.git"), checkout=str(self.root / "checkout"),
                   revision=f"{number:040x}", resource_group="game",
                   phases={"build": {"keep": [self.relative]}})
        job.update(fields)
        (entry / "job.json").write_text(json.dumps(job))
        retained = entry / "out" / self.relative if job["driver"] == "commands" else entry / "roadside-picnic"
        if binary:
            retained.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2("/bin/sh", retained)
        return retained

    def assert_reclaimed(self, count):
        self.assertIn(f"reclaimed {count} obsolete", retention.reclaim(self.home))

    def test_verified_copy_beats_newer_unverified_build_across_physical_queues(self):
        old = self.receipt(1, days=8)
        verified = self.receipt(2, days=7, home=self.sibling)
        self.receipt(3, days=6, kind="verify", revision=f"{2:040x}", binary=False)
        self.receipt(4, days=5, kind="verify", revision=f"{1:040x}", binary=False, exit_code=2)
        latest = self.receipt(5, days=3)
        entry = old.parents[3]
        protected = [verified, entry / "job.json", entry / "run.log",
                     old.with_name("screenshot.png"), self.home / "cache/game/data",
                     self.home / "snapshots/game/target/game"]
        for path in protected[2:]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("evidence")
        self.assert_reclaimed(2)
        self.assertFalse(old.exists() or latest.exists())
        self.assertTrue(all(path.exists() for path in protected))

    def test_one_verified_copy_per_development_lane_and_project(self):
        keep, remove = [], []
        for n in range(1, 5):
            lane = dict(checkout_branch=f"integration-agent{n}")
            remove.append(self.receipt(10*n, days=1, **lane))
            keep.append(self.receipt(10*n+1, days=0, home=self.sibling, kind="verify",
                                     task_link={"run_dir": str(self.root / "other-run")}, **lane))
            remove.append(self.receipt(10*n+2, days=0, state="failed", **lane))
        keep.append(self.receipt(50, checkout_branch="integration-agent1",
                                 common=str(self.root / "other/.git")))
        keep.append(self.receipt(51, kind="verify"))
        remove.append(self.receipt(52, checkout_branch=None))
        keep.append(self.receipt(53, resource_group="another-project"))
        self.assert_reclaimed(len(remove))
        self.assertTrue(all(path.exists() for path in keep))
        self.assertFalse(any(path.exists() for path in remove))
        self.assert_reclaimed(0)

    def test_corrupt_winner_does_not_displace_a_verified_copy(self):
        old = self.receipt(1, days=5, kind="verify")
        expected = hashlib.sha256(old.read_bytes()).hexdigest()
        latest = self.receipt(2, kind="verify", executable_sha256={self.relative: expected})
        latest.write_bytes(b"corrupt")
        self.assert_reclaimed(0)
        shutil.copy2(old, latest)
        self.assert_reclaimed(1)
        self.assertFalse(old.exists())

    def test_invalid_receipts_cannot_replace_the_latest(self):
        paths = [self.receipt(1, days=10), self.receipt(2, exit_code=1),
                 self.receipt(3, checkout=None), self.receipt(4, state="running")]
        self.assert_reclaimed(0)
        self.assertTrue(all(path.exists() for path in paths))

    def test_sweep_preserves_recent_and_active_revision_artifacts(self):
        active = self.receipt(1, days=10)
        recent = self.receipt(2, days=1)
        self.receipt(3, days=0)
        self.receipt(4, home=self.sibling, state="queued", revision=f"{1:040x}", binary=False)
        self.assertIn("reclaimed 0", retention.reclaim(self.home, days=2))
        self.assert_reclaimed(1)
        self.assertTrue(active.exists())
        self.assertFalse(recent.exists())

    def stale_gate(self, **fields):
        entry = self.sibling / f"{4:032x}"
        gate = dict(unit=f"roadside-queue-{entry.name}.service", state="queued",
                    job=str(entry), revision=f"{1:040x}", kind="gate")
        self.receipt(4, home=self.sibling, binary=False, **(gate | fields))
        return entry / "job.json"

    def test_missing_unit_releases_only_the_stale_revision_pin(self):
        old = self.receipt(1, days=8)
        self.receipt(2)
        gate = self.stale_gate(state="running")
        before = gate.read_bytes()
        with patch("artifact_retention.subprocess.check_output", return_value="not-found") as lookup:
            with patch("sys.stderr") as report:
                self.assertIn("would reclaim 1", retention.reclaim(self.home, dry_run=True))
                self.assertIn(gate.parent.name, str(report.write.call_args_list))
            self.assertTrue(old.exists())
            self.assertIn(f"roadside-queue-{gate.parent.name}.service", lookup.call_args.args[0])
            self.receipt(3, home=self.sibling, state="queued", revision=f"{1:040x}", binary=False)
            self.assert_reclaimed(0)
            shutil.rmtree(self.sibling / f"{3:032x}")
            self.assert_reclaimed(1)
        self.assertEqual(gate.read_bytes(), before)
        self.assertFalse(old.exists())

    def test_uncertain_publication_and_surviving_leases_keep_pins(self):
        self.receipt(1)
        self.receipt(2, days=1)
        gate = self.stale_gate(execution_home=str(self.home))
        reservation = retention.Admission(self.home).reservation_path(self.home)
        reservation.parent.mkdir()
        with patch("artifact_retention.subprocess.check_output", return_value="not-found") as lookup:
            for path in (self.sibling / "submit.lock", self.home / "lane.lock", reservation):
                with path.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assert_reclaimed(0)
            (gate.parent / "playtest-test").mkdir()
            self.assert_reclaimed(0)
            (gate.parent / "playtest-test").rmdir()
            data = json.loads(gate.read_text())
            for override in (dict(task_link={}), dict(unit="wrong.service"), dict(playtest_active=True)):
                gate.write_text(json.dumps(data | override))
                self.assert_reclaimed(0)
            lookup.assert_not_called()
            gate.write_text(json.dumps(data))
            for result in ("loaded", "", "error", OSError(), subprocess.TimeoutExpired("show", 2)):
                lookup.side_effect = [result]
                self.assert_reclaimed(0)
            def complete(*args, **kwargs):
                gate.write_text(json.dumps(data | dict(state="passed")))
                return "not-found"
            lookup.side_effect = complete
            self.assert_reclaimed(0)

    def test_running_executable_and_shared_launch_lease_each_protect_file(self):
        running = self.receipt(1, days=10)
        leased = self.receipt(2, days=9)
        self.receipt(3)
        proc = subprocess.Popen([running, "-c", "read value"], stdin=subprocess.PIPE)
        try:
            with leased.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH)
                self.assert_reclaimed(0)
                self.assertTrue(running.exists() and leased.exists())
        finally:
            proc.terminate()
            proc.communicate(timeout=5)
        self.assert_reclaimed(2)

    def run_prune(self, *args, home=None):
        env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(home or self.home))
        return subprocess.check_output(
            [Path(__file__).with_name("pwq"), "prune", "--days", "0", *args], env=env, text=True)

    def test_prune_keeps_only_recent_lane_winners_and_their_verification_receipts(self):
        for keep_logs in (False, True):
            with self.subTest(keep_logs=keep_logs):
                n = 20 if keep_logs else 10
                lane = dict(checkout_branch="integration-agent1")
                older = self.receipt(n, days=0.5, **lane)
                latest = self.receipt(n + 1, days=0.2, **lane)
                proof = self.receipt(n + 2, days=0.1, binary=False, kind="verify",
                                     revision=f"{n+1:040x}", **lane)
                sibling = self.receipt(n + 3, days=0.2, home=self.sibling, **lane)
                another_lane = self.receipt(n + 4, days=0.5, checkout_branch="integration-agent2")
                expired = self.receipt(n + 5, days=1.1, checkout_branch="integration-agent3")
                screenshot = latest.with_name("screenshot.png")
                screenshot.write_text("test")
                mode = ("--keep-logs",) if keep_logs else ()
                self.run_prune(*mode, "--dry-run")
                self.assertTrue(all(path.exists() for path in (older, latest, expired, screenshot)))
                self.run_prune(*mode)
                self.assertTrue(latest.exists() and another_lane.exists())
                self.assertTrue((proof.parents[3] / "job.json").exists())
                self.assertFalse(older.exists() or expired.exists())
                self.assertEqual(screenshot.exists(), not keep_logs)
                self.run_prune(*mode, home=self.sibling)
                self.assertFalse(sibling.exists())

    def test_prune_respects_active_revision_shared_launch_lease_and_walk_tree(self):
        for keep_logs in (False, True):
            with self.subTest(keep_logs=keep_logs):
                n = 200 if keep_logs else 100
                leased = self.receipt(n)
                active = self.receipt(n + 1)
                scratch_job = self.receipt(n + 2, isolated_walks=True)
                scratch = scratch_job.parents[3] / "playtest-test"
                scratch.mkdir()
                self.receipt(n + 3, home=self.sibling, state="queued",
                             revision=f"{n+1:040x}", binary=False)
                mode = ("--keep-logs",) if keep_logs else ()
                with leased.open("rb") as handle:
                    fcntl.flock(handle, fcntl.LOCK_SH)
                    self.run_prune(*mode)
                    self.assertTrue(leased.exists() and active.exists() and scratch.exists())
                self.run_prune(*mode)
                self.assertFalse(leased.exists())

    def test_sweep_skips_globs_other_phase_evidence_symlinks_and_hardlinks(self):
        globbed = self.receipt(1, phases={"build": {"keep": ["target/**"]}})
        evidence = self.receipt(2, phases={"build": {"keep": [self.relative]},
                                           "verify": {"keep": ["target/**"]}})
        linked = self.receipt(3)
        alias = self.root / "alias"
        os.link(linked, alias)
        symlink = self.receipt(4)
        symlink.unlink()
        symlink.symlink_to(alias)
        newer = self.receipt(5, days=0)
        self.assert_reclaimed(0)
        self.assertTrue(all(path.exists() for path in (globbed, evidence, linked, symlink, newer)))

    def test_standalone_worker_reclaims_after_completion(self):
        fixture = test_lane.LaneTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.env["ROADSIDE_QUEUE_HOME"] = str(self.home)
        fixture.env.pop("PWQ_COMPLETION_HOOK", None)
        (fixture.repo / ".gitignore").write_text("target/\n")
        fixture.commit({"phases": {"build": {
            "run": ["mkdir -p target/playtest", f"cp /bin/sh {self.relative}"], "keep": [self.relative],
        }}})
        latest = fixture.submit("build")
        old = self.receipt(1, days=8, **{key: latest[key] for key in (
            "common", "checkout", "checkout_branch", "resource_group",
        )})

        out = fixture.finish(latest)
        self.assertTrue((out / self.relative).exists())
        self.assertFalse(old.exists())

    def test_dry_run_and_automatic_completion_hook(self):
        digest = hashlib.sha256(Path("/bin/sh").read_bytes()).hexdigest()
        old = self.receipt(1, days=7, driver="roadside", binary_sha256=digest)
        latest = self.receipt(2, days=0, driver="roadside", binary_sha256=digest)
        marker = self.root / ".pwq-artifact-retention.lock"
        cli = Path(__file__).with_name("pwq")
        env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(self.home))
        env.pop("PWQ_COMPLETION_HOOK", None)
        preview = subprocess.check_output([cli, "prune", "--artifacts-only", "--dry-run"], env=env, text=True)
        self.assertIn("would reclaim 1", preview)
        self.assertTrue(old.exists())
        self.assertFalse(marker.exists())
        finished = subprocess.check_output([cli, "_finish", f"{2:032x}"], env=env, text=True)
        self.assertIn("reclaimed 1", finished)
        self.assertFalse(old.exists())
        self.assertTrue(latest.exists() and marker.exists())
        self.assertIn("reclaimed 0", retention.reclaim(self.sibling))


if __name__ == "__main__":
    unittest.main()
