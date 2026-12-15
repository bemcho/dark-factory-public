"""Exercise flow routing and queue-home setup without submitting any jobs."""
from contextlib import chdir
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))
import df_flow as flow
import df_stage as stage
from dark_factory.queue_lanes import CHECKS_ONLY_MARKER


class QueueRoutingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "state" / "roadside-queue"
        self.env = {"HOME": str(self.root), "PATH": os.defpath, "ROADSIDE_QUEUE_HOME": str(self.home)}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def manifest(self, **fields):
        path = self.root / "flow.json"
        path.write_text(json.dumps({"group": "fixture", "integration": str(self.root / "integration"),
                                    "jobs": [], **fields}))
        return flow.read_manifest(path)

    def cli(self, command, *args):
        return subprocess.run([sys.executable, "-B", str(KIT / command), *args], cwd=self.root,
                              text=True, capture_output=True, timeout=10)

    def prepare(self, *lanes):
        result = self.cli("df-prepare-lanes", *lanes)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_manifest_options_are_optional_and_strictly_typed(self):
        self.assertNotIn("check_lane", self.manifest())
        self.assertNotIn("isolated_walks", self.manifest())
        self.assertEqual(self.manifest(check_lane="a")["check_lane"], "a")
        result = self.cli("pwq", "list", "--lane", "a")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.home.parent.exists())
        for enabled in (True, False):
            self.assertIs(self.manifest(isolated_walks=enabled)["isolated_walks"], enabled)
        for value in (None, True, 1, [], {}, "", "agent1", "E", "é", "e\n", "/e", ".."):
            with self.subTest(check_lane=value), self.assertRaisesRegex(ValueError, "single lowercase ASCII letter"):
                self.manifest(check_lane=value)
        with self.assertRaisesRegex(ValueError, "not discovered by pwq"):
            self.manifest(check_lane="e")
        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(isolated_walks=value), self.assertRaisesRegex(ValueError, "must be a boolean"):
                self.manifest(isolated_walks=value)

    def test_lane_preparation_publishes_only_requested_private_homes(self):
        b = self.home.with_name("roadside-queue-b")
        b.mkdir(mode=0o700, parents=True)
        with self.assertRaisesRegex(ValueError, "not discovered by pwq"):
            self.manifest(check_lane="b")

        self.prepare("b", "d")
        self.assertFalse(self.home.exists())
        self.assertFalse(self.home.with_name("roadside-queue-c").exists())
        for lane in ("b", "d"):
            home = self.home.with_name(f"roadside-queue-{lane}")
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            self.assertEqual({path.name for path in home.iterdir()}, {"lane.lock", "submit.lock"})
            for lock in home.iterdir():
                self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
            self.assertEqual(self.manifest(check_lane=lane)["check_lane"], lane)
            result = self.cli("pwq", "list", "--lane", lane)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(result.stdout, rf"(?m)^{lane}\s+idle$")

        lock = b / "lane.lock"
        ident = (lock.stat().st_dev, lock.stat().st_ino)
        lock.write_text("existing lock contents")
        self.prepare("b", "c", "d")
        self.assertEqual((lock.stat().st_dev, lock.stat().st_ino), ident)
        self.assertEqual(lock.read_text(), "existing lock contents")
        self.assertEqual(self.manifest(check_lane="c")["check_lane"], "c")

    def test_checks_only_preparation_is_explicit_and_idempotent(self):
        self.prepare("b", "z")
        for lane in ("a", "E", "é", "../e", "ee"):
            with self.subTest(lane=lane):
                self.assertEqual(self.cli("df-prepare-lanes", "--checks-only", "e", lane).returncode, 2)
                self.assertFalse(self.home.with_name("roadside-queue-e").exists())
        lanes = ("b", "c", "d", "e")
        self.prepare("--checks-only", *lanes)
        for lane in lanes:
            home = self.home.with_name(f"roadside-queue-{lane}")
            self.assertEqual({path.name for path in home.iterdir()}, {"lane.lock", "submit.lock", CHECKS_ONLY_MARKER})
            self.assertEqual(stat.S_IMODE((home / CHECKS_ONLY_MARKER).stat().st_mode), 0o600)
            self.assertEqual(self.manifest(check_lane=lane)["check_lane"], lane)
        marker = self.home.with_name("roadside-queue-e") / CHECKS_ONLY_MARKER
        original = marker.stat()
        self.prepare("--checks-only", *lanes)
        self.prepare("e")
        self.assertEqual(marker.stat(), original)
        self.assertFalse(self.home.exists())
        self.assertFalse((self.home.with_name("roadside-queue-z") / CHECKS_ONLY_MARKER).exists())
        self.assertEqual(self.manifest(check_lane="z")["check_lane"], "z")

    def test_checks_only_preparation_rejects_unsafe_markers(self):
        e = self.home.with_name("roadside-queue-e")
        e.mkdir(mode=0o700, parents=True)
        marker = e / CHECKS_ONLY_MARKER
        outside = self.root / "external"
        outside.write_text("keep", encoding="utf-8")
        outside.chmod(0o600)

        def create_public_marker():
            marker.touch()
            marker.chmod(0o644)

        for create, remove in ((lambda: marker.symlink_to(outside), marker.unlink),
                               (lambda: marker.hardlink_to(outside), marker.unlink),
                               (lambda: marker.mkdir(mode=0o700), marker.rmdir),
                               (create_public_marker, marker.unlink)):
            create()
            original = marker.lstat()
            result = self.cli("df-prepare-lanes", "--checks-only", "e")
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(str(marker), result.stderr)
            self.assertEqual(marker.lstat(), original)
            self.assertFalse((e / "submit.lock").exists())
            remove()
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_preparation_and_flow_refuse_linked_state(self):
        outside = self.root / "outside"
        outside.mkdir()
        b = self.home.with_name("roadside-queue-b")
        b.parent.mkdir()
        b.symlink_to(outside, target_is_directory=True)
        self.assertNotEqual(self.cli("df-prepare-lanes", "b").returncode, 0)
        with self.assertRaisesRegex(ValueError, "not discovered by pwq"):
            self.manifest(check_lane="b")
        self.assertEqual(list(outside.iterdir()), [])
        b.unlink()
        b.mkdir(mode=0o700)
        marker = outside / "existing.lock"
        marker.touch(mode=0o600)
        (b / "lane.lock").touch(mode=0o600)
        for name, target in (("submit.lock", marker), ("snapshots", outside), ("cache", outside),
                             ("target", outside), ("cache/project", outside),
                             ("snapshots/project", outside), ("snapshots/project/target", outside)):
            with self.subTest(name=name):
                unsafe = b / name
                unsafe.parent.mkdir(parents=True, exist_ok=True)
                unsafe.symlink_to(target, target_is_directory=target.is_dir())
                self.assert_unsafe_lane(str(unsafe))
                if name != "submit.lock":
                    self.assertFalse((b / "submit.lock").exists())
                unsafe.unlink()
        hardlink = b / "submit.lock"
        hardlink.hardlink_to(marker)
        self.assert_unsafe_lane("queue lock must be a private regular file")
        self.assertEqual(marker.read_bytes(), b"")

    def assert_unsafe_lane(self, diagnostic):
        result = self.cli("df-prepare-lanes", "b")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(diagnostic, result.stderr)
        with self.assertRaises(ValueError) as error:
            self.manifest(check_lane="b")
        self.assertIn(diagnostic, str(error.exception))

    def test_owner_must_tighten_lane_home_before_use(self):
        self.prepare("b")
        b = self.home.with_name("roadside-queue-b")
        b.chmod(0o775)
        self.assert_unsafe_lane("queue home must be private")
        self.assertEqual(stat.S_IMODE(b.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE((b / "submit.lock").stat().st_mode), 0o600)
        b.chmod(0o700)
        self.prepare("b")
        self.assertEqual(self.manifest(check_lane="b")["check_lane"], "b")

    def test_validation_does_not_inspect_build_outputs(self):
        self.prepare("b")
        b = self.home.with_name("roadside-queue-b")
        for name in ("target/debug", "snapshots/project/target/debug", "cache/project/deps"):
            output = b / name
            output.mkdir(parents=True)
            (output / "linked-artifact").symlink_to(self.root / "external-artifact")
        self.prepare("b")
        self.assertEqual(self.manifest(check_lane="b")["check_lane"], "b")

    def test_manifest_rejects_common_target_inside_check_lane(self):
        self.prepare("b")
        target = self.home.with_name("roadside-queue-b") / "target"
        self.home.mkdir(mode=0o700)
        alias = self.home / "target"
        alias.symlink_to(target, target_is_directory=True)
        for override in (None, str(alias), str(target)):
            with self.subTest(override=override), patch.dict(os.environ):
                if override is not None:
                    os.environ["ROADSIDE_QUEUE_TARGET"] = override
                with self.assertRaisesRegex(ValueError, "common queue target overlaps check lane b"):
                    self.manifest(check_lane="b")

    def test_queue_commands_use_homes_validated_from_the_controller_directory(self):
        self.prepare("b")
        with chdir(self.root), patch.dict(os.environ, ROADSIDE_QUEUE_HOME="state/roadside-queue"):
            manifest = self.manifest(check_lane="b")
            result = subprocess.CompletedProcess([], 0, "{}", "")
            with patch.object(stage.subprocess, "run", return_value=result) as run:
                for args in (("check",), ("build",), ("status", "receipt")):
                    stage._queue(manifest, self.root / "checkout", *args)
                    self.assertEqual(run.call_args.kwargs["env"]["ROADSIDE_QUEUE_HOME"], str(self.home))

    def test_submission_argv_and_opt_in_environment_preserve_task_binding(self):
        self.prepare("--checks-only", "e")
        common_target = str(self.root / "warm-target")
        os.environ["ROADSIDE_QUEUE_TARGET"] = common_target
        manifest = self.manifest(check_lane="e", isolated_walks=True, integration_task="integration-claim")
        os.environ["DF_ISOLATED_WALKS"] = "inherited"
        job = {"name": "job"}
        entry = {"run_name": "verify", "revision": "pinned"}
        receipt = {"id": "receipt", "revision": "pinned", "state": "queued"}
        result = subprocess.CompletedProcess([], 0, json.dumps(receipt), "")
        with patch.object(stage.subprocess, "run", return_value=result) as run:
            checked = stage._submit(manifest, job, entry, self.root, "check", "checking")
            self.assertEqual(run.call_args.args[0][3:], ["--task", "verify", "--lane", "e", "check"])
            self.assertNotIn("DF_ISOLATED_WALKS", run.call_args.kwargs["env"])
            self.assertNotIn("ROADSIDE_QUEUE_TARGET", run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["DF_RESOURCE_GROUP"], "fixture")
            self.assertEqual(checked["job_id"], "receipt")

            for phase in ("build", "test", "gate", "walk", "verify"):
                with self.subTest(phase=phase):
                    stage._submit(manifest, job, entry, self.root, phase, "verifying", integration=True)
                    self.assertEqual(run.call_args.args[0][3:], ["--task", "integration-claim", phase,
                                                               "--single", stage.SINGLE_REASON])
                    self.assertEqual(run.call_args.kwargs["env"].get("DF_ISOLATED_WALKS"),
                                     "1" if phase == "verify" else None)
                    self.assertEqual(run.call_args.kwargs["env"]["ROADSIDE_QUEUE_TARGET"], common_target)

            self.assertIsNone(stage._poll(manifest, checked, "repair"))
            self.assertEqual(run.call_args.args[0][3:], ["status", "receipt"])
            self.assertNotIn("DF_ISOLATED_WALKS", run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["ROADSIDE_QUEUE_TARGET"], common_target)

            stage._submit(self.manifest(), job, entry, self.root, "check", "checking")
            self.assertEqual(run.call_args.args[0][3:], ["--task", "verify", "check"])
            self.assertEqual(run.call_args.kwargs["env"]["ROADSIDE_QUEUE_TARGET"], common_target)

            for options in ({}, {"isolated_walks": False}):
                stage._submit(self.manifest(**options), job, entry, self.root,
                              "verify", "verifying", integration=True)
                self.assertEqual(run.call_args.args[0][3:], ["verify", "--single", stage.SINGLE_REASON])
                self.assertNotIn("DF_ISOLATED_WALKS", run.call_args.kwargs["env"])
            self.assertEqual(os.environ["DF_ISOLATED_WALKS"], "inherited")
