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
