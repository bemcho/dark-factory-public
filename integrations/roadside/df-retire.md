# Retire delivered task worktrees

Run `df-retire` from the Roadside integration kit. Supply the absolute,
canonical path to the root of one Git checkout. A primary checkout or a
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
commit match a delivered task in the local Factory run registry. The original
delivery receipt must still verify, and that commit must be an ancestor of
`refs/heads/main` in the same repository. A delivery to an integration branch
can qualify on a later invocation after an external merge into local main.
A remote-tracking ref or matching file contents cannot establish ancestry.
There is no minimum age once the evidence qualifies.

The sweep retains primary, named, locked, overlapping, dirty and reused
checkouts. Detached worktrees and branches outside `task/*` are outside the
candidate set. Tracked changes, untracked or ignored data, unexpected
filesystem entries, and index entries that hide changes all prevent removal.
Active or unresolved registered assignments, queue jobs, launches, QA claims,
and flow references also prevent removal. Missing or invalid evidence can
keep a worktree in place even after its commit reaches main.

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

## Reconcile verified flow jobs before retirement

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

Configure the named repository's existing timer through a drop-in for its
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
