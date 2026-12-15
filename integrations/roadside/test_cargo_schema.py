"""Schema checks for the commands driver's optional Cargo policy flag."""
import sys
from pathlib import Path
import unittest

QUEUE = Path(__file__).resolve().parents[2] / "queue"
sys.path.insert(0, str(QUEUE))
sys.path.insert(0, str(QUEUE / "drivers"))
import commands


class CargoSchemaTests(unittest.TestCase):
    def config(self, **extra):
        return {"phases": {"check": {"run": ["true"]}}, **extra}

    def test_queue_only_cargo_accepts_only_json_booleans(self):
        for value in (True, False):
            with self.subTest(value=value):
                commands.validate_config(self.config(queue_only_cargo=value))

    def test_queue_only_cargo_is_optional(self):
        commands.validate_config(self.config())

    def test_queue_only_cargo_rejects_non_booleans(self):
        for value in ("true", 1, 0, None, [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "queue_only_cargo must be a boolean"):
                    commands.validate_config(self.config(queue_only_cargo=value))


if __name__ == "__main__":
    unittest.main()
