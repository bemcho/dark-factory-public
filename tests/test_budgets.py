"""Offline coverage of shared host reservations and the supervisor CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import budgets


CLI = Path(__file__).resolve().parents[1] / "integrations/roadside/df-budget"
BOOT = "12345678-1111-4123-8123-123456789abc"


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.root)))
        self.state = self.root / "dark-factory/budgets"
        self.ledger = self.state / "ledger.json"

    def fake_host(self):
        self.clock = self.enterContext(patch.object(budgets, "_now", return_value=100 * 10**9))
        self.boot = self.enterContext(patch.object(budgets, "_boot_id", return_value=BOOT))
        self.enterContext(patch.object(budgets.os, "cpu_count", return_value=8))

    def test_directory_sync_failure_cannot_orphan_a_lease(self):
        self.fake_host()
        def sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("directory sync unsupported")
        with patch.object(os, "fsync", side_effect=sync):
            lease = budgets.reserve("a", ".", {"cpu": 1})
        budgets.release(lease["token"])
        self.assertEqual(budgets.list_reservations(), [])

    def test_writable_state_parent_is_refused(self):
        self.state.parent.mkdir()
        self.state.parent.chmod(0o777)
        with self.assertRaisesRegex(budgets.BudgetError, "parent"):
            budgets.reserve("a", ".", {"cpu": 1})

    def test_lock_and_snapshot_share_a_pinned_directory(self):
        self.fake_host()
        budgets.reserve("a", ".", {"cpu": 1})
        with budgets._locked(write=True) as path:
            self.state.rename(self.root / "moved")
            self.state.mkdir()
            self.assertTrue(path.samefile(self.root / "moved/ledger.json"))

    def test_missing_ledger_reads_empty_without_creating_state(self):
        with patch.object(budgets, "_boot_id", side_effect=AssertionError("no boot probe needed")):
            self.assertEqual(budgets.foreign_reservations(None, "/missing"), {})
            self.assertEqual(budgets.list_reservations(), [])
        self.assertFalse(self.state.exists())

    def test_cpu_uses_all_groups_for_admission_and_no_other_telemetry(self):
        self.fake_host()
        with (patch.object(budgets, "_ram_capacity") as ram, patch.object(budgets, "_gpu_capacity") as gpu,
              patch.object(budgets, "_disk") as disk):
            first = budgets.reserve("a", "/missing", {"cpu": 4})
            budgets.reserve("b", "/missing", {"cpu": 4})
            with self.assertRaisesRegex(budgets.BudgetError, "insufficient cpu"):
                budgets.reserve("b", "/missing", {"cpu": 1})
            ram.assert_not_called()
            gpu.assert_not_called()
            disk.assert_not_called()
        self.assertEqual(first["remaining_seconds"], budgets.DEFAULT_TTL)
        self.assertEqual(budgets.foreign_reservations(None, "/missing"),
                         {"cpu": 8, "ram_gb": 0, "vram_gb": 0, "disk_gb": 0, "gpu_percent": 0})
        self.assertEqual(budgets.foreign_reservations("a", "/missing")["cpu"], 4)

    def test_disk_reservations_share_devices_across_directories(self):
        self.fake_host()
        devices = {"a": 10, "b": 10, "c": 11}
        with patch.object(budgets, "_disk", side_effect=lambda cwd, **kw: (devices[cwd], 100)):
            budgets.reserve("project-a", "a", {"disk_gb": 70, "cpu": 2})
            budgets.reserve("project-c", "c", {"disk_gb": 100, "cpu": 1})
            with self.assertRaisesRegex(budgets.BudgetError, "insufficient disk_gb"):
                budgets.reserve("project-b", "b", {"disk_gb": 31})
            budgets.reserve("project-b", "b", {"disk_gb": 30})
            self.assertEqual(budgets.foreign_reservations(None, "b")["disk_gb"], 100)
            self.assertEqual(budgets.foreign_reservations("project-b", "b"),
                             {"cpu": 3, "ram_gb": 0, "vram_gb": 0, "disk_gb": 70, "gpu_percent": 0})
            self.assertEqual(budgets.foreign_reservations("project-a", "c")["disk_gb"], 100)

    def test_missing_disk_telemetry_refuses_disk_requests(self):
        self.fake_host()
        with self.assertRaisesRegex(budgets.BudgetError, "disk_gb telemetry unavailable"):
            budgets.reserve("a", self.root / "missing", {"disk_gb": 1})
        self.assertFalse(self.ledger.exists())

    def test_ram_uses_available_memory_less_ten_percent_of_total(self):
        self.fake_host()
        meminfo = "MemTotal: 10485760 kB\nMemFree: 1 kB\nMemAvailable: 5242880 kB\n"
        with patch.object(Path, "read_text", return_value=meminfo):
            budgets.reserve("a", self.root, {"ram_gb": 4})
            with self.assertRaisesRegex(budgets.BudgetError, "insufficient ram_gb"):
                budgets.reserve("b", self.root, {"ram_gb": 0.1})
        with patch.object(Path, "read_text", return_value="MemTotal: 10485760 kB\n"):
            with self.assertRaisesRegex(budgets.BudgetError, "ram_gb telemetry unavailable"):
                budgets.reserve("b", self.root, {"ram_gb": 1})

    def test_gpu_keeps_vram_and_compute_headroom_on_each_card(self):
        self.fake_host()
        smi = subprocess.CompletedProcess([], 0, "10240, 5120, 20\n20480, 5120, 50\n")
        with patch.object(budgets.subprocess, "run", return_value=smi):
            budgets.reserve("a", self.root, {"vram_gb": 3, "gpu_percent": 40})
            for key in ("gpu_percent", "vram_gb"):
                with self.subTest(key=key), self.assertRaisesRegex(budgets.BudgetError, f"insufficient {key}"):
                    budgets.reserve("b", self.root, {key: 0.1})

    def test_unknown_gpu_fields_fail_closed_independently(self):
        self.fake_host()
        with patch.object(budgets.subprocess, "run") as probe:
            for row, known, unknown in (("8192, 4096, N/A", "vram_gb", "gpu_percent"),
                                        ("N/A, N/A, 20", "gpu_percent", "vram_gb")):
                with self.subTest(row=row):
                    probe.return_value = subprocess.CompletedProcess([], 0, row)
                    lease = budgets.reserve("a", self.root, {known: 1})
                    with self.assertRaisesRegex(budgets.BudgetError, f"{unknown} telemetry unavailable"):
                        budgets.reserve("b", self.root, {unknown: 1})
                    budgets.release(lease["token"])
            probe.side_effect = FileNotFoundError("nvidia-smi")
            with self.assertRaisesRegex(budgets.BudgetError, "vram_gb telemetry unavailable"):
                budgets.reserve("a", self.root, {"vram_gb": 1})

    def test_renew_resets_monotonic_expiry_and_expired_lease_cannot_return(self):
        self.fake_host()
        first = budgets.reserve("a", self.root, {"cpu": 8}, ttl=10)
        self.clock.return_value = 107 * 10**9
        self.assertEqual(budgets.list_reservations()[0]["remaining_seconds"], 3)
        with patch.object(budgets.os, "cpu_count", return_value=None):
            renewed = budgets.renew(first["token"], ttl=20)
        self.assertEqual(renewed["remaining_seconds"], 20)
        self.clock.return_value = 110 * 10**9
        self.assertEqual(budgets.foreign_reservations(None, self.root)["cpu"], 8)
        self.clock.return_value = 127 * 10**9
        self.assertEqual(budgets.list_reservations(), [])
        for action in (budgets.renew, budgets.release):
            with self.assertRaisesRegex(budgets.BudgetError, "unknown or expired"):
                action(first["token"])
        second = budgets.reserve("b", self.root, {"cpu": 8})
        self.assertNotEqual(first["token"], second["token"])
        self.assertEqual(len(json.loads(self.ledger.read_text())["reservations"]), 1)

    def test_reboot_invalidates_leases_even_if_clock_value_is_earlier(self):
        self.fake_host()
        old = budgets.reserve("a", self.root, {"cpu": 8})
        self.boot.return_value = "12345678-2222-4123-8123-123456789abc"
        self.clock.return_value = 4 * 10**9
        self.assertEqual(budgets.foreign_reservations(None, self.root), {})
        with self.assertRaisesRegex(budgets.BudgetError, "unknown or expired"):
            budgets.renew(old["token"])
        budgets.reserve("b", self.root, {"cpu": 8})
        self.assertEqual([lease["group"] for lease in budgets.list_reservations()], ["b"])

    def test_ledger_keeps_only_digest_and_uses_private_permissions(self):
        self.fake_host()
        token = budgets.reserve("a", self.root, {"cpu": 1})["token"]
        self.assertNotIn(token, self.ledger.read_text())
        self.assertNotIn("token", budgets.list_reservations()[0])
        self.assertNotIn("token", budgets.renew(token))
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        for path in (self.ledger, self.state / "ledger.lock"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        budgets.release(token)
        self.assertEqual(budgets.list_reservations(), [])

    def test_corrupt_state_fails_closed_and_survives_failed_commands(self):
        self.fake_host()
        token = budgets.reserve("a", self.root, {"cpu": 1})["token"]
        valid = self.ledger.read_text()
        for content in ("{", "[]", valid.replace('"cpu": 1', '"cpu": NaN'),
                        valid.replace('"cpu": 1', '"cpu": 1, "cpu": 2'), valid.replace('"version": 1', '"version": 2')):
            with self.subTest(content=content[:40]):
                self.ledger.write_text(content)
                for operation in (lambda: budgets.reserve("b", self.root, {"cpu": 1}),
                                  lambda: budgets.foreign_reservations(None, self.root),
                                  lambda: budgets.release(token)):
                    with self.assertRaisesRegex(budgets.BudgetError, "corrupt budget ledger"):
                        operation()
                self.assertEqual(self.ledger.read_text(), content)

    def test_symlink_ledger_is_refused(self):
        self.fake_host()
        budgets.reserve("a", self.root, {"cpu": 1})
        original = self.root / "original.json"
        self.ledger.rename(original)
        self.ledger.symlink_to(original)
        with self.assertRaisesRegex(budgets.BudgetError, "cannot read budget ledger"):
            budgets.reserve("b", self.root, {"cpu": 1})
        self.assertTrue(self.ledger.is_symlink())

    def test_interrupted_publication_preserves_previous_snapshot(self):
        self.fake_host()
        budgets.reserve("a", self.root, {"cpu": 1})
        original = self.ledger.read_bytes()
        with patch.object(budgets.os, "replace", side_effect=OSError("publication failed")):
            with self.assertRaisesRegex(budgets.BudgetError, "publication failed"):
                budgets.reserve("b", self.root, {"cpu": 1})
        self.assertEqual(self.ledger.read_bytes(), original)
        self.assertEqual({path.name for path in self.state.iterdir()}, {"ledger.json", "ledger.lock"})

    def cli(self, *args, token=None):
        return subprocess.run([CLI, *args], cwd=self.root, input=token, capture_output=True, text=True, timeout=10)

    def test_cli_json_lifecycle_and_stdin_token_from_project_directory(self):
        empty = self.cli("list")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(json.loads(empty.stdout), [])
        grant = self.cli("reserve", "--group", "project", "--cpu", "0.5")
        self.assertEqual(grant.returncode, 0, grant.stderr)
        lease = json.loads(grant.stdout)
        token = lease.pop("token")
        self.assertEqual(json.loads(self.cli("list").stdout)[0]["resources"], {"cpu": 0.5})
        renewed = self.cli("renew", "-", "--ttl", "60", token=token + "\n")
        self.assertEqual(renewed.returncode, 0, renewed.stderr)
        self.assertEqual(json.loads(renewed.stdout)["remaining_seconds"], 60)
        released = self.cli("release", token)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertEqual(json.loads(released.stdout)["group"], "project")
        self.assertEqual(json.loads(self.cli("list").stdout), [])
        for args in (("release", token), ("release", "-", token)):
            failed = self.cli(*args)
            self.assertEqual(failed.returncode, 2)
            self.assertNotIn(token, json.loads(failed.stderr)["error"])

    def test_cli_invalid_inputs_have_no_side_effects(self):
        cases = (("--group", "a"), ("--group", " ", "--cpu", "1"), ("--cpu", "1"),
                 *(("--group", "a", "--cpu", value) for value in ("0", "-1", "nan", "inf", "one")),
                 *(("--group", "a", "--cpu", "1", "--ttl", ttl) for ttl in ("0", "86401", "1.5")),
                 ("--group", "a", "--gpu-percent", "101"))
        for args in cases:
            with self.subTest(args=args):
                result = self.cli("reserve", *args)
                self.assertEqual(result.returncode, 2, result)
                self.assertTrue(json.loads(result.stderr)["error"])
        self.assertFalse(self.state.exists())

    def test_concurrent_processes_cannot_oversubscribe(self):
        # Start each contender with the same two-core capacity and hold them on stdin.
        script = "import os, runpy, sys; os.cpu_count = lambda: 2; sys.stdin.readline(); runpy.run_path(sys.argv.pop(1), run_name='__main__')"
        children = []
        try:
            for index in range(8):
                child = subprocess.Popen([sys.executable, "-B", "-c", script, str(CLI), "reserve", "--group",
                                          f"project-{index}", "--cpu", "1"], cwd=self.root, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                children.append(child)
            for child in children:
                child.stdin.write("\n")
                child.stdin.flush()
            grants = []
            for child in children:
                output, error = child.communicate(timeout=10)
                if child.returncode == 0:
                    grants.append(json.loads(output)["token"])
                else:
                    self.assertEqual(child.returncode, 2, error)
                    self.assertIn("insufficient cpu", json.loads(error)["error"])
            self.assertEqual(len(set(grants)), 2)
            self.assertEqual(len(budgets.list_reservations()), 2)
            self.assertEqual(budgets.foreign_reservations(None, self.root)["cpu"], 2)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()

    def test_concurrent_renew_cannot_resurrect_released_lease(self):
        grant = self.cli("reserve", "--group", "project", "--cpu", "0.5")
        self.assertEqual(grant.returncode, 0, grant.stderr)
        token = json.loads(grant.stdout)["token"] + "\n"
        with ThreadPoolExecutor(max_workers=2) as pool:
            renew = pool.submit(self.cli, "renew", "-", token=token)
            release = pool.submit(self.cli, "release", "-", token=token)
        self.assertEqual(release.result().returncode, 0, release.result().stderr)
        renewed = renew.result()
        if renewed.returncode != 0:
            self.assertEqual(renewed.returncode, 2)
            self.assertIn("unknown or expired", json.loads(renewed.stderr)["error"])
        self.assertEqual(budgets.list_reservations(), [])


if __name__ == "__main__":
    unittest.main()
