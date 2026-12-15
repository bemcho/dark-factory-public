# Keep a ready pool with `df-pool`

Use the project’s existing `DF_DOCS` and `DF_WT`. Create a JSON manifest
in backlog order with one job per dedicated linked worktree and brief.
Use the exact Dark Factory project group ID that existing runs use.

```json
{
  "group": "example-project",
  "cap": 12,
  "jobs": [
    {
      "name": "terrain-seam",
      "cwd": "/absolute/worktrees/terrain-seam",
      "brief": "/absolute/worktrees/briefs/terrain-seam.md",
      "destination": "/absolute/project",
      "target": "integration",
      "outcome": "Fix the terrain seam and retain verification evidence.",
      "approved": true,
      "independent": true,
      "checks": ["test", "review"]
    }
  ]
}
```

The orchestrator sets `cap` to a positive integer (default 12). Set `approved` and `independent` only
after an operator approves dispatch and confirms the job can run alongside
the other work. Entries with either flag false, `"blocked": true`, or any
entries in `depends_on` are skipped. The operator decides when a dependency
has been resolved and the worktree and brief are ready. `checks` defaults to
`["review"]`. The brief is passed to the Codex worker as supplied.

```sh
export DF_DOCS=/absolute/project/reviews
export DF_WT=/absolute/worktrees
/absolute/dark-factory/integrations/roadside/df-pool /absolute/ready.json --dry-run
/absolute/dark-factory/integrations/roadside/df-pool /absolute/ready.json --once
/absolute/dark-factory/integrations/roadside/df-pool /absolute/ready.json
```

Use `--dry-run` for a read-only preview and `--once` for one fill pass.
The foreground controller checks again every five seconds while eligible
jobs remain. Stop it with Ctrl-C or SIGTERM. A handoff already in progress
can finish. Existing launches stay under `df-launch` supervision. Inspect
the run folder’s `launch.log` for its unit and use
`systemctl --user stop UNIT` to stop that specific runtime if needed. Stop
and restart the controller to load manifest changes.

Capacity comes from journals in `DF_DOCS` and other same-group runs in the
local catalog. Worker and reviewer starts each take a slot until a matching
launch end or verified delivery of the same attempt with a released launcher
lock. Missing, unreadable or busy locks keep unmatched starts counted. An explicit writer stop
confirmation also releases earlier worker starts for that attempt. These
rules leave the journal intact. Ambiguous launch sequences stop dispatch.
A running claim without launch evidence retains a slot until its status is
established. If a rebase reopens a reviewed attempt after its worker launch
ended, that writer retains a slot until a new
worker launch starts. Finished launches without such a reopening rebase do not
remain pending. Review uncertain claims with `status`, `watch`, and the retained
launcher logs. The pool leaves recovery to the operator.

Keep the same `DF_DOCS` and `XDG_STATE_HOME` across invocations and retain
the run records. One controller per group can hold the lock in that state
home. A task name or worktree already recorded for the group is skipped
regardless of its outcome. Both controllers allow up to two seconds for a
new local run folder to publish its journal before registration. An unreadable
run in the scan stops dispatch.
Manual launches run outside pool admission, so pause the pool before
starting them when the cap must hold across both entry points. Register
same-group runs stored outside `DF_DOCS` so they count on the next pass.

The pool uses [`df-task`](df-task.md) and its existing managed launcher.
Review dispatch, candidate approval, and Git delivery remain operator
steps. The pool checks worktree identity and relies on the operator to
confirm task scopes and shared resource needs.
