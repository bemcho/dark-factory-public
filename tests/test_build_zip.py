"""tools/build-zip packs committed content only, and validates the operator index."""
import os
import runpy
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "build-zip"


@unittest.skipUnless((REPO / ".git").exists(), "the ZIP is built from a Git checkout")
class BuildZipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tooling, self.wt = self.root / "tooling", self.root / "wt"
        for root in (self.tooling / "skills", self.wt / "briefs"):
            root.mkdir(parents=True)
            (root / "private.txt").write_text("local-only")

    def build(self, *args):
        env = dict(os.environ, AGENTIC_TOOLING=str(self.tooling), DF_WT=str(self.wt))
        return subprocess.run([sys.executable, str(TOOL), str(self.root / "out.zip"), *args], env=env, text=True,
                              capture_output=True)

    def test_only_public_skills_ship(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        with zipfile.ZipFile(self.root / "out.zip") as archive:
            names = archive.namelist()
            self.assertFalse(any("/extras/" in path or path.endswith("private.txt") for path in names))
            for skill in ("dark-factory", "df-orc", "df-dev"):
                path = f"dark-factory/skills/{skill}/SKILL.md"
                self.assertIn(f"name: {skill}\n", archive.read(path).decode())

    def test_feature_index_must_list_flow(self):
        check = runpy.run_path(str(TOOL))["check_feature_index"]
        skill = (REPO / "skills/dark-factory/SKILL.md").read_text()
        with self.assertRaisesRegex(SystemExit, "df-flow"):
            check("HEAD", skill.replace("`df-flow`", ""))

    def test_archive_preserves_legacy_queue_symlink_and_runs_extracted_help(self):
        done = self.build("--core-only")
        self.assertEqual(done.returncode, 0, done.stderr)
        with zipfile.ZipFile(self.root / "out.zip") as archive:
            self.assertFalse(any("/skills/" in path for path in archive.namelist()))
            name = "dark-factory/integrations/roadside/pwq"
            self.assertTrue(stat.S_ISLNK(archive.getinfo(name).external_attr >> 16))
            self.assertEqual(archive.read(name), b"../../queue/pwq")
            # zipfile.extractall does not preserve symlinks or executable modes.
            for entry in archive.infolist():
                path = self.root / "unpacked" / entry.filename
                mode = entry.external_attr >> 16
                if stat.S_ISLNK(mode):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.symlink_to(archive.read(entry).decode())
                else:
                    archive.extract(entry, self.root / "unpacked")
                    if not entry.is_dir() and mode:
                        path.chmod(mode & 0o777)
        root = self.root / "unpacked/dark-factory"
        cli = root / "integrations/roadside/pwq"
        self.assertTrue(cli.is_symlink())
        env = dict(os.environ)
        env.pop("PWQ_DRIVER", None)
        help_result = subprocess.run([cli, "--help"], cwd=root, env=env,
                                     capture_output=True, text=True)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("walk", help_result.stdout)

        budget_cli = root / "integrations/roadside/df-budget"
        env["XDG_STATE_HOME"] = str(self.root / "state")
        budget_result = subprocess.run([budget_cli, "list"], cwd=self.wt, env=env, capture_output=True, text=True)
        self.assertEqual(budget_result.returncode, 0, budget_result.stderr)
        self.assertEqual(budget_result.stdout.strip(), "[]")
        supervisor_result = subprocess.run(
            [sys.executable, "-B", "-m", "dark_factory.supervisor", "archive", "--handoff-status"],
            cwd=root, env=env, capture_output=True, text=True)
        self.assertEqual(supervisor_result.returncode, 0, supervisor_result.stderr)
        self.assertEqual(supervisor_result.stdout.strip(), "null")
