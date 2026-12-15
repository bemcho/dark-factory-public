# Git pilot: plural formatting

From the Dark Factory repository root, select a new path under a scratch directory:

```sh
scratch=$(mktemp -d)
python3 examples/git-pilot/run.py "$scratch/git-pilot"
python3 -m dark_factory --run-dir "$scratch/git-pilot/factory/run" status
python3 -m dark_factory --run-dir "$scratch/git-pilot/factory/run" packet format-count
```

The script creates a fresh local Git repository, an integration branch named
`pilot-integration`, and a linked worktree named `pilot-worker`. There are no
remotes. It fills in the three placeholders in `brief.json` with the base
commit and exact checkout locations. It uses only fixed commands for this toy
fixture; the supervisor never executes commands obtained from a handoff.

The pilot exercises two simulated role handoffs (not authenticated people or
independent agents). The worker first records the new singular test failing on the baseline.
The first candidate adds singular formatting but removes
the zero-case regression. Its own narrow tests pass. Independent black-box
checks run in a separate working directory on files read from that exact
commit, reject the zero result, and preserve the review log. The second
candidate restores zero, after recording the missing zero test failing against
the rejected commit. It passes all three
checks, is reviewed, and gets a separate operator approval record.

The supervisor exits after approval. A fresh CLI invocation inspects the
durable accepted status, with the integration checkout still at the original
base, then promotes the reviewed commit. A further verification command tests
the actual merged checkout and matches its tree and parents to the accepted
commit and original base. Repeating delivery returns the existing receipt and
does not merge again. An attempted delivery before approval is refused. Both
commits, candidate evidence, acceptance records, and review snapshots remain
inspectable.

## Observations and comparison

A retained development run is at
`/tmp/dark-factory-git-pilot.F2nzaN/evidence` (temporary; regenerate as above
if the system clears temporary files). It measured:

| Measure | Factory | Manual control |
| --- | ---: | ---: |
| Wall time (setup, two attempts, checks, local delivery) | 1.496 s | 0.436 s |
| Independent fixture reviews | 2 | 2 |
| Human interventions | 0 | 0 |
| Simulated approvals | 1 | 1 |
| CLI invocations | 17 | 0 |

The manual control uses the same fixture, edits, independent review checks,
and integrated tests, but does not maintain the supervisor journal or restart
its delivery workflow. The small workload accentuates orchestration cost.
This is one scripted comparison, not an estimate of human productivity or
agent token use; those measurements are unavailable.

The accepted commit was `d9284d105e6df5a79436def9403b736da2520fd2` and the
merged commit was `0a167967e99776cd6aeca502a822a6913becf1be`. The merged
checkout passed all three tests. Inspect the run's `factory/final.json`,
`factory/evidence/review-1.txt`, `factory/evidence/review-2.txt`, `factory/evidence/worker-1-red.txt`,
`factory/evidence/worker-2-red.txt`,
`factory/evidence/merged-tests.txt`, and `metrics.json` for specifics.

## Authority and recovery

The factory's approval record is not a replacement for the repository's
write guard. The adapter asks the installed guard about the exact local
merge invocation. If the guard needs human confirmation, denies the write,
or is unavailable for a protected target, delivery remains blocked. The
authorized operator must handle that decision separately and, if authorized,
apply the exact approved non-fast-forward merge themselves. Running
`deliver` again reconciles the receipt only if the destination's merge
parents and tree match the approved identities. It does not retry a blocked
side effect just because the original base is still present. A base change
or new candidate needs reviewed scope, not a blind merge. No remote
publication takes place.

After the successful receipt is recorded, repeat delivery verifies the
receipt's exact merge, parents and tree in the approved target branch's
history. The old candidate worktree can be retired, and the integration
branch can legitimately advance. If the approved merge disappears from
that history, repeat delivery refuses verification without performing a write.
