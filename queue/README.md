# Priority work queue (pwq)

Each local lane runs committed Git revisions, most changes first, regardless
of the project's language or verification tools. Requires Linux, Git,
Python 3.11+ and a running systemd user manager. The project's own tools
must be installed separately; the queue installs nothing. Run only trusted
projects and drivers: commands execute with your Linux user's permissions.

```sh
pwq -C /path/to/clean/project check
pwq test -- -k login
pwq queue
pwq list --all --short
pwq wait JOB_ID
pwq watch JOB_ID OTHER_JOB_ID --timeout 600
PWQ_COMPLETION_HOOK=/absolute/path/to/handler pwq build
pwq status JOB_ID
pwq log JOB_ID
pwq cancel JOB_ID
pwq prune --days 7 --dry-run
pwq prune --artifacts-only --dry-run
pwq prune --keep-logs --days 1 --dry-run  # old jobs: keep only .log .jsonl .json .txt .csv, delete other files
```

Here `pwq` means this folder's executable, or its legacy entrypoint at
`integrations/roadside/pwq` (a relative symlink). Submit returns a JSON receipt,
not proof of success. `wait` returns nonzero for a failed or interrupted job
(and exit 2 for `--timeout S`); `status` returns the record without waiting.
`list` shows 20 recent jobs by default, `-n N` or `--all` changes the limit.
`log -n N` shows failure context or a tail. `cancel` stops a job's unit and
its processes; `prune` removes old terminal job directories, never snapshots, and
lists each project key with the size of what it grows: `cache` (`PWQ_CACHE`,
`<state>/cache/<key>`) and `snapshot target` (`<state>/snapshots/<key>/target`, where plain
`cargo` writes). Nothing there is deleted by default: `pwq prune --drop-cache KEY` removes both
of that key (never the snapshot worktree itself; `--dry-run` previews) and refuses while a job
holds the lane. Linked cache and snapshot paths are skipped. A snapshot target must be verifiably
free of files tracked by Git in HEAD or the index before either directory is removed. The listing walks every file, so `prune` takes a while on a cache of hundreds of GB.

The lane pins HEAD at submission, rejects dirty submitting checkouts,
and runs in one queue-owned detached worktree per repository. It reuses
that checkout across revisions, refusing dirty snapshots with their
changed/untracked paths rather than deleting edits. Commands must write
to `PWQ_OUT`, `PWQ_CACHE` or gitignored paths, not tracked or unignored
paths inside the snapshot. Ignored files can persist across revisions:
make a phase responsible for the freshness of its own artifacts.
The lane lock covers the entire job, including prerequisites, asset reads
during walks and cleanup. Snapshot readers in the bundled drivers inherit
the lock, so another job waits for them to exit even if their worker
has stopped. Snapshot directories and their parent must be
private to the lane. Symlinked snapshot paths are refused. Units wait
by change count (merged task branches plus one for direct commits) plus
one per elapsed aging interval. Earlier submissions win ties. After 15
minutes, an eligible request precedes newer work in its lane and when
competing for shared capacity with sibling lanes. On Linux, waiting workers
watch for a build reservation to close and retry admission immediately.
A three-second fallback covers unavailable watches, lost notifications and
other resource changes. The scheduler rechecks capacity and ownership on
every wake. It reuses terminal job history only within one locked decision.
`--changes N` overrides the count; `--single REASON` records why a non-check
job must run alone instead of consolidating small changes.

Automated callers can pass `--submission-key HEX` after the phase, using a
fresh 32-digit lowercase hexadecimal key for each new request. Persist the
key before invoking the queue. Repeating the same request against the same
queue root returns the original job receipt, including its current state.
The key is also the job ID. Use `pwq status ID` to confirm queue acceptance
and check the result. A reused key with changed inputs fails. The queue keeps
small key records after full job pruning so an old key cannot start work
again. If publication succeeded and the unit never started, status reports
an interruption.

Each `job.json` records the submitting `checkout` path and pinned `revision`.
When that checkout's HEAD is on a local branch at the pinned revision,
`checkout_branch` records its short name, such as `integration/agent1`.
Detached HEADs, mismatched revisions and older records can lack this field.
Use the recorded branch to distinguish builds from different integration
branches. A missing field means the submission branch is unknown.

## Completion without an agent monitor

For unattended work, set `PWQ_COMPLETION_HOOK` on submission to a trusted
absolute executable. The unit calls it once on exit after releasing the
build lane. This also covers cancellation and worker failure while systemd
is running. A linked job records its journal result first. The hook receives
a JSON line on stdin with `event` set to `pwq-completed`, `id`, `kind`,
`revision`, `state` and, when available, `exit_code`, `resource_group` and
`ended`. Use the job ID for deduplication. No shell is involved.

The job directory retains `completion.json` alongside `job.json`. Delivery
is marked `uncertain` before the call, then `delivered` or `failed` on exit.
A five-second timeout leaves the attempt uncertain. Legacy submissions keep
one attempt and hook failures leave the job result intact. Read `pwq status ID`
after a host outage or missing event.

Set `PWQ_COMPLETION_RETRY=1` at submission to opt into durable delivery.
The queue persists `completion-request.json` before it starts the unit.
The stop hook still makes the first attempt during normal operation.
Run `pwq recover-completion [ID ...]` with the same absolute
`PWQ_COMPLETION_HOOK` path to recover terminal results when the stop hook
never ran or delivery remains unconfirmed. Without IDs it checks all opted-in
jobs for that handler across the current queue and its sibling lanes.
Recovery waits for systemd to confirm the unit is gone before recording an
interruption or retrying. It skips active units and acknowledged deliveries.
Full job pruning keeps pending requests until acknowledged. Separate
executable cleanup follows the usual artifact retention rules.

Make the receiver idempotent by recording the job ID in the same transaction
as its effect and returning zero after commit, including for a duplicate ID.
A crash can occur after the receiver commits but before the queue saves its
acknowledgment. For automatic recovery create a user
`pwq-recover-completion.service` under `$HOME/.config/systemd/user` with
these settings. Replace the paths and set `ROADSIDE_QUEUE_HOME` if you
submitted to a custom queue.

```ini
[Service]
Type=oneshot
Environment=PWQ_COMPLETION_HOOK=/absolute/path/to/handler
ExecStart=/absolute/path/to/queue/pwq recover-completion
```

In the same directory create `pwq-recover-completion.timer`.

```ini
[Timer]
OnCalendar=minutely
Persistent=true

[Install]
WantedBy=timers.target
```

Run `systemctl --user daemon-reload` then
`systemctl --user enable --now pwq-recover-completion.timer` to retry while
the user manager is running and resume after it restarts. Stop or disable
this timer through the usual systemd user commands.

For interactive observation, `pwq watch ID...` prints the initial JSON record
and each observed change in state or wait reason for every job, even when an earlier job is
still queued. It also reports detached playtest transitions and the effective
walk limit. Both `watch` and `wait` subscribe to receipt changes before
reading state and re-arm after atomic replacement. A 15-second fallback
checks for vanished workers, or one second if inotify is unavailable.
Use the completion hook for unattended delivery. There is no default timeout. Both `watch` and `wait` exit 0 only
if every job passed, 1 on failure or interruption and 2 on `--timeout S`.
`wait` keeps its ordered final records. A failed stop request returns an error
without marking an active job interrupted.

## Running more than one lane

Each queue home has its own lock, snapshot and build output. Lane `a` uses
`~/.local/state/roadside-queue`. Start lane `b` by submitting a job from a clean checkout.

```sh
ROADSIDE_QUEUE_HOME=~/.local/state/roadside-queue-b pwq check
pwq list
pwq queue --lane b
pwq --lane b build
```

The queue discovers sibling directories named `roadside-queue-*` with a
`lane.lock` or `submit.lock`. The suffix names the lane. The current home
is always included. Submissions use `ROADSIDE_QUEUE_HOME` or the default
unless `--lane NAME` selects a discovered lane. Place it before the action
or before any positional driver arguments. `prune` stays in the current home
except when `--artifacts-only` sweeps sibling lanes.

Use [`df-prepare-lanes --checks-only`](../integrations/roadside/df-prepare-lanes.md)
to keep selected private homes out of automatic `parallel_builds` spillover
while retaining explicit lane selection and cross-lane job lookup.

With multiple lanes, `list` and `queue` show a LANE column, running jobs,
then waiting jobs in each lane's priority order. A starred state means systemd
could not verify the recorded state. The peak RAM line appears when the job
has logged it. `list` fills the remaining slots with recent history (20 jobs
per lane by default, always including active work). Use `--short` for abbreviated
IDs with `list`. Use `--lane NAME` to filter either view. With one lane, `list` still prints
JSON lines by default and `queue` shows only waiters. Use full job IDs with
`status`, `wait`, `watch`, `log` and `cancel` from any lane.

Workers record `admission_policy_version` before waiting for a slot. For active
jobs, `status` and `watch` also report `expected_admission_policy_version` from
the CLI and `admission_policy_status`. `current` means the versions match,
`stale` means they differ, and `unreported` covers both workers started before
version reporting and jobs whose worker has yet to publish its version. The
queue and short list views show that information alongside each active job.
The recorded worker version remains in its finished receipt. Increment
`POLICY_VERSION` in `build_admission.py` when changing admission behavior.

An installed update applies to new worker processes. During a rollout, use
`pwq watch JOB_ID OTHER_JOB_ID --timeout 600` to follow the affected workers by
their existing job IDs. It reports when each worker leaves the queue and when
it finishes, with a final exit status once all have drained or the timeout
expires. Keep the existing submissions and their approvals and leases.
For a running flow, use `df-flow MANIFEST --notify-drain DF-orc-1 --rollout ID
--queue-job FULL_ID` for one channel notification when the group drains,
fails or times out. Repeat `--queue-job` for each additional worker. Check
the [rollout instructions](../integrations/roadside/df-flow.md) before restarting.

Budget disk for another snapshot and another target directory, potentially
tens of GiB. Keep mutable Cargo output private to each lane, including any
target overrides. Cargo projects in both built-in drivers use the same
dependency cache across lanes.
Each build needs the free RAM specified by its `mem_gb`. The lanes check free
memory independently, so budget for both builds at once. Two walks can run
together when each uses its own virtual X display and the driver allows it.
The bundled Roadside walker also takes a shared GPU lock, so its walks still
serialize. A build in another lane can overlap a walk.

With `parallel_builds` enabled, two measured builds, tests, gates or checks
can overlap on separate private homes in either order. A warm runtime of
120 seconds or more adds a 10% margin to that job's highest measured peak.
The configured memory floor, host headroom and resource holds still apply.
Unknown, cold and `--single` jobs remain exclusive. A running job that
outlasts its admission window prevents new overlap until release.
Walk verification retains its own GPU admission rules.

## Lane settings

| Environment variable | Default / meaning |
|---|---|
| `ROADSIDE_QUEUE_HOME` | State root as above; job records, logs, snapshots, caches |
| `ROADSIDE_QUEUE_AGING_S` | 1800 seconds per added rank point |
| `ROADSIDE_QUEUE_CONSOLIDATE_BELOW` | 5 changes; smaller non-check jobs receive a consolidation note |
| `ROADSIDE_QUEUE_MIN_MEM_GB` | 8 GiB for Roadside; 0 disables the driver's memory floor for all drivers |
| `ROADSIDE_QUEUE_MEM_WAIT_S` | 2400 seconds to wait for the driver's memory floor |
| `ROADSIDE_QUEUE_MIN_DISK_GB` | 40 GiB free where the commands driver writes its cache (sized for Cargo); 0 disables the floor |
| `ROADSIDE_QUEUE_DISK_WAIT_S` | 2400 seconds to wait for the disk floor, then the job fails |
| `ROADSIDE_QUEUE_JOB_LIMIT_S` | 7200 seconds of running time, excluding queue wait |
| `ROADSIDE_QUEUE_JOBS` | 6 parallel build jobs (driver-dependent) |
| `PWQ_SCCACHE` | Set to `0` to skip automatic dependency caching for a job |

### Resource reservations

The queue reads active explicit reservations from the per-user Dark Factory
ledger. Flow submissions set `DF_RESOURCE_GROUP` from the manifest's
`group`. The queue records it as `resource_group` in the job receipt and
passes it to child commands and walks. The receipt controls the group
even when the project's `pwq.json` declares that environment variable.
Standalone submissions without a group and older receipts count every
group's reservations.
Submission records the effective `XDG_STATE_HOME` as `state_home` and passes
it to the worker and its children, including walks launched by `pwq.json`.

Before any start, including `--single`, the queue subtracts other groups'
RAM and disk holds from free capacity. The job still needs its usual
free-space floors, and a zero floor still leaves explicit holds in place.
Disk holds apply to the filesystems used for the lane's build outputs and
cache. CPU holds leave only whole cores available to new jobs. The built-in
drivers cap `PWQ_JOBS` and Cargo jobs at that headroom up to the configured
job count. The commands driver's Cargo wrapper also caps explicit
`-j` and `--jobs` options, including for `cargo package`.

The worker checks capacity again after preparing the snapshot. Jobs waiting
for resources appear as queued with a `wait_reason` in `pwq status` and a
reason in `pwq queue`. They release the lane before retrying so other
eligible jobs can start. RAM and disk floor waits use the
timeouts above, and a job with fewer than one CPU core of headroom retries
while queued. Running jobs keep their admitted settings. Ledger read
errors are surfaced as failures. The walker handles GPU and VRAM admission.

## Roadside walk resolution

`pwq walk --screen 1920x1080` sizes the private X display only. For a
1920×1080 game window, also supply `-- --settings PATH` with
`display.size = 1920x1080` in the game's settings. Without that setting
the game can still render at 1280×720 inside the larger display.

## Choose a driver

Before the action, pass `--driver NAME_OR_PATH`; otherwise use `PWQ_DRIVER`,
then the **committed** regular file `pwq.json` at the submitted revision (not a
symlink or directory). A file with
`{"driver": "roadside"}` selects the Roadside driver, and a file with a
`phases` table selects the declarative `commands` driver unless overridden.
The file can select only built-in drivers; only `--driver` or `PWQ_DRIVER`
may load a custom Python module. The chosen driver validates the file even
when overridden; Roadside accepts only the optional `driver` key.
Without configuration, the Roadside driver is the historical default, so
old revisions still work. The selected name or absolute module path is
recorded as `driver` in `job.json`; earlier records without it are Roadside.
The selected driver determines the submit actions and options in `--help`.
Status, wait and other lane commands do not depend on the current project's
configuration.

### Python module interface

Built-ins reside in `drivers/`. An explicit path to a trusted Python module
is resolved relative to the invocation directory and stored as an absolute
path. Keep that module available and unchanged until the job finishes and
for as long as its records need short descriptions;
only the project revision, not the external driver source, is pinned.
A module supplies:

- `actions(config)`: mapping from action names to short help lines;
  `config` is the committed JSON object (or an empty dict); refuse unsupported
  configuration before accepting submission.
- `add_options(parser, action)`: augment the action's argparse parser.
  The lane supplies `--changes` and (except for check) `--single`.
- `validate(args, config, root)`: validate submission, raising ValueError
  for invalid options/config; return driver-owned JSON fields to store in
  the job record. `root` is the queue state Path.
- `ENV_NAMES`: iterable of additional environment variable names to inherit
  into the transient systemd unit; the lane propagates PATH and its own
  timing/memory controls.
- `describe(data)`: one-line job description for `list --short` and `queue`.
- `prepare(data, tree, job)`: set up the driver environment and return it.
  Called after acquiring the lane and switching the snapshot (Roadside initializes
  its Cargo environment and sccache here).
- `memory(data)`: minimum free GiB (0 means no wait). The lane checks this
  floor before preparation and again before execution.
- The optional `admission_memory(data)` sets the memory floor when other
  groups hold RAM. It defaults to `memory(data)`.
- `perform(data, tree, job, record, env)`: execute with the prepared environment
  in the pinned tree, with
  Path objects for the checkout, job directory and job.json. Mutate
  `data` with evidence fields, raise on failure. The lane records the final
  state and exit code; use `lane_support.save(record, data)` to publish
  intermediate progress atomically if needed.

Drivers must join processes that use the snapshot. Give those subprocesses
`pass_fds=lane_support.lane_fds()` so they hold the lane if the worker exits
before them. Forward those descriptors through launch wrappers that close
inherited descriptors.

The lane owns common record fields (ID, state, revision, paths, driver,
kind, timing, priority, exit code and error); drivers should not overwrite
them except for intentional intermediate progress. Roadside's driver
retains its own build/test/walk options and fields; see
[Roadside recipes](../integrations/roadside/README.md).

## Declarative projects

In your project's root, commit `pwq.json` with only the desired phases:
`check` (fast static proof), `test` (selected tests), `gate` (everything a
merge needs), `build` (runnable artifact), `verify` (user-visible outcome
with evidence). Roadside calls its verification action `walk` instead.

Each phase requires a nonempty `run` list of command lines. Each line
runs separately as `/bin/sh -c CMD pwq ARGS...` in the pinned tree. The
first failure stops a serial phase and fails the job. Pass arguments after
`--` and use `"$@"` to preserve their boundaries in each command (including
prerequisite commands).
Shell state does not persist between lines; use one line for commands
that need a common shell. Optional `needs` names one declared prerequisite
phase; chains run first in order in the same job (cycles are refused).
Optional `mem_gb` is a nonnegative number, default 0; the maximum floor
of the requested dependency chain applies. Optional `keep` is a list
of relative glob patterns (use `dir/**` to retain files recursively).
Regular matching files are copied preserving their paths into the job's
output folder even when a command fails. Symlink files and paths resolving
outside the tree are not copied. Keep patterns cannot be absolute or
contain `..`. Unknown keys, phases, invalid types and missing dependencies
are refused before launch.

The optional top-level `queue_only_cargo` setting must be a JSON boolean.
DF shell-capable launches in Rust or pwq projects guard Cargo compilation by default.
Set it to false to opt out. The queue removes the guard from its own PATH.
The guard covers normal PATH-based commands and leaves formatting available.

The optional top-level `env` object maps environment names to string
values. These may override inherited values such as `PATH`, `HOME` and
`ROADSIDE_QUEUE_*` in child commands. Queue-provided variables take precedence
over inherited values and `env` assignments.
Commands additionally receive:
`PWQ_TREE` (pinned checkout), `PWQ_OUT` (existing per-job output folder),
`PWQ_CACHE` (existing persistent cache per repository), `PWQ_JOBS` (parallel
job count). They do not require any Python driver code in the project.
After execution starts, `status` shows the absolute `out` folder in the
record. The commands driver uses exit codes, not test-count parsing.

### Retained executable copies

After a build, verification or walk finishes, and when jobs first wait for
disk space, PWQ sweeps all sibling queues. For each project and executable
name it keeps the newest verified copy per development lane
(`integration-agent1`, `integration-agent2`, etc.) and one for shared work.
Physical build queues and linked run IDs do not create extra copies.
If no verified executable exists it keeps the most recent successful one.
A successful verify or walk qualifies directly. A build also qualifies
when a later verification passes for its revision, lane and resource group.
Failed and interrupted copies never displace a success. Active revisions
and leased binaries are protected until a subsequent sweep.

The sweep covers literal executable paths copied from `phases.build.keep`
and the built-in Roadside driver's retained executable. It preserves receipt
folders, logs, verification evidence, glob-only outputs, snapshots, Cargo
build directories, and persistent caches. Running legacy ELF executables are
recognized through `/proc`. Dashboard launch commands hold a shared `flock`
lease for the lifetime of the executable, including during launch.
New commands-driver build receipts record SHA-256 digests of retained
executables in `executable_sha256`. Dashboard launch commands check the
leased file and execute it through the same file descriptor. Older receipts
are labeled as lacking a digest and remain launchable. A digest mismatch
blocks launch and prevents that copy from displacing an older one during
cleanup.

`pwq prune --artifacts-only --dry-run` previews the eligible copies and their
allocated disk space. Omit `--dry-run` to reclaim them, or set `--days` to
add a grace period for that sweep (default zero). Whole-job `prune` and
`prune --keep-logs` default to seven days. Even when given a shorter age,
they preserve the latest verified executable per development lane until
24 hours after verification, including after merge. If no verified copy
is available, the latest successful build gets 24 hours from completion.
Whole-job pruning also preserves the corresponding receipts during that
period. `--keep-logs` can still remove other files from those receipts'
job directories. Both modes respect launch leases and active job revisions.

All prune previews report the job ID, revision and reason for each outstanding
pin on stderr. A missing systemd unit releases only the revision pin of an
unchanged, unlinked receipt after submission and execution lease checks.
The interrupted job's own directory stays intact. A busy lane, uncertain
unit state, active playtest, scratch directory or linked receipt keeps the
revision protected. Automatic sweeps apply the same checks silently.

### GPU verification groups

Opt in by setting both `gpu_target` and `walk_groups` in `phases.verify`.
Keep the existing `run` command strings in order. Each group is a
zero-based inclusive `[first, last]` range. The ranges must partition the
entire list in order, with no gaps, overlaps, or empty ranges. For example,
these options divide a four-command verification into two groups.

```json
"gpu_target": 90,
"walk_groups": [[0, 1], [2, 3]]
```

`gpu_target` must be the JSON integer `90`, which enables the walker's
GPU admission logic. Grouped commands receive it as `PWQ_GPU_TARGET`.

The queue runs prerequisites serially and waits for them to finish.
Put build commands in a prerequisite phase and have grouped commands
use the prebuilt artifact. Config validation rejects `cargo` tokens in
grouped `run` strings, including executable paths and `rustup run stable cargo`.
The grouped phase's shim also catches indirect calls that resolve `cargo`
through PATH, regardless of `queue_only_cargo`. These checks guard against
ordinary mistakes.
Committed shell is trusted and runs without a sandbox. Grouped scripts must
never compile or bypass the shim.

Optional `phases.verify.walk_slots` sets the group limit in the pinned snapshot
and the command driver's walk admission limit. It must be a JSON integer
from 1 through 8 and defaults to 3. Set `"walk_slots": 8` to allow up to eight
independent walks when GPU and host admission allow it. To cap grouped
walks across projects sharing a DF state home, put a single integer from
1 through 8 in `$XDG_STATE_HOME/dark-factory/walk-slots` (default state
home `$HOME/.local/state`). A missing file leaves project limits unchanged.
Invalid settings stop grouped verification. At group launch the smaller
limit sets both the worker pool size and `PWQ_WALK_SLOTS`. Inspect
`effective_walk_slots` in the receipt. Running groups retain their limit.
Walkers sharing a user runtime directory share a FIFO and eight GPU slots
across lanes. Each walk waits until the total active count is below its job's
configured limit, including walks admitted by jobs with higher limits.
The walker reports available and required host RAM when memory is low.
It keeps its FIFO position, releases the GPU lock between checks and retries
until the original `-T` admission deadline. Check the group log before
resubmitting a wait. Process detection failures and invalid RAM readings
stop the walk.
Commands run in order within each group.
Group commands inherit the lane lock and receive its descriptor number
in `PWQ_LANE_FD` for wrappers that pass the lock to snapshot readers.
Use separate output paths for groups that write evidence concurrently.
The job keeps one receipt and a combined `run.log` with each group's
start, commands, and result. For live stdout and stderr from a group, open
the corresponding `verify-group-N.log` beside `run.log`. The combined log
names each group's file when the group starts and includes its captured output
when it finishes.

A failed command stops its group. The queue waits for all other groups
to finish, collects the phase's `keep` files, and fails the job. In
`pwq status JOB`, `verify_failures` lists each failed group in configuration
order with its command range, a short error, and the `log` path for that
group when available. Its `diagnostic` records the failing command's zero-based
index, exit code, and up to six short lines from the end of that command's output.
A failed queued walk can also record the launch session leader PID, helper
Python version, path to the last completed capture, game log path, and game
exit code if observed before cleanup. Evidence paths are relative to the
checkout and are available after cleanup if the phase retains them with `keep`.
The receipt records observations. Use the full log for crash investigation.
Jobs run with older drivers may only have the combined `log` path. `pwq prune --keep-logs` preserves both kinds of log.
Omit both settings to run all verification commands serially.

### Cargo phases

The commands driver wraps `cargo` on the phase's `PATH` and supplies
`--locked` to dependency-resolving commands such as `check`, `build`, `test`,
`run`, `clippy` and `metadata`. If Cargo reports a stale or missing lockfile,
generate it in the submitting checkout and commit it before resubmitting.
The failed job leaves the snapshot's lockfile in place. Cargo invocations
through absolute paths or custom subcommands need their own lock enforcement.

Compiler commands such as `build`, `check`, `test`, `run` and `clippy`,
including built-in aliases, default to `--quiet --message-format=short`.
Use `-v` or `-vv` for progress and `--message-format=human` for full
diagnostics. Explicit Cargo verbosity and formats such as JSON take
precedence over their respective defaults. Arguments after `--` pass through
to the program, compiler or test harness. Test summaries, failure details
and compiler warnings remain in the job log. Cargo's quiet mode suppresses
warnings emitted by build scripts.

The wrapper sets `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR` to the
snapshot's `target/` for warm reuse across revisions. Ignore that folder
in Git. Keep any explicit command-line overrides private to the snapshot
and lane. Cargo's registry and Git download caches can be shared.

### Shared Rust dependency cache

The `commands` and `roadside` drivers enable sccache when the pinned snapshot
has a root `Cargo.toml`. They reuse a compatible local server on port 4226
or start the persistent `roadside-sccache` systemd user unit. A new queue
server defaults to 30 GB and uses `ROADSIDE_QUEUE_SCCACHE_SIZE` from the worker
environment if set. Existing servers keep their settings and counters.

The wrapper sends registry and Git dependencies from Cargo's download cache
through sccache. Workspace and other path crates use rustc directly, with
Cargo's incremental settings and the lane's own build directories. Compatible
dependency compiles can hit across lanes. Compiler, profile, flags and
dependency inputs can affect cache reuse.
The wrapper leaves Cargo's output arguments intact and removes queue-specific
Cargo directory and job settings from cached compiler invocations so older
sccache versions can share keys across lanes.

Set `PWQ_SCCACHE=0` when submitting to disable the queue's automatic wrapper.
The `commands` driver also accepts it in its existing `env` configuration.
Explicit Cargo wrappers, including empty environment assignments, take
precedence. If the cache components or server are unavailable, Cargo compiles
locally. Job logs show changes in requests, hits and misses during the job
and cumulative totals. Both include concurrent clients of the same server.
A warm Cargo target may need no compiler requests. A decrease in any counter
indicates a reset, so the log omits that interval's counts.

### npm + Playwright (not run here)

For an npm project with lint, test and build scripts, Playwright tests
configured to start its own web server and produce the usual report folders,
and ignored `node_modules/`, `dist/`, `playwright-report/` and `test-results/`:

```json
{
  "env": {"CI": "1"},
  "phases": {
    "check": {"run": ["npm ci --cache \"$PWQ_CACHE/npm\"", "npm run lint"]},
    "test": {"run": ["npm ci --cache \"$PWQ_CACHE/npm\"", "npm test -- \"$@\""]},
    "gate": {"run": ["npm ci --cache \"$PWQ_CACHE/npm\"", "npm run lint", "npm test"]},
    "build": {"run": ["npm ci --cache \"$PWQ_CACHE/npm\"", "npm run build", "cp -R dist \"$PWQ_OUT/\""]},
    "verify": {
      "needs": "build",
      "mem_gb": 4,
      "run": ["npx playwright test \"$@\""],
      "keep": ["playwright-report/**", "test-results/**"]
    }
  }
}
```

With the project's npm dependencies and Playwright browsers available,
`pwq verify -- --grep login` builds then runs the selected browser tests.

### Python + REST check (not run here)

For a Python package with ruff, pytest and build installed, and a trusted
local app exposing `/health` on port 8767 when launched as `python -m myapp`:

```json
{
  "phases": {
    "check": {"run": ["ruff check ."]},
    "test": {"run": ["pytest -q \"$@\""]},
    "gate": {"run": ["ruff check .", "pytest -q"]},
    "build": {"run": ["python -m build --outdir \"$PWQ_OUT\""]},
    "verify": {
      "needs": "build",
      "run": ["python -m myapp > \"$PWQ_OUT/server.log\" 2>&1 & pid=$!; trap 'kill \"$pid\" 2>/dev/null || true' EXIT; curl --fail --retry 10 --retry-connrefused --retry-delay 1 --output \"$PWQ_OUT/health.json\" http://127.0.0.1:8767/health"]
    }
  }
}
```

`pwq test -- -k login` selects tests; `pwq verify` builds the package,
starts the local server, saves the health response and cleans up the server.
The example assumes the source package is importable in the project tree
and the port is free; curl checks HTTP success, not the response schema.
Ignore any generated Python build metadata and cache directories in Git.
