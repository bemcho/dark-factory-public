import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import patch

import cargo_cache
from drivers import commands, roadside


class SharedCargoCacheTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.cache = self.bin / "sccache"
        self.cache.touch(mode=0o700)
        self.environ = {"HOME": str(self.root), "PATH": str(self.bin) + os.pathsep + os.defpath,
                        "CARGO_HOME": str(self.root / "cargo"), "CARGO_INCREMENTAL": "1",
                        "CARGO_TARGET_DIR": "inherited", "CARGO_BUILD_BUILD_DIR": "inherited",
                        "SCCACHE_SERVER_PORT": "1234", "SCCACHE_SERVER_UDS": "/other/socket",
                        "SCCACHE_START_SERVER": "1"}
        self.enterContext(patch.dict(os.environ, self.environ, clear=True))
        self.enterContext(patch.object(cargo_cache, "RUNTIME_DIR", self.root))
        self.run = self.enterContext(patch.object(cargo_cache, "run"))
        self.listening = self.enterContext(patch.object(cargo_cache, "listening"))

    def snapshot(self, lane, *, rust=True):
        tree = self.root / lane / "snapshots/project"
        tree.mkdir(parents=True)
        if rust:
            (tree / "Cargo.toml").write_text("[workspace]\n")
        return tree

    @staticmethod
    def counters():
        return subprocess.CompletedProcess([], 0, "Compile requests   17\nCache hits   12\n"
                                                 "Cache hits (Rust)   12\nCache misses   5\n")

    def test_two_parallel_lanes_share_startup_and_stats_with_private_build_dirs(self):
        commands_tree = self.snapshot("commands-lane")
        roadside_tree = self.snapshot("roadside-lane")
        commands_job = commands_tree.parents[1] / "job"
        roadside_job = roadside_tree.parents[1] / "job"
        for job in (commands_job, roadside_job):
            job.mkdir()
        commands_data = {"env": {}, "kind": "build", "args": [], "phases": {"build": {"run": ["true"]}}}
        roadside_data = roadside.validate(argparse.Namespace(action="build", profile="dev"),
                                          {}, roadside_job.parent)
        ready = Event()
        first_checks = Barrier(2, timeout=5)
        check_lock = Lock()
        checks = 0

        def listening():
            nonlocal checks
            with check_lock:
                checks += 1
                first_two = checks <= 2
            if first_two:
                first_checks.wait()
                return False
            return ready.is_set()

        def run(*args, env=None):
            if args[0] == "systemd-run":
                self.assertFalse(ready.is_set())
                self.assertIn(cargo_cache.UNIT, args)
                self.assertIn("--setenv=SCCACHE_START_SERVER=1", args)
                self.assertIn("--setenv=SCCACHE_IDLE_TIMEOUT=0", args)
                self.assertIn("--setenv=SCCACHE_SERVER_PORT=4226", args)
                self.assertIn("--setenv=SCCACHE_CACHE_SIZE=30G", args)
                self.assertEqual(args[-1], str(self.cache))
                ready.set()
                return subprocess.CompletedProcess(args, 0)
            self.assertEqual(args, (str(self.cache), "--show-stats"))
            self.assertEqual(env["SCCACHE_SERVER_PORT"], "4226")
            return self.counters()

        self.listening.side_effect = listening
        self.run.side_effect = run
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(commands.prepare, commands_data, commands_tree, commands_job)
            second = pool.submit(roadside.prepare, roadside_data, roadside_tree, roadside_job)
            commands_env, roadside_env = first.result(), second.result()
        for env, target in ((commands_env, commands_tree / "target"),
                            (roadside_env, roadside_job.parent / "target")):
            self.assertEqual(env["CARGO_BUILD_RUSTC_WRAPPER"], str(cargo_cache.WRAPPER))
            self.assertEqual(env["PWQ_SCCACHE_BIN"], str(self.cache))
            self.assertEqual(env["CARGO_TARGET_DIR"], str(target))
            self.assertEqual(env["CARGO_BUILD_BUILD_DIR"], str(target))
            self.assertEqual(env["CARGO_INCREMENTAL"], "1")
            self.assertNotIn("SCCACHE_SERVER_UDS", env)
            self.assertNotIn("SCCACHE_START_SERVER", env)

        output = StringIO()
        with redirect_stdout(output), patch.object(roadside, "build"):
            commands.perform(commands_data, commands_tree, commands_job, commands_job / "job.json", commands_env)
            roadside.perform(roadside_data, roadside_tree, roadside_job, roadside_job / "job.json", roadside_env)
        actions = [call.args[0] for call in self.run.call_args_list]
        self.assertEqual(actions.count("systemd-run"), 1)
        self.assertEqual(output.getvalue().count("during job (all clients) requests=0 hits=0 misses=0"), 2)
        self.assertEqual(output.getvalue().count("shared totals (all clients) requests=17 hits=12 misses=5"), 2)

    def test_activity_includes_other_clients_and_detects_reset(self):
        tree = self.snapshot("lane")
        self.listening.return_value = True
        self.run.return_value = self.counters()
        env = dict(os.environ)
        baseline = cargo_cache.configure(tree, env)
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, "Compile requests 21\nCache hits 15\nCache misses 6\n")
        with redirect_stdout(StringIO()) as output:
            cargo_cache.report(env, baseline)
        self.assertIn("during job (all clients) requests=4 hits=3 misses=1", output.getvalue())
        with redirect_stdout(StringIO()) as output:
            cargo_cache.report(env, baseline | {"Cache hits": "42"})
        self.assertIn("counters reset", output.getvalue())
        self.assertNotIn("hits=-", output.getvalue())

    def test_existing_server_is_used_without_restarting_it_or_resetting_stats(self):
        tree = self.snapshot("lane")
        self.listening.return_value = True
        self.run.return_value = self.counters()
        env = dict(os.environ)
        cargo_cache.configure(tree, env)
        self.assertEqual(env["PWQ_SCCACHE_BIN"], str(self.cache))
        self.assertEqual([call.args for call in self.run.call_args_list],
                         [(str(self.cache), "--show-stats")])

    def test_non_cargo_commands_keep_the_original_environment(self):
        tree = self.snapshot("lane", rust=False)
        env = commands.prepare({"env": {"FIXTURE": "yes"}}, tree, self.root / "job")
        self.assertEqual(env["FIXTURE"], "yes")
        self.assertEqual(env["CARGO_TARGET_DIR"], "inherited")
        self.assertEqual(env["CARGO_BUILD_BUILD_DIR"], "inherited")
        self.assertNotIn("PWQ_SCCACHE_BIN", env)
        self.listening.assert_not_called()
        self.run.assert_not_called()

    def test_opt_out_and_explicit_wrappers_take_precedence(self):
        tree = self.snapshot("lane")
        configurations = [("PWQ_SCCACHE", "0"), ("RUSTC_WRAPPER", ""),
                          ("RUSTC_WORKSPACE_WRAPPER", "custom"),
                          ("CARGO_BUILD_RUSTC_WRAPPER", "custom"),
                          ("CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER", "custom")]
        for name, value in configurations:
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                env = commands.prepare({"env": {}}, tree, self.root / "commands-job")
                self.assertEqual(env[name], value)
                self.assertNotIn("PWQ_SCCACHE_BIN", env)
                env = roadside.prepare({"target": "private"}, tree, self.root / "roadside-job")
                self.assertEqual(env[name], value)
                self.assertNotIn("PWQ_SCCACHE_BIN", env)
        for directory in (tree / ".cargo", tree.parent / ".cargo", Path(os.environ["CARGO_HOME"])):
            directory.mkdir(parents=True)
            config = directory / "config.toml"
            config.write_text('[build]\nrustc-workspace-wrapper = "custom"\n')
            with self.subTest(config=config):
                env = dict(os.environ)
                cargo_cache.configure(tree, env)
                self.assertEqual(env, dict(os.environ))
            config.unlink()
        self.listening.assert_not_called()
        self.run.assert_not_called()

    def test_nested_config_only_overrides_cache_for_its_own_invocation(self):
        tree = self.snapshot("lane")
        member = tree / "crates/game"
        (member / ".cargo").mkdir(parents=True)
        (member / ".cargo/config.toml").write_text('[build]\nrustc-wrapper = "custom"\n')
        self.listening.return_value = True
        self.run.return_value = self.counters()
        env = commands.prepare({"env": {}}, tree, self.root / "job")
        fake = self.bin / "cargo"
        fake.write_text('#!/bin/sh\necho "$CARGO_BUILD_RUSTC_WRAPPER"\n')
        fake.chmod(0o700)
        for cwd, expected in ((tree, str(cargo_cache.WRAPPER)), (member, ""),
                              (member.parent, str(cargo_cache.WRAPPER))):
            result = subprocess.check_output([sys.executable, "-B", commands.CARGO_SHIM, fake, "build"],
                                             cwd=cwd, env=env, text=True)
            self.assertEqual(result.strip(), expected)

    def test_missing_binaries_and_unavailable_user_bus_fall_back(self):
        tree = self.snapshot("lane")
        self.listening.return_value = False
        self.run.return_value = subprocess.CompletedProcess([], 1)
        env = dict(os.environ)
        output = StringIO()
        with redirect_stdout(output):
            cargo_cache.configure(tree, env)
            with patch.object(cargo_cache, "WRAPPER", self.root / "absent"):
                cargo_cache.configure(tree, env)
            self.cache.unlink()
            cargo_cache.configure(tree, env)
        self.assertEqual(env, dict(os.environ))
        self.assertIn("shared server unavailable, compiling locally", output.getvalue())
        self.assertEqual(output.getvalue().count("missing sccache or wrapper"), 2)
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.run.call_args.args[0], "systemd-run")

    def test_server_disappearance_does_not_log_synthesized_zeroes(self):
        env = {"PWQ_SCCACHE_BIN": str(self.cache), "CARGO_BUILD_RUSTC_WRAPPER": str(cargo_cache.WRAPPER)}
        self.listening.side_effect = [True, False]
        self.run.return_value = self.counters()
        with redirect_stdout(StringIO()) as output:
            cargo_cache.report(env)
        self.assertEqual(output.getvalue(), "sccache: shared totals unavailable\n")
