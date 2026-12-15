"""Tracked project inspection through the running monitor."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from dark_factory.state import RunStore


class ProjectFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "main"
        self.work = self.root / "worker"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        self.git(self.repo, "config", "user.name", "Test")
        (self.repo / "README.md").write_text("# Original\n")
        (self.repo / "src.rs").write_text("fn hello() {}\n")
        (self.repo / "plot.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>')
        (self.repo / "outside").symlink_to("/etc/hosts")
        self.git(self.repo, "add", "README.md", "src.rs", "plot.svg", "outside")
        self.git(self.repo, "commit", "-m", "base")
        self.base = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "worktree", "add", "-b", "task", str(self.work))
        self.store = RunStore(self.root / "run")
        self.delivery = {"adapter": "git", "source": str(self.work), "destination": str(self.repo),
                         "branch": "task", "target_branch": "main", "expected_base": self.base}
        self.store.append({"type": "init", "project": {
            "id": "files", "name": "Project files", "outcome": "Inspect", "revision": "1",
            "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
            "tasks": [{"id": "task", "workspace": str(self.work), "artifacts": ["README.md"],
                       "checks": ["look"], "depends_on": [], "delivery": self.delivery}],
        }})
        self.process = subprocess.Popen(
            [sys.executable, "-m", "dark_factory", "--run-dir", str(self.store.root),
             "monitor", "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop)
        self.url = self.process.stdout.readline().strip()
        self.assertRegex(self.url, r"^http://127\.0\.0\.1:\d+/$")

    @staticmethod
    def git(repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def stop(self):
        self.process.terminate()
        self.process.communicate(timeout=5)

    def get(self, route, **params):
        with urlopen(self.url + route + "?" + urlencode({"task": "task", **params}), timeout=10) as response:
            return response.read(), response.headers

    def index(self):
        return json.loads(self.get("api/project-files")[0])

    def file(self, path, revision):
        return json.loads(self.get("api/project-file", path=path, revision=revision)[0])

    def claim(self):
        self.store.append({"type": "claim", "task_id": "task", "attempt_id": "one", "worker": "writer"})

    def test_ready_and_running_inspect_immutable_files_not_worktree(self):
        self.assertEqual(self.index()["revision"], self.base)
        self.claim()
        (self.work / "README.md").write_text("# Dirty\n")
        (self.work / "untracked.txt").write_text("private")
        listed = self.index()
        self.assertEqual(listed["revision"], self.base)
        self.assertEqual(set(listed["files"]), {"README.md", "src.rs", "plot.svg"})
        self.assertEqual(self.file("README.md", self.base)["text"], "# Original\n")
        for name in ("outside", "untracked.txt", "../README.md", "/etc/hosts"):
            with self.subTest(name=name), self.assertRaises(HTTPError) as failure:
                self.file(name, self.base)
            failure.exception.close()

    def test_changed_checkpoint_stales_reads(self):
        self.claim()
        (self.work / "README.md").write_text("# New\n")
        self.git(self.work, "add", "README.md")
        self.git(self.work, "commit", "-m", "change")
        new = self.git(self.work, "rev-parse", "HEAD")
        self.assertEqual(self.index()["revision"], new)
        with self.assertRaises(HTTPError) as failure:
            self.file("README.md", self.base)
        failure.exception.close()
        self.assertEqual(self.file("README.md", new)["text"], "# New\n")
        image, headers = self.get("api/project-image", path="plot.svg", revision=new)
        self.assertTrue(image.startswith(b"<svg"))
        self.assertEqual(headers["Content-Type"], "image/svg+xml")
        self.assertIn("sandbox", headers["Content-Security-Policy"])

    def test_delivered_candidate_survives_worktree_removal_and_later_main(self):
        self.claim()
        (self.work / "README.md").write_text("# Delivered\n")
        self.git(self.work, "add", "README.md")
        self.git(self.work, "commit", "-m", "change")
        candidate = self.git(self.work, "rev-parse", "HEAD")
        self.store.append({"type": "candidate", "task_id": "task", "attempt_id": "one",
                           "identity": candidate, "evidence": [{
                               "check_id": "look", "candidate_identity": candidate, "method": "read",
                               "result": "pass", "reference": "README.md", "source": "worker",
                               "timestamp": "2026-12-04T12:00:00Z"}]})
        self.store.append({"type": "review", "task_id": "task", "attempt_id": "one", "identity": candidate,
                           "reviewer": "reviewer", "decision": "accept", "delivery": self.delivery,
                           "checks": {"look": "pass"}})
        self.store.append({"type": "approve", "task_id": "task", "attempt_id": "one", "identity": candidate,
                           "approver": "operator", "authority": "fixture", "delivery": self.delivery})
        # Simulate the authorized operator's merge in this disposable fixture;
        # CLI then reconciles the exact existing merge.
        self.git(self.repo, "merge", "--no-ff", "task", "-m", "fixture merge")
        delivered = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir",
                                    str(self.store.root), "deliver", "task"], capture_output=True, text=True)
        self.assertEqual(delivered.returncode, 0, delivered.stderr)
        self.git(self.repo, "worktree", "remove", str(self.work))
        (self.repo / "README.md").write_text("# Later\n")
        self.git(self.repo, "add", "README.md")
        self.git(self.repo, "commit", "-m", "later")
        self.assertEqual(self.index()["revision"], candidate)
        self.assertEqual(self.file("README.md", candidate)["text"], "# Delivered\n")


class ReportFileTests(unittest.TestCase):
    def test_declared_chart_in_verified_report(self):
        from dark_factory.promotion import identify
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "report"
            source.mkdir()
            (source / "README.md").write_text("# Report\n![Chart](chart.svg)\n")
            for name in ("chart.svg", "private.svg"):
                (source / name).write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>')
            store = RunStore(root / "run")
            delivery = {"adapter": "files", "source": str(source),
                        "destination": str(root / "published"), "expected_base": None}
            store.append({"type": "init", "project": {
                "id": "report", "name": "Report", "outcome": "Inspect", "revision": "1",
                "inputs": {}, "scope": "local", "approval_policy": "explicit", "budget": {},
                "tasks": [{"id": "task", "workspace": str(source), "artifacts": ["README.md", "chart.svg"],
                           "checks": ["look"], "depends_on": [], "delivery": delivery}],
            }})
            store.append({"type": "claim", "task_id": "task", "attempt_id": "one", "worker": "writer"})
            revision = identify(source)
            store.append({"type": "candidate", "task_id": "task", "attempt_id": "one",
                          "identity": revision, "evidence": [{
                              "check_id": "look", "candidate_identity": revision, "method": "read",
                              "result": "pass", "reference": "README.md", "source": "worker",
                              "timestamp": "2026-12-04T12:00:00Z"}]})
            store.append({"type": "review", "task_id": "task", "attempt_id": "one", "identity": revision,
                          "reviewer": "reviewer", "decision": "accept", "delivery": delivery,
                          "checks": {"look": "pass"}})
            store.append({"type": "approve", "task_id": "task", "attempt_id": "one", "identity": revision,
                          "approver": "operator", "authority": "fixture", "delivery": delivery})
            delivered = subprocess.run([sys.executable, "-m", "dark_factory", "--run-dir",
                                        str(store.root), "deliver", "task"], capture_output=True, text=True)
            self.assertEqual(delivered.returncode, 0, delivered.stderr)
            process = subprocess.Popen(
                [sys.executable, "-m", "dark_factory", "--run-dir", str(store.root),
                 "monitor", "--port", "0"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                url = process.stdout.readline().strip()

                def get(route, **params):
                    with urlopen(url + route + "?" + urlencode({"task": "task", **params}), timeout=10) as response:
                        return response.read(), response.headers

                result = json.loads(get("api/project-files")[0])
                self.assertEqual(set(result["files"]), {"README.md", "chart.svg"})
                self.assertEqual(result["revision"], revision)
                self.assertEqual(json.loads(get("api/project-file", path="chart.svg", revision=revision)[0]),
                                 {"kind": "image"})
                self.assertTrue(get("api/project-image", path="chart.svg", revision=revision)[0].startswith(b"<svg"))
                with self.assertRaises(HTTPError) as failure:
                    get("api/project-image", path="private.svg", revision=revision)
                failure.exception.close()
                (root / "published" / "chart.svg").write_text("Changed")
                with self.assertRaises(HTTPError) as failure:
                    get("api/project-image", path="chart.svg", revision=revision)
                failure.exception.close()
            finally:
                process.terminate()
                process.communicate(timeout=5)
