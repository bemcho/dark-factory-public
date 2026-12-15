"""Resource admission tests using only synthetic flow snapshots."""
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import df_resources


class ResourceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {"resources": {"cpu": 8, "ram_gb": 24, "disk_gb": 100},
                         "line_limits": {"backend": 1}}
        self.job = {"name": "next", "cwd": "/tmp", "line": "backend",
                    "resources": {"cpu": 2, "ram_gb": 4, "disk_gb": 10}}
        self.state = {"group": "fixture", "jobs": {}, "leases": {}}
        self.capacity = {"cpu": 8.0, "ram_gb": 24.0, "disk_gb": 100.0}
        budgets = ModuleType("dark_factory.budgets")
        budgets.reservations_by_group = lambda cwd: {}
        self.enterContext(patch.dict(sys.modules, {"dark_factory.budgets": budgets}))
        self.measurement = patch.object(df_resources, "measure", return_value=self.capacity)
        self.measurement.start()
        self.addCleanup(self.measurement.stop)

    def lease(self, name, **values):
        lease = {"line": None, "resources": {}, "paths": [], "resource_keys": []}
        lease.update(values)
        self.state["leases"][name] = lease
        self.state["jobs"][name] = {"phase": "working", "reason": "", "updated": 0,
                                    "attempt": 1, "revision": "fixture"}

    def test_admits_when_requested_resources_fit_configured_capacities(self):
        self.lease("existing", resources={"cpu": 5, "ram_gb": 18, "disk_gb": 80})
        self.assertEqual(df_resources.reason(self.manifest, self.job, self.state), "")

    def test_host_measurements_are_separate_from_project_ceilings(self):
        self.manifest["resources"] = {"cpu": 2, "ram_gb": 3, "disk_gb": 4}
        self.measurement.stop()
        try:
            with patch.object(df_resources.os, "cpu_count", return_value=16), \
                    patch.object(df_resources, "_available_ram_gb", return_value=32), \
                    patch.object(df_resources.shutil, "disk_usage",
                                 return_value=SimpleNamespace(free=10 * 1024**3)):
                measured = df_resources.measure(self.manifest, self.job)
        finally:
            self.measurement.start()
        self.assertEqual(measured, {"cpu": 16, "ram_gb": 32, "disk_gb": 10})

    def test_blocks_cpu_ram_and_disk_over_configured_thresholds(self):
        for resource, amount in (("cpu", 7), ("ram_gb", 23), ("disk_gb", 99)):
            with self.subTest(resource=resource):
                self.state["leases"].clear()
                self.job["resources"][resource] = amount
                self.lease("existing", resources={resource: 2})
                self.assertIn(f"waiting for {resource} capacity", df_resources.reason(
                    self.manifest, self.job, self.state))
                self.job["resources"][resource] = {"cpu": 2, "ram_gb": 4, "disk_gb": 10}[resource]

    def test_blocks_gpu_and_lane_leases_but_allows_different_lanes(self):
        self.job["resources"].update(gpu=True, lane="build-a")
        self.lease("walk", resources={"gpu": "primary", "lane": "build-b"})
        self.assertIn("GPU lease", df_resources.reason(self.manifest, self.job, self.state))
        self.state["leases"]["walk"]["resources"].pop("gpu")
        self.assertEqual(df_resources.reason(self.manifest, self.job, self.state), "")
        self.state["leases"]["walk"]["resources"]["lane"] = "build-a"
        self.assertIn("lane build-a", df_resources.reason(self.manifest, self.job, self.state))

    def test_blocks_intersecting_explicit_paths_and_resource_keys(self):
        self.job["paths"] = ["/workspace/tree/src"]
        self.lease("writer", paths=["/workspace/tree"])
        self.assertIn("overlapping job paths", df_resources.reason(self.manifest, self.job, self.state))
        self.state["leases"]["writer"]["paths"] = ["/other/tree"]
        self.job["resource_keys"] = ["shared-renderer"]
        self.state["leases"]["writer"]["resource_keys"] = ["shared-renderer"]
        self.assertIn("resource key shared-renderer", df_resources.reason(self.manifest, self.job, self.state))

    def test_paths_and_keys_can_be_disjoint(self):
        self.job["paths"] = ["/workspace/one"]
        self.job["resource_keys"] = ["renderer-a"]
        self.lease("other", paths=["/workspace/two"], resource_keys=["renderer-b"])
        self.assertEqual(df_resources.reason(self.manifest, self.job, self.state), "")

    def test_enforces_per_line_limit_and_ignores_terminal_leases(self):
        self.lease("backend-job", line="backend")
        self.assertIn("line backend capacity", df_resources.reason(self.manifest, self.job, self.state))
        self.state["jobs"]["backend-job"]["phase"] = "verified"
        self.assertEqual(df_resources.reason(self.manifest, self.job, self.state), "")

    def test_validates_resource_shapes(self):
        self.job["resources"] = []
        with self.assertRaisesRegex(ValueError, "resources must be an object"):
            df_resources.reason(self.manifest, self.job, self.state)

    def test_write_scope_requires_canonical_relative_paths(self):
        self.assertIsNone(df_resources.write_scope({}))
        self.assertEqual(df_resources.write_scope({"write_scope": []}), [])
        self.assertEqual([str(path) for path in df_resources.write_scope({"write_scope": [".", "a/b"]})],
                         [".", "a/b"])
        for paths in ("src", [""], ["/etc"], ["../src"], ["a/../a"], ["a//b"], ["a", "a"], ["a\0b"]):
            with self.subTest(paths=paths), self.assertRaisesRegex(ValueError, "write_scope"):
                df_resources.write_scope({"write_scope": paths})


if __name__ == "__main__":
    unittest.main()
