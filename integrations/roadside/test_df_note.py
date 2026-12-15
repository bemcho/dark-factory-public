"""Registry discovery through the df-note CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

KIT = Path(__file__).resolve().parent
FACTORY = KIT.parents[1]
sys.path.insert(0, str(FACTORY))

from dark_factory.registry import RunRegistry  # noqa: E402
from dark_factory.state import RunStore  # noqa: E402


class DfNoteRegistryTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()
        self.env = dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"),
                        DF_PYTHON=sys.executable)
        self.env.pop("DF_DOCS", None)
        self.env.pop("DF_FACTORY", None)
        self.registry = RunRegistry(self.root / "state" / "dark-factory")

    def make_run(self, group, task="task", *, day="2026-12-14"):
        folder = self.root / group / "reviews" / f"{day}-{task}-factory"
        (folder / "handoffs").mkdir(parents=True)
        store = RunStore(folder / "run")
        store.append({"type": "init", "project": {
            "id": f"{group}-{task}", "name": task, "outcome": "Fixture", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "project_group": {"id": group, "name": group},
            "tasks": [{"id": task, "depends_on": [], "checks": ["test"], "workspace": str(folder / "work"),
                       "artifacts": ["file"], "delivery": {
                           "adapter": "files", "source": str(folder / "work"),
                           "destination": str(folder / "delivery"), "expected_base": None,
                       }}],
        }})
        store.append({"type": "claim", "task_id": task, "attempt_id": f"{task}-attempt-1", "worker": "fixture"})
        self.registry.register(store.root)
        return folder

    def note(self, name="task", **env):
        return subprocess.run([sys.executable, "-B", str(KIT / "df-note"), name, "Progress recorded"],
                              cwd=self.root, env=self.env | env, text=True, capture_output=True)

    def assert_recorded(self, folder):
        journal = json.loads((folder / "run" / "events.json").read_text())
        self.assertEqual(journal[-1]["message"], "Progress recorded")
        self.assertTrue((folder / "handoffs" / "01-progress-recorded.json").is_file())

    def test_selects_unique_registered_task_from_outside_project(self):
        target = self.make_run("demogame")
        other = self.make_run("roadside", "different-task")

        result = self.note()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_recorded(target)
        self.assertEqual(list((other / "handoffs").iterdir()), [])

    def test_ambiguity_names_projects_and_does_not_record_either_run(self):
        runs = [self.make_run(group) for group in ("demogame", "roadside")]

        result = self.note()

        self.assertEqual(result.returncode, 1)
        self.assertIn("ambiguous", result.stderr)
        self.assertIn("DF_DOCS", result.stderr)
        for folder in runs:
            self.assertIn(str(folder.parent), result.stderr)
            self.assertEqual(list((folder / "handoffs").iterdir()), [])
            journal = json.loads((folder / "run" / "events.json").read_text())
            self.assertEqual(journal[-1]["type"], "claim")

    def test_explicit_docs_selects_latest_run_and_prevents_registry_fallback(self):
        old = self.make_run("demogame", day="2026-12-13")
        latest = self.make_run("demogame")
        other = self.make_run("roadside")

        result = self.note(DF_DOCS=str(latest.parent))
        missing = self.note(DF_DOCS=str(self.root / "other-project" / "reviews"))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_recorded(latest)
        for folder in (old, other):
            self.assertEqual(list((folder / "handoffs").iterdir()), [])
        self.assertEqual(missing.returncode, 1)
        self.assertIn("other-project", missing.stderr)

    def test_missing_run_names_registry_and_known_project(self):
        folder = self.make_run("demogame", "another-task")

        result = self.note()

        self.assertEqual(result.returncode, 1)
        self.assertIn("no registered run for 'task'", result.stderr)
        self.assertIn("demogame", result.stderr)
        self.assertIn(str(self.registry.path), result.stderr)
        self.assertEqual(list((folder / "handoffs").iterdir()), [])

    def test_unavailable_same_name_run_prevents_writing_to_other_project(self):
        unavailable = self.make_run("demogame")
        other = self.make_run("roadside")
        (unavailable / "run" / "events.json").unlink()

        result = self.note()

        self.assertEqual(result.returncode, 1)
        self.assertIn("unavailable", result.stderr)
        self.assertIn("demogame", result.stderr)
        self.assertIn(str(unavailable), result.stderr)
        self.assertEqual(list((other / "handoffs").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
