# Close and reconcile a Dark Factory Git task

```sh
df-close NAME --spec FILE --sha FULL_HEAD [--base FULL_BASE] [--dry-run]
df-close NAME --reconcile [--dry-run]
df-close NAME --verified-flow MANIFEST --approver NAME --authority TEXT [--dry-run]
```

Write any final `df-note` entries before closing. Use the full 40-hex
candidate commit and a JSON spec with the actual independent review,
approval authority and evidence for the candidate.

```json
{
  "reviewer": "Independent reviewer",
  "review_reference": "/absolute/review.md",
  "approver": "Authorized operator",
  "authority": "Operator's explicit approval for this candidate and destination",
  "source": "Recorded local verification",
  "evidence": {
    "check-id": {
      "method": "How the check was performed",
      "reference": "/absolute/check.log",
      "result": "pass"
    }
  }
}
```

Name exactly the manifest's check IDs. Each result defaults to `pass`,
so include only evidence you can substantiate. Optional keys include
`rebase_reason`, `review_verdict` (`accept` or `accept-with-nits`),
`review_blocking`, `review_runtime`, `review_model`,
`review_reasoning_effort`, and `review_launch_id`.

The close records a rebase if needed, followed by candidate, review and
approval. Before a merge, the base must be the current tip of the approved
target branch, and the candidate must contain it. After landing, the base
defaults to the pinned `expected_base`. It must be an ancestor of both
the candidate and the landing commit's first parent.

After approval, `df-close` reads the approved destination's local target
branch under `refs/heads/` and finds the first commit on its first-parent
history that brought in the candidate. A merge can qualify after later
commits or when it brought in an integration branch containing the
candidate. The helper passes the full merge SHA to
`deliver --integration-merge` and prints the verified receipt returned by
the factory. Git inspection is read-only.

If the approved candidate is still absent from the target branch, the task
stays accepted. Perform the authorized `--no-ff` merge into the branch
named in the output, then run `df-close NAME --reconcile`. If the candidate
arrived directly on the first-parent line, inspect that history before
reconciling. A fast-forward or a squash cannot supply an introducing
merge for the exact approved SHA.

`--reconcile` uses the journaled identity and destination for accepted or
delivery-blocked tasks, including interrupted deliveries. It takes only the
task name and optional `--dry-run`, and can also reverify an existing
receipt. A factory verification error is reported with the merge SHA and
target branch. Resolve the factory error before retrying. The close dry run
prints the proposed handoffs, and a reconciliation dry run previews the
verification command when a merge is available.

If a rolling source branch has advanced, reconciliation can still prove an
exact landing. The source must retain the candidate in its history and the
target's first-parent merge must have the approved base and candidate as its
two parents, with exactly the candidate tree. Pending promotions and batch
merges still require the original source tip.

`--verified-flow` recovers a stale `running` task journal only when the named
job has only the native review check, is terminal `verified` in the flow state and the original reviewer PASS,
candidate pin, candidate check receipt, all configured integration receipts,
and existing target-branch landing still agree. It verifies there is no lease,
stage, batch membership, or uncertain dispatch for that job. It never writes
flow state or changes leases. For a historical sync, DF checks the unique common base and previews any
required rebase event. Supply the
explicit named approver and standing delivery authority that covers this
destination. The flow manifest's `approved` admission flag is not delivery
approval. `--dry-run` performs the same evidence checks and previews the close
events. If a journal already has a matching approval, rerunning the command
reuses that approval and follows ordinary reconciliation behavior.
