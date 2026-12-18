# Retire merged task worktrees

Run `df-retire` from the Roadside integration kit. Use `./df-retire --all`
to preview all registered Git projects. Add `--apply` to reconcile proven
assignments and remove eligible worktrees. The [global timer](README.md#automatic-worktree-cleanup)
runs the same command. Each invocation discovers destinations from readable
journals and groups checkouts by Git common directory. A failure in one
repository is reported while independent repositories continue.

For a single repository, supply the absolute, canonical path to the root of
one Git checkout. A primary checkout or a
linked checkout can identify the repository. The named checkout is retained.

```sh
./df-retire --repo "$repo"
./df-retire --repo "$repo" --verbose
./df-retire --repo "$repo" --apply
```

The default is a dry run. The summary counts the repository's `task/*`
worktrees, including retained candidates. Each eligible or removed worktree
is listed. Use `--verbose` for the individual paths and reasons behind the
skip counts. Exit status 0 covers an empty sweep and ordinary skips. Exit
status 2 reports invalid inputs, a busy sweep or shared state lock, or an evidence
or Git error. In apply mode, other independently verified worktrees may
already have been removed if one candidate reports an error.

A worktree qualifies when its canonical path, branch and exact current
commit match one delivered task or reconciled assignment in the local
Factory registry. The delivery receipt or verified integration history
must still verify, and that commit must be an ancestor of
`refs/heads/main` in the same repository. A delivery to an integration branch
can qualify on a later invocation after an external merge into local main.
A remote-tracking ref or matching file contents cannot establish ancestry.
There is no minimum age once the evidence qualifies.

The sweep retains primary, named, locked, overlapping, dirty and reused
checkouts. Detached worktrees and branches outside `task/*` are outside the
candidate set. Tracked changes, untracked or unknown ignored data, unexpected
filesystem entries, and index entries that hide changes all prevent removal.
Active or unresolved registered assignments, queue jobs, launches, QA claims,
and flow references also prevent removal. Missing or invalid evidence can
keep a worktree in place even after its commit reaches main.

DF checks all local queue lanes and observable processes of the current
Linux user, including open files and working directories. It recognizes
ignored Python bytecode inside `__pycache__` only with the current cache
tag, a matching header and tracked source. It saves ignored
`.codex/config.toml` and `.claude/settings.local.json` privately before
removal. All other ignored data, including build output, blocks cleanup.
DF refuses symlinks, hard links and changed files in the ignored set.

The state root defaults to `$HOME/.local/state/dark-factory` or uses
`$XDG_STATE_HOME/dark-factory`. Check the printed recovery path under
`retired-worktrees/task-*/retirement.json`. A prepared record is written
before removal and marked `removed` afterward. To recover a checkout,
recreate the worktree on its retained branch, verify the recorded tip and
restore only its saved files from the sibling `settings/` directory.
These private backups can contain credentials. Keep them out of source control.

A periodic user timer can run the apply command with the same
`XDG_STATE_HOME` and user account as Dark Factory. Retirement uses the
registered journals and persisted flow state. Register runs before relying
on their assignments to protect a checkout. Apply serializes retirement
calls for the repository, rechecks evidence, and calls Git's non-forced
worktree removal. Arbitrary concurrent Git commands and filesystem edits
do not share the retirement lock. Branch refs, run and flow records, and
logs and artifacts outside the removed checkout are preserved.

The preview reads a single catalog snapshot. Before each removal DF refreshes
the catalog under the registry lock and rechecks the worktree and assignments.
An empty directory left by a catalog lock or a duplicate parent of a registered
run produces a warning and cannot supply delivery evidence. Other missing or
corrupt journals stop retirement for affected candidates.

Registration records canonical task paths and Git common directories.
Global apply upgrades older entries from readable journals in one batch.
A missing or corrupt run can be isolated only if its recorded scope proves
it belongs elsewhere. A matching name alone cannot establish ownership.
Readable runs still protect cross-project workspaces and logs. A missing
journal of unknown scope blocks removal and produces one catalog error per
repository. Investigate the original registration before removing it.

## Automatic assignment reconciliation

A flow can finish verification while its worker journal still says running.
An ordinary sweep checks up to four matching assignments per repository,
rotating past incomplete evidence via `df-assignment-reconciliation.json`
in the common Git directory. Preview leaves the journal and cursor intact.
DF checks the original attempt, independent review, candidate check, phase
receipts and exact integration merge. The verified revision must be reachable
from both the integration target and local main. Leases, active launches,
holds, conflicting registrations or changed checkout identity prevent closure.

Apply records a `reconcile_assignment` event and moves the task to
`completed` in History. It can then retire the worktree in the same sweep
if all removal checks pass. Completion grants no delivery approval and
leaves delivery dependencies locked. Never relabel old receipts to match
rewritten history.

## Daily findings

The [daily service](README.md#automatic-worktree-cleanup) runs
`df-retire --all --apply --daily-report`. It discovers projects each time,
serializes with the frequent service through the user runtime lock and
atomically publishes `retirement-daily.json` in the state root with mode
0600. It reports the latest sweep, including UTC start and end times,
exit code, action totals, discovery warnings, errors and each checkout's
decision. Check the user journal for prior runs. A preview with
`df-retire --all --daily-report` writes `retirement-preview.json` separately.

Use `--compare-unmerged --verbose` for the same read-only comparison on
demand. It compares exact trees or paths changed since a unique merge
base, including file modes and deletions. Missing or multiple bases
leave the comparison unresolved. An unmerged tip always stays in place.

## One-time historical checkout cleanup

After migrating an existing project, review the inventory independently.
A historical sweep can remove a merged checkout without recording a
delivery, changing an assignment or deleting a branch. It never uses an
old clone or translates a receipt. Use only a newly audited private file
(mode 0600) with canonical absolute paths and exact local Git IDs.

```json
[
  {
    "repo": "/absolute/project/main",
    "path": "/absolute/project/worktrees/example",
    "ref": "refs/heads/task/example",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "empty_dirs": ["assets/obsolete"]
  }
]
```

Omit `empty_dirs` unless those specific relative directories have been
checked and are empty. The inventory modification time bounds the Git
identity, journal and worker checks. A moved pin, an incompatible owner,
a live assignment or an unresolved flow keeps the worktree. Every running
retry needs a successful closed worker, a reported heartbeat and a verified
flow matching the task, path and reviewed tip. Protected work remains in
place even if its Git content is already on main.

```sh
./df-retire --repo "$repo" --archive-inventory "$pins" --verbose
# After reviewing the preview and confirming cleanup authority
./df-retire --repo "$repo" --archive-inventory "$pins" --verbose --apply
```

This option is exclusive to a single repository and cannot be combined
with standing delivery reconciliation. Neither timer uses it.

## Optional delivery with standing authority

A verified flow job can retain a running journal after its integration merge
has reached main. A retirement instance can reconcile these jobs before
checking removal when the named approver grants standing authority for each
configured group and integration branch. Use an absolute, canonical JSON
configuration owned by the service account and writable only by its owner.
Use `chmod 600 "$config"` to set its permissions.

```json
{
  "repo": "/absolute/project/main",
  "docs": "/absolute/project/reviews",
  "worktrees": "/absolute/project/worktrees",
  "approver": "Name of the approving supervisor",
  "authority": "Reference to the standing grant for the named groups and branches",
  "flows": [
    {
      "manifest": "/absolute/project/flow-agent1.json",
      "group": "project-agent1",
      "target": "integration-agent1"
    }
  ]
}
```

The manifest and run directories must be the same ones the flow uses. Preview
with `df-retire --repo "$repo" --reconcile-config "$config" --verbose`. This
lists the next candidates that pass the basic checks. The apply pass also
checks the original independent reviewer evidence, candidate and integration
receipts, persisted assignment, exact landed revision and delivery approval.
It records the recovery as a normal verified historical delivery. Existing
matching approvals are reused. The pass retains jobs with active or
uncertain assignments and reports missing or conflicting evidence for
supervisor follow-up.

For `--all`, place this optional configuration at `df-retirement.json` in
that repository's Git common directory. The configured pass runs before
ordinary assignment reconciliation. Keep each grant limited to the approved
repository, groups and branches. A malformed grant stops that repository.

For a single repository, configure its existing timer through a drop-in for its
service instance. The timer will use the configured command on its next
trigger.

```ini
[Service]
ExecStart=
ExecStart=/usr/bin/env "%Y/df-retire" --repo "%f" --reconcile-config "/absolute/project/retirement.json" --apply
```

The pass tries at most four jobs per sweep, allows up to 20 seconds for each
verified close, and saves its position in `df-retirement-handoff.json` in the
shared Git directory. Later sweeps rotate past jobs with incomplete evidence.
A new close records its review and approval together before verifying delivery,
so an interruption can leave an approved delivery for the next sweep to
verify. Existing manual close commands remain available for supervisor
follow-up. Removing the option returns the service to its standard
retirement sweep.
