# Prepare agent integration branches with `df-lanes`

Use an existing project `df-flow` manifest to prepare one linked integration
checkout and one controller manifest per agent. Each lane stages and verifies
its own work. Keep the original manifest for draining existing jobs and for
shared delivery. Let it drain before starting the new controllers if they
will use the same project budget.

Pass the full, verified commit SHA from the project repository and the
parent directory for the new worktrees. `--count` must be a positive integer
within the project cap. The default invocation previews paths and budgets.

```sh
kit=/absolute/dark-factory/integrations/roadside
manifest=/absolute/project/reviews/project-flow.json
worktrees=/absolute/project/worktrees

"$kit/df-lanes" "$manifest" --count 3 --base "$verified_sha" --worktree-root "$worktrees"
"$kit/df-lanes" "$manifest" --count 3 --base "$verified_sha" --worktree-root "$worktrees" --apply
```

For group `example`, the first lane uses the branch and checkout name
`integration-agent1`, group `example-agent1` and sibling manifest
`example-agent1-flow.json`. The CLI preflights every requested lane before
creating anything. It reuses matching manifests as written, including
approved jobs and integration branches that have advanced. A branch without
a manifest can be picked up after an interrupted apply if its registered
worktree matches the expected path and repository and its tip equals the
supplied base. An occupied path, conflicting branch, mismatched manifest or
sibling lane beyond the requested count stops the command. If creation stops
partway through, rerun with the same arguments after resolving the error.

Each new manifest gets an integer share of the remaining cap. Earlier new
lanes receive the extra slots when it divides unevenly. An explicit project
`line_limits.agentN` can reduce that lane's line limit. Each supplied numeric
resource ceiling is divided equally after subtracting the allocations of
reused lanes. Undeclared ceilings stay unset. If existing lanes consume the
available slots or exceed a ceiling, the command refuses the requested split.
It copies the integration phases, batch size and retry limit into empty new
manifests. Jobs, attempts, approvals and backlog synchronization stay with
their existing flow. New lanes start with refill disabled.

## Operate a lane

Add new jobs with `line: "agent1"`, `target: "integration-agent1"`, the lane's
integration checkout as `destination`, and a separate linked worktree for
each job's `cwd`. Use the usual [flow job fields and approval process](df-flow.md#prepare-the-manifest).
Review dependencies and write scopes across lanes before approving work.

`df-lanes` prints the preview and watch commands for every lane. Run them
explicitly once each lane is ready. `DF_DOCS`, `DF_WT` and the Dark Factory
state root should be shared by the controllers for the project.

```sh
export DF_DOCS=/absolute/project/reviews
export DF_WT=/absolute/project/worktrees
"$kit/df-flow" "$DF_DOCS/example-agent1-flow.json" --dry-run
"$kit/df-flow" "$DF_DOCS/example-agent1-flow.json" --watch
```
