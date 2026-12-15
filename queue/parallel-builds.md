# Automatic build lanes

The commands driver can use spare configured lanes for measured builds. Add
`"parallel_builds": true` to the project's root `pwq.json` and commit it.
Omitting the setting or setting it to `false` keeps the project's usual
lane selection.

```json
{
  "driver": "commands",
  "parallel_builds": true,
  "phases": {
    "check": {"run": ["cargo check --workspace"]},
    "package-dev": {"run": ["make package-dev"], "mem_gb": 2}
  }
}
```

`check`, `test`, `build`, and `gate` are eligible. With the opt-in, custom
non-interactive build phases such as `package-dev` use the same schema and
can be submitted as `pwq package-dev`. Use a lowercase letter followed by
lowercase letters, digits, hyphens, or underscores. Queue command names and
`walk` are reserved. Keep interactive or display-based verification in
`verify`. A `verify` job and any chain that includes `verify` keep their
usual lane selection. A chain runs in order in one locked snapshot and
retains evidence as usual.

## Lane selection

The home selected by `ROADSIDE_QUEUE_HOME` or the normal default remains
the preferred lane. When it is busy and the build qualifies, `pwq` can
send the submission to a free sibling discovered through the
[normal lane configuration](README.md#running-more-than-one-lane). It
doesn't create a spare lane. Queued work counts as busy. A worker that had
to wait can also use an eligible spare that becomes available after
submission. The original lane retains the receipt, unit, logs, and outputs.
The receipt's `execution_home` names the spare holding the snapshot and
cache, and live status shows the worker on that lane. An explicit
`--lane` pins the job to that lane. `--single REASON` also keeps the
job on its chosen lane and makes the opted-in build exclusive.

Automatic spillover onto a home with a regular `.pwq-checks-only` marker
requires a managed check with matching warm history. Use
[`df-prepare-lanes --checks-only`](../integrations/roadside/df-prepare-lanes.md)
to reserve private homes for checks.

Each lane keeps its own snapshot, cache directory and Cargo target. Keep
mutable output within the snapshot, `PWQ_OUT` or `PWQ_CACHE`. The usual
Cargo wrapper sets both Cargo build directories to the snapshot's
`target/`. An explicit `--target-dir` must resolve to that directory, and
Cargo configuration passed on the command line keeps both outputs there.
Commands that bypass the wrapper or write to external paths
must arrange their own isolation. Each spare lane needs disk space for
its own build outputs.

## Evidence and admission

Run a build in isolation on each lane you want to qualify. Admission uses
successful records from the last seven days on the destination lane for the
same Git repository, phase chain, commands, arguments, declared environment,
`PWQ_JOBS`, and cache generation. The first run on a lane and the first run
after `prune --drop-cache` need to run serially. Pin a job with `--lane`
to populate an empty spare. A second comparable run measures warm demand.

An automatic `build`, `test`, or `gate` can gather that warm measurement
with an ordinary request. The preferred lane must be idle and have measured
warm history for the same phase and job count. The spare must be idle and
have a populated Cargo target and a successful receipt for its current cache
generation. A previous phase can establish that the target is populated,
while the new receipt measures only its own phase. The request starts
serially with no active build reservations and records the generation in
`serial_measurement`. A failed or unmeasured attempt prevents repeat
sampling for that phase and configuration within the seven-day history
window. The queue creates no extra jobs. Explicit lane choices, single jobs,
checks and custom phases retain their routing.

For older receipts without a cold marker, a long run counts as bootstrap
only when the original log records a new detached checkout at the receipt
revision and the matching snapshot, target, private cache and generation
marker were all created within that run. Missing creation times or
inconsistent timing leave the long run in the estimate. Receipts stay intact.

The queue marks a job as `cold_cache` when neither its private cache nor
its target directory existed before preparation. These bootstrap jobs
are excluded from admission history. Joining an active job requires every
other recent comparable success to have a valid duration and a positive
`peak_bytes` measurement. If the longest sample took at least 120 seconds,
add 10% to the highest observed peak. Each job reserves the larger of
its adjusted peak and its chain's `mem_gb` floor. The transient systemd job records its cgroup v2
`memory.peak` in bytes before it exits. Old logs and direct invocations
outside the job's cgroup supply no measurement for admission.

At most two managed jobs run concurrently for the queue user on the
host. Explicitly pinned checks share those slots, including checks in
dedicated homes. A full host keeps automatic submissions on their
preferred lane. Workers check the slots again under lock before
starting. A detached playtest frees its build lane and reservation
while its walk continues.

When workloads would overlap, the new estimate plus all active
reservations must be strictly below Linux `MemAvailable` minus 10% of
`MemTotal` and minus other groups' explicit RAM holds. Active reservations
count in full even after the host has accounted for part of their memory
use. A shared lock serializes the lane
choice at submission and the admission decision at execution. If conditions
change, the worker releases decision and lane locks before retrying. Older
eligible requests can claim a shared slot ahead of recent requests once
they have waited 15 minutes. Unknown jobs and measurement runs stay exclusive.
Two measured jobs may overlap in either order, even when both normally
take several minutes. The running job accepts new overlap for the greater
of 120 seconds and its longest measured warm runtime, bounded by the job
timeout. After that window it must release its reservation first. A held lane lock without a reservation also prevents new
starts, including when a child survives its worker. Already admitted jobs
continue.

The spare-lane choice and worker admission both use the current
[resource reservations](README.md#resource-reservations). A CPU hold can
reduce `PWQ_JOBS`, which means history must match the reduced job count to
qualify for overlap.

Managed workers share reservations through the systemd user runtime at
`/run/user/<uid>/dark-factory-build-admission`, regardless of their queue
homes. Use the same updated `pwq` for all managed jobs. Existing manual
jobs keep their lane rules. On the same queue parent, they still wait
while an opted-in build holds admission. If the local reservation
directory is unavailable, workers run serially across the discovered
sibling lanes. Managed workers require access to the shared runtime
directory to start. Jobs without an estimate, including builds on hosts
without usable cgroup accounting, can still run serially with the
driver's existing memory and disk checks.
Measurements estimate demand, which can change with revisions and tools.
The budget uses host RAM and does not enforce a memory cap
or account for separate cgroup limits, other users or outside schedulers.

When an automatically routed job waits for its home slot, `pwq queue`
also reports why eligible idle lanes could not accept it. For example,
a lane without qualifying warm history must build serially first.
Invalid durations and missing memory peaks have separate explanations. These checks use the same history scan
as the admission decision.
The explanation clears on admission and does not change queue rank.
