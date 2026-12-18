# Cross-project worker admission

Flows that share the same user's Dark Factory state directory coordinate
worker starts and repairs. Set the same `XDG_STATE_HOME` for those
controllers. The default is `~/.local/state`. Each flow keeps its own
`cap` and `line_limits`.

Use the job's `resources` object to request capacity. Use the same keys in
the manifest's top-level `resources` object to set ceilings. Requests and
ceilings accept finite nonnegative numbers. A missing or zero request skips
that resource's admission check.

| Key | Unit and host measurement |
| --- | --- |
| `cpu` | Logical CPUs |
| `ram_gb` | Available RAM in GiB |
| `disk_gb` | Free GiB on the job checkout's filesystem |
| `vram_gb` | Free GiB on NVIDIA GPU 0 |
| `gpu_percent` | Percentage points of headroom on NVIDIA GPU 0, computed as 100 minus the reported utilization |

For example, set the top-level `"resources": {"cpu": 12, "vram_gb": 6}`
and give a worker `"resources": {"cpu": 2, "vram_gb": 1.5}`. Only positive
numeric GPU requests query `nvidia-smi`. A job waits when the requested GPU
metric is unavailable, including when a ceiling is set. The existing
`gpu` key still requests exclusivity. An exclusive GPU lease also
conflicts with a numeric GPU claim. Declared paths, resource keys, and lane
keys continue to exclude conflicting jobs.

For each requested resource, DF counts active worker claims and deducts the
uncovered portion of other projects' explicit reservations. A peer holding
4 CPUs with 3 CPUs leased counts as 4 CPUs. A peer holding 4 with 6 leased
counts as 6. Your project's explicit hold is excluded from that calculation
and your other workers' leases still count. Disk leases on known different
filesystems are excluded. Peer reservations and leases consume host headroom. Only local
claims consume the project ceiling. Transient ledger read errors wait for a new poll.

DF publishes the claim and launch intent together under the shared flow
state lock, releasing the lock before starting the worker. Numeric claims
apply during the handoff and worker execution. Confirmed worker exit releases
numeric capacity before checks, reviews, staging, or a queued repair. If a
handoff was interrupted or its outcome is uncertain, reconcile the launch
evidence before clearing the claim. Confirmed startup failures release the
claim immediately.

`--dry-run` previews current admission without claiming a lease or writing
flow state. The `Wait JOB (...)` line gives the primary reason. Additional
`Lease conflict for JOB (...)` lines identify incompatible path reservations
and Git write scopes, including active journal writers whose scope cannot be
established. Lease conflicts can appear alongside capacity waits.

Use the owners listed in the preview to agree which jobs can write each file.
Record precise repository-relative `write_scope` entries when approving future
jobs. Let active owners finish or reconcile their work through the normal
supervised flow before retrying dispatch. Numeric admission requires the
`dark_factory.budgets` module from the same Dark Factory installation.

## Standalone write scopes

A flow job with a `write_scope` waits for every open standalone writer of its
repository. Declare the files of such a run so that jobs on other files can start:

```sh
df-task NAME ... --write-scope src/render --write-scope Cargo.toml   # at the start
df-note NAME "why" --write-scope src/render                          # later: preview
df-note NAME "why" --write-scope src/render --apply                  # later: record
```

Paths follow the rules of `write_scope`. `df-note` needs `--attempt N` when the
open attempt is not the first. The newest declaration of the open attempt replaces
earlier ones, so repeat every path to widen a scope. A new attempt starts undeclared.

**At every admission check** DF proves the declaration again. The checkout must be
the claimed one, on its claimed branch, readable, in this repository and without an
unfinished Git operation. There must be one merge base with the claimed target
branch, and every file that differs from it must lie inside the declared paths:
committed, staged, unstaged, or untracked and not ignored. Otherwise the run counts
as undeclared, and the wait ends with `(declaration not proven: REASON)`, which
names the first file outside. An overlap names the file and the run.

**Declaring is checked first.** `df-task` and `df-note --apply` hold the catalog and
flow state locks from the check until the record. They refuse and name the owner if:

- the scope overlaps an active flow lease or another run's declared scope
- an active flow lease in the repository has no scope
- the run already changed a file outside the scope.

Each refusal names the run or job and what helps. If only an unscoped flow lease is in
the way, a `df-task` start without `--write-scope` still works. A refused `df-note`
leaves the run as it was. Other runs without a declaration do not
prevent a declaration. They still hold back flow jobs.

A `df-task` start **without** `--write-scope` is refused while a flow lease or another
run in the same repository has a declared scope, because it could write those files.
In the same way, a flow job without a `write_scope` waits for a proven declared run, as
it does for a scoped lease.

**A flow's own worker launch is covered by its lease**, so the journals of runs in other
checkouts do not matter to it. The lease covers one worker: the launch is refused while
a run registered for the same checkout still has an open writer there, or has a damaged
journal.

**A declaration needs the run catalog**, because other starts look for it there. A run
outside the catalog cannot declare, and the refusal prints the `register` command.

**Damaged journals.** Starts, declarations and flow jobs without a `write_scope` skip
every run that the catalog registered for another repository. They stop at the damaged
journal of a run registered for this repository, or registered without its repository or
with one that has moved. A flow job **with** a `write_scope` waits for a damaged journal
in any repository, because an undeclared worker can write in any checkout.

**Removed checkouts.** While a run whose checkout was removed still has an open writer:

- A start or declaration is still compared with the files that run declared. If its
  registration does not tell its repository, every start and declaration is refused.
  A run that declared nothing stops neither.
- A flow job with a `write_scope` waits for the run, declared or not, in any repository.
- A flow job without a `write_scope` does not wait for it.

A start or declaration refused for a damaged journal or an unknown repository prints the
`python3 -m dark_factory unregister` command for that run. Use it only if the run has
ended. `unregister` takes the folder that holds the run's `events.json`. A flow job's wait
names that folder for a damaged journal, and the task and checkout for a removed checkout.

**Time under the locks.** A start or declaration proves its own files before it takes
the locks. Flow admission proves each declared run of the repository while it holds both
locks, which takes about 25 ms per run (0.5 s for 20 declared runs on 2026-12-17).

Not checked: claims recorded with `df-stream` or `dark_factory record`, and a `rebase`
that reopens the writer of a submitted candidate. Coordinate those by hand.

## Reviewed backlog

When a blocked integration owner holds the checkout, a full line can
otherwise leave workers idle while reviewed candidates wait to stage. Set
`"reviewed_backlog_limits": {"agent1": 1}` in that lane's flow manifest
to allow one extra in-progress assignment while the line has at least one
eligible waiting candidate. The allowance is capped by the number of
approved, pinned PASS candidates on that line without work in flight.
It applies while the integration owner is blocked and quiescent, or when
there is no owner and Git confirms a local main conflict at two pinned
revisions. Ordinary synchronization waits do not qualify.

The allowance affects the line count alone. Existing candidates keep their
leases, and their paths, Git scopes and resource keys still block overlapping
work. The flow cap, host capacity, approval and dependency gates still apply.
The controller gives an eligible scoped repair a chance to start ahead of a
first-time ordinary worker on a line with an allowance. Once integration
resumes, the regular line limit blocks further admissions until enough jobs
complete. Existing assignments can finish. Remove the setting or set it to
zero to return to regular admission on reload. Use the heartbeat wait
timestamps and blocked integration status to decide where the allowance helps.
