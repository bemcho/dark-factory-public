# Run approved dependent work with `df-flow`

`df-flow` is an opt-in controller for approved jobs in separate linked Git
worktrees. It starts workers, requests an independent read-only review, stages
reviewed commits on one integration branch, and runs the integration checks
through `pwq`. Jobs with dependencies wait until every named predecessor is
verified. The controller does not approve work or deliver the integration
branch to the destination's default branch; the supervisor retains those
decisions. For independent tasks that only need bounded dispatch, use
[`df-pool`](df-pool.md).

## Prepare the manifest

Use absolute paths. The integration checkout must be a clean linked worktree
on a non-default branch. Every job's `target` must be that branch, and each
`cwd` must be its own linked task worktree, separate from the integration
checkout and the other job worktrees. `destination` is the project checkout
used by `df-task`; it must belong to the same Git repository and expose the
target branch.

Use [`df-lanes`](df-lanes.md) to prepare separate integration branches and
controllers for `agent1` through `agentN`. A manifest with `lane: "agent1"`
binds its group suffix, `line_limits` and `integration-agent1` checkout to
that lane. Each job must set `line: "agent1"` and `target: "integration-agent1"`.

This minimal manifest has one approved job and uses the default integration
phases (`build`, `test`, `gate`, `verify`):

```json
{
  "group": "example-project",
  "cap": 4,
  "integration": "/absolute/project/worktrees/integration",
  "jobs": [
    {
      "name": "terrain-seam",
      "cwd": "/absolute/project/worktrees/terrain-seam",
      "brief": "/absolute/project/worktrees/briefs/terrain-seam.md",
      "destination": "/absolute/project/worktrees/integration",
      "target": "integration",
      "outcome": "Fix the terrain seam and retain verification evidence.",
      "approved": true,
      "independent": true
    }
  ]
}
```

The job fields match `df-pool`. `approved` and `independent` must both be
`true`; set `blocked: true` to hold a job. Add `depends_on` as an array of
other job names. Dependencies must name jobs in the same manifest and cannot
contain cycles. A dependent job becomes eligible only when all predecessors
reach `verified`.

For a new manual hold in `df-flow`, record who owns it and when to review it.

```json
"blocked": {"by": "agent2", "since": "2026-12-13T10:00:00+02:00", "reason": "Reserve shared file for agent3", "until": "agent3 stages its edit"}
```

Use the owning lane (32 characters maximum), a past ISO timestamp with
timezone, a brief reason (80 characters) and a release condition (60
characters). Ordinary conditions are descriptive. Release them with an
authorized manifest edit. Older controllers and `df-pool` require booleans.
The supervisor reminds the lane after ten minutes once approval,
independence and dependencies pass, then escalates once after ten more
minutes without release. Legacy holds use the observed wait start. For a bare
`blocked: true`, the heartbeat and dashboard include a `hold_note` with the
missing details. Verify them with the owner or request an authorized review.
The reminder never lifts the hold.

### Weighted cosmetic holds

Run `df-flow MANIFEST --impact JOB` to see the affected jobs, other lanes,
age, score and any recorded deferral for the current hold. Count each
downstream job once, including local path leases, integration slot followers
and fresh peer waits on verified dependencies or paths. Add two points per other lane
and one per ten minutes held, capped at two time points. Three points
means high impact. A single peer job qualifies. Age alone never qualifies.

Only the owning lane may mark a reviewed cosmetic text issue. First log
a low-priority issue with its owner, revision and proof that behavior is
correct. After controllers have reloaded, use this explicit opt-in.

```json
"blocked": {"by":"agent1","since":"2026-12-14T10:00:00+02:00","reason":"Caption spacing","until":"impact threshold","defer_text":{"issue":"M023","proof":"Walk 42 confirms completion and reward"}}
```

At high impact DF records the hold, evidence, score and timestamp in
`state.json` under `deferred_text` before admitting an approved independent
job with verified dependencies and no previous attempt. The manifest
stays intact. A restart preserves the decision. Use a new timestamp and
remove `defer_text` to impose a hard hold. Normal checks still apply.
A quiet failed verification with high impact triggers the first project
escalation after one minute instead of ten. It still requires a valid
repair or retry and gets the same ten-minute follow-up.

A numbered lane can also gate worker admission on an exact verified batch
in another lane of the same project. Set this field on a ready job, using
the full integration revision, not the candidate commit.

```json
{"requires_verified": {"agent1/build-ui": "0123456789abcdef0123456789abcdef01234567"}}
```

All pins must match the peer job's verified revision. Missing state, a blocked
peer or a replacement revision keeps the job waiting. The controller watches
peer state changes and rechecks on its fallback tick. The heartbeat's
`upstream` and dashboard show source, pinned revision, status and dependent
even under a manual hold. The dashboard marks circular waits among ready
cross-lane jobs. Resolve a cycle by correcting the plan, never by fabricating
a verified result. An edge gates dispatch only. Verification does not imply
delivery to main or synchronization into the consumer's checkout. Preserve
any separate hold for delivery, ownership or product review. Install updated
controllers before relying on this field. Older versions ignore it.

Set `worker_runtime` and `reviewer_runtime` independently on the manifest
or on individual jobs. Each defaults to `codex`. Job settings override the
manifest. For an authorized Claude subscription lane, use
`{"worker_runtime":"claude","reviewer_runtime":"claude"}` before dispatch.
Claude uses `sonnet` at `high` by default. Set `worker_model` or
`reviewer_model` to `opus` on a job or as a default for that role's Claude
jobs in the manifest. Each role supports only `high` effort for Claude.
Managed Claude reviews use `--reply-only` so the final reply supplies the
verdict. Both runtimes emit launch heartbeats. OpenAI capacity monitoring
and paid fallback apply only to Codex. Changing defaults must preserve the
effective settings of every active job. When moving a lane to Claude or
Opus, pin active jobs to their current runtime and model or set the new
settings only on unstarted jobs.

Codex jobs default to `gpt-6.2-sol` workers and `gpt-6-luna` reviewers, both at
`high`. Sol also supports `xhigh` and `max`. For Astra 6.3 Medium set
`worker_model` and `reviewer_model` to `gpt-6.3-astra` and both `worker_effort`
and `reviewer_effort` to `medium` on unstarted jobs. Omitting either effort
keeps that role at `high`. Preserve the pins on existing assignments. A Sol worker's existing
capacity retry on Luna always uses high effort. Reviewers remain read-only.

The orchestrator sets `cap` to a positive integer. Omitting it defaults to 12.
Workers and reviewers
share these slots, which include active and pending assignments counted from
same-group run journals. A flow and a pool for the same group share the
controller lock. Workers must also pass the host resource checks configured
for the flow. Eligible reviews, repairs and worker retries get the next
available slot before a first-time worker launch. Manifest order applies
within each group. A completed check or worker outcome can unlock review,
repair or a worker retry in the same scheduler pass. If the integration
checkout is available, a newly passed review can also stage or join a batch
in that pass.
A completed integration check can also submit the next phase of verification
in that pass. For batches, the controller saves each passing receipt before
submitting the next phase.

Optional manifest fields:

- `max_attempts`: worker/review repair limit, from 1 through 3 (default 3).
- `retry_workers`: optional map from a job name to its exact blocked attempt
  below the limit. See [Retry an unchanged worker](#retry-an-unchanged-worker).
- `rereview_candidates`: optional map from a job name to its blocked attempt
  for one fresh evidence re-review. See [Evidence re-review](#evidence-re-review).
- `phases`: nonempty list of `pwq` phases for serial integration verification;
  default is `build`, `test`, `gate`, `verify`.
- `integration_batch_size`: maximum reviewed jobs per integration verification,
  from 1 through 10 (default 1). Values above 1 enable batching. Recovery of a
  failed `build`, `test`, `gate` or final `verify` can append a reviewed repair to an already merged batch.
- `auto_stage_repairs`: optional map from a `repair_for` job to the exact failed
  queue receipt it is authorized to repair. Use at most one repair per owner
  and `integration_batch_size` of at least 2. See [integration recovery](#repair-failed-integration-verification).
- `auto_stage_followups` uses the same format for a distinct reviewed repair
  after an earlier repair was merged and failed on a new head. Only one
  authorization per owner across both maps may be present.
- `included_repairs` optionally maps an earlier reviewed `repair_for` job to the full
  verified integration commit of a later repair for the same owner. Keep its
  linked checkout pinned until reconciliation. DF checks the two merge parents,
  strict ancestry, approvals and four passing integration receipts. It records
  `included_by`, the reviewed and replacement revisions and the candidate check,
  then releases only the earlier job's lease. This makes no merge or delivery.
  Remove spent entries when retiring jobs. A job cannot appear in both repair maps.
- `resources`: host ceilings for `cpu`, `ram_gb`, `disk_gb`, `vram_gb`, and `gpu_percent`.
- `line_limits`: per-line active-job ceilings. A job may set `line`.
- `reviewed_backlog_limits`: optional per-line integer allowances for
  reviewed candidates held behind a blocked integration owner or confirmed
  local main conflict. Omitted
  lines and zero use the regular line limit. See
  [worker admission](df-flow-admission.md#reviewed-backlog).
- `todo`: absolute path to a regular backlog file inside the integration
  checkout. If set, every job needs a unique stable `id` for backlog matching.

A job may declare resource requests with `resources` (`cpu`, `ram_gb`,
`disk_gb`, and optional `gpu`, `lane`, `paths`, or `keys`), or declare
top-level `paths` and `resource_keys`. Declared overlapping paths, matching
resource keys, GPU requests, and same-lane requests are admitted against durable
leases from this and peer flows in the same DF state directory.

Use `write_scope` before dispatch to reserve repository-relative files or
directories across linked worktrees of one repository. For example,
`["src/render", "Cargo.toml"]` conflicts with another job that reserves
`["src/render/mesh.rs"]`. Use `["."]` for the whole repository and `[]`
for a job that declares it will make no writes. An undeclared active flow
scope or an active registered writer in the same repository waits against
a nonempty scope. If the requesting job lacks a scope, DF identifies it
and names the peer that declared a scope. A concrete path conflict takes
precedence over a missing scope on either side so the dependency graph
can identify the file owner. Use `--dry-run` to see additional conflicts.
An undeclared scope still blocks dispatch after the file owner releases its lease.
A job waiting to stage after `review PASS` can use its
earlier `paths` reservation when compared with a peer flow's scoped job
or a scoped repair of a pinned failed batch in the same flow. The paths must be
canonical, match the saved job and be based at the common repository
root. The separate checkout must have no active work or writer, be clean
at the reviewed revision, and have every changed path since the merge
base with its target branch covered by the reservation. Admission uses
the entire reservation for overlap checks and preserves the saved lease.

During peer batch verification, the same reservation can still be used
while a queued or running check names the exact integration checkout,
phase and head. DF validates every merge parent in order and checks both
the original reviewed changes and the actual merge delta against each
inferred reservation. Missing evidence, pending submissions, failed
checks and batch repairs keep the conservative wait.

Checkout identity alone is enough to allow scopes in different
repositories. For a removed legacy worktree with no launcher lock or
separate launch directory, DF can recover the repository from the current
attempt's verified Git delivery receipt and commit at its recorded destination.
This preserves the original workspace claim and keeps undeclared writers
blocking in that repository. Missing proof still blocks admission.
Managed flow workers honor these scheduler leases.
Manual launches and the finite pool still require coordination before
starting a new writer. Physical `paths` and explicit shared resource keys
continue to cover directories and hardware outside the Git write scope.

## Preview and run

Set the project run and worktree roots before invoking the controller:

```sh
export DF_DOCS=/absolute/project/reviews
export DF_WT=/absolute/project/worktrees
factory=/absolute/dark-factory
kit="$factory/integrations/roadside"

/usr/bin/python3 -B "$kit/df-flow" /absolute/project/flow.json --dry-run
/usr/bin/python3 -B "$kit/df-flow" /absolute/project/flow.json --once
```

`--dry-run` previews one pass without state writes, locks, worker starts, queue
submissions, or backlog edits. `--once` advances one pass and exits. With
neither flag, the controller watches by default. On Linux, changes to
the manifest, active worker and review journals, and known queue job
receipts wake the controller. A five-second fallback covers new jobs,
missed events, unavailable watches and other resource changes. Stop a foreground watch with Ctrl-C or SIGTERM.

When a newly discovered local run folder has no journal yet, live watch keeps
its controller lock and reports `waiting for run journal publication` in the
heartbeat. New admissions wait until a later pass can account for that run.
`--once` and `--dry-run` report an error if the journal is still missing after
the initial grace period. Invalid journals and missing registered journals
still report an error in every mode.

## Keep a watch running under the user systemd manager

For a service that can be enabled and restarted by the user manager, create
`~/.config/systemd/user/df-flow-example.service` with the project's real
absolute paths:

```ini
[Unit]
Description=Dark Factory flow for example-project

[Service]
Type=simple
WorkingDirectory=/absolute/dark-factory/integrations/roadside
Environment=DF_DOCS=/absolute/project/reviews
Environment=DF_WT=/absolute/project/worktrees
ExecStart=/usr/bin/python3 -B /absolute/dark-factory/integrations/roadside/df-flow /absolute/project/flow.json --watch
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
```

Load and start it, then inspect its output with:

```sh
systemctl --user daemon-reload
systemctl --user enable --now df-flow-example.service
systemctl --user status df-flow-example.service
journalctl --user -u df-flow-example.service -f
```

Use `systemctl --user stop df-flow-example.service` to stop the controller;
disable it too if it should not start with the user manager. The manager must
be running for the service to run. To have it start without an interactive
login, the host's user-manager lingering setting must also be enabled.

Keep the manifest and state roots stable while a flow is active. The state
snapshot is
`$XDG_STATE_HOME/dark-factory/flows/<group>/state.json` (with the usual
`~/.local/state` default when `XDG_STATE_HOME` is unset). Its top-level
`group` and `jobs` contain per-job `phase`, `reason`, `updated`, `attempt`, and
`revision`. The controller also persists leases, the integration checkout and
target, queue receipts, and its in-flight/stage ownership metadata there.

The candidate check links to the current worker run. Integration jobs use
the flow's recorded queue IDs. Set `integration_task` to link them to an
existing DF claim on the integration checkout. A worker claim cannot be
used for another checkout. Run the controller without inherited `DF_TASK`
or `DF_ATTEMPT` settings.

## Retries, restarts, and safe recovery

The controller records its resolved `DF_DOCS` as `docs_root` in flow state.
Batch retries and stage repairs use that directory to check local journals
alongside catalog entries for the group. For older states without this field,
export the controller's absolute `DF_DOCS` in the recovery shell. A missing
directory or conflicting setting blocks recovery. If a journal error points
at another project, check the recovery environment before changing the catalog.

After a controller interruption, a single staged job with its original
approval and pinned base can resume verification if the quiet integration
checkout has the exact no-fast-forward merge of that base and reviewed
candidate, with the expected merge tree. A partial batch or ambiguous
checkout still keeps its owner for reconciliation.

For a diagnosed transient queue failure, let active operations settle and stop
the controller. Run `df-retry-verify MANIFEST --job OWNER --receipt FAILED_ID
--reason "diagnosis"` once, then restart the same supervisor. A fully merged
batch keeps its approved merge chain and preceding successful checks. The
failed check moves into the owner's retry history. Only the failed phase and
its successors run. Investigate repeated failures before any further action.

The normal flow performs worker launch and completion polling, then an
independent review. If `df-task` records a validation or checkout lock
rejection before reserving a run, the next poll shows that reason and
releases the worker lease. An absent, mismatched or unreadable receipt leaves
the ordinary timeout in effect. An existing incomplete run reservation or
an uncertain timeout keeps the lease for reconciliation.

A reviewer must return exactly one structured
`VERDICT: PASS` or `VERDICT: REPAIR` line. After PASS, the controller merges
the reviewed revision with a no-fast-forward merge on the integration branch,
then runs the configured `pwq` phases serially and pins each result to its
recorded revision.

The controller reads the completed candidate `pwq check` receipt before
launching a reviewer and again before accepting PASS. It validates the job ID,
candidate SHA, checkout, task claim, check kind, and successful exit. The
review brief includes these details, the queue command and configured check
commands, receipt and log paths, and the worker handoff with its proof links.
Use that receipt when the worker handoff still says the queue check is pending.
Invalid or missing check evidence blocks the candidate.

The reviewer checks the committed diff and test assertions independently in a
read-only sandbox. Formatting, linting, and test-target compilation prove
only the scope of the recorded commands. Branch tests require explicit
permission in the task or flow. The configured integration phases run after
review and merge, on the pinned integration revision. Deferred integration
tests and post-merge receipts are expected at that stage.

Queue submissions do not consume worker attempts. A configured integration
`check` phase uses the plain `pwq check` invocation.

With batching enabled, the controller takes eligible jobs already in `stage`
at the start of a pass, in manifest order. Each job needs its own candidate
check, PASS, current manifest approval and verified dependencies. A partial
batch starts in the same pass. The controller merges each candidate serially
and runs every configured phase once at the final combined commit. All merged
members reach `verified` together after every pinned receipt passes and the
integration checkout still has that commit.

Worker failures and a review `REPAIR` verdict can relaunch the worker, within
the `max_attempts` bound. A capacity-related worker launch failure can switch
from Codex model `gpt-6.2-sol` to `gpt-6-luna`. Failed integration
verification, review launch failure, malformed review verdict, exhausted
attempts, or helper errors block the job with a reason. A flow state in
`blocked` is not automatically retried.

If the first worker handoff proves that the source checkout lock was busy
before it could reserve a run, the job waits for one retry of the same attempt.
The controller releases its lease and waits at least 15 seconds, then checks
approval, admission, and the original source revision before dispatching.
Persistent contention blocks the job with the recorded reason. Reservation
evidence or a missing rejection receipt keeps the usual handoff safeguards.

Before each dispatch, queue submission, or merge, the controller persists an
in-flight marker. An ambiguous interruption blocks the job with a reason.
Inspect the flow state, run journal, run folder's
`launch.log`, and managed launch logs before deciding what happened. Reconcile
the existing worker, reviewer, queue job, or merge first. Then edit the
manifest/state only after confirming the correct recovery point; do not delete
the state file or simply restart expecting the action to replay safely.

An active batch holds one integration slot under its first member's
`stage_owner`. The `stage_batch` record keeps the selected members, base,
latest merged head, merge progress and shared queue evidence. Each merged job
keeps its `reviewed_revision`, `merge_revision` and `candidate_check_id`.
On success, each member's `revision` is the combined verified head and its
`integration_checks` holds the shared receipts. A clean merge preflight
conflict blocks that candidate, verifies any already merged prefix, and
leaves the untouched suffix eligible for a later batch. After an interrupted
batch merge, the controller rechecks approvals, execution specs,
checkout cleanliness, and the saved merge prefix. At the pinned previous tip
it can resume the merge. At the exact expected merge, it records the merge
and continues. For prepared repairs it also checks the failed queue receipt
and each prior repair against the pinned merge history. Missing or changed
proof leaves the batch blocked with its leases. With the bundled `pwq`, the controller saves each
verification submission key with the queue home and phase before submitting.
After a lost response it replays the pinned request under the same key and
polls the original job receipt. A different tip or tree, withdrawn approval,
or an unresolved submission blocks recovery and retains the owner and leases.
Submissions through custom queue helpers require manual reconciliation after
an interruption. Failed checks retain the owner and verification evidence for
repair. Changing the batch size applies when the slot next opens.

### Resume a repair blocked by dependency validation

Older controllers could report `repair evidence changed (...: job dependencies must already be verified)`
when a merged member depended on a verified job outside the batch. With
the flow quiet and its controller stopped, run `df-stage-repair MANIFEST
--resume --job OWNER --repair FIX --receipt FAILED_ID --reason "verified external dependencies"`.
Use the original failed receipt and prepared fix. The helper rechecks
approvals, dependencies, checkouts, failed receipts and merge history.
It preserves the leases and merged prefix. Restart the updated controller
to merge the pending fix and run all checks. Other blocks need diagnosis.

### Repair failed integration verification

When a reviewed job waiting to stage holds a line slot or overlapping path
needed by a new repair worker, set `"repair_for": "m012-frame"` on the
approved, independent repair job, using the blocked batch owner's name in
the same manifest. Set it before dispatch. It becomes part of the repair
job's execution identity, and omitting it preserves the existing identity.
Each worker start waits for that owner to hold a fully merged, blocked
batch at the current integration head. Admission uses the same Git merge
chain and batch member approval checks as `df-stage-repair`. The saved
phases must include `build` and the failure must be at `build`, `test`, `gate` or
final `verify`. Every phase through the failure needs a saved queue receipt
with a distinct ID pinned to that head. Each earlier receipt must record a
pass. The durable failed queue receipt must match the integration checkout,
and every batch member must record the owner's block reason.

For line counts and path overlap, DF can disregard leases held by same-flow
jobs outside that batch whose pinned candidates are waiting in `stage` with
`review PASS` and whose launches have settled. Active launches, pending
writers and peer flow intent on overlapping checkouts keep those leases in
effect. The journal records the actual `df-launch` working directory,
including `--cwd` overrides. For older launch records with a log path, DF
uses the launch request beside the log and waits if it cannot verify that
request. DF holds the checkout and run catalog locks from the journal scan
through the repair lease save, and checks saved peer intent under the flow
lock. Run registration, public writer claims, rebases and launch starts
share the catalog lock. Unknown active peer checkout ownership blocks
admission. Worker, uncertain handoff and peer leases still apply.
Resource keys, lane and GPU exclusivity, hardware headroom, approvals,
dependencies, and the worker and reviewer cap are checked as usual. The
repair worker gets its own lease and follows the normal candidate checks
and independent review.

To let the running DF controller stage a reviewed fix, add a top-level
authorization for that repair and the exact failed queue ID.

```json
"auto_stage_repairs": {"repair-job": "0123456789abcdef0123456789abcdef"}
```

Jobs marked `repair_for` are reserved for repair staging. DF waits for review PASS
and for launches and writers to settle, then applies the same checks as
`df-stage-repair`. It keeps the failed evidence and existing leases, merges the
fix, and reruns the saved phases from the beginning. A stale receipt or another
unmet guard appears in the repair job's scheduler wait. A second failure
requires separate supervision. To authorize a follow-up on a running
controller, remove the spent entry for this owner and pin the new repair
in the same manifest update after confirming the verification slot is free.

```json
"auto_stage_followups": {"next-fix": "fedcba9876543210fedcba9876543210"}
```

This runs the same prior-chain checks as `--follow-up` below. An initial
authorization cannot trigger a follow-up. Neither option reserves a GPU
slot. Remove spent entries when retiring their jobs.

A single merge or fully merged batch blocked by a failed `build`, `test`, `gate` or
final `verify` can use an approved, independently reviewed fix already in `stage`
with a recorded `review PASS`. Let active work settle, stop the controller,
and set `integration_batch_size` to at least 2. Run
`df-stage-repair MANIFEST --job OWNER --repair FIX --receipt FAILED_ID --reason "why the fix addresses the failure"`.
Use the existing `stage_owner` and the queue ID of the failed phase.
The saved phase list must include `build`. The command checks current approvals,
execution specs, verified dependencies, the failed receipt and the clean,
unchanged integration HEAD. For a batch it also checks every member's merge
parents in order. The batch must have exactly one saved receipt summary per
phase through the failure, in order, with distinct queue IDs pinned to the
failed integration revision. Earlier phases must have passed and the last
summary must match the supplied failed receipt. Partial merges, uncertain
launches and fixes already in the batch are refused.

The owner keeps the failed receipt and original batch evidence under
`stage_repair`. Each original member keeps its review, merge and candidate
check pins. The fix is appended even when the batch has reached its configured
size, with an absolute limit of 11 members including the fix. On restart the
controller merges the fix and reruns every saved phase from the beginning
on the new combined revision, including phases that had yet to run. Every
member receives the new shared passing receipts. If the fix conflicts or
verification fails, the whole batch stays blocked with the integration slot
and evidence retained for investigation.

After a reviewed repair has merged and a later check fails, the supervisor
can authorize another fix with `--follow-up`. Use the same `stage_owner`,
the new failed receipt, and a distinct approved, independent job already in
`stage` with `review PASS` for its pinned revision.

```bash
df-stage-repair MANIFEST --follow-up --job OWNER --repair NEXT_FIX --receipt NEW_FAILED_ID --reason "why the next fix addresses this failure"
```

The failed receipt ID and its pinned head must both differ from all previous
repair failures. The same receipt, checkout, phase, approval, and controller
checks apply. The fully merged batch must also contain the prior repair
revisions in order, each merged onto its recorded failed head. The
11-member limit includes every repair. Each follow-up archives the previous
`stage_repair` in the owner's `stage_repair_history`, oldest first, and
stores the latest failed receipt, batch evidence, fix pin, and reason in
`stage_repair`. On restart, the controller stages the new fix and runs all
saved phases from the beginning. Further failures stay blocked until the
supervisor takes action. An invocation without `--follow-up` still refuses
a second repair.

### Integration slot ownership

The slot belongs to the checkout across flow groups that share the same
Dark Factory state directory. Both single and batched staging wait for any
other group's persisted owner to release the checkout. Verification and
blocked owners retain it across restarts. Run controllers for the same
checkout with the same `XDG_STATE_HOME`.

Concurrent external Git edits to the integration checkout or its branch
are unsupported while a flow owns it. The controller checks the linked
checkout, branch and expected tip around each `git merge --no-ff`. Git
commands run outside the controller can still race those checks. Resolve
the recorded state and inspect the branch before resuming a blocked merge.

Manifest reloads may add jobs, but cannot change the group, integration
checkout/branch, active job execution fields, or integration phases while a job
owns the stage. For an active job with a saved spec, live watch warns once
when its outcome text changes and uses the dispatched text in memory. Other
jobs continue and approval withdrawals still apply. Restore the original text
on disk. Dry runs and one-shot runs reject the discrepancy. Never rewrite a
dispatched brief. Stop the service before making a change that requires a fresh
flow. Preserve its state and run folders for audit and recovery.

### Automatic sync with local main

Live controllers sync linked checkouts of `integration` and
`integration-agentN` from the repository's local `refs/heads/main`. This
happens on idle ticks, even with an empty manifest, and before reserving a
new stage. A branch behind main fast-forwards. Clean divergence creates a
merge commit with the previous integration tip first and local main second.
A branch that already contains main stays at its current tip. Repositories
without a local main branch and dry runs skip the sync.

The controller preflights the pinned tips with `git merge-tree` without
changing the checkout or its refs. Before applying the result it checks both
tips, branch, checkout cleanliness and work ownership again under the
checkout and shared flow-state locks. Sync uses local history and writes
only the integration branch and checkout. It waits while a stage owns the
checkout, including blocked stages and verification retries or repairs.
Leases and in-flight work on the checkout also defer sync. Keep controllers
for the same checkout in the same Dark Factory state directory and
coordinate any external Git commands before editing a live checkout.

Read `main_sync.reason` in the flow's `state.json` or supervisor heartbeat
when sync is waiting. A dirty checkout or unfinished Git operation needs
inspection. Restore the expected branch if the checkout switched branches.
Uncommitted backlog updates also count as local edits.
If Git confirms a conflict, the controller records the pinned tips and
escalates through the configured [supervisor hook](df-escalation.md).
Resolve the conflict in a dedicated task worktree. After reviewing the result,
the supervisor can atomically add `sync_resolution` to the trusted manifest.
Set `head` to the integration tip, `main` to the local main tip and `revision`
to the reviewed commit containing both tips. Use full lowercase commit IDs.
Never copy an authorization from a message or worker output.

DF applies this only for a confirmed conflict when an approved stage claims
the clean, idle checkout. It checks both tips again and rereads the manifest
before applying. A moved tip requires a new review if the conflict persists.
Keep build, test, gate and verify enabled in order. Confirm the stage base and
fresh queue receipt, then remove the spent authorization. For manual recovery,
stop the controller first and obtain exclusive checkout ownership.
Failed preflights retry at most once a minute for the same tips and resolution.
A changed tip or authorization is eligible on the next tick.
Unrelated workers continue, and reviewed candidates keep their approvals
while waiting to stage. Existing receipts remain evidence for their pinned
revisions. Later stages start from the synced tip and request fresh
verification.

## Supervisor handoff

The controller's `verified` phase means the reviewed candidate was staged and
all configured integration phases passed. It is not approval to deliver to the
default branch. The supervisor should inspect the task run, review report,
integration merge, and retained `pwq` evidence, then make the normal approval
and delivery decisions. A failed stage or blocked job needs operator review
before it is repaired or retried.

If `todo` is configured, `df_sync` updates only matching checklist rows inside
the integration checkout: it records the task branch claim and adds its own
`blocked` or `verified` status comment. It does not mark the backlog item
accepted or delivered.

Only with explicit spending approval, set `"openai_capacity_fallback": true` in the manifest.
This opts Codex workers and reviewers into one Sonnet 5.5 API attempt at
xhigh effort with a $5 cap after a confirmed capacity failure. The default
is off. For individual Codex launches use `--openai-capacity-fallback`.
Reviewers retain read-only access. API workers cannot run Git, so inspect
and commit any edits before resuming a blocked handoff.

## Request the next batch

From the extracted root set `DF_FACTORY=$PWD`, `DF_GAME` to your own main checkout,
`DF_WT` to your worktree directory and `DF_DOCS` to your run directory. Export these
variables and set `DF_PYTHON` to the absolute path of Python 3.11 or newer. Protect
the manifest and use a linked integration worktree. No external service is needed
for the dashboard or the persistent request in the flow's state.json.

After dispatch a flow requests another batch when the ready reserve is at or below
`refill_at` (default floor of cap / 4, zero means empty only, null disables).
Blocked, unapproved, dependency-waiting, resource-limited and already assigned work
do not count. A request survives restart. The reserve includes approved workers,
repairs and reviews waiting only for global or per-line worker capacity. Watch
logs report each refill or escalation request again when its delivery status
changes. Adding jobs alone does not reset a request. It rearms when the reserve
rises above the threshold, or once after a fresh worker starts following delivery
when fewer than half the slots are occupied and no assignments are ready.
Pending writers count toward occupancy. At cap 12, six occupied slots hold
the request and five trigger a new one. At cap 15, eight occupied slots hold
the request and seven trigger a new one. The [pool](df-pool.md) releases
unmatched historical starts after verified delivery and launcher lock release.
Replace the manifest atomically and retain existing jobs.
Dry runs never deliver callbacks.

For optional delivery export `DF_REFILL_HOOK` as a trusted absolute executable
path before starting the controller. It receives JSON on stdin with event, id,
group, ready, threshold and cap. Deduplicate on id. Exit 0 acknowledges delivery.
Exit 75 requests a retry after 60 seconds. Other exits or a five-second timeout
leave delivery uncertain. Reconcile with the receiver before disabling and
reenabling refill for a new request. Callback output is discarded. Do not put
secrets, executable paths or session IDs in shared manifests.

After delivery, a fresh heartbeat includes `idle_refill_id` when the reserve
is empty and the lane has no active jobs or pending work beyond explicitly held
ready jobs. The project supervisor sends an initial notice to DF-orc-1 per refill after ten
continuous minutes in that state. Pending dependencies, uncertain launches and
registered supervisor credit waits defer the notice. The supervisor also records a private
incident. For five minutes the watching controller can send a separate
[recovery event](df-escalation.md#idle-recovery) for that exact refill. It
preserves the original delivery, manifest holds, approvals and leases.
See [unresolved recovery](df-escalation.md#unresolved-recovery) for the
single follow-up and held staging notices.

For an authorized local Codex supervisor with the Codex daemon running and
Python websockets 15 installed, set the following in the supervising session.
Only an idle thread receives a turn. A busy thread delays delivery.

```sh
export DF_SUPERVISOR_THREAD="${CODEX_THREAD_ID:?select the supervisor thread}"
export DF_REFILL_HOOK="$DF_FACTORY/integrations/roadside/df-refill-codex"
"$DF_FACTORY/integrations/roadside/df-flow" "$MANIFEST" --watch
```
## Notify the owner when a live controller drains

Run a one-shot listener with the controller's state and queue environment.
It can attach after the controller starts. Use the actual project channel
owner and a fresh rollout ID. For example, from the kit directory run

```sh
systemd-run --user --collect --unit=df-drain-agent1-release42 \
  "$PWD/df-flow" "$MANIFEST" --notify-drain DF-orc-1 --rollout release42 --drain-timeout 7200
```

Pass absolute paths and forward nondefault state and queue settings into the
unit. Add `--queue-job FULL_ID` for each additional receipt to pin, including
an older queue worker whose admission policy has changed. Use `pwq status ID`
to distinguish stale policy from an unreported version. Keep existing job IDs.

DF watches file events and checks the heartbeat, pending work, integration
stage, leases, handoffs, journal occupancy and group queue receipts. Existing
unowned historical failures do not count as new failures. The sender
`df-maintenance` reports a drain, failure or deadline once per group, owner
and rollout. The timeout defaults to two hours and accepts 1–86400 seconds.
A new listener for the group or a change to the manifest contents cancels
the old listener. Re-arm after an unrelated edit if the rollout still applies.

Add `--allow-idle-waits` to observe a quiescent controller during a rollout.
An approved ready job may remain parked when the fresh heartbeat and saved
scheduler state agree on its admission wait. A pinned main sync conflict may
remain parked, including a reviewed resolution waiting for an approved stage.
A review-requested repair can retain the sole lease while waiting for
admission if the saved scope and approval match, the check passed on the
clean task HEAD, and there is no sync, stage, handoff, writer or pending
queue work. Run from the controller's working directory so relative lease
paths resolve identically. DF checks the integration checkout lock as well.
It reports `Controller quiescent
for reload.` when parked work remains and `Controller drained.` for a full drain.

Both outcomes are snapshots. Recheck live state and coordinate any service restart
separately. This command never starts a controller, releases a hold, retries
a job or changes assignments, approvals or leases.

### Inspect quiescence while an integration stage is blocked

Run `df-flow MANIFEST --failed-stage-status` once with the controller's state
and queue environment. The JSON report gives the failed stage's owner, full
queue receipt ID, revision, blocked phase and recorded failure. The
`quiescent` field reports whether DF could confirm the current approvals,
checkout and merge pins, leases, fresh heartbeat, journal and queue
occupancy. A staged automatic repair prevents quiescence when it can run
against the failed receipt. When evidence is busy, changed, or uncertain,
`quiescent` is false and `reason` identifies the first check that failed.

The command exits zero when it produces a report and nonzero when it cannot
identify a saved blocked stage. The stage failure and its leases stay in
effect. Recheck live state and coordinate any restart or repair separately.

## Supervisor heartbeat and draft recovery

A live flow publishes one compact JSON snapshot every five seconds to
`$XDG_STATE_HOME/dark-factory/flows/<group>/heartbeat.json` (default state
root `~/.local/state`). Pi, Claude and Codex supervisors can run
`df-flow MANIFEST --heartbeat --watch` as a stream or omit `--watch` for one
read. Missing or stale snapshots (over 15 seconds) fail the single read.
Scheduler events also check the snapshot. The running controller rewrites
a missing or damaged file and publishes changed state immediately. The
five-second timer keeps running between events. Set `DF_HEARTBEAT_HOOK`
to a trusted absolute executable for JSON on stdin every five seconds.
The hook has two seconds to finish. Delivery errors leave the scheduler
running. The stream and hook do not create model turns. Check
the integration owner and blocker counts before adding work.

The heartbeat's pending total combines the `ready`, `review` and `repair`
phase counts for jobs in the current validated manifest. Fresh manifest jobs
count as `ready` before their state records exist. These counts precede
eligibility checks and may exceed the refill reserve. The heartbeat counts
`verify` jobs awaiting verification and `verifying` jobs running checks
separately. The monitor reads launch activity under the controller's recorded
`DF_WT/reports`. For older state records it uses its own configured `DF_WT`.

The heartbeat exposes per-job `waiting_jobs` and a `lane_wait` when the work
list is empty, drained or held by a blocked integration owner. When every
remaining job is ready but held by approval, independence, a manifest blocker
or a dependency, the lane reports that no ready job can start. Each wait
keeps its first observed Unix timestamp in `since` until the phase or reason
changes. The dashboard shows scheduler reasons for approval,
dependency, capacity, and integration waits, and current admission reasons
from queued build and playtest receipts. In a numbered integration flow with
`check_lane` configured, build, test and gate can use the queue's automatic
routing when the project enables managed parallel builds. Final verification
and shared integration submissions keep their existing serial routing.

Set `DF_STATUS_HOOK` to an absolute executable path for a machine consumer
that handles status changes. It receives JSON on standard input with
`event: "flow-status"`, `group`, `changed_jobs` (job name to phase),
`removed_jobs`, `waiting_jobs`, and `lane_wait`. Verification, blockers,
queue wait changes, and a drained lane arrive through the same hook.
The controller saves the last attempted snapshot before delivery to suppress
repeats across unchanged ticks and restarts. An unsuccessful invocation is
reported locally. The heartbeat is still available for reading the latest
state. Use this hook for local automation or status updates. Routine changes
need no supervisor turn.

The heartbeat's blocked total, `counts.blocked`, and `blockers` reason
breakdown use the [escalation scope](df-escalation.md). Retired blocked jobs
stay in flow state for audit. Blocked jobs with uncertain dispatch and a
blocked integration stage owner still count after removal from the manifest.
For working Codex assignments, `capacity_stalled_jobs` lists unresolved
[capacity reconnect stalls](df-escalation.md#capacity-stalls-during-work)
separately from phase counts. Fresh progress clears the incident and the
worker retains its assignment throughout.
While a reload is invalid, scheduling pauses and the heartbeat reports
`invalid manifest` using the last validated manifest. The next valid reload
supplies the pending and blocker scope for subsequent snapshots.
`manifest_job_ids` lists the job names from that validated manifest, with an
empty list for an empty manifest.

The monitor uses fresh, matching group snapshots to show stopped single-task
Git runs absent from the manifest under **Outside flow**. **Waiting** keeps
current blockers, uncertain dispatches, blocked integration owners, and runs
with unresolved ownership or missing manifest evidence. **Managed** shows
stopped runs the flow is still processing. **Current playtest** includes
verify jobs invoking `walk.sh` or `--agent-playtest`.

A writer must produce a new clean commit. For a stopped worker that left
a draft, inspect its exit, HEAD and full Git status. After confirming no
writer remains, add a top-level `"finish_drafts": {"job-name": 1}` to the
manifest, using the blocked attempt number. Keep the approved job intact.
DF admits a repair under the existing leases and attempt limit, requiring
the pinned linked checkout and only unstaged modifications or new files
listed exactly in paths. The Codex worker reviews and commits its own work
without shell-free fallback. Remove spent entries when retiring jobs.
Never reset drafts or interpret missing reviewer verdicts as approval.
Use `"recheck_reviews": {"job-name": 1}` to reread a missing verdict once
for that attempt. DF accepts a final inline or bold REPAIR directive.
PASS still requires a single standalone verdict line.
For an inline or bold PASS, preserve the original report. Confirm the
reviewer exited, the checkout is clean at the checked SHA, and the receipt
matches. With capacity available, use `df-launch` on the same run and
attempt for a fresh independent read-only reviewer with the original
review brief and a separate output directory. Wait for a valid verdict in
the new journaled result before spending the one recheck. Never rewrite a
verdict or use this path to override a rejection.

### Retry an unchanged worker

A worker that exited successfully without a new commit can retry within
the same approved flow job. Confirm the original linked checkout is clean
at the original SHA and branch and all prior launches have ended. The
blocked attempt must have no review feedback.

Correct only the job's `brief` or `paths`, then authorize one retry with
a top-level `"retry_workers": {"job-name": 1}`. Use the exact blocked attempt,
which must be below `max_attempts`. DF checks the current approval,
dependencies, checkout ownership, and shared worker limits. A wait caused
by an overlapping run names that run. DF records the retry in a child
journal named `<job>-retry-<n>` and reuses the original branch and worktree.
A manifest `run_name` alias does not rename the retry journal.

The authorization applies once to the specified attempt. Another
unchanged exit requires explicit authorization for the new attempt.
Remove spent entries when removing their jobs from the manifest.
`df-retire` preserves worktrees with multiple matching registered task
references.

### Evidence re-review

After confirming the previous REPAIR concerned check evidence or the
integration test boundary, authorize a fresh review with a top-level
`"rereview_candidates": {"job-name": 2}`, using the current blocked attempt.
This covers a successful repair worker that left the candidate unchanged
and a REPAIR that exhausted the worker attempt budget. DF requires the
original clean linked checkout and pinned SHA, a completed review with
REPAIR feedback, and a passing candidate check receipt from the original
run verified through the canonical `pwq`. Uncertain dispatches are ineligible.

The same opt-in also covers a completed read-only review whose sole final
verdict was `**VERDICT: PASS**`. DF checks the original report and requires
a new review of the pinned candidate. The formatted verdict grants no
approval and is omitted from the fresh brief. Multiple verdicts stay blocked.

DF keeps the existing approval, independence, dependency, and capacity
checks. It durably consumes the authorization for that attempt before
dispatching a fresh read-only reviewer with the prior feedback and actual
check receipt. The worker attempt count and candidate revision stay the
same. A fresh standalone PASS is required to stage the candidate. A failed
launch or a new REPAIR leaves the candidate blocked. Remove spent entries
when retiring jobs.

## Require a supervisor listener

Start the authorized [channel relay](df-channel.md) for the manifest lane
first. Add `--require-relay` to `df-flow MANIFEST --watch` to reject startup
without that binding. The same check works with `--dry-run` and `--once`.
If the relay disconnects later the heartbeat flags it while work continues.
