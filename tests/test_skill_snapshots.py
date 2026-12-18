"""Validate the checkout's skills without creating a distribution."""
from pathlib import Path
import runpy
import unittest

REPO = Path(__file__).resolve().parents[1]
PACKAGING = runpy.run_path(str(REPO / "tools" / "build-zip"))


@unittest.skipUnless((REPO / ".git").exists(), "skill snapshots require a Git checkout")
class SkillSnapshotTests(unittest.TestCase):
    def test_checkout_contains_the_same_skills_as_the_full_distribution(self):
        parts = PACKAGING["TOOLING_PARTS"]
        expected = {key for key in parts if key.startswith("skills/")}
        skills = {path.parent.relative_to(REPO).as_posix() for path in (REPO / "skills").glob("*/SKILL.md")}
        self.assertEqual(skills, expected)
        for folder in skills:
            path = REPO / folder / "SKILL.md"
            self.assertFalse(path.is_symlink() or path.parent.is_symlink())
            self.assertIn(f"name: {path.parent.name}\n", path.read_text())

    def test_feature_index_covers_public_commands(self):
        skill = (REPO / "skills/dark-factory/SKILL.md").read_text()
        PACKAGING["check_feature_index"]("HEAD", skill)
