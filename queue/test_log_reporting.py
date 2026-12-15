"""Regression tests for concise failure context in `pwq log`."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


QUEUE = Path(__file__).resolve().parent
CLI = QUEUE / "pwq"


class LogReportingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "roadside-queue"
        self.job = self.home / ("a" * 32)
        self.job.mkdir(parents=True)
        self.log = self.job / "run.log"
        (self.job / "job.json").write_text(json.dumps({
            "id": self.job.name,
            "state": "failed",
            "unit": "roadside-queue-fixture.service",
            "log": str(self.log),
        }))

    def show(self, *args):
        env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(self.home))
        return subprocess.run([sys.executable, "-B", CLI, "log", *args, self.job.name],
                              capture_output=True, text=True, env=env, timeout=10)

    def test_long_cargo_log_shows_first_panic_and_summary(self):
        noise = "\n".join(f"test module::case_{i} ... ok" for i in range(500))
        self.log.write_text(noise + """

failures:

---- input::tests::first_broken_case stdout ----

thread 'input::tests::first_broken_case' panicked at src/input.rs:42:9:
assertion `left == right` failed
  left: []
 right: [1, 2]
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace

---- input::tests::second_broken_case stdout ----

thread 'input::tests::second_broken_case' panicked at src/input.rs:88:3:
second failure body

failures:
    input::tests::first_broken_case
    input::tests::second_broken_case

test result: FAILED. 498 passed; 2 failed; 0 ignored; 0 measured; 9.00s
error: test failed, rerun with `--lib`
""")

        result = self.show()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("---- input::tests::first_broken_case stdout ----", result.stdout)
        self.assertIn("assertion `left == right` failed", result.stdout)
        self.assertIn("left: []", result.stdout)
        self.assertIn("test result: FAILED. 498 passed; 2 failed", result.stdout)
        self.assertIn("error: test failed", result.stdout)
        self.assertNotIn("second_broken_case stdout", result.stdout)
        self.assertNotIn("case_499", result.stdout)

    def test_non_cargo_failure_keeps_existing_context_behavior(self):
        self.log.write_text("setup\nerror: compiler failed\ndetail\n")

        result = self.show("-n", "3")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "setup", "error: compiler failed", "detail",
        ])


if __name__ == "__main__":
    unittest.main()
