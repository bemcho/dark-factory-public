import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dark_factory import channel, supervisor, tooling_requests


class ProjectTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=home))
        self.root = Path(home) / "dark-factory"
        self.root.mkdir(mode=0o700)
        self.state = self.root / "incidents.json"
        self.relay = self.enterContext(patch.object(supervisor.channel_relay, "status", side_effect=lambda project, lane: {"bound": lane != "DF-orc-1"}))
        self.credit = self.enterContext(patch.object(supervisor.credit_wait, "status", return_value=[]))

    def tick(self, now, counts=None, *, peer=None, **extra):
        for lane in ["one", "two"]:
            group = "demo-" + lane
            path = self.root / "flows" / group / "heartbeat.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            work = {"working": 1} if lane == "two" else ({"blocked": 1} if counts is None else counts)
            beat = dict(event="heartbeat", group=group, timestamp=now, counts=work, manifest_job_ids=["task"])
            if lane == "one":
                beat.update(extra)
            elif peer:
                beat.update(peer)
            path.write_text(json.dumps(beat))
        return supervisor.supervise_lanes("demo", ["one", "two"], self.root, self.state, now)

    def stage_notice(self, *, project="demo", ack=True, pin=None, created=1300):
        group = f"{project}-one"
        folder = self.root / "flows" / group
        folder.mkdir(parents=True, exist_ok=True)
        receipt, incident = "a" * 32, "b" * 32
        owner = dict(phase="blocked", job_id=receipt, updated=1)
        repair = dict(phase="blocked", reason="worker exited without a new commit", updated=80,
                      attempt=1, spec={"repair_for": "task"})
        request = dict(status="delivered", id=incident, created=80)
        supervisor.durable_json(folder / "state.json", dict(
            group=group, stage_owner="task", jobs=dict(task=owner, fix=repair),
            escalation=dict(request=request, covered={"task": "fingerprint"})))
        args = dict(blocked_stage_id=receipt, manifest_job_ids=["task", "fix"])
        if project == "demo":
            for now in (1, 601, 1201):
                with patch("time.time", return_value=now):
                    self.tick(now, **args)
            for msg in channel.inbox(project, channel.PROJECT_OWNER):
                channel.ack(project, channel.PROJECT_OWNER, msg["id"])
        supervisor.channel_relay.subscribe(project, "one")
        with patch("time.time", return_value=created):
            msg = channel.send(project, channel.PROJECT_OWNER, "one", f"private details {pin or incident}.")
        if ack:
            channel.ack(project, "one", msg["id"])
        return msg, args

    def test_acknowledged_decision_after_old_followup_requires_real_progress(self):
        msg, args = self.stage_notice()
        before = json.loads(self.state.read_text())["one"]
        self.tick(1899, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        self.tick(1900, **args)
        notice, = channel.inbox("demo", channel.PROJECT_OWNER)
        for word in (msg["id"], "one/task", "a" * 32, "acknowledged", "fix", "retry_workers"):
            self.assertIn(word, notice["text"])
        self.assertNotIn("private", notice["text"])
        self.assertEqual(json.loads(self.state.read_text())["one"]["wake_at"], before["wake_at"])
        channel.ack("demo", channel.PROJECT_OWNER, notice["id"])
        self.state.unlink()
        for now in (1901, 2501, 3101, 5000):
            self.tick(now, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))

    def test_accepted_without_ack_defers_uncertain_delivery_and_credit_waits(self):
        msg, args = self.stage_notice(ack=False, pin="a" * 32)
        relay = supervisor.channel_relay
        relay.claim("demo", "one")
        self.tick(1900, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        with channel._connection("demo", write=True) as db:
            db.execute("UPDATE relay SET pending=NULL WHERE lane='one'")
        self.credit.side_effect = lambda project, lane: [{"scope":"supervisor"}] if lane == channel.PROJECT_OWNER else []
        self.tick(1901, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        self.credit.side_effect = None
        self.tick(1902, **args)
        notice, = channel.inbox("demo", channel.PROJECT_OWNER)
        self.assertIn("without acknowledgement", notice["text"])
        self.assertIn(msg["id"], notice["text"])
        channel.ack("demo", "one", msg["id"])
        self.tick(2000, **args)
        self.assertEqual(len(channel.inbox("demo", channel.PROJECT_OWNER)), 1)

    def test_only_direct_coordinator_notices_count_and_latest_one_wins(self):
        _, args = self.stage_notice()
        with patch("time.time", return_value=1400):
            msg = channel.send("demo", "DF-orc-2", "one", "a" * 32)
            channel.ack("demo", "one", msg["id"])
            for sender in ("two", "DF-orc-2-extra"):
                peer = channel.send("demo", sender, "one", "a" * 32)
                channel.ack("demo", "one", peer["id"])
        self.tick(1900, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        self.tick(2000, **args)
        notice, = channel.inbox("demo", channel.PROJECT_OWNER)
        self.assertIn(msg["id"], notice["text"])

    def test_stage_notice_requires_current_pin_and_no_progress(self):
        msg, args = self.stage_notice(pin="b" * 33)
        self.tick(1900, **args)
        other, _ = self.stage_notice(project="other")
        self.tick(2000, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        with patch("time.time", return_value=2100):
            decision = channel.send("demo", channel.PROJECT_OWNER, "one", "a" * 32)
        channel.ack("demo", "one", decision["id"])
        self.tick(2700, {"working": 1}, **args)
        path = self.root / "flows/demo-one/state.json"
        state = json.loads(path.read_text())
        state["jobs"]["fix"]["updated"] = 2700
        supervisor.durable_json(path, state)
        for now in (2701, 3301, 3901):
            self.tick(now, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        for project in ("other", "late"):
            if project == "late":
                self.stage_notice(project=project)
            folder = self.root / "flows" / f"{project}-one"
            for now in (1400, 2000, 2600, 3200):
                supervisor.durable_json(folder / "heartbeat.json", dict(
                    event="heartbeat", group=folder.name, timestamp=now, counts={"blocked":2}, **args))
                supervisor.supervise_lanes(project, ["one"], self.root, self.root / (project + ".json"), now)
            alerts = [m for m in channel.inbox(project, channel.PROJECT_OWNER) if "acknowledged" in m["text"]]
            self.assertEqual(len(alerts), 1)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))

    def test_clearance_follows_the_named_job_after_ack_and_restart(self):
        from dark_factory import clearances
        lead = channel.PROJECT_OWNER
        with patch("time.time", return_value=100):
            row = clearances.issue("demo", lead, "one", "tide", "slot", "Check scope")
        channel.ack("demo", "one", row["id"])
        self.tick(699, {"working": 1})
        self.assertEqual(len(channel.recent("demo")), 1)
        with patch("time.time", return_value=700):
            self.tick(700, {"working": 1})
        notice, = channel.inbox("demo", "one")
        self.assertIn("tide", notice["text"])
        channel.ack("demo", "one", notice["id"])
        self.state.unlink(missing_ok=True)
        for now in (1299, 1300, 1301):
            self.tick(now, {"working": 1})
        escalation, = channel.inbox("demo", lead)
        self.assertIn("tide", escalation["text"])
        self.assertEqual(len(channel.recent("demo")), 3)
        path = self.root / "flows/demo-one/state.json"
        (self.root / "2026-12-15-tide-factory").mkdir()
        start = dict(type="progress", task_id="tide", timestamp="1970-01-01T00:02:00+00:00",
                     launch=dict(id="id", role="worker", phase="start"))
        spawn = dict(type="progress", task_id="tide", process=dict(launch_id="id", pid=42))
        journal = dict(project=dict(project_group=dict(id="demo-one")), events=[start])
        self.enterContext(patch.object(supervisor, "read_run", return_value=journal))

        def report(phase, updated, **beat):
            task = dict(phase=phase, attempt=1, updated=updated, run_name="tide")
            supervisor.durable_json(path, dict(group="demo-one", jobs={"tide": task}, docs_root=str(self.root)))
            self.tick(1400, {phase: 1}, manifest_job_ids=["tide"], **beat)
        report("working", 1399)  # launch intent alone
        journal["events"].append(spawn)
        start["launch"]["role"] = "reviewer"
        report("working", 1399)
        start["launch"]["role"] = "worker"
        start["timestamp"] = "1970-01-01T00:01:00+00:00"
        report("working", 1399)
        start["timestamp"] = "1970-01-01T00:02:00+00:00"
        report("working", 80)
        report("ready", 1399)
        report("working", 1399, timestamp=1200)
        self.assertEqual(len(clearances.listing("demo")), 1)
        report("working", 1399)
        self.assertEqual(clearances.listing("demo"), [])
        self.assertEqual(clearances.listing("demo", True)[0]["status"], "started")

    def test_clearance_respects_credit_waits(self):
        from dark_factory import clearances
        with patch("time.time", return_value=100):
            clearances.issue("demo", channel.PROJECT_OWNER, "one", "tide", "slot", "Check scope")
        self.credit.side_effect = lambda project, lane: [{"scope": "supervisor"}] if lane == "one" else []
        self.tick(800, {"working": 1})
        self.assertEqual(len(channel.recent("demo")), 1)

    def test_refill_reports_exhausted_review_without_private_feedback(self):
        refill = "a" * 32
        self.tick(100, idle_refill_id=refill)
        task = dict(phase="blocked", reason="review requested repair; retry limit reached", attempt=3,
                    revision="d" * 40, feedback="private", updated=99)
        path = self.root / "flows/demo-one/state.json"
        supervisor.durable_json(path, dict(group="demo-one", jobs={"task": task}))
        self.tick(700, idle_refill_id=refill)
        notice, = channel.inbox("demo", channel.PROJECT_OWNER)
        for word in ("task", "3", "successor", "dddddddd", "independent review"):
            self.assertIn(word, notice["text"])
        self.assertNotIn("private", notice["text"])

    def test_retired_lane_clears_incident_and_changed_evidence_restores_supervision(self):
        self.tick(100)
        lane = self.root / "flows/demo-one"
        supervisor.durable_json(lane / "state.json", dict(group=lane.name, jobs={"task": dict(phase="verified")}))
        supervisor.durable_json(lane / "retired.json", dict(group=lane.name, last_heartbeat=101))
        self.relay.side_effect = lambda project, lane: {"bound": lane == "two"}
        self.assertFalse(self.tick(101, {"verified": 1}))
        self.assertEqual(json.loads(self.state.read_text()), {})
        self.assertIn("one", self.tick(102))
        self.assertFalse(channel.recent("demo"))

    def test_named_hold_explains_release_when_dependencies_clear(self):
        hold = dict(by="one", since="1970-01-01T00:00:01Z", reason="reserve file", until="peer stages")
        wait = dict(phase="ready", reason="manifest blocker present", since=1, hold=hold, dependencies_met=False)
        self.tick(601, {"ready": 1}, waiting_jobs={"task": wait})
        self.assertFalse(channel.recent("demo"))
        wait["dependencies_met"] = True
        self.tick(602, {"ready": 1}, waiting_jobs={"task": wait})
        msg, = channel.inbox("demo", "one")
        for fragment in ("Only the manual", "Held by one", "10 min", "reserve file", "until peer stages"):
            self.assertIn(fragment, msg["text"])

    def test_ready_hold_reminder_survives_other_work_and_escalates_once(self):
        self.relay.side_effect = lambda project, lane: {"bound": True}
        edge = dict(source="two/sync", revision="a" * 40, status="verified")
        wait = dict(phase="ready", reason="manifest blocker present", since=1)
        args = dict(manifest_job_ids=["held", "other"], upstream={"held": [edge]},
                    waiting_jobs={"held": wait})
        with patch("dark_factory.channel.time.time", return_value=601):
            self.tick(600, {"ready": 1}, **args)
            self.assertFalse(channel.recent("demo"))
            self.tick(601, {"ready": 1, "working": 1}, **args)
        notice, = channel.inbox("demo", "one")
        self.assertIn("held", notice["text"])
        self.assertIn("two/sync@aaaaaaaaaa", notice["text"])
        self.assertIn("dispatch", notice["text"])
        self.assertIn("no recorded owner, reason or release condition", notice["text"])
        self.assertIn("keep the hold in place and request an authorized review", notice["text"])
        channel.ack("demo", "one", notice["id"])
        self.state.unlink(missing_ok=True)
        self.tick(1200, {"ready": 1}, **args)
        self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
        for now in (1201, 2000):
            self.assertFalse(self.tick(now, {"ready": 1}, **args))
        lead, = channel.inbox("demo", channel.PROJECT_OWNER)
        self.assertIn("one", lead["text"])
        self.assertIn("request an authorized review", lead["text"])
        self.assertEqual(len(channel.recent("demo")), 2)

    def test_legacy_hold_upgrade_keeps_the_existing_reminder_key(self):
        key = supervisor.reminder_key("hold", "one", "task", 1)
        with patch("dark_factory.channel.time.time", return_value=601):
            old = channel.send("demo", supervisor.OWNER, "one", "Previous hold reminder text", once=key)
        channel.ack("demo", "one", old["id"])
        wait = dict(phase="ready", reason="manifest blocker present", since=1,
                    hold_note="No hold owner, reason or release condition recorded. Request a hold review.")
        for now in (602, 1200):
            self.assertFalse(self.tick(now, {"ready": 1}, waiting_jobs={"task": wait}))
        self.assertFalse(channel.inbox("demo", "one"))
        self.assertEqual(len(channel.recent("demo")), 1)
        for now in (1201, 2000):
            self.assertFalse(self.tick(now, {"ready": 1}, waiting_jobs={"task": wait}))
        self.assertFalse(channel.inbox("demo", "one"))
        lead, = channel.inbox("demo", channel.PROJECT_OWNER)
        self.assertIn("no recorded owner, reason or release condition", lead["text"])
        self.assertEqual(len(channel.recent("demo")), 2)

    def test_hold_waits_for_verified_pins_and_respects_release_and_credits(self):
        edge = dict(source="two/sync", revision="a" * 40, status="revision mismatch")
        wait = dict(phase="ready", reason="manifest blocker present", since=1)
        args = dict(upstream={"task": [edge]}, waiting_jobs={"task": wait})
        self.tick(601, {"ready": 1}, **args)
        edge["status"] = "verified"
        self.credit.return_value = [{"scope": "supervisor"}]
        self.tick(602, {"ready": 1}, **args)
        self.assertFalse(channel.recent("demo"))
        self.credit.return_value = []
        with patch("dark_factory.channel.time.time", return_value=603):
            self.tick(603, {"ready": 1}, **args)
        wait["reason"] = "waiting for overlapping job paths held by two/repair"
        self.tick(1203, {"ready": 1}, **args)
        self.assertEqual(len(channel.recent("demo")), 1)
        self.tick(1803, {"ready": 1}, **args)
        self.assertIn("two/repair", channel.recent("demo")[-1]["text"])

    def test_mixed_wait_names_lease_and_reminds_again_only_for_new_hold(self):
        held = dict(phase="ready", reason="manifest blocker present", since=1)
        lease = dict(phase="ready", reason="waiting for overlapping job paths held by two/repair")
        args = dict(manifest_job_ids=["task", "next"], waiting_jobs={"task": held, "next": lease})
        for now in (1, 601, 602):
            self.tick(now, {"ready": 2}, **args)
        notices = channel.inbox("demo", "one")
        self.assertEqual(len(notices), 2)
        self.assertTrue(any("two/repair" in n["text"] for n in notices))
        self.assertTrue(any("explicit manifest hold" in n["text"] for n in notices))
        held["since"] = 700
        self.tick(1299, {"ready": 2, "working": 1}, **args)
        self.assertEqual(len(channel.recent("demo")), 2)
        self.tick(1300, {"ready": 2, "working": 1}, **args)
        self.assertEqual(len(channel.recent("demo")), 3)

    def test_one_reminder_to_staged_lease_owner_for_two_waiters(self):
        peer = dict(counts={"stage": 1}, manifest_job_ids=["caption"], waiting_jobs={
            "caption": dict(phase="stage", reason="awaiting supervised repair staging", since=1)})
        wait = dict(phase="ready", since=1,
                    reason="waiting for overlapping job paths held by demo-two/caption")
        args = dict(manifest_job_ids=["first", "second"], waiting_jobs={"first": wait, "second": wait})
        self.tick(601, {"ready": 2}, **args)  # No matching stage at the owner.
        self.assertFalse(channel.recent("demo"))
        for now in (602, 603):
            self.tick(now, {"ready": 2}, peer=peer, **args)
        notice, = channel.inbox("demo", "two")
        self.assertIn("one/first", notice["text"])
        self.assertIn("one/second", notice["text"])
        self.assertIn("caption", notice["text"])
        self.assertIn("supervised repair", notice["text"])
        self.tick(604, {"ready": 1}, peer=peer, waiting_jobs={"first": wait}, manifest_job_ids=["first"])
        self.assertEqual(len(channel.recent("demo")), 1)

    def test_old_refill_wording_cannot_crash_supervisor_or_rearm_wake(self):
        ident = "f" * 32
        with patch("dark_factory.channel.time.time", return_value=10):
            old = channel.send("demo", supervisor.OWNER, channel.PROJECT_OWNER,
                               "one previous template", once="refill-" + ident)
        self.tick(1000, {}, idle_refill_id=ident)
        issue = self.tick(1600, {}, idle_refill_id=ident)["one"]
        self.assertEqual(issue["lead"], old["id"])
        self.assertNotIn("wake_at", issue)
        self.assertEqual(channel.recent("demo"), [old])

    def test_restart_ack_and_recovery(self):
        self.tick(1)
        self.tick(600)
        self.assertFalse(channel.recent("demo"))
        incident = self.tick(601)["one"]
        channel.ack("demo", "one", incident["owner"])
        self.tick(1201)
        self.tick(2001)
        self.assertEqual([m["to"] for m in channel.recent("demo")], ["one", "two"])
        self.assertFalse(self.tick(2002, {"working": 1}))
        self.tick(2003)
        self.tick(2603)
        self.assertEqual(len(channel.recent("demo")), 3)

    def test_ignore_active_drained_approval_and_credit_waits(self):
        for phase in ["verified", "working", "reviewing", "checking", "verifying"]:
            self.assertFalse(self.tick(1, {phase: 1}))
        self.assertFalse(self.tick(2, {"ready": 1}, waiting_jobs={"a": {"reason": "manifest blocker present"}}))
        self.credit.return_value = [{"scope": "supervisor"}]
        self.assertFalse(self.tick(3))

    def test_delivered_refill_goes_to_project_lead_once_per_request(self):
        refill = "a" * 32
        held = {"ready": 1, "blocked": 1}
        self.tick(1, held, idle_refill_id=refill)
        self.tick(600, held, idle_refill_id=refill)
        self.assertFalse(channel.recent("demo"))

        incident = self.tick(601, held, idle_refill_id=refill)["one"]
        self.assertEqual(incident["wake_at"], 601)
        self.assertEqual(self.tick(700, held, idle_refill_id=refill)["one"]["wake_at"], 601)
        message, = channel.recent("demo")
        self.assertEqual(message["to"], channel.PROJECT_OWNER)
        self.assertIn(refill, message["text"])
        self.assertIn("Keep manifest holds", message["text"])

        # Channel deduplication survives a credit wait or a lost incident file.
        self.state.unlink()
        self.tick(800, {}, idle_refill_id=refill)
        self.tick(1400, {}, idle_refill_id=refill)
        self.assertEqual(channel.recent("demo"), [message])
        self.assertFalse(self.tick(1401, {"working": 1}))
        self.tick(1402, {}, idle_refill_id="b" * 32)
        self.tick(2002, {}, idle_refill_id="b" * 32)
        self.assertEqual(len(channel.recent("demo")), 2)

    def test_delivered_refill_respects_credit_waits(self):
        refill = "a" * 32
        self.credit.side_effect = lambda project, lane: [{"scope": "supervisor"}] if lane == "one" else []
        self.assertFalse(self.tick(1, {}, idle_refill_id=refill))
        self.assertFalse(self.tick(601, {}, idle_refill_id=refill))
        self.credit.side_effect = lambda project, lane: [{"scope": "supervisor"}] if (
            lane == channel.PROJECT_OWNER) else []
        self.tick(602, {}, idle_refill_id=refill)
        self.tick(1202, {}, idle_refill_id=refill)
        self.assertFalse(channel.recent("demo"))
        self.credit.side_effect = None
        self.tick(1203, {}, idle_refill_id=refill)
        message, = channel.recent("demo")
        self.assertEqual(message["to"], channel.PROJECT_OWNER)

    def test_high_impact_stage_shortens_only_the_first_grace_period(self):
        args = dict(blocked_stage_id="c" * 32, stage_impact=dict(score=3, waiting=["agent2/next"]))
        self.tick(1, **args)
        self.tick(60, **args)
        self.assertFalse(channel.recent("demo"))
        incident = self.tick(61, **args)["one"]
        self.assertEqual(incident["wake_at"], 61)
        args["stage_impact"]["score"] = 4
        self.assertEqual(self.tick(160, **args)["one"], incident)
        message, = channel.recent("demo")
        self.assertIn("Impact 3", message["text"])

    def test_quiet_blocked_stage_arms_one_recovery_per_queue_job(self):
        failed_id = "a" * 32
        counts = {"blocked": 1, "stage": 6}
        self.tick(1, counts, blocked_stage_id=failed_id)
        self.tick(600, counts, blocked_stage_id=failed_id)
        self.assertFalse(channel.recent("demo"))

        incident = self.tick(601, counts, blocked_stage_id=failed_id)["one"]
        self.assertEqual(incident["issue"], {"blocked_stage_id": failed_id})
        self.assertEqual(incident["wake_at"], 601)
        message, = channel.recent("demo")
        self.assertEqual(message["to"], channel.PROJECT_OWNER)
        self.assertIn(failed_id, message["text"])

        self.assertEqual(self.tick(700, counts, blocked_stage_id=failed_id)["one"], incident)
        self.assertEqual(channel.recent("demo"), [message])
        self.assertFalse(self.tick(701, counts | {"verifying": 1}, blocked_stage_id=failed_id))
        self.tick(702, counts, blocked_stage_id="b" * 32)
        new = self.tick(1302, counts, blocked_stage_id="b" * 32)["one"]
        self.assertEqual(new["wake_at"], 1302)
        self.assertNotEqual(new["key"], incident["key"])
        self.assertEqual(len(channel.recent("demo")), 2)

    def test_blocked_stage_does_not_arm_during_lane_credit_wait(self):
        failed_id = "a" * 32
        self.credit.side_effect = lambda project, lane: [{"scope": "supervisor"}] if lane == "one" else []
        for now in (1, 601, 1201):
            self.assertFalse(self.tick(now, {"blocked": 1, "stage": 1}, blocked_stage_id=failed_id))
        self.assertFalse(channel.recent("demo"))

    def test_recovery_without_progress_escalates_once_without_rearming(self):
        for index, field in enumerate(("blocked_stage_id", "idle_refill_id")):
            ident = str(index) * 32
            args = {field: ident}
            start = 5000 * index
            self.tick(start, **args)
            first = self.tick(start + 600, **args)["one"]
            channel.ack("demo", channel.PROJECT_OWNER, first["lead"])
            self.tick(start + 1199, **args)
            self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
            overdue = self.tick(start + 1200, **args)["one"]
            self.assertEqual(overdue["wake_at"], first["wake_at"])
            notice, = channel.inbox("demo", channel.PROJECT_OWNER)
            self.assertIn(ident, notice["text"])
            self.assertIn("still", notice["text"])
            channel.ack("demo", channel.PROJECT_OWNER, notice["id"])
            self.state.unlink()
            for offset in (1300, 1900, 2500, 3200):
                self.tick(start + offset, **args)
            self.assertFalse(channel.inbox("demo", channel.PROJECT_OWNER))
            self.assertEqual(len(channel.recent("demo")), 2 * (index + 1))

    def test_staged_hold_goes_only_to_lead_and_never_arms_recovery(self):
        counts = {"ready": 1, "stage": 1, "verified": 3}
        waits = {name: dict(phase=phase, reason="manifest blocker present")
                 for name, phase in [("draft", "ready"), ("reviewed", "stage")]}
        for now in (1, 600, 601, 1201, 2001):
            incident = self.tick(now, counts, waiting_jobs=waits)["one"]
        notice, = channel.recent("demo")
        self.assertEqual(notice["to"], channel.PROJECT_OWNER)
        self.assertIn("reviewed", notice["text"])
        self.assertNotIn("wake_at", incident)
        self.assertFalse(self.tick(2002, {"verifying": 1}))

    def test_lead_credit_wait_defers_followup(self):
        args = {"blocked_stage_id": "c" * 32}
        self.tick(1, **args)
        self.tick(601, **args)
        self.credit.side_effect = lambda project, lane: (
            [{"scope": "supervisor"}] if lane == channel.PROJECT_OWNER else [])
        self.tick(1201, **args)
        self.assertEqual(len(channel.recent("demo")), 1)
        self.credit.side_effect = None
        self.tick(1202, **args)
        self.assertEqual(len(channel.recent("demo")), 2)

    def test_disconnected_relay_escalates_to_designated_agent_once(self):
        self.relay.side_effect = lambda project, lane: {"bound": lane != "one"}
        for now in [1, 601, 1201, 1801]:
            self.tick(now, {"working": 1})
        request, = tooling_requests.listing("demo", "df-maintenance")
        self.assertIn("disconnected", request["text"])
        self.assertTrue(request["blocking"])
        self.assertFalse(channel.inbox("demo", "two"))

    def test_main_orchestrator_gets_the_unresolved_blocker_before_a_peer(self):
        self.relay.side_effect = lambda project, lane: {"bound": True}
        for now in [1, 601, 1201]:
            self.tick(now)
        self.assertEqual(len(channel.inbox("demo", "DF-orc-1")), 1)
        self.assertFalse(channel.inbox("demo", "two"))

    def test_sync_pin_change_restarts_grace(self):
        self.tick(1, main_sync={"head": "a", "main": "b"})
        self.tick(601, main_sync={"head": "a", "main": "c"})
        self.assertFalse(channel.recent("demo"))

    def test_stale_and_missing_are_distinct(self):
        self.tick(1)
        path = self.root / "flows/demo-one/heartbeat.json"
        self.assertIn("stale", supervisor.diagnose(path, "demo-one", 100))
        path.unlink()
        self.assertIn("missing", supervisor.diagnose(path, "demo-one", 100))
