# Dark Factory

Dark Factory coordinates parallel work on one machine. Give each task a worker,
dependencies and acceptance checks. Follow it from assignment through review
to delivery, then inspect the evidence for the exact revision that shipped.

The local Python CLI keeps the run journal. A browser dashboard shows who owns
each task, what is waiting and which checks have finished. The optional
[flow controller](integrations/roadside/df-flow.md) schedules approved work
across lanes. For work within an approved plan, a lane can
[prepare one fallback and track replacement jobs](integrations/roadside/df-flow.md#recover-within-an-approved-plan).
This is an experimental v0 release.

[Try the report example](#try-it-locally) · [Architecture](arch-readme.md) · [Work queue](queue/README.md) · [Agent skills](skills/README.md)

## Dashboard tour

![Dark Factory dashboard showing three agent assignments, a coordinator message, completed checks and the Managed and Active run filters](docs/dashboard.gif)

*The recording uses fictional inventory tasks in the dashboard. The report
example below shows a single task with two attempts.*

| To find out | Look at |
| --- | --- |
| Who owns a task, including work that has yet to start | **Agent assignments** lists controller tasks, waits and [reported work outside runs](integrations/roadside/df-channel.md#report-work-outside-runs). Use **Copy text** to share one owner’s list. |
| What is happening now | **Active** opens by default. It includes running workers and **Managed** runs where the controller owns the next step. |
| Whether a worker is still reporting | Check the worker heart beside the task. The controller clock above it can keep advancing during code review or a queue wait. |
| What passed | Expand **Completed work** to inspect delivery times, revisions and checks. **Code review** and **Integration checks** track separate steps. |

Hover over a heading or focus a tab for help. The [monitor guide](#live-run-monitor)
covers filters, lane builds, QA and recovery.

## Try it locally

Use Linux, Python 3.11 or newer and a browser. From the repository root or
the extracted application folder, run the offline report example in a fresh
directory outside a Git checkout. It needs no agent credentials or paid services.

```sh
demo="$(mktemp -d "$HOME/df-demo.XXXXXXXX")/report-pilot"
python3 examples/report-pilot/run.py "$demo" &&
  python3 -m dark_factory --run-dir "$demo/run" monitor --port 0
```

Open the loopback address printed by the monitor. Select **report** to compare
the rejected attempt with the accepted one. Inspect the files in
`$demo/published/v2/`. Press Ctrl+C to stop the monitor.

For a code project, try the [Git pilot](examples/git-pilot/README.md).
For your own project, [initialize a persistent run](#run-locally) and choose
an [operator, coordinator or maintenance skill](skills/README.md).


## Agent skills

A Git checkout includes [three skills](skills/README.md): [operating a project](skills/dark-factory/SKILL.md),
[coordinating lanes](skills/df-orc/SKILL.md) and [maintaining DF](skills/df-dev/SKILL.md).

## Start from the ZIP

Use Linux `unzip` to preserve symlinks and executables. The archive ships the
CLI, browser assets, vendor licenses, tests, the Roadside kit, both pilot
examples and the three operator skills. `--core-only` omits the skills. Supply
your own runtime, credentials and budget approval.
See [flow setup and refill callbacks](integrations/roadside/df-flow.md#request-the-next-batch)
and [portable Cargo defaults](integrations/roadside/README.md).

## What a project can be

The same work contract applies to code, research, data analysis, documentation, design, art, and ordinary services or physical tasks that need a human actor. Project type determines the staging, verification and delivery methods.

| Project | Candidate | Evidence | Delivery |
|---|---|---|---|
| Software library or game | Git worktree and task commit | Regression tests, builds, reviewer findings, runtime checks as applicable | Approved local merge and merged-result verification |
| Data analysis | Private inputs and run directory | Input identities, independent recomputation, units and counts | Versioned data/report outputs |
| Research or document | Draft version and source references | Claim/source audit, relevant rendered pages | Accepted document version |
| Design or art | Editable sources and separate exports | Visual review, agreed format, dimensions or target render | Versioned sources and requested exports |
| Service or physical task | Scoped instructions and assigned actor | Receipt or measurement, human observation with limitations | Recorded completion or handover |

Git, a particular language, Cargo, a GPU, systemd, or a particular agent harness are optional.

## How work flows

```mermaid
flowchart LR
    A[Brief and agreed criteria] --> B[Supervisor plans dependencies]
    B --> C[Worker claims ready task]
    C --> D[Isolated candidate and evidence]
    D --> E[Independent review]
    E -->|Revise| C
    E -->|Accept| F[Authorized promotion]
    F --> G[Verify actual delivery]
    G --> H[Unlock dependent tasks]
    C -->|Interrupted| I[Persistent checkpoint]
    I --> C
```

The commissioning person defines the outcome, acceptance criteria, scope, budget and permitted destinations. The supervisor allocates work, coordinates resource use, resolves integration and verifies delivery. Workers execute individual tasks to agreed criteria. Reviewers independently assess the candidate and evidence. A human executor owns work that requires an appropriately authorized person to perform it.

A project manifest records a stable identity, brief revision and task dependency graph. A task has one active owner, unique attempt ID, inputs, expected outputs, required checks and workspace. A candidate records its exact revision or hash, source inputs and artifact references. Reviews, authority decisions, delivery receipts and failure records are bound to the candidate identity. Dependency tasks unlock only after verified delivery.

Durable state records ready, running, review, revision-required, accepted, awaiting-approval, delivering, delivered, blocked, interrupted and cancelled statuses. A restart reconciles prior attempts, resources and effects before retrying. Interrupted or superseded attempts retain evidence. A task with an approval requirement waits for the approved operation; scope changes revise the brief. The factory works within existing project and tool authority.

## Lessons incorporated

- Isolate writes. Git tasks use linked worktrees and task branches. File-oriented tasks use private staging folders or duplicate documents. Shared or irreversible destinations need appropriate authorization.
- Check the actual output identity. A build marked fresh or a passing test may belong to a previous revision. Pin and verify candidates, tests and delivery.
- Verify the user outcome. A green test suite can coexist with a broken runtime scene, misplaced model, cropped export or wrong dataset unit. Select evidence appropriate to the deliverable.
- Reuse verified tools and caches. A serialized build queue can safely reuse mutable dependency artifacts in its exclusively owned checkout. Parallel mutable workspaces remain separate. Serialize exclusive devices and expensive resources.
- Persist concise task packets, attempt outcomes and decisions outside conversation context. Resume from records after compaction, interruption or agent handoff.
- Keep tool repairs and skill updates in their owning repositories and retain an issue queue.

This repository carries the revision-pinned [priority work queue](queue/README.md) (`pwq`: checks, tests, gates, builds and verification), its Roadside walkthrough evidence capture and the run helpers ([`integrations/roadside/`](integrations/roadside/README.md)). The local agentic-tooling catalog owns the Git write guard (never packed), the domain skills and the walk's X11 helpers (the ZIP carries snapshots of those two). Project Ledger already catalogs local projects, including non-Git folders, with notes and Git review. The factory should use these where appropriate. The local work protocol and two promotion adapters are implemented; integration with other tools remains proposed.

## v0 scope

A small local Python standard-library CLI with durable JSON project state and event journal, manually handed-off task packets, independent review records, and Git and file promotion adapters. Start with these two contrasting pilots:

1. **Git software pilot.** In a temporary local repository, change a formatting function to correctly render a count of one while preserving zero and multiple counts. Catch a missing regression in review, recover an interrupted accepted task, perform the authorized local merge exactly once, and rerun tests on the delivered commit.
2. **Non-Git analysis/report pilot.** In an ordinary directory, produce a one-page Markdown stock summary and JSON totals from an immutable fictional CSV. Independent recomputation rejects an incorrect initial candidate. Recover once before publication and once after publication but before recording its receipt. Deliver the accepted report version exactly once, preserving the input and the rejected attempt.

Both pilots require identical core state and review contracts, independent acceptance, verified delivery provenance, recoverable interruptions, and no network or paid service. Measure elapsed time, attempts, human interventions and available usage against the manual workflow.

After both pilots, a local Factory run monitor and opt-in human QA workflow were added. Additional domain adapters and an optional Project Ledger link remain candidates for further work.

## Numbered agent assignments

A task manifest can include an optional positive integer `"agent_id": 2`.
The task board, run catalog, task detail and recorded deliveries display
**Agent 2** beside that task. The numbered assignment remains visible before
a claim, across retries with different workers, and after delivery. Existing
worker labels still identify individual attempts. Agent badges use a stable
15-color palette that repeats for higher numbers while keeping each agent number
visible. Unspecified assignments use a neutral color.

For an existing journal, including completed runs, append an assignment
with the normal `record /absolute/event.json` command:

```json
{"type": "assign_agent", "task_id": "count", "agent_id": 2, "actor": "supervisor", "reason": "Confirmed agent lane"}
```

This records a current task-level assignment or reassignment with its
operator and reason, preserving the original brief, claims, evidence and
delivery receipts. Use only verified assignments. Older tasks without an
explicit number display "Agent unspecified".

## Worker model labels

Record the worker handle, the exact runtime model ID and its reasoning effort when claiming a task. The same fields apply to every provider. For example, a claim can contain the following metadata.

```json
{"type":"claim","task_id":"count","attempt_id":"first","worker":"/root/worker","model":"gpt-6.2-sol","reasoning_effort":"high"}
```

The catalog, task board, assignment and attempt history show the recorded values. Each missing value is labelled unrecorded. When a runtime trace later identifies either value, use an attempt-specific annotation through `record`.

```json
{"type":"annotate_worker_model","task_id":"count","attempt_id":"first","model":"gpt-6.2-sol","reasoning_effort":"high","actor":"supervisor","reason":"Verified against this worker’s runtime session"}
```

Supply either field or both. Model IDs accept up to 128 printable characters and reasoning effort up to 64. Use the provider's recorded effort. A worker handle, supervisor setting or model family name alone does not establish either value. Each value is immutable once recorded for that attempt. Annotations preserve the original claim, review and delivery receipt.

When a team shares one attempt, add a `contributor` handle to an annotation
for each verified implementation worker. The board, work history and current
queue summaries show the named contributors and their recorded settings. The
assignment and attempt history retain the full handles and original worker.

```json
{"type":"annotate_worker_model","task_id":"count","attempt_id":"first","contributor":"/root/teammate","model":"claude-sonnet-5-5","reasoning_effort":"medium","actor":"supervisor","reason":"Verified against this contributor’s runtime session"}
```

A contributor handle accepts up to 128 printable characters. Each
contributor's fields can be filled independently and are immutable once
recorded. The activity log retains the annotator and reason.

## Run locally

Use Python 3.11+ on a local Linux filesystem (the file adapter requires atomic
no-replace directory publication with Linux `renameat2`). No packages need
installing. Git is required only for the Git adapter and its pilot.

From the checkout root, run the tests and the pilot examples with fresh
directories outside any Git checkout:

```sh
python3 -m unittest discover -s tests -v
python3 integrations/roadside/test_df_helpers.py     # the df-* helpers against a real scratch run
python3 queue/test_lane.py                          # generic shell fixture (real unit test needs systemd user manager)
python3 integrations/roadside/test_queue.py          # Roadside driver (needs a systemd user manager and Cargo)
python3 examples/git-pilot/run.py "$(mktemp -d)/git-pilot"
python3 examples/report-pilot/run.py "$(mktemp -d)/report-pilot"
```

The example runners retain inputs, task packets, candidate versions, review/check
references, event journals, fault snapshots, actual delivery receipts and
measured scripted comparison metrics in the supplied directory. The report
pilot removes Git from PATH and exercises publication with two process exits:
first after acceptance, next after publication but before recording the receipt.
Both pilots are deterministic local fixtures; reviewer/worker/operator roles
are represented by distinct labels and checks, not authenticated identities
or separately launched agents. Read the individual example READMEs for details.

The CLI uses versioned JSON task packets; all paths in the delivery manifest
are concrete absolute paths. For a real task, instantiate a manifest modeled
on the examples, then submit explicit handoffs:

```sh
python3 -m dark_factory --run-dir /absolute/run init /absolute/project.json
python3 -m dark_factory --run-dir /absolute/run status
python3 -m dark_factory --run-dir /absolute/run packet task-id
python3 -m dark_factory --run-dir /absolute/run record /absolute/event.json
python3 -m dark_factory --run-dir /absolute/run deliver task-id
python3 -m dark_factory --run-dir /absolute/run deliver task-id --integration-merge FULL_SHA
```

`--integration-merge` is for tasks that were gated and merged together on one integration branch, then into the
target as a single `--no-ff` merge: it verifies that this merge is on the target branch's own first-parent line,
that its first parent descends from the approved base, and that it brought the (reviewed, still checked out)
candidate in, then records that merge as the receipt. It writes nothing to the repository. The receipt's tree is
the merge's, so it holds the other tasks as well; later `deliver` calls re-verify the same history.

With `--integration-merge`, Dark Factory reads the approved local `refs/heads/<target_branch>` from the
destination repository. The branch name must be literal. The approved destination can be on `main` while the
target branch is checked out in another linked worktree. Ordinary delivery and Git base recovery still require
the destination checkout to be on the approved target branch.

Verifying a merge that is already in the target's history (this flag, or a plain `--no-ff` merge of the candidate while it is still the destination checkout's HEAD; once anything lands on top, use `--integration-merge`) needs
no clean checkouts, so another session's uncommitted files in a shared destination checkout do not block it. A delivery
still pending, where `deliver` would write the merge, keeps the clean-checkout check. When the destination checkout is both dirty and behind the pinned base, `deliver` reports the stale base (use `rebase`, which still requires a clean checkout), not the dirty checkout. `--integration-merge` also
reconciles a single task merged after main moved on (the merge's first parent differs from the approved base).

### Ordered Git delivery

In a multi-task run, a Git delivery may set `"expected_base": {"delivered_by": "first"}`
when `first` is a direct dependency targeting the same checkout and branch.
DF resolves the verified predecessor merge SHA in the ready task packet
before claim. Use that resolved base for the worker checkout, review,
approval and queue entry. The original manifest keeps the reference.
A later target change still needs a rebase and fresh evidence.

Use one trusted local plan per destination. Each entry identifies a run and
pins the exact Git candidate and base. Use full commit IDs in place of the
placeholders below.

```json
{
  "destination": "/absolute/checkout",
  "target_branch": "integration",
  "entries": [
    {"run": "/absolute/run", "task": "change", "identity": "FULL_CANDIDATE_SHA", "expected_base": "FULL_BASE_SHA"}
  ]
}
```

Preview with `python3 -m dark_factory merge-queue PLAN`. An authorized
controller can invoke `python3 -m dark_factory merge-queue PLAN --apply`
when the plan or approval journal changes and again after each delivery.
Each call verifies the delivered prefix and advances at most one entry.
The run journals supply the durable cursor. A restarted controller can
reconcile an exact landing after a crash. Only use operator-owned plans
and journals outside worker write access and keep one controller per target.

JSON status is `ready` for preview, `delivered` for a successful step,
`drained` after the last verified receipt, or `blocked` with the head and
reason (exit 1). Stop on a blocker. An unapproved task, mismatched pin,
dirty checkout or changed base never authorizes skipping ahead. Resync a
stale candidate and repeat its checks, review and approval before updating
the plan. Protected branch permissions still apply. A queue entry alone
grants no authority to merge, amend a candidate or push.

#### Wake the queue on approval

An authorized Linux controller can drain a fixed, trusted plan after preview.

```sh
python3 -B -m dark_factory merge-queue "$PLAN" --apply --watch --notify demogame agent1
```

One watcher owns the destination checkout. It subscribes to the current
journal during review and approval, rechecks after subscribing and replays
the delivered prefix on restart. A changed plan requires a fresh preview
and restart. A blocked head stops the watcher. Optional `--notify PROJECT LANE`
records one supervisor message from `df-merge` per pinned blocker across retries.
Inspect stderr for controller failures such as a missing plan or channel error.

To gate a new merge on managed flow evidence, add a nonempty
`"verified_batches": [{"group": "pilot-agent1", "job": "item", "revision": "FULL_COMMIT"}]`
to the entry. Each revision must be an ancestor of the candidate or the
candidate itself. DF reads trusted local flow state and requires an idle
verified job with matching build, test, gate and verify receipts. A missing
or stale proof stops the queue. Already landed deliveries reconcile from
Git and the journal even after flow retirement. Keep the independent review,
explicit approval and original destination permissions.

### Stalled attempts and worker heartbeats

The factory launches nothing, so a worker that never started, died or hung would look like one at work: the task
stays `running`. `watch` and the `attention` field of `status` say otherwise (read-only; nothing is recorded or killed):

```sh
python3 -m dark_factory --run-dir /absolute/run watch [--stale-after SECONDS]   # exit 3 if any attempt stopped
python3 -m dark_factory --run-dir x watch --all-runs                             # every registered run
python3 -m dark_factory --run-dir /absolute/run heartbeat TASK ATTEMPT --pid N --runtime pi \
    --activity-at 2026-12-05T17:00:00+00:00 [--exit-code N]
```

A local worker's launcher ([`integrations/roadside/df-launch`](integrations/roadside/README.md)) writes a heartbeat
on confirmation, when activity changes and every 3 s while idle. Each update
includes the launch ID, PID and last activity time so the launcher can restore
a lost heartbeat without making an idle worker look busy. A beat is
a file `<run>/heartbeats/<attempt>.json` (pid, runtime, `beat`, `activity_at` = when the worker last produced
output, `exit_code` once it ended), so beats do not grow the journal. A beat from a different
launch or PID starts a fresh record. When spawning fails, a fresh terminal beat omits the PID and includes the startup error.
The launcher's structured end record
is attempted even if an earlier handoff is unconfirmed; only exit code 1 with a last non-empty
stderr line starting with `dark_factory: ` and no Python traceback counts as a definite refusal,
removing the temporary file and reporting the reason. Uncertain outcomes leave numbered `.json.tmp` files
for reconciliation, without blocking later records. A running attempt is:

| `kind` | When |
|---|---|
| `exited` | the worker ended or its launch failed. The task is still `running`. A later supervisor progress note or the worker's successful report receipt clears the alert |
| `gone` | the worker's pid no longer exists and nothing recorded why |
| `silent` | no beat for 30 s (ten missed): the launcher or the machine is gone |
| `finished-lingering` | Claude emitted a result and the worker is still alive after 15 min of inactivity. Check the outcome before accepting delivery. |
| `hung` | the pid lives but nothing was produced for 15 min |
| `quiet` | no heartbeat on record and no journal event for `--stale-after` (default 20 min) |

A claim or progress event may also carry `"process": {"pid": N}`, which gives `gone` without a heartbeat. The
monitor shows the stall reason in the Runs list, task card, and task details. `status` includes `attention` for those
alerts. Run `watch --all-runs` whenever you wake or poll a supervised run.

When a journal entry for the current attempt acknowledges a worker exit, a task still waiting on its writer shows
**Awaiting supervisor** in the Runs list, task board, and task details. Its journal status stays `running` until the
supervisor advances it. The status and run catalog APIs use `heartbeat: "stopped"` with `awaiting_supervisor: true`
for this display. The next launch on the attempt replaces the old exit heartbeat.

The task board and Runs list show a heart and an ECG trace on each task and assigned worker. A healthy attempt
has a pulsing red heart and a regular green trace. A stalled attempt with a silent, hung or quiet worker has
an irregular amber trace. An exited or missing worker, a finished task or a task without a heartbeat report
has a flat gray trace. Named contributors show a flat trace unless they are the assigned worker.
With reduced motion enabled, the healthy heart stays red without pulsing.
Collapse Runs to see live counts of healthy, unhealthy, awaiting supervisor and inactive tasks across the selected project.

### Performance ledger

Read the registered run journals on demand, without writing a ledger or
maintaining counters:

```sh
python3 -m dark_factory performance
python3 -m dark_factory performance --by kind --since 2026-12-01 --json
python3 -m dark_factory performance --by role
python3 -m dark_factory --run-dir RUN performance --json
python3 -m dark_factory recommend --kind ui --role worker
python3 -m dark_factory recommend --kind ui --role reviewer
```

The same JSON is available at the read-only monitor's `GET /api/performance`
(optional query parameters `by` and `since`); the run-prefixed endpoint limits
it to that run. Missing or unreadable journals are listed in `unavailable`.
The date selects tasks with journal activity on or after the inclusive date
(UTC); their entire history is used so an earlier rejection is not hidden.
The default groups by runtime, model and reasoning effort, separately for each
role. `kind` additionally splits by manifest task tags (a multi-tag task counts
once in each tag, so do not sum across tags); `role` combines entities into
a population, not a single rated entity. Incomplete runtime/model/effort
identities are **unidentified** history: observations and counts remain
visible, but neither these pools nor role populations receive ratings (also
in JSON).

- Workers: distinct tasks worked on, attempts, candidates, launches, failed
  launches (did not start, nonzero exit, or no end and no attributed
  activity, over launches with a recorded or classifiable outcome), median launch seconds (with timed launch count), deliveries,
  first-pass acceptances (including accept-with-nits, over tasks with known
  review history), and rejecting rounds before the last acceptance per
  delivered task with known review history. A task contributes once to each
  worker entity recorded as participating; these are shared task outcomes, not
  causal credit for a particular worker. A launch that did not start, or has no
  end and no later attributed activity, counts only as a failed launch, not
  task work or delivery. A later candidate belongs to the latest worker launch
  of its attempt; a subsequent note with the same recorded process ID also
  shows activity. A linked review result shows reviewer activity. An absent
  end still leaves the real exit code and duration unknown. Launches are
  paired by attempt and launch ID.
- Reviewers: recorded rounds, accepts, accepts with nits, rejects, sum of
  recorded blocking findings, and observed false accepts. A false accept is
  an accepting round with a known candidate identity followed in the same
  task's journal by a rejecting round for that exact identity, an operator
  `needs-rework` verdict for it, or a failed QA result for a manifest-required
  check on it. Count an acceptance at most once even with multiple signals.
  Optional QA failures, rejection of a different/unknown candidate, a rebase,
  and delivery alone do not count. The denominator is accepting rounds with
  a recorded candidate identity, not proof that all other accepts were correct.

Cost is optional: a launch record may carry `cost_usd`, or an absolute `log`
path (the `events.jsonl` of a Claude launch) whose last `result` event's
`total_cost_usd` is read once the launch has ended. `df-launch --runtime claude-api`
records the wrapper's reported cost when available. Any figure from a Claude
subscription log represents the API-equivalent price. Rows show `cost_usd`
and `costed_launches` (`null` and 0 when nothing is recorded). The JSON also
lists `run_costs`, one entry per run read that has any cost, summed over the
whole journal whatever `--since` selects.

The optional manifest `kinds` list contains unique short tags with no factory
semantics. Launch progress events carry a `launch` object with launch ID,
role, phase (`start` or `end`), runtime, model, reasoning effort, sandbox and
label; end records include outcome, exit code and elapsed seconds. Review
progress events and lifecycle `review` events may carry a `review_round`
object with verdict, blocking count, report, launch ID, entity and candidate
identity. Within a task, a round is identified by attempt and launch ID,
otherwise by attempt, candidate, reviewer identity and verdict. Repeated notes
do not change the first round; a matching lifecycle review formalizes it without counting it twice or
overwriting its verdict (it may supply a missing candidate identity or
report path). `not_recorded.review_report` counts a round only when neither
its note nor its matching lifecycle review names a report.
A round naming a commit that was never submitted as a `candidate` rates one
plan sub-task of a single delivery unit: it is bound to the nearest preceding
worker launch of its attempt and is one sample per producing launch. A fix is
usually a new launch: when a launch's first round follows a sub-task still
rejected on the same attempt, all its rounds in that attempt join that sub-task
(even the delivery candidate it also submitted). That is a one-fix acceptance if
the same entity fixed it, while another entity's fix is no sample for the fixer,
and a rejected fix by another entity keeps the sub-task open for the next
launch. Only later launches are sampled again. The journal cannot tell a reject
the controller overruled (no re-review) from an open one, so the next launch is
absorbed the same way. `df-note --kind TAG` puts the
round under that tag for `--by kind` (an ambiguous round taints only that tag);
`df-note --backfill` marks a note written after the fact. Such a note does not
make the history opaque, but its round is never rated: it is no worker sample
(task level or sub-task) and no reviewer rating denominator
(`not_recorded.backfilled_rounds`); the reviewer's plain counts (rounds,
accepts, rejects, blocking) still include it. Journals without sub-task rounds,
`kind` or `backfill` rate exactly as before. A plan run that follows the
journaling mandate with plain `df-note` progress lines still reads as opaque
history, so it stays unrated (see `todo-issues.md`).
Old progress metadata not matching the launch or review-round shape is
ignored. Recognized observation objects are validated. These observations
do not change the lifecycle, checks or approval rules.

History is intentionally conservative: claims without structured worker
launches contribute attempt-level model/effort (including explicit attempt
annotations), candidates and delivery outcomes, not an invented launch.
Verified contributor annotations also give their entity task outcome credit
with unrecorded launches; partial annotations for the same contributor are
combined.
Legacy lifecycle reviews contribute their recorded verdict, not invented
intermediate rounds, blocking counts or reviewer identities. Neither old
launcher text nor free-form notes are parsed. Partial identity fields are
null in JSON; `not_recorded` counts the affected observations (for example,
attempts without launch records, launches without ends, legacy reviews
without round history, reviews without blocking counts or candidate identity,
and tasks without tags). The number of entirely unrecorded launches or rounds
is unknowable: these are counts of gaps, not estimates of missing events.
First-pass and fix-round metrics require at least one recorded candidate,
a structured worker launch in every attempt, a structured round for every
candidate (same attempt and identity), structured lifecycle reviews, and a
result linked to every participating reviewer launch. Any opaque progress
note from the beginning of the task through the last candidate or review
also makes coverage unknown: a prose-only rejection may have preceded even
the first recorded candidate. Only structured launch/round notes and
launcher confirmations carrying a matching `process.launch_id` are exempt.
This deliberately conservative rule does not infer coverage from an empty
set of reviewer launches. It covers recorded observations, not a guarantee
that every dispatch was logged. Missing first-pass and fix-round samples
are reported separately.
A zero denominator means no recorded sample, not a zero success rate.

**Ratings** show the numerator, denominator and sample count (`n`).
For identified entities below three samples the rating is **Too few**
(terminal: **not enough data**), never a numeric score.

- Worker: 100 × (first-review accepts + 0.5 × accepts after exactly one
  rejecting round before the first acceptance) / tasks reviewed.
  Only tasks with known review history and a reviewed candidate attributable
  to that worker entity count in its denominator, once per task. The
  first-review and one-fix outcomes for this score use that entity's
  attributable rounds, not reviews of another worker's candidates. A named
  candidate is credited only to the entity of its producing worker launch:
  the latest launch in the same attempt with a start record preceding the
  candidate's submission (or its first named review note when no submission
  exists) and no `did-not-start` outcome. Failed starts and end-only records
  never produce a candidate or displace a qualifying launch. The candidate
  counts keep their existing rules; a candidate without a qualifying launch
  gives no rating sample, and ambiguous attribution is not a sample.
  Shared participation, first-pass and fix-round counts remain separate.
  Delivery is not required. Failed launches are a separate measure, not a
  penalty.
- Reviewer: 100 × (accepts − observed false accepts) / accepts, where
  accepts includes accepts with nits and uses the ledger's denominator of
  accepting rounds with a recorded candidate identity. Without that identity
  later evidence cannot be attributed reliably.

The scores are descriptive, not a guarantee of future performance. Small
samples remain unstable even at three; task size, difficulty, and shared
worker contributions differ. Incomplete historical observations and partial
entity identities limit attribution; absence of a recorded false accept is
not proof of correctness. `recommend --kind KIND [--role worker|reviewer]`
ranks only entities with enough samples for that exact kind (worker by
default), lists insufficient samples and unidentified history separately at
the end, never ranks unidentified history, and never dispatches. It reads
registered runs, or one run if `--run-dir` is supplied.

### Live run monitor

Open a local read-only task board for any initialized run, from the Factory
checkout:

```sh
python3 -m dark_factory --run-dir /absolute/run monitor
```

Open the printed address (default `http://127.0.0.1:8765/`) in a browser.
Use `--port 0` to let the OS assign an available local port, or
`--port 8766` to monitor another run concurrently. Stop with Ctrl-C.
The board replays the selected run's journal every three seconds, displaying
queued, current, attention-needed and completed tasks, progress, attempt
ownership, review and approval state, required checks, recorded evidence and
delivery identities. Select a task to inspect its history and review evidence
references. A failed refresh clearly marks the last successful snapshot as stale.

**Agent assignments** shows numbered controllers across projects before the
run catalog and queue finish loading. Each card lists unfinished tasks from
the current manifest, active work first, with scheduler waits and main sync
conflicts. **Copy text** copies the agent heading, tasks and wait reasons as
plain text, including collapsed tasks. **Copy all text** includes every
agent card. Selecting text pauses assignment updates until the selection
is cleared. A missing or stale
controller heartbeat leaves current ownership unknown. **Flows** retains
the historical job list separately. Project-wide worker ratings refresh every
30 seconds and on **Refresh**.

Choose **Theme** in the header: **System** (the default, follows the OS),
**Light** or **Dark**. The browser remembers the preference locally across
runs and refreshes, including the project-file reader and implementation
diffs. Mermaid diagrams use the selected palette; other images and recorded
media retain their original colors.

Choose a **Project** tab to see its registered runs, task status, assigned
workers, revisions and delivery counts. A project can contain several repositories.
Open a project tab to view its most recent active run, or its most recent run
if none are active. Click a run card to switch runs on the same local server.
The run filters apply to the selected project. **Active** is the default
on page load for every lane, including idle lanes. Background updates keep
your chosen filter. **Active** includes live runs and all **Managed** runs,
so the two counts overlap. **All** counts each run once. A badge shows the
current queue activity for a job’s direct owners. Inherited revisions do
not own the job. **Code review** means a reviewer is inspecting the changes.
**Integration checks** covers automated builds, tests and playtests on
combined changes. A queued job can appear in **Active** while it waits for
a slot. **Active** cards show the matching controller’s heartbeat time
separately from worker health. The controller can keep reporting after the
worker exits. Missing or stale reports show a gray trace.
Hover over a section or tab or focus it with the keyboard for a
description. Press Escape to dismiss it.

**Waiting** groups stopped runs that need supervisor attention or whose flow
ownership is uncertain, with current flow blockers first.
**Managed** shows stopped runs the flow is still processing.
**Outside flow** shows stopped single-task Git runs with known destinations
whose job IDs are absent from the current manifest. The card identifies a
different Git destination when applicable. Retired blockers can appear here
even when the flow state retains their records. Uncertain dispatches and
blocked integration owners stay in Waiting.
Normally, Outside flow requires a manifest snapshot from the same group's
controller heartbeat, at most 15 seconds old. When the heartbeat expires,
Managed and Outside flow runs return to Waiting.

To [retire a lane](integrations/roadside/df-flow.md#retire-a-lane), confirm
delivery or handoff and preview `df-flow MANIFEST --retire-lane`. With
approval add `--apply`. The controller checks for unfinished work, pins the
final heartbeat in `retired.json` and exits. When that heartbeat expires,
the project supervisor drops the lane from its checks and the dashboard
keeps its old blockers in Outside flow. New heartbeat evidence, active work
or an unresolved manifest job restores visibility.

**History** includes verified and superseded attempts, with their original
delivery records. **Unavailable** lists unreadable runs, and **All** includes every
category. The playtest lane includes verify jobs whose configured commands
invoke walk.sh or --agent-playtest for the duration of that phase.

New durable `init` runs register
automatically in the per-user XDG state registry (by default
`~/.local/state/dark-factory/runs.json`). Scratch runs under temporary
directories do not register automatically. A monitor of a durable run
also discovers the established project review layout under
`~/.local/share/dark-factory/projects/*/reviews/`. Explicitly register
an older or separately located initialized run with:

```sh
python3 -m dark_factory --run-dir /absolute/other-run register
```

`register` skips a run under a temporary directory (`/tmp` and the like) unless
you pass `--allow-temp`. To take a run off the board, for example a throwaway
smoke run, drop its catalog entry by run id or directory. The run folder and
journal stay as they are:

```sh
python3 -m dark_factory unregister RUN_ID_OR_ABSOLUTE_RUN_DIR
```

`unregister` also records the id in `unregistered.json` next to `runs.json`, so
the monitor's start-up discovery of the review layout does not bring the run
back. Any `register` that adds the run again, with or without `--allow-temp`
(starting the monitor on that run included), clears the record. A corrupt `unregistered.json` is ignored with a warning.

Set `"project_group": {"id": "delivery-suite", "name": "Delivery suite"}`
at the top level of each new manifest that shares a project tab. Use the same
group ID and label even when the runs deliver to different repositories.
For older manifests, the established `<project>/reviews/…` directory supplies
the group. Runs elsewhere fall back to their manifest ID and name.

**Work summary** covers the selected project's runs. Open **Completed work**
to search delivered tasks by name, revision or verification method, and follow
a task to its evidence. **Git history** pages through the selected destination
branch, including commits made before a run was registered.

Each local `integration-agentN` branch has an Agent N row, even before its
first run. Matching `PROJECT-agentN` runs in the same repository appear under
the parent project tab. Opening a lane run keeps the other rows visible.
`df-task` records Agent N for new lane targets. An explicit `assign_agent`
also places an older task and its linked checks in that row. This leaves its
Git delivery target unchanged. Shared builds stay with shared integration.
Filter runs and inspect task and worker heartbeats on the left.
For a dedicated merge from numbered lanes, start the task ID with
`merge-lanes-` (for example `merge-lanes-release`) and set the Git delivery
target to `main` or `master`. For these targets, record `assign_agent` with
the verified lane number so the task appears in that lane's **Runs**. Its
card appears under **Open delivery** above the filter results when the
selected filter would hide it. Once the task is delivered or cancelled, its
card follows the usual filters.
The right shows build, playtest, waiting, rework, completed tasks and history.
Physical queue slots are independent of these branches.

**Run latest binary** below the project tabs collects the numbered lanes'
launch commands, even when the lanes are idle. It also shows shared integration
when a shared command is available. **Built** shows the completion date and
time in the browser's local time zone, day first. Hover over a shortened
revision or queue job ID to read its full value. **Newest verified** marks the verified
executable with the latest build completion time. Use **Copy command** on that row
to launch it from a terminal. An unverified fallback never gets this label.
A lane without a retained executable shows a message instead of a command.

The same control in each numbered lane's **Current build** prefers verified executables, then
the latest completion time. A passed `pwq verify` can supply its own retained
executable. If it follows a retained build with the same repository, revision,
recorded branch and group, the monitor uses the original build and marks it
verified. An ungrouped verify is eligible when its recorded `integration-agentN`
branch belongs to the exact repository and identifies one project there.
Ordinary numbered-lane builds require the project or lane group. Conflicting
group or task ownership excludes the receipt. Narrow displays stack runs
above the summary.

Under **Work summary → Current playtest**, **Run latest binary** shows a shell
command for the selected project. It prefers the newest passed `pwq build`
with a passed `pwq verify` for the same repository and exact revision. If none
match, it shows the newest eligible build as **Built only (fallback)**. The
revision identifies the retained build.

The commands driver must list an explicit file in `phases.build.keep` whose
basename matches the project group's ID or name, ignoring case and treating
spaces as hyphens. The executable must still be present under its own queue
job's `out/` directory. For DemoGame, this selects `target/playtest/demogame`
from the retained output. Save a **Reusable** command once per lane. For
example, from the factory root run the following command.

```sh
integrations/roadside/df-run-latest "$DF_GAME" agent2
```

The dashboard supplies an absolute helper path. Each launch resolves a passed,
explicitly grouped integration binary, checks its digest when recorded, and
holds a shared lease. It materializes tracked files from the exact Git revision
in a private temporary directory and sets `BEVY_ASSET_ROOT` there. Merging or
retiring the checkout is safe while the commit remains available. Normal user
settings and saves apply. Append `--check` to validate without launching, or
`--` followed by game arguments. Use `shared` for the unnumbered lane.
**Pinned to this job** commands (including built-only, ungrouped or task-linked
fallbacks) can expire when the executable or matching checkout disappears.

The 12 panels from **Worker ratings** through **Project scope and inputs**
start closed. Their headings show live counts, status or the current
selection. Click a heading or use Enter or Space while it has keyboard focus
to open that panel. The tab remembers each panel's state for the run across
refreshes and automatic reloads. Links to a task or playtest open its panel.

**Worker ratings** covers the selected project's registered runs (including
the current run). Filter by task kind, sort ascending or descending by the
selected rating, and expand an entity/role row to follow the tasks behind it,
including their recorded status. Overall ratings remain visible beside
kind-specific ones; first review, mean fixes per delivered task and failed
launches follow the filter. The table and open row refresh without resetting
the filter or sort. In **Task details → Workers**, launches and review rounds
are shown in recorded order, with labels, outcomes, durations, blocking
counts, report paths and fix rounds. Each entity shows its ratings for the
task's kinds, explicitly falling back to overall if there is no kind or its
sample is too small. Unidentified history shows counts instead of kind or
overall ratings. Unstructured history shows recorded assignments and reviews,
with unknown details marked not recorded.

The read-only `GET /api/worker-ratings` endpoint returns overall rows, per-kind
rows, contributing task references and launch/review details for the selected
run. Its optional `scope=project` parameter uses the selected run's project
group for the aggregate rows (the board uses this scope); the default is
run-only. Unavailable journals are reported rather than silently counted.

On Git project tabs, **Current build**, **Current playtest** and **Waiting**
show live jobs across all [queue lanes](queue/README.md#running-more-than-one-lane)
for the selected project's repositories. Each job shows its lane, operation,
pinned commit, job ID and matching task revisions. Waiting jobs appear in
priority order within each lane. The board is read-only. When builds or
playtests are idle, their cards show the latest successful artifact across lanes. Expand the
delivered-task count to see what the job inherited. Expand **Rework** to see open
worker reports, independent review rejections, operator requests and failed
human QA checks, with the recorded reason and source. A review rejection stays
visible through the replacement attempt until an independent reviewer accepts it.

The catalog refreshes from this registry, so a run started after the
monitor remains visible without restarting it. Each scoped URL uses a
stable opaque run ID. All journal, merge-history and playtest-media
requests on that page are tied to the selected registered run. Browser
paths cannot select arbitrary filesystem locations. Detailed human QA
authority remains bound to the explicitly enabled default run of that
monitor; selecting another run does not transfer its QA key.
Browser tabs also check the frontend asset version every three seconds. An
updated frontend reloads automatically once, preserving the selected task,
expanded attempt details and page position. If human QA has unsaved text or a
write in flight, the update waits until that work is submitted or discarded.
Tabs opened before this feature need one initial manual refresh.

[Automatic worktree cleanup](integrations/roadside/README.md#automatic-worktree-cleanup)
discovers registered Git projects on each sweep. After a merge into local
main, DF can reconcile an outstanding assignment from its original checks,
independent review and verified integration history. The board counts it as
**Done** and reports it separately from deliveries. A hold, stale proof or
active assignment keeps the checkout in place.

The dedicated **Merged into main** panel verifies completed Git receipts
against the actual local target branch history. It shows the real merge
commit, subject, commit time, task and target repository. Later commits and
ordinary retirement of a task worktree preserve a valid historical receipt.
Missing/changed Git history is shown as unverified; file and other-branch
deliveries are distinct. Checks are cached by receipt identity and the
current target ref so a three-second refresh only rechecks changed history.

The monitor listens on IPv4 loopback only and is read-only by default.
Optional browser actions cover human QA, implementation feedback, agent questions and
project scope decisions. Workers and deliveries stay under their controllers.

### Approve job scopes in the dashboard

On a trusted workstation set `DF_APPROVAL_PROJECTS='*'` in the monitor's
environment at startup. The shared inbox discovers all local project
channels on each poll, including projects created later. A channel that
cannot be read gets a warning while other projects remain usable.
To restrict the monitor, set a comma-separated list of project IDs instead.
Leaving the setting unset disables both dashboard inboxes.
A lane can [request approval](integrations/roadside/df-channel.md#request-owner-approval)
for a job pinned to a full commit and an explicit file list.

[Agent questions](integrations/roadside/df-channel.md#answer-agent-questions)
appear in a chat at the bottom right. Minimize it to keep a count of pending
questions. Open-ended questions have a text box. For fixed choices, use
radio buttons to pick one answer or checkboxes to pick several. **Agent
recommends** marks suggested answers without selecting them. Switch between
questions without losing drafts or selections. Send a reply
with **Send reply** or Ctrl+Enter. A reply via `df-channel answer` clears
the same notification on the next poll, normally within five seconds.
Use `df-channel ask` once per question. Claude lanes can also
[mirror native choice prompts](integrations/roadside/df-channel.md#mirror-native-claude-questions)
from a bound session. Choosing an answer there clears the matching popup.
Dashboard replies reach the lane through DF and leave the native dialog
open. For ordinary CLI conversations the agent records your reply against
the question ID. Chat replies never grant job scope.

The final reply or decision closes its popup. Both share sound settings.
**Approvals** shows the pending count across enabled projects on every run.
New requests open a popup with a short two-note chime when the tab is visible.
If your browser blocks autoplay, select **Enable sound** to hear a preview.
**Mute sound** saves your preference in this browser. Routine dashboard
updates and reopening the inbox stay quiet.

Check the project, lane, job, scope, revision and files, then choose
**Approve scope**, **Decline** or **Later**. Add an optional
note for the lane and project lead. **Later** leaves the request pending.
The inbox shows the last ten decisions. Each saved decision writes a receipt
and queues notices for the lane and DF-orc-1 together.

Use only on a trusted local account. Browser origin checks and per-request
tokens protect against cross-site and stale submissions. Processes with
access to the same account share its authority. Keep the port private.
The lane checks the receipt and records the exact approved scope in its
supervisor workflow. Existing holds, leases, checks, Git prompts, spending
limits and delivery permissions remain in effect.

### Browse project files

Select a task and open **Browse project files**. The searchable path selector
shows regular tracked files at the task's exact committed Git snapshot:
the pinned base for pending/ready tasks, the current committed task checkpoint
or candidate, or the verified delivered candidate even after its worktree is
retired. It excludes symlinks, submodule entries, untracked files and dirty
edits. Non-Git file deliveries expose only identity-verified declared
artifacts (regular text files and supported chart images). The index loads
only while the panel is open. The closed heading identifies the last
browsed snapshot when available. The reader is independent of the
implementation verdict.

Source files and fenced Markdown code blocks have offline language highlighting.
Markdown files default to a rendered preview with headings, tables, code,
local tracked PNG/JPEG/GIF/WebP/SVG images (including linked charts), and
Mermaid fenced diagrams and charts. Switch **File view** to **Source** to
see the original text, or expand any diagram's Mermaid source. Mermaid
renders lazily in an isolated opaque-origin frame; its output is displayed
as an inert image. Raw HTML, custom Mermaid configuration and external
resource loading are disabled. Unsupported or malformed diagrams remain
readable as source. No CDN is required. The file index is bounded to 2 MiB,
source files to 512 KiB and embedded chart images to 8 MiB; partial text
and path indexes are labeled and stale revision requests are rejected.

### Quick operator verdict

Launch the local monitor with `--operator-verdicts` to let the trusted local
operator click **OK** or **Needs rework** underneath a displayed implementation
preview, with an optional note. Actual recording or screenshots are preferred
when tied to the exact attempt and revision; otherwise a bounded committed Git
diff or verified declared text artifact is shown. The diff groups source
lines by changed file, with a file-jump selector, old and new line-number
gutters, green additions, red deletions and blue hunk headers. Long lines
retain whitespace and scroll within the panel; a bounded/truncated
preview is labelled. These display choices do not change the original
preview identity. Play or seek a recording before giving a verdict. When there is no eligible preview, the buttons remain
absent. Feedback is bound to the precise artifact reference and content digest,
current attempt, candidate (if available), delivery receipt and task state. A
changed or missing preview rejects stale feedback. Verdicts are visible on the task board and in the
journal. The supervisor uses Needs rework as a follow-up signal. Neither
verdict approves a delivery, replaces required human QA, undoes a delivered
commit, nor changes task status. Ordinary read-only monitors remain passive.

This opt-in grants local browser feedback authority on the loopback monitor.
The browser obtains a short-lived server-instance/run-specific request token
via a same-origin fetch; write requests must match origin and token. No key
or claim is required for this limited feedback operation. Use only on this
trusted local user's machine.

### Human QA

A task can offer human inspection of an immutable candidate or delivered
version. For a new project manifest, add an optional `qa_checks` array to
each relevant task. Each check has a unique ID within that task, a title,
instructions and an explicit `required` flag. For example, a report task can
require an independent reading of the source figures:

```json
"qa_checks": [
  {"id":"read-report","title":"Proofread the report",
   "instructions":"Compare every published figure with the input CSV; record mismatches and source reference.",
   "required":true}
]
```

Required human checks must pass on the current candidate before the independent
review may accept it. Human QA is additional to the named machine checks and
does not grant approval or publication authority. A failure can be rechecked
explicitly or the reviewer can reject the candidate and request a new attempt.

For an existing run, including a completed task, the operator may append
a clearly optional QA offer with `record /absolute/event.json`:

```json
{"type":"qa_offer","task_id":"task-id","check":{"id":"follow-up","title":"Read delivered output","instructions":"Open the published result and check the formatting.","required":false}}
```

Optional observations after verified delivery preserve the delivered status
and receipt. The recorded claim names the exact candidate identity and, when
claimed after delivery, the promoted identity. The monitor shows both current
claims and historical results. Rejected or superseded attempts retain their
observations; old claims cannot submit results for a replacement candidate.

Start the monitor with human QA action access:

```sh
python3 -m dark_factory --run-dir /absolute/run monitor --human-qa
```

It prints a neutral viewer URL and a separate private QA action URL. Keep
the private action URL local; the browser removes its key fragment after
loading and stores the key for the tab. For a service or persistent local
monitor, put a random key in a user-owned mode-0600 file outside the project
and its evidence, then use `--human-qa --qa-key-file /absolute/private/key`.
This prints only the neutral URL. From another terminal, open the authorized
default-browser tab without printing the key:

```sh
python3 -m dark_factory --run-dir /absolute/run open-qa --qa-key-file /absolute/private/key
```

Pass the same non-default `--port` to both commands when needed. The neutral
viewer can also enter the private key explicitly under Human QA.

Choose an available check, enter your own name or reviewer label, and click
**Claim for myself**. Read its instructions, inspect the real output, then
enter notes and an evidence reference and choose **Report pass** or
**Report fail**. **Release claim** allows another reviewer to take it.
Only one claim per check can be active; the same browser can recover its own
saved claim after reload. Results are timestamped and recorded alongside
the attempt, preserving previous failures, releases and candidate identities.

The key grants local QA actions only and is not a user-authentication system.
Use the trusted local operator's actual reviewer label. Evidence references
are recorded as text; the browser does not open arbitrary file paths or
execute commands from QA instructions. A user can inspect external artifacts
with the appropriate project tools.

### Optional priority work queue (checks, tests, gates, builds and verification)

For a Git project on the local shared build host, opt in
through its manifest with `"integrations": {"work_queue": true}` (`roadside_queue`, the key's first name, is still accepted).
Dark Factory delegates to the [`queue/pwq` CLI](queue/README.md)
(`WORK_QUEUE_CLI` names another copy; the adapter passes the queue its own state folder).
The committed regular file `pwq.json` selects a built-in driver or defines shell phases;
only an explicit `--driver` or `PWQ_DRIVER` may load a custom Python module.
The standalone `pwq list` and `pwq queue` show every discovered lane. Start
a second lane with `ROADSIDE_QUEUE_HOME=~/.local/state/roadside-queue-b pwq check`.
Use `pwq list --lane b` to inspect it. The factory's `pwq list` below lists
the run's recorded requests.
Roadside remains the default for historical revisions. Roadside keeps its
warm Cargo checkout, GPU slot and scratch saves.
Use the current task ID and running attempt ID, a unique stable request ID,
and one of the supported explicit operations (`check`, `test`, `gate`,
`build`, `verify` or Roadside's `walk`), as declared by the driver:

```sh
python3 -m dark_factory --run-dir /absolute/run pwq submit task-id attempt-id quick-check check
python3 -m dark_factory --run-dir /absolute/run pwq submit task-id attempt-id focused-test test avatar_roll_
python3 -m dark_factory --run-dir /absolute/run pwq submit task-id attempt-id full-gate gate --profile playtest
python3 -m dark_factory --run-dir /absolute/run pwq submit task-id attempt-id build-game build
python3 -m dark_factory --run-dir /absolute/run pwq submit task-id attempt-id watch-test walk --watch --video --inputs 'shot:before sleep:10 shot:after' --gaps ''
python3 -m dark_factory --run-dir /absolute/run pwq status focused-test
python3 -m dark_factory --run-dir /absolute/run pwq list
```

Submit from a clean claimed linked workspace. The adapter pins its full
commit and reserves the request before launching the fixed queue CLI.
Repeating the same request retrieves its recorded job, regardless of
later task changes; conflicting reuse is rejected. If the external
submission is interrupted without a complete matching receipt, the
request stays uncertain and does not submit again. Inspect its retained
stdout/stderr and actual queue before choosing a new request. The explicit
command arguments may include the normal `pwq` options. Journal text is
never executed.

The monitor refreshes job-owned status records directly, showing queued,
building/running, walking, passed, failed or interrupted and actual exit
codes separately from Factory review and acceptance. Unavailable/partial
status records are labeled and do not imply success or failure. Run
`pwq status REQUEST` at terminal completion to retain the authoritative job
record, output log and available confirmed media under the run's
`roadside-queue/REQUEST/` before the external queue prunes its job.

For a declarative project, submit e.g. `pwq submit task-id attempt-id smoke verify -- --grep login`.
The driver's `out` field points to its evidence/artifacts in the queue state;
the adapter retains the record and log, not arbitrary declarative artifacts.

With `walk --watch --video`, the browser's Watch playtest card shows
the latest game-window JPEG while the isolated playtest is running, with
the actual capture time and a waiting state before the first frame. After
the walk, use native media controls to seek through the finalized MP4
and open the named screenshot gallery. Only expected job-created
JPEG/PNG/MP4 files are served locally (up to 16 MiB per image, 1 GiB per
video and 200 screenshots per job). Watching does not drive the game or
approve the candidate.

An already-produced worker recording can be attached without launching
another queue job. While its exact clean candidate is still the claimed
task attempt, retain the explicitly selected recording and screenshots:

```sh
python3 -m dark_factory --run-dir /absolute/run pwq attach-media task-id attempt-id demo CANDIDATE_SHA CAPTURED_BINARY_SHA256 --video /absolute/demo.mp4 --image /absolute/checkpoint.png
```

Repeat `--image` for additional labeled screenshots. The adapter copies the
actual canonical media files into the run's private retained directory,
checks their SHA-256, and binds them to the current task, full candidate
commit and captured executable identity. It serves only the retained
approved media names. The monitor labels this as a worker recording, with
no invented queue job or result. Attachment does not satisfy a check,
approve or deliver the candidate.

### Local contract

A project has `id`, `name`, `outcome`, `revision`, `inputs`, `scope`,
`approval_policy`, `budget`, and `tasks`. Each task specifies its `id`,
`depends_on`, required named `checks`, `workspace`, `artifacts` and a
`delivery` record. Delivery specifies `adapter` (`files` or `git`),
`source`, `destination` and `expected_base` (null for a new file version,
full Git base commit for Git). Git additionally specifies the approved
`branch` and `target_branch`.

Record handoffs in order: `claim` (unique attempt ID and worker),
`candidate` (immutable identity and evidence list), `review` (different
reviewer label, decision, same identity and delivery, check results), and
`approve` (approver, identity and exact delivery). Each required check's
evidence includes its check ID, candidate identity, method, result, reference,
source and timestamp. Rejection allows a new claim; explicit interruption,
blocking, cancellation and resume are recorded. Only deliver can begin and
finish a promotion; its receipt is bound to the candidate and reverified.
`status` and `packet` inspect the journal without running project commands.

When the integration branch moves while a Git task is claimed, reviewed or
approved (another agent's merge, a queue-only commit), record a `rebase`
instead of cancelling and starting a successor run:

```json
{"type":"rebase","task_id":"task-id","attempt_id":"attempt-id","expected_base":"<full new base commit>","reason":"main moved: <what changed>"}
```

It re-pins the task's `delivery.expected_base` (the manifest event stays as
approved; `packet` and `status` show the new pin and a `rebases` list with
every old base, new base and reason). A running claim keeps its attempt and
writer: the worker merges the new base into the task branch and records fresh
evidence. A candidate, review or approval already recorded is set aside under
the attempt's `superseded` and the task returns to `running`, so evidence,
independent review and approval repeat on the new identity, and `review` and
`approve` must carry the delivery with the new base. Only Git deliveries
rebase, and the new base must be a full commit hash that differs from the
pinned one. Delivery still requires the integration
branch tip to equal the pinned base when it runs, so pin the current tip.

If delivery blocked on a stale Git base, first incorporate the new integration tip
in the task branch and use the same `rebase` handoff. Dark Factory checks that
both checkouts are clean, the target descends from the previous base, and the
old candidate is absent from the target history. The old delivery record joins
the superseded candidate and approval. The next delivery still requires fresh
approval and normal Git authorization. Other blocked deliveries require
reconciliation.

While a claimed attempt is still running, optionally record a factual
progress observation using the same `record` command:

```json
{"type":"progress","task_id":"task-id","attempt_id":"attempt-id","message":"Focused tests passed; preparing runtime capture"}
```

When a bulk build or playtest sends a running task back for correction, add
`"rework":"open"` to its progress event and describe the failure in `message`.
A later progress event with `"rework":"resolved"` records the successful
recheck. Independent acceptance also clears the outstanding worker report.

Use the current task and attempt IDs from `packet`. The journal timestamps
the observation when recorded, and the monitor displays the latest update on
the running task and in Run activity. Progress observations do not change
task state, satisfy checks, authorize work or unlock dependencies.

### Limits

- POSIX file locking and a local filesystem are required; publication currently
  requires Linux's no-replace rename support. Unsupported publication fails
  closed. This is not a distributed transaction protocol.
- Review, approval and evidence identities are supplied by a trusted operator;
  the CLI validates record consistency but does not authenticate actors,
  enforce budgets or independently execute arbitrary check references.
  Claims exclude overlapping resolved workspace paths (including symlink
  aliases) within a run; operators must coordinate unrelated runs and ensure
  directories are stable while workers hold them.
- Files publish only to a new version directory, not over existing destinations.
  A retry reconciles an exact existing destination; conflicting state blocks.
- Git merges only a clean linked worktree's approved commit into its exact
  base on the approved local integration branch. Protected writes without explicit guard authority require
  separate authorized operator action; no remote publication or commands
  extracted from task packets are implemented. Once a delivery receipt is
  recorded, later `deliver` calls verify that exact merge's two parents and
  tree, and its ancestry in the approved target branch. Legitimate subsequent
  commits and retirement of the old clean worktree preserve the receipt.
- Whole-journal atomic replacement is intentionally small-scale and assumes
  cooperating local writers and filesystem durability. There is no process
  launcher, remote network service, secret store or resource scheduler.
  The local browser monitor is optional and remains view-only unless
  explicitly enabled for the limited human QA actions.
- The example comparisons measure scripted elapsed time, not human labour or
  model-token costs. Actual deployments need independently operated reviews,
  domain-specific verification and authorization at the destination.

## Build the standalone ZIP

From a Git checkout, create an archive of the committed revision.

```sh
tools/build-zip dark-factory.zip
unzip dark-factory.zip
```

The archive contains the CLI, dashboard, examples, [priority work queue](queue/README.md),
[Roadside integration](integrations/roadside/README.md) and [three skills](skills/README.md).
Use `--core-only` to omit the skills. Linux `unzip` preserves the executables
and the legacy queue symlink.

Keep project briefs, runtime credentials and service configuration outside the
archive. Configure `DF_GAME`, `DF_WT` and `DF_DOCS` before using project helpers.
The optional X11 walk needs local capture tools (`X11_APP_SCREENSHOT`).
API launches need an authorized wrapper (`DF_LAUNCH_CLAUDE_API`) and spending
approval. A protected Git merge also requires the operator’s installed guard.
The [architecture guide](arch-readme.md#what-ships-beside-the-package) explains
these boundaries.

## Project supervisor

From the checkout, start one process per project under the same user and
state home as the lane controllers. Use one listener per lane and bind the
designated coordinator to its authorized session. At startup, keep the current
lead, select the most capable available supervisor using the
[ranked roster](integrations/roadside/df-channel.md#designate-the-main-orchestrator-at-startup),
or ask the human for a dedicated session when the choice is unclear.
Blocking tooling requests reach both maintenance and DF-orc-1. Maintenance
updates marked `blocked` reach the requester and DF-orc-1.

```sh
integrations/roadside/df-channel --project "$project" --lane DF-orc-1 relay --codex-thread "$CODEX_THREAD_ID"
# In a separate service
python3 -B -m dark_factory.supervisor "$project" agent1 agent2 agent3 agent4
```

Use a [tracked scheduling clearance](integrations/roadside/df-channel.md#track-a-scheduling-clearance)
when a specific job gets a slot. Assignments shows whether the recipient
acknowledged it while the supervisor waits for a matching worker launch.
Exhausted jobs keep their history and show the next recovery step.

This service checks the PROJECT-LANE heartbeats every 30 seconds. A heartbeat
over 90 seconds old is stale. After ten minutes of a continuous incident it
contacts the lane once. After another ten minutes without progress, it asks
DF-orc-1 for help, falling back to a connected unaffected peer. Listener and
heartbeat failures go to DF maintenance. Credit waits use their own reset
and backup path. Ordinary running checks, healthy workers, drained manifests
and explicit manifest holds alone do not trigger recovery. Receipt of a
message does not prove progress. If a lane stays idle for ten minutes without
eligible assignments after refill delivery, the service sends an initial notice per
refill directly to DF-orc-1, including lanes with only held jobs.
The same refill or failed verification still idle ten minutes after
escalation gets one follow-up per ID without replaying the controller hook.
For a failed stage, a later direct coordinator message can start a new
ten-minute check. Include the full queue receipt or delivered escalation ID.
If the stage and its repair still show no progress, DF reports the latest
matching message once to DF-orc-1 with the stage owner and acknowledgement
status. The alert preserves the retry limit and never starts a worker.
When all unfinished jobs are on manifest hold and at least one is staged,
the lead receives one reminder after ten minutes to review the reservation.
A ready job held solely by an explicit manifest blocker gets a separate
review reminder to its lane after ten minutes, even during other work.
DF waits for all listed cross-lane verification pins to match. If the hold
persists ten minutes after the reminder, DF-orc-1 receives one escalation.
Acknowledgement does not clear a hold. The lane checks who set it and the
original release condition. A verified dispatch pin alone requires no merge.
When a path wait and the corresponding owner's staged wait both last ten
minutes, the owner gets one reminder grouping affected jobs for that stage.
Changing the notice wording or restarting the supervisor does not reopen
a delivered recovery window.
Registered supervisor credit waits pause these notices. A project lock and
durable incident keys under the DF state directory in `supervisors` bound
duplicate notices.
Use `--once` for one **live** cycle. No assignment, lease or approval changes
are inferred from elapsed time.

To arrange a one-shot handoff, the project lead can arm the running
supervisor with the full native `pwq verify` receipt ID, the source development
lane, the next owner's channel lane and an absolute expiry with a UTC offset.
Set `ROADSIDE_QUEUE_HOME` when the receipt belongs to a custom queue.

```sh
python3 -B -m dark_factory.supervisor "$project" --arm-handoff "$receipt" \
  --from-lane agent1 --next-owner agent2 --until "$expires"
python3 -B -m dark_factory.supervisor "$project" --handoff-status
```

The supervisor stores one pending handoff per project under
`supervisors/handoffs` in the DF state directory. An identical arm returns the
existing reservation. The CLI refuses a different reservation while one is
pending. The source receipt must carry the resource group `PROJECT-SOURCE`.
The supervisor pins its location, repository and revision and resumes
observing it after restart.

On success, the supervisor checks for queued or active verify and walk jobs
across the discovered pwq lanes, including other projects. Check, build,
test and gate jobs can run independently. The next owner gets one channel
notice when verification passes and the queue is quiet, the pinned receipt
records a failure or interruption, or the reservation expires. The owner
rechecks the queue before taking the next authorized step. Holds, approvals
and queue admission remain under their existing owners.

Clean sync stays with each lane controller. To additionally deliver a trusted
fixed Git plan, preview with `python3 -B -m dark_factory merge-queue "$plan"`
and start the project supervisor with `--apply-plan "$plan" --merge-owner DF-orc-1`
only under standing delivery authority. It uses the same destination lock,
approval events, receipt checks and FIFO order as the standalone queue.
A blocker notifies the designated merge owner and ends delivery for this
plan while lane supervision continues. A changed plan requires a fresh
preview and restart. Never auto-restart a delivery service on a mutable plan.
Conflicts require reviewed resolution. The controller never chooses a side.
