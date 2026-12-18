"""Exercise global retirement against private repositories and a private registry."""
import json
import sys
import unittest

import df_retire_all
import test_df_retire


class GlobalRetirementTests(unittest.TestCase):
    def setUp(self):
        self.first = self.project()
        self.second = self.project()
        self.second.env = self.first.env
        self.second.registry = self.first.registry

    def project(self):
        project = test_df_retire.RetirementTests()
        self.addCleanup(project.doCleanups)
        project.setUp()
        return project

    def cli(self, *args, code=0):
        return self.first.command(
            sys.executable, "-B", str(test_df_retire.KIT / "df-retire"), "--all",
            "--verbose", *args, code=code,
        )

    def test_discovers_new_repositories_and_waits_for_main(self):
        integration = self.first.integration()
        self.first.deliver(target=integration, branch="integration", historical=True)
        self.assertIn("delivered tip is absent from local main", self.cli("--apply"))
        self.assertTrue(self.first.work.exists())

        self.first.git(self.first.repo, "merge", "--ff-only", "integration")
        self.first.init_run(run=self.first.run.parent / "other" / "run", source=integration,
                            task_branch="task/unrelated")
        self.second.deliver()
        preview = self.cli()
        for project in (self.first, self.second):
            self.assertEqual(preview.count(f"Repository {str(project.repo)!r}"), 1)
            self.assertIn(f"would remove {str(project.work)!r}", preview)
            self.assertTrue(project.work.exists())

        applied = self.cli("--apply")
        for project in (self.first, self.second):
            self.assertIn(f"removed {str(project.work)!r}", applied)
            self.assertFalse(project.work.exists())
            self.assertEqual(project.git(project.repo, "rev-parse", "task/example"), project.tip)
        self.assertEqual(self.cli("--apply").count("0 removed"), 2)

    def test_daily_preview_preserves_last_apply_and_compares_unmerged(self):
        self.first.deliver()
        self.second.init_run()
        root = self.first.registry.root
        latest = root / "retirement-daily.json"
        self.cli("--daily-report")
        self.assertFalse(latest.exists())
        self.assertTrue(self.first.work.exists())
        preview = json.loads((root / "retirement-preview.json").read_text())
        self.assertEqual(preview["totals"], {"eligible": 1, "skipped": 1})
        self.assertIn("differ from local main", preview["repositories"][str(self.second.repo)][0]["reason"])
        self.cli("--apply", "--daily-report")
        published = latest.read_bytes()
        self.assertEqual(json.loads(published)["totals"], {"removed": 1, "skipped": 1})
        self.assertEqual(latest.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.first.work.exists())
        self.assertTrue(self.second.work.exists())
        self.cli("--daily-report")
        self.assertEqual(latest.read_bytes(), published)

    def test_daily_report_exposes_discovery_and_repository_failures(self):
        self.first.init_run()
        self.second.init_run()
        self.second.run.joinpath("events.json").unlink()
        (self.first.repo / ".git" / "df-retirement.json").write_text("{}")
        self.cli("--daily-report", "--apply", code=2)
        root = self.first.registry.root
        latest = root / "retirement-daily.json"
        data = json.loads(latest.read_text())
        self.assertEqual(data["exit_code"], 2)
        self.assertIn(str(self.first.repo), data["errors"][0])
        self.assertIn(str(self.second.run), data["discovery_warnings"][0])
        self.first.registry.path.write_text("invalid")
        self.cli("--daily-report", "--apply", code=2)
        self.assertIn("registry", json.loads(latest.read_text())["errors"][0])

    def test_only_apply_upgrades_legacy_ownership_and_preserves_missing_entries(self):
        self.first.init_run()
        self.second.init_run()
        registry = self.first.registry
        rows = registry.records()
        for row in rows:
            row.pop("task_scope", None)
        with registry.locked():
            registry.write(rows)
        self.second.run.joinpath("events.json").unlink()
        df_retire_all.repositories(registry)
        self.assertEqual(registry.records(), rows)
        df_retire_all.repositories(registry, apply=True)
        upgraded, missing = registry.records()
        self.assertEqual(missing, rows[1])
        self.assertEqual(upgraded.pop("task_scope")["git_common_dirs"], [str(self.first.repo / ".git")])
        self.assertEqual(upgraded, rows[0])

    def test_repository_failure_does_not_stop_the_sweep(self):
        self.first.deliver()
        self.second.deliver()
        broken, healthy = sorted((self.first, self.second), key=lambda project: project.repo)
        (broken.repo / ".git" / "df-retirement.json").write_text("{}")
        applied = self.cli("--apply", code=2)
        self.assertTrue(broken.work.exists())
        self.assertFalse(healthy.work.exists())
        self.assertIn(f"removed {str(healthy.work)!r}", applied)

    def test_global_mode_uses_repository_standing_authority(self):
        config, store, flow = self.first.handoff_fixture()
        config.rename(self.first.repo / ".git" / "df-retirement.json")
        before = store.journal.read_bytes(), flow.read_bytes()
        self.assertIn("would check original evidence and reconcile", self.cli())
        self.assertEqual((store.journal.read_bytes(), flow.read_bytes()), before)
        self.assertTrue(self.first.work.exists())

    def test_unavailable_catalog_entry_leaves_other_repositories_discoverable(self):
        self.first.deliver()
        self.second.init_run()
        self.second.run.joinpath("events.json").unlink()
        repos, warnings = df_retire_all.repositories(self.first.registry)
        self.assertEqual(repos, {self.first.repo / ".git": self.first.repo})
        self.assertEqual(len(warnings), 1)
        self.assertIn(str(self.second.run), warnings[0])

    def test_selection_rejects_reconciliation_config_in_global_mode(self):
        self.cli("--reconcile-config", str(self.first.root / "authority.json"), code=2)


if __name__ == "__main__":
    unittest.main()
