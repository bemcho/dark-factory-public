# Start a Git task with `df-task`

Use an existing, dedicated linked worktree on the task branch and a worker brief
that describes the scope and evidence to collect. Select the local branch that
will receive the work. Pass either the checkout that holds that branch or the
repository's primary checkout. Given the primary checkout, `df-task` finds the
worktree that holds the target branch. Both checkouts must share a Git repository.

```sh
export DF_DOCS=/absolute/project/reviews
export DF_WT=/absolute/project-worktrees
/absolute/dark-factory/integrations/roadside/df-task terrain-fix \
  --brief "$DF_WT/briefs/terrain-fix.md" \
  --cwd "$DF_WT/terrain-fix" \
  --destination /absolute/project \
  --target integration \
  --group project-name \
  --outcome "Fix the terrain seam and retain the verification results." \
  --check test --check review
```

`DF_DOCS` holds the run folders. `DF_WT/reports` holds launcher logs and
worker output. Set both for the project and keep those outputs outside the
project checkouts. The run is stored in `DF_DOCS/<date>-<NAME>-factory`.
Temporary runs are skipped by the catalog. For a fixture that needs catalog
coverage, set an isolated `XDG_STATE_HOME` and pass `--allow-temp`.
Use a unique name within `DF_DOCS`. Names that collide with the launcher's
suffix lookup are refused. `NAME` is the task ID and can differ from the
checked-out Git branch. `--group` supplies both the catalog group ID and
its display name.

The command records the full merge base of the task and target as the starting
delivery base. Repeat `--check` to name the required acceptance evidence.
Without that flag the single check is `review`. Queue submission and delivery
remain separate operations. Delivery requires explicit approval.

Repeat `--write-scope PATH` to declare the repository-relative files or directories
the run writes. Flow jobs on other files can then start beside it. The start is
refused, also under `--dry-run`, if it conflicts with an active flow lease or another
declared run. Without the option it is refused while either one has a declared scope in
the same repository. If a competing start wins between the first check and the claim,
the unclaimed run folder stays, so use a new name. See
[standalone write scopes](df-flow-admission.md#standalone-write-scopes).

The default worker is Codex with `gpt-6.2-sol` at `high` effort. You can
override `--model` or `--effort`, or select a launcher worker explicitly
with `--runtime claude` (Sonnet at high) or `--runtime pi` (DeepSeek Flash
at max). The command records the requested worker settings in attempt
`<NAME>-attempt-1` before handing off to `df-launch`.

For an explicitly authorized API worker, use `--runtime claude-api`; this fixes
the model to Sonnet 5.5 at xhigh and the cap to $5. Its tools are limited to
Read, Write, Edit, Grep and Glob, so it cannot run shell commands or commit.
The supervisor owns any Git commit. Add `--openai-capacity-fallback` to a
Codex task to allow one such API attempt only after an explicit capacity or
overload error from Codex. The fallback is separately recorded in the launch
journal. Automatic API reviews use read-only xhigh with a $5 cap. Manual reviews retain their
existing per-review `--cap` setting.

The launcher uses a managed systemd user service by default. Pass
`--foreground` to supervise directly when a user manager is unavailable,
including offline tests. Repeat `--add-dir DIR` to pass additional
directories to the launcher. Their use depends on the worker runtime.

Use `--dry-run` to validate inputs and print the project JSON without
creating a run. With `--detach`, the command returns once it has recorded
the claim and handed off to the managed launcher. Inspect `launch.log` in
the run folder for the launcher output. [`df-pool`](df-pool.md) uses these
options to replenish a bounded group of pre-approved independent jobs.

By default the command prints the absolute run directory after the claim and
returns the launcher's exit status. An execution error or an unsuccessful
wait before worker startup is recorded as an interruption when the journal
and heartbeat permit it. An exit after a worker starts is retained for supervisor
reconciliation. Check the launcher output, result files, and journal for the
actual outcome. Inspect the retained run with
`python3 -m dark_factory --run-dir /absolute/path/to/run status` from the
Dark Factory checkout. The command refuses to overwrite an existing run.

To exercise the command locally with temporary Git repositories and a stub
worker, run `/usr/bin/python3 -B integrations/roadside/test_df_task.py` from a
Dark Factory checkout with the managed launcher and its support module. The
worker fixtures run in the foreground and write local reports.
