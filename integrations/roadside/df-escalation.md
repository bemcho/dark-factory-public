# Supervisor escalation

After scheduling, `df-flow` checks for jobs that ended in the `blocked` phase
and running Codex workers stalled on a capacity reconnect. Blocked jobs include missing review
verdicts and repair attempts that finish on the same candidate after a review
requested changes. The supervisor can use the retained review and queue
evidence to decide whether that candidate needs a code repair or a fresh
independent review. The usual approval, review and delivery rules apply.
Jobs waiting for approval, dependencies, resources or worker capacity are
handled by the scheduler's normal wait rules.

Escalation and the [supervisor heartbeat](df-flow.md#supervisor-heartbeat-and-draft-recovery)
use the same set of blocked jobs. This set includes blocked jobs in the current
validated manifest, blocked jobs with uncertain dispatch, and the integration
stage owner when blocked. Other retired blocked jobs remain in `state.json`
for audit and drop out of both reports.

### Capacity stalls during work

For a `working` job, DF uses the recorded `run_name` to find its unique run
folder under `DF_DOCS`. It reads the latest worker launch for that run's
`<run_name>-attempt-1` journal entry. Flow retries use separate run names.
The launch's `events.jsonl` path identifies the sibling `progress.json`.
The attempt heartbeat must identify the same live Codex launch. DF requires
both records to be under 30 seconds old, prior meaningful work, the
launcher's `stalled` flag, and an explicit capacity retry diagnostic.

A confirmed incident appears in `escalation.capacity_stalls` by flow task ID.
It records the flow attempt, run name, launch ID and time of last progress.
The heartbeat lists unresolved IDs in `capacity_stalled_jobs`. The job stays
`working` and holds its assignment. The escalation only reports evidence for
the supervisor to inspect while the worker remains running.

Retry counts, retry wording and timestamps of heartbeat writes leave the
notice deduplicated. Fresh work resolves the incident silently and a later
stall can send a new notice. A launch end or a change of assignment clears
the old incident. A temporarily missing or stale sample preserves an existing
incident for deduplication and cannot trigger delivery by itself.

### Local main synchronization conflicts

When Git confirms a conflict between local main and the flow's integration
branch, DF reports the branch and both pinned commit IDs. The last reported
pair is retained across controller restarts, preflight retries and temporary
checkout waits. A changed pair can trigger a new notice. Ordinary lock,
ownership and cleanliness waits remain visible in `main_sync.reason`.

### Scheduling

Escalation runs before the next-batch notification, even with
`"refill_at": null` or when the ready reserve is above the threshold.
`--dry-run` leaves the escalation journal and hooks untouched.

## Hook configuration

Set `DF_ESCALATION_HOOK` to a trusted absolute executable for a custom
supervisor harness. If it is unset and `DF_REFILL_HOOK` resolves to the
bundled `df-refill-codex` executable, the controller sends both events to that
hook. An existing custom `DF_REFILL_HOOK` keeps its refill-only contract
unless it is also explicitly configured for escalation. The Codex hook uses
the bound `DF_SUPERVISOR_THREAD` as described in the [flow guide](df-flow.md).

The escalation hook reads one JSON object from stdin.

```json
{
  "event": "escalation",
  "id": "30f01f00e337d82523491abc317de526",
  "group": "example",
  "state_path": "/var/lib/example/dark-factory/flows/example/state.json",
  "blockers": [
    {"task": "candidate-a", "category": "review_unchanged", "job_id": "3c5a2abc6f3341799052d3f38bc87803"},
    {"task": "candidate-b", "category": "review_verdict"},
    {"task": "candidate-c", "category": "worker_capacity_stall"}
  ],
  "omitted": 0
}
```

`task` is the flow job name. The notice includes up to eight changed blockers
with names of up to 128 characters and includes a queue job ID when the state
has a canonical PWQ receipt. When present, the optional `main_sync` object
contains `branch`, `head` and `main` and occupies one of the eight slots.
`omitted` counts additional job changes. Look up
blocked jobs under `jobs` and capacity incidents under
`escalation.capacity_stalls` in the referenced state file. See `main_sync`
for current synchronization evidence.
Use the event data as identifiers. The bundled Codex hook builds its prompt
from fixed instructions, validated identifiers, and fixed reason categories.
The detailed reasons, reviewer feedback, logs and absolute paths stay out of
the prompt.

## Delivery and recovery

- Exit 0 acknowledges the notice. Deduplicate accepted notices by `id`.
- Exit 75 means the receiver is busy or unavailable and accepted nothing.
  The scheduler retries after 60 seconds with the same ID and coalesces
  any new changes that remain blocked. If both events use the same executable,
  this retry takes priority over refill delivery during the cooldown.
- A timeout, any other exit, or a scheduler interruption during delivery
  leaves the notice `uncertain`. Check the receiver for the request ID.
  The controller will never replay that ID. A new or changed unresolved
  blocker can still produce a fresh notice.

The flow's `state.json` retains the last request status, the most recent
prior uncertain receipt when superseded, and a fingerprint for each covered
blocker. A restart preserves all three. Resolved blockers are dropped from
the comparison, so recovery alone sends no notice and a later recurrence
can be reported.

### Idle recovery

A numbered watch controller rechecks the private project incident, delivered
zero-reserve refill, current manifest, idle state, leases, listener binding and
credit waits. The escalation hook receives an `escalation` event with the
incident `id`, `group`, original refill ID in `recovery_for` and empty `blockers`.
A file-based receiver must consume this event separately from channel notices.
Check both IDs in live flow state and confirm the lane is still idle before
preparing eligible work or recording a blocker. No message grants authority.

The controller saves `refill.recovery` before calling the hook. Only definite
non-delivery (75) permits retry, at one-minute intervals within five minutes
of escalation. An ambiguous timeout or interrupted delivery stays uncertain.
Delivery confirms transport only. Check the heartbeat for actual progress.

### Blocked verification recovery

A failed or interrupted queue job can leave its integration owner blocked
while reviewed followers wait to stage. After ten quiet minutes with the
same `blocked_stage_id`, the project supervisor sends an initial alert per
queue job and arms a private recovery incident. Only leases belonging to
staged jobs may remain. A held or unapproved owner, pending execution,
sync issue or stale controller prevents the callback.

The escalation event uses `stage_for` in place of `recovery_for`. Check it
against the live stage owner's `job_id` and `stage_recovery.stage_for`.
Match the incident ID to `stage_recovery.id`. The same delivery journal
and five-minute retry rules apply. Coordinate the verification slot with
the lead and use only already authorized recovery procedures. Otherwise
record the blocker and wake condition. Leave every lease in place.

### Unresolved recovery

If the same idle refill or blocked verification persists ten minutes after
the initial escalation, DF sends one follow-up to the project lead per ID.
Acknowledging a message does not count as progress. The follow-up never
rearms the hook. If only manifest holds remain and at least one job is in
staging, the lead gets one reminder after ten minutes for that held set.
Draft-only holds stay quiet. Recheck the slot and coordinate with the owner.
No message releases a hold or authorizes another repair.
