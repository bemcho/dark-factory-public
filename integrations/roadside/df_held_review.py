"""Shared proof that one held, reviewed job is unstaged and idle, for the commands that end it."""
from contextlib import ExitStack, contextmanager
from pathlib import Path

import df_flow as flow  # First: it puts the factory package on the import path.
import df_actions as actions
from df_drain import group_receipts, held_stage_checkout
from df_flow_reconcile import require_brief_pin
from df_recovery import require_quiescent
from df_stage import local_main_pins, require_sync_checkout, staging_lock
from dark_factory.promotion import GIT_OBJECT_ID, _git, _git_layout
from dark_factory.queue_lanes import current_home, lane_homes
from dark_factory.registry import read_run
from dark_factory.state import require
from dark_factory.work_queue import JOB_ID

RECOVERY_AUTHORIZATIONS = ("retry_workers", "recheck_reviews", "rereview_candidates", "finish_drafts",
                           "included_repairs", "auto_stage_repairs", "auto_stage_followups")
INTEGRATION_HISTORY = ("reviewed_revision", "merge_revision", "included_by",
                       "stage_repair", "plan_repair", "withdrawal")


def review_evidence(run, job, row, group):
    journal = read_run(run / "run")
    name = row["run_name"]
    task = journal["tasks"].get(name, {})
    require(journal["project"].get("project_group", {}).get("id") == group
            and journal["project"]["id"] == f"{group}-{name}"
            and task.get("current_attempt") == f"{name}-attempt-1"
            and task.get("spec", {}).get("workspace") == job["cwd"]
            and task.get("status") not in {"delivering", "delivered"}
            and task.get("receipt") is None,
            "journal does not match the undelivered candidate")
    label = actions._rereview_label(row)
    launch, result = actions._launch_result(run, name, "reviewer", label)
    require(actions._read_only_review(launch, result, label)
            and launch["start"]["launch"].get("cwd") == job["cwd"]
            and result.get("cwd") == job["cwd"], "no completed read-only review for this candidate")
    verdict, report, content = actions._review_verdict(run, launch["end"], result)
    require(verdict == "PASS", "candidate review did not pass")
    return result["id"], report, content


def require_full_pins(name, attempt, revision, check):
    require(flow.NAME.fullmatch(name) and attempt > 0, "expected a job name and a positive attempt")
    require(GIT_OBJECT_ID.fullmatch(revision) and JOB_ID.fullmatch(check),
            "expected a full revision and a queue check ID")


class HeldJob:
    """One approved job under a literal manifest hold, named by the operator's full pins."""

    def __init__(self, manifest_path, name, attempt, revision, check):
        self.name, self.attempt, self.revision, self.check = name, attempt, revision, check
        self.manifest_path = manifest_path
        self.manifest_source = manifest_path.read_bytes()
        self.manifest = flow.read_manifest(manifest_path)
        self.group = self.manifest["group"]
        self.job = next((entry for entry in self.manifest["jobs"] if entry["name"] == name), None)
        require(self.job and self.job.get("blocked") is True and self.job["approved"] and self.job["independent"],
                "job must be approved and independent with a literal manifest hold")
        self.checkout, self.integration = Path(self.job["cwd"]), Path(self.manifest["integration"])
        self.registry = flow.RunRegistry()
        self.flows = self.registry.root / "flows"
        self.state_path = self.flows / self.group / "state.json"

    def require_no_recovery_authorization(self):
        require(all(self.name not in self.manifest.get(field, {}) for field in RECOVERY_AUTHORIZATIONS),
                "job has a pending recovery authorization")

    @contextmanager
    def preview_locks(self):
        """Keep other writers out for the length of a preview. Creates no lock file."""
        with self._staging_locks() as lock_fds, flow.flow_state_lock(self.flows, create=False):
            yield lock_fds

    @contextmanager
    def apply_locks(self):
        """Also take the controller and registry locks. A running lane controller refuses."""
        with (flow.controller_lock(self.registry, self.group), self._staging_locks() as lock_fds,
              self.registry.locked(), flow.flow_state_lock(self.flows, create=False)):
            yield lock_fds

    @contextmanager
    def _staging_locks(self):
        with ExitStack() as locks:
            yield {worktree: locks.enter_context(staging_lock(worktree, blocking=False))
                   for worktree in sorted({self.checkout, self.integration})}


class SavedReview:
    """The saved flow record of a held job. Create and use it under the locks of that job.

    Call match_assignment, then prove_reviewed_and_idle. Between them a command adds its own refusals.
    """

    def __init__(self, held):
        self.held = held
        path = held.state_path
        require(path.is_file() and not path.is_symlink(), "existing flow state is required")
        self.state = flow.load_state(path, held.group)
        self.row = self.state["jobs"].get(held.name, {})
        self._require_reviewed_and_unstaged()
        self._require_quiet_flow()

    def match_assignment(self):
        """Pin the integration branch and local main once the saved record matches the manifest."""
        self.branch = flow.integration_branch(self.held.manifest)
        self._require_matching_assignment()
        self.integration_head, self.main = local_main_pins(self.held.integration, self.branch)

    def prove_reviewed_and_idle(self, lock_fds):
        """Return the review evidence once the check, the review, both checkouts and all writers are proven quiet."""
        held = self.held
        self.docs = flow.recovery_docs(self.state)
        self.homes = tuple(lane_homes(current_home()).values())
        _, self.repository = _git_layout(held.integration)
        confirm = held_stage_checkout(held.job, self.state, self.docs, self.homes, self.repository)
        review = self._review()
        self._require_no_other_work()
        require_sync_checkout(held.integration, self.branch, lock_fds[held.integration])
        require_sync_checkout(held.checkout, _git(held.checkout, "branch", "--show-current"),
                              lock_fds[held.checkout])
        confirm()
        return review

    def require_review_of_revision(self):
        """Prove that the passed review was ordered for exactly the pinned commit."""
        run, task = self._run(), self.row["run_name"]
        launch, _ = actions._launch_result(run, task, "reviewer", actions._rereview_label(self.row))
        require_brief_pin(self.held.name, task, run, launch, self.held.revision)

    def peers(self):
        scheduler = flow.Flow(self.held.state_path, self.state, self.held.registry, self.docs, dry_run=True)
        return scheduler.peer_leases(self.held.flows)

    def require_unchanged(self, review, operation):
        held = self.held
        require(self._review() == review, "review evidence changed")
        require(held.state_path.is_file() and held.manifest_path.read_bytes() == held.manifest_source
                and flow.load_state(held.state_path, held.group) == self.state
                and local_main_pins(held.integration, self.branch) == (self.integration_head, self.main),
                f"flow, manifest or integration checkout changed during {operation} validation")

    def pins(self):
        held = self.held
        return dict(group=held.group, job=held.name, attempt=held.attempt, revision=held.revision, check=held.check)

    def evidence(self, review):
        return dict(review_launch=review[0], journal=str(self._run() / "run" / "events.json"),
                    lease=self.state["leases"][self.held.name])

    def end(self, **changes):
        """Save the final record of this job and release its lease, in one state write."""
        self.row.update(changes)
        del self.state["leases"][self.held.name]
        flow.save_state(self.held.state_path, self.state)

    def _require_reviewed_and_unstaged(self):
        held, row = self.held, self.row
        require(row.get("phase") == "stage" and row.get("reason") == "review PASS",
                "job is not waiting at reviewed stage")
        require((row["attempt"], row["revision"], row.get("job_id")) == (held.attempt, held.revision, held.check),
                "saved attempt, revision or check does not match")
        staged = {self.state.get("stage_owner"), *self.state.get("stage_batch", {}).get("members", [])}
        require(held.name not in staged and all(field not in row for field in INTEGRATION_HISTORY),
                "candidate has existing integration or recovery history")

    def _require_quiet_flow(self):
        jobs, owner = self.state["jobs"], self.state.get("stage_owner")
        require_quiescent(self.state)
        require(not owner or jobs[owner]["phase"] == "blocked", "flow has an active integration stage")
        require(all(entry["phase"] in {"ready", "verified", "blocked", "stage"} for entry in jobs.values()),
                "flow has unresolved work")

    def _require_matching_assignment(self):
        held, state = self.held, self.state
        flow.validate_reload(held.manifest, self.branch, state)
        require(state.get("integration") == str(held.integration)
                and state.get("target") == held.job["target"] == self.branch
                and self.row.get("spec") == flow.identity(held.job) and held.name in state.get("leases", {}),
                "candidate does not match its saved execution spec, integration target or lease")

    def _run(self):
        return actions._existing_run(self.docs, self.row["run_name"])

    def _review(self):
        return review_evidence(self._run(), self.held.job, self.row, self.held.group)

    def _require_no_other_work(self):
        held = self.held
        worktrees = held.checkout, held.integration

        def in_use(workspace):
            return any(flow.overlaps(workspace, worktree) for worktree in worktrees)

        for run_state in flow.group_runs(held.registry, self.docs, held.group):
            active, pending = flow.journal_occupancy(run_state)
            require(not (active or pending), "flow has an active journal launch or pending writer")
        for writer, workspace in flow.journal_writers(held.registry, self.docs, include_reviewers=True):
            require(not in_use(workspace), f"checkout held by journal writer {writer}")
        for workspace in flow.peer_checkout_work(self.peers()):
            require(not in_use(workspace), "checkout held by active peer work")
        pending = next(group_receipts(self.homes, held.group, checkouts=tuple(map(str, worktrees))), None)
        require(not pending, f"queue job {pending} pending")
