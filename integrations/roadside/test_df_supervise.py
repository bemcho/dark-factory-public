"""Offline binding tests. The controller, hooks and Codex socket are never opened."""
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


KIT = Path(__file__).resolve().parent
THREAD = "01234567-89ab-7cde-8fed-0123456789ab"
MANIFEST = "lane files/flow.json"
main = runpy.run_path(str(KIT / "df-supervise"))["main"]


class SuperviseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.hook = self.root / "supervisor hook"
        self.hook.touch(mode=0o700)
        self.env = {
            "DF_DOCS": "/project/reviews",
            "DF_WT": "/project/worktrees",
            "DF_SUPERVISOR_THREAD": "inherited-thread",
            "DF_ESCALATION_HOOK": "/inherited/escalation",
            "DF_REFILL_HOOK": "/inherited/refill",
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.execve = self.enterContext(patch.object(os, "execve"))

    def launched_env(self):
        self.execve.assert_called_once()
        executable, argv, env = self.execve.call_args.args
        flow = str(KIT / "df-flow")
        self.assertEqual((executable, argv), (flow, [flow, MANIFEST, "--watch"]))
        self.assertEqual({key: env[key] for key in ("DF_DOCS", "DF_WT")},
                         {key: self.env[key] for key in ("DF_DOCS", "DF_WT")})
        return env

    def rejected(self, message, *args):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as result:
            main([MANIFEST, *args])
        self.assertEqual(result.exception.code, 2)
        self.assertIn(message, stderr.getvalue())
        self.execve.assert_not_called()

    def codex_prerequisites(self, home, version="15.0.1"):
        socket = home / "app-server-control/app-server-control.sock"
        socket.parent.mkdir(parents=True)
        socket.touch()
        self.socket_check = self.enterContext(patch.object(Path, "is_socket", autospec=True, return_value=True))
        websockets = ModuleType("websockets")
        websockets.__version__ = version
        client = ModuleType("websockets.sync.client")
        client.unix_connect = Mock(side_effect=AssertionError("unexpected Codex connection"))
        self.addCleanup(client.unix_connect.assert_not_called)
        self.enterContext(patch.dict(sys.modules, {websockets.__name__: websockets, client.__name__: client}))
        return socket

    def test_explicit_and_exclusive_binding(self):
        self.rejected("one of the arguments", "--escalations-only")
        self.rejected("not allowed with argument", "--hook", str(self.hook), "--codex-thread", THREAD)

    def test_require_relay_reaches_controller(self):
        main([MANIFEST, "--hook", str(self.hook), "--require-relay"])
        self.assertEqual(self.execve.call_args.args[1][1:], [MANIFEST, "--watch", "--require-relay"])

    def test_generic_hook_overwrites_inherited_bindings(self):
        main([MANIFEST, "--hook", str(self.hook)])
        env = self.launched_env()
        self.assertEqual(env["DF_ESCALATION_HOOK"], str(self.hook))
        self.assertEqual(env["DF_REFILL_HOOK"], str(self.hook))
        self.assertNotIn("DF_SUPERVISOR_THREAD", env)
        self.assertEqual(dict(os.environ), self.env)

    def test_escalations_only_removes_inherited_refill_hook(self):
        main([MANIFEST, "--hook", str(self.hook), "--escalations-only"])
        env = self.launched_env()
        self.assertEqual(env["DF_ESCALATION_HOOK"], str(self.hook))
        self.assertNotIn("DF_REFILL_HOOK", env)

    def test_generic_hook_must_be_an_absolute_executable_file(self):
        self.rejected("absolute executable path", "--hook", "supervisor-notify")
        self.rejected("not an executable file", "--hook", str(self.root / "missing"))
        self.rejected("not an executable file", "--hook", str(self.root))
        self.hook.chmod(0o600)
        self.rejected("not an executable file", "--hook", str(self.hook))

    def test_codex_binds_both_hooks_to_the_bundled_notifier(self):
        home = self.root / "codex home"
        os.environ["CODEX_HOME"] = str(home)
        socket = self.codex_prerequisites(home)
        main([MANIFEST, "--codex-thread", THREAD])
        env = self.launched_env()
        self.assertEqual(env["DF_SUPERVISOR_THREAD"], THREAD)
        self.assertEqual(env["DF_ESCALATION_HOOK"], str(KIT / "df-refill-codex"))
        self.assertEqual(env["DF_REFILL_HOOK"], env["DF_ESCALATION_HOOK"])
        self.assertEqual(env["CODEX_HOME"], str(home))
        self.socket_check.assert_called_once_with(socket)

    def test_codex_escalations_only_uses_default_home(self):
        socket = self.codex_prerequisites(self.root / ".codex")
        with patch.object(Path, "home", return_value=self.root):
            main([MANIFEST, "--codex-thread", THREAD, "--escalations-only"])
        env = self.launched_env()
        self.assertEqual(env["DF_SUPERVISOR_THREAD"], THREAD)
        self.assertEqual(env["DF_ESCALATION_HOOK"], str(KIT / "df-refill-codex"))
        self.assertNotIn("DF_REFILL_HOOK", env)
        self.socket_check.assert_called_once_with(socket)

    def test_codex_rejects_malformed_thread_ids(self):
        for invalid in ("", "thread-id", THREAD.replace("-", ""), f" {THREAD}"):
            with self.subTest(invalid=invalid):
                self.rejected("requires a hyphenated UUID", "--codex-thread", invalid)

    def test_codex_requires_a_control_socket(self):
        os.environ["CODEX_HOME"] = str(self.root)
        socket = self.root / "app-server-control/app-server-control.sock"
        self.rejected(f"Codex control socket unavailable at {socket}", "--codex-thread", THREAD)
        socket.parent.mkdir()
        socket.touch()
        self.rejected(f"Codex control socket unavailable at {socket}", "--codex-thread", THREAD)

    def test_codex_requires_supported_websockets(self):
        os.environ["CODEX_HOME"] = str(self.root)
        self.codex_prerequisites(self.root, version="14.2")
        self.rejected("requires websockets 15 or newer", "--codex-thread", THREAD)
        with patch.dict(sys.modules, {"websockets": None}):
            self.rejected("requires websockets 15 or newer", "--codex-thread", THREAD)
