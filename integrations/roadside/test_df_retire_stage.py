from contextlib import nullcontext
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

import df_flow as flow

retire = runpy.run_path(str(Path(__file__).with_name("df-retire-stage")))["retire"]


class StageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.registry = flow.RunRegistry(root)
        self.path = root / "flow.json"
        self.path.write_text("{}")
        self.target = root / "flows/demo/state.json"
        self.target.parent.mkdir(parents=True)
        self.head = "a" * 40
        self.mapping = {"b" * 40: self.head}
        ident = "c" * 32
        self.receipt = root / ident / "job.json"
        self.receipt.parent.mkdir()
        self.receipt.write_text(json.dumps(dict(id=ident, revision="b" * 40, kind="test",
                                                checkout_branch="integration", state="failed")))
        check = dict(submission=dict(id=ident, revision=self.head), queue_home=str(root), phase="test")
        job = dict(flow.new_job(), phase="blocked", job_id=ident, merge_revision=self.head,
                   reviewed_revision="d" * 40, revision=self.head)
        self.state = dict(group="demo", jobs=dict(old=job, other=flow.new_job()), leases={"other": {}},
                          integration=str(root), target="integration", stage_owner="old", stage_phases=["test"],
                          stage_batch=dict(members=["old"], merged=1, base="e" * 40,
                                           head=self.head, checks=[check]))
        self.manifest = dict(group="demo", jobs=[dict(name="old")], phases=["test"], integration=str(root))
        for name, value in [("RunRegistry", self.registry), ("read_manifest", self.manifest),
                            ("integration_branch", "integration")]:
            p = patch.object(flow, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.base = self.head
        def git(repo, command, *args):
            if command == "show":
                return "e" * 40 + " " + "d" * 40
            return self.base if command == "merge-base" else self.head
        p = patch.dict(retire.__globals__, _git=git, _require_quiet=lambda repo: None,
                       staging_lock=lambda *a, **kw: nullcontext(), group_receipts=lambda *a, **kw: [])
        p.start()
        self.addCleanup(p.stop)
        self.target.write_text(json.dumps(self.state))

    def call(self, apply=True):
        return retire(self.path, "old", self.head, self.mapping, apply)

    def test_preview_apply_and_repeat(self):
        self.assertFalse(self.call(False)["applied"])
        self.assertEqual(json.loads(self.target.read_text()), self.state)
        self.assertTrue(self.call()["applied"])
        state = flow.load_state(self.target, "demo")
        self.assertNotIn("stage_owner", state)
        self.assertEqual(state["leases"], self.state["leases"])
        self.assertEqual(state["jobs"]["old"]["phase"], "blocked")
        self.assertEqual(state["jobs"]["old"]["retired_stage"]["batch"], self.state["stage_batch"])
        with self.assertRaises(ValueError):
            self.call()

    def test_guards(self):
        with flow.controller_lock(self.registry, "demo"), self.assertRaisesRegex(ValueError, "controller"):
            self.call()
        self.manifest["jobs"] += [dict(name="next", depends_on=["old"])]
        with self.assertRaisesRegex(ValueError, "dependents"):
            self.call()
        self.manifest["jobs"].pop()
        with patch.dict(retire.__globals__, group_receipts=lambda *a, **kw: ["busy"]):
            with self.assertRaisesRegex(ValueError, "queue still active"):
                self.call()
        self.base = "f" * 40
        with self.assertRaisesRegex(ValueError, "local main"):
            self.call()
        self.mapping.clear()
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.call()
        self.assertEqual(json.loads(self.target.read_text()), self.state)

    def duplicate_fixture(self):
        self.state["archived_jobs"] = dict(done=dict(flow.new_job(), phase="verified", attempt=1))
        self.state["jobs"]["done"] = dict(flow.new_job(), reason="existing run done")
        self.target.write_text(json.dumps(self.state))
        return runpy.run_path(str(Path(__file__).with_name("df-archive-jobs")))["archive"]

    def test_duplicate_repair_preserves_history_and_other_work(self):
        archive = self.duplicate_fixture()
        original = self.target.read_bytes()
        self.assertFalse(archive(self.path, False, "done")["applied"])
        self.assertEqual(self.target.read_bytes(), original)
        with flow.controller_lock(self.registry, "demo"), self.assertRaisesRegex(ValueError, "controller"):
            archive(self.path, True, "done")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        result = archive(self.path, True, "done")
        self.assertEqual(Path(result["backup"]).read_bytes(), original)
        del self.state["jobs"]["done"]
        self.assertEqual(flow.load_state(self.target, "demo"), self.state)
        with self.assertRaisesRegex(ValueError, "expected a duplicate"):
            archive(self.path, True, "done")

    def test_duplicate_repair_requires_durable_backup_and_valid_remainder(self):
        archive = self.duplicate_fixture()
        with patch("os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            archive(self.path, True, "done")
        self.assertEqual(json.loads(self.target.read_text()), self.state)
        self.state["archived_jobs"]["other"] = flow.new_job()
        self.target.write_text(json.dumps(self.state))
        with self.assertRaisesRegex(ValueError, "invalid job archive"):
            archive(self.path, True, "done")
        self.assertEqual(json.loads(self.target.read_text()), self.state)

    def test_duplicate_repair_rejects_activity_or_reused_name(self):
        archive = self.duplicate_fixture()
        job = self.state["jobs"]["done"]
        for fields in [dict(attempt=1), dict(revision="a"), dict(launch="x"),
                       dict(phase="working"), dict(reason=""), dict(uncertain_dispatch=True)]:
            self.state["jobs"]["done"] = dict(job, **fields)
            self.target.write_text(json.dumps(self.state))
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "unstarted"):
                archive(self.path, True, "done")
            self.assertEqual(json.loads(self.target.read_text()), self.state)
        self.state["jobs"]["done"] = job
        self.state["leases"]["done"] = {}
        self.target.write_text(json.dumps(self.state))
        with self.assertRaisesRegex(ValueError, "unleased"):
            archive(self.path, True, "done")
        del self.state["leases"]["done"]
        self.target.write_text(json.dumps(self.state))
        self.manifest["jobs"].append(dict(name="done"))
        with self.assertRaisesRegex(ValueError, "archived"):
            archive(self.path, True, "done")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_archive_preserves_owner_and_protection(self):
        from df_retire import flow_states
        archive = runpy.run_path(str(Path(__file__).with_name("df-archive-jobs")))["archive"]
        with self.assertRaisesRegex(ValueError, "leased"):
            archive(self.path, True)
        self.state["leases"].clear()
        self.target.write_text(json.dumps(self.state))
        self.assertEqual(archive(self.path, False)["archived"], 1)
        self.assertEqual(json.loads(self.target.read_text()), self.state)
        self.assertEqual(archive(self.path, True)["archived"], 1)
        self.assertEqual(archive(self.path, True)["archived"], 0)
        state = flow.load_state(self.target, "demo")
        self.assertEqual(set(state["jobs"]), {"old"})
        self.assertEqual(state["stage_batch"], self.state["stage_batch"])
        self.assertEqual(next(flow_states(self.registry))[1]["jobs"], self.state["jobs"])
        self.manifest["jobs"].append(dict(name="other"))
        with self.assertRaisesRegex(ValueError, "archived"):
            flow.validate_reload(self.manifest, "integration", state)
