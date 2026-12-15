# Shared resource reservations

`df-budget` lets supervisors reserve capacity before starting work in any
project on the same Linux host. All projects for a user share the ledger at
`$XDG_STATE_HOME/dark-factory/budgets/ledger.json`. The default state home is
`$HOME/.local/state`. Use the same state home on a local filesystem for every
project that coordinates capacity.

Run the executable from the project's working directory. `kit` is the
absolute path to `integrations/roadside` in a checkout or extracted ZIP.
The archive built with `tools/build-zip --core-only` includes the CLI and its
Python module.

```bash
"$kit/df-budget" reserve --group project-a --cpu 2 --ram-gb 4 --disk-gb 12 --ttl 900
"$kit/df-budget" list
printf '%s\n' "$token" | "$kit/df-budget" renew - --ttl 1200
printf '%s\n' "$token" | "$kit/df-budget" release -
```

Supply at least one positive amount to `reserve`. The available options are
`--cpu` in logical cores, `--ram-gb`, `--vram-gb`, and `--disk-gb` in GiB, and
`--gpu-percent` in percentage points. Fractional amounts are accepted. Disk
capacity and competing disk reservations are scoped to the current directory's
filesystem device. Pass a project-specific `--group` name so callers can
distinguish their own reservations from other projects' reservations.

Admission adds the request to active reservations from all groups and checks
only the requested resources. RAM uses Linux `MemAvailable` less 10% of total
RAM. VRAM uses free NVIDIA VRAM less 10% of total VRAM. GPU compute uses 90%
less current utilization. On a multi-GPU host, reservations are shared and the
lowest available capacity across reported GPUs applies to each GPU resource.
If `nvidia-smi` cannot supply a requested GPU resource, that request fails.
CPU-only requests need only a logical core count for capacity. Disk uses free
space available to the invoking user. These checks are admission estimates,
and the supervisor remains responsible for keeping work within its lease.

The default lease lasts 900 seconds. `reserve` and `renew` accept an integer
TTL from 1 to 86400 seconds. The clock advances during suspend, and a reboot
invalidates earlier leases. Renewing sets the lifetime from the time of
renewal and preserves capacity already granted. Release returns capacity
immediately. Expired tokens cannot be renewed or released.

Each successful command emits JSON on stdout. `reserve` returns `group`,
`resources`, `disk_device`, `remaining_seconds`, and a private `token`. Keep
the token from that response in the supervisor. `list` returns an array of
active reservations. `renew` and `release` return the affected reservation.
Only `reserve` prints a token. The other token-consuming commands accept a
positional token or `-` to read it from stdin. Prefer stdin to keep tokens out
of process arguments. Failures return exit code 2 and a JSON `error` on stderr.

The ledger stores token digests and uses a private directory and files. A
separate lock file coordinates access while JSON snapshots are replaced.
Malformed state causes an error and stays available for inspection.

## Python API

`dark_factory.budgets.foreign_reservations(group, cwd)` returns totals for
`cpu`, `ram_gb`, `vram_gb`, `disk_gb`, and `gpu_percent` across active leases
outside `group`. Pass `None` to include every group. Only the device backing
`cwd` contributes to `disk_gb`. The function returns `{}` when there are no
applicable leases and raises `BudgetError` if the ledger or required device
lookup is unavailable. It reads state without probing host capacity.
