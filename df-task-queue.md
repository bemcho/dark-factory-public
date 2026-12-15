# Link a PWQ job to a Dark Factory task

From the task's clean, committed, claimed Git worktree, use the Roadside kit's
`pwq` entry point. Set `DF_DOCS` to the directory containing the run folders.

```sh
export DF_DOCS=/path/to/project/reviews
pwq --task map-notes-keys check
pwq --task map-notes-keys --attempt 2 test map_notes
```

`DF_TASK` and `DF_ATTEMPT` provide the same options through the environment.
Explicit flags take precedence over their corresponding variables. The default
attempt number is `1`. Set these variables per command to link individual jobs.

```sh
DF_TASK=map-notes-keys DF_ATTEMPT=2 pwq check
```

PWQ uses the newest `*-NAME-factory` folder under `DF_DOCS` and the attempt ID
`NAME-attempt-N`. The attempt must be current and running, and the submitting
checkout must be its claimed linked worktree on the task branch. Use `-C` to
submit from that checkout by path. PWQ rejects invalid links before starting a
queue unit. Linked submissions use a built-in queue driver and require a
systemd user manager with systemd 254 or later.

The submission returns the full job ID and pinned Git revision. Dark Factory's
activity journal records the job ID, phase, revision and log path when PWQ
submits it. The detached queue unit records `passed`, `failed` or `interrupted`
against the original attempt, even if a new attempt starts before it finishes.
Launch failures are also recorded. The result includes an exit code or error
when available. You can close the submitting terminal after submission and
inspect a job later using `pwq status JOB_ID` or `pwq log JOB_ID`.

The catalog and task details show queued and running linked jobs while their
systemd units are live. Worker health still comes from the attempt's worker
heartbeat and journal activity. The queue result is a job observation.
Independent review and explicit approval are still required.

Keep the Factory checkout that supplied `pwq` and the run journal available
until the job finishes. A host shutdown that prevents systemd's completion hook
from running can leave only the submission in the journal. A stale queue record
without a live unit is hidden from the live display.
