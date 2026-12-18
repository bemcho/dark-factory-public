# Recover an unstarted worker handoff

## Attempt zero after Git synchronization

Use this procedure only when DF rejected the original assignment for
multiple merge bases before starting `df-task`. First verify that the
original approval covers the current brief, model, effort and scope.
Keep the saved job, receipt and checkout. Run this preview under the
controller's original `DF_WT`, `DF_DOCS` and state home.

```sh
integrations/roadside/df-recover-handoff /absolute/flow.json --job JOB \
  --project PROJECT --readmit-approval FULL_ID
```

The blocked record must have zero attempts, an empty revision and no
lease, stage membership or launch evidence. The latest owner decision
for this job and lane must be an approval from before the block. The saved
outcome must cite `DF approval ID` with an unambiguous prefix of at least
eight lowercase hexadecimal digits. Both path lists must match the receipt.
The original branch must be clean at the approved SHA, now the sole
merge base with the clean integration target. The helper also checks the
saved roots against a registered sibling journal and worker log. A job
without this evidence needs separate investigation.

A preview can run alongside other work. Coordinate a full drain and stop
only this controller before applying. Verify there are no outstanding
launchers, reviewers, queue jobs or uncertain operations. Keep the service
settings for restart. Rerun the same command with the following options.

```sh
--apply --confirm-no-launcher --reason "Integration now contains the approved task tip"
```

The offline command locks the controller, checkouts, run directory,
registry and flow state. It records `admission_recovery` and returns the
job to `ready` at attempt zero. Restart with the updated kit and verify
the next transition. The controller checks the receipt, brief digest and
branch again and passes the exact pin to `df-task`. Normal holds, admission,
checks and independent review remain in force. A second application fails.
Never use this path for a previous or uncertain launch.

## Attempt one with an uncertain handoff

Use `df-recover-handoff` for a flow job blocked on attempt 1 with
`uncertain_dispatch: true` and the saved reason
`worker handoff timed out before journal start`. This procedure applies
when the task and integration branches have multiple Git merge bases and
`df-task` aborts before reserving a run folder.

1. As the supervisor, use the original controller's `XDG_STATE_HOME`,
   `DF_DOCS`, `DF_WT`, and user journal. Capture proof while the original
   controller is still running. Save the JSON in a supervisor-owned file
   outside factory state.

   ```sh
   integrations/roadside/df-recover-handoff /absolute/flow.json \
     --job JOB --capture-controller-pid PID > /absolute/job-controller-proof.json
   ```

   Capture reads the running controller's environment and command line,
   the saved job record, and the user journal. The original controller's
   `DF_DOCS` and `DF_WT` must be absolute paths because the worker launcher
   can run from a different directory. Capture requires the exact manifest
   and evidence roots and one ordered working-to-timeout transition from the
   controller's PID, boot, and systemd invocation. For new handoffs the
   controller saves `handoff_transition_id` with the timeout and prints the
   same ID on the timeout line. The ID binds the line even when the tick
   prints in a later second.

   Legacy records without an ID still accept an unambiguous timeout printed
   in the saved handoff's second. For a delayed legacy timeout, capture
   requires the selected job to be the sole current blocker and the saved
   escalation coverage to contain its exact fingerprint. The saved
   one-blocker request must be delivered, have a unique ID, and have been
   created in a second after the saved timeout and no later than the journal
   tick. The invocation's retained journal must show consecutive lines for
   the flow summary, the timeout, any dependency waits, and the delivery of
   that exact request. Missing, replayed, or ambiguous evidence blocks capture.

   A supervised controller may appear as `df-flow MANIFEST --watch` after
   the `df-supervise` exec. Capture leaves flow state untouched.

2. Stop the controller and prevent it from restarting during recovery.
   Confirm that all its workers, reviewers, and detached launchers have
   exited, including any launcher that timed out. Keep the captured
   manifest, original evidence roots and state directory, and original
   `DF_PYTHON`.

3. With the original approved job and checkouts in place, run the offline recovery.

   ```sh
   integrations/roadside/df-recover-handoff /absolute/flow.json \
     --job JOB --controller-proof /absolute/job-controller-proof.json \
     --confirm-no-launcher \
     --reason "Confirmed the detached handoff exited before reserving a run"
   ```

The command takes the controller and flow-state locks and checks the
approved job against its saved execution spec, first-attempt record, and
lease. It requires proof with `binding.version` set to `1`, the capture
format that requires absolute controller evidence roots. Older unversioned
proofs are refused. The proof must match the job, attempt, evidence roots,
manifest, and saved job record. The command rereads the user journal and
verifies the captured entries. Delayed legacy proof also retains the tick
entries and the request ID, creation time, and exact blocker fingerprint.
Offline recovery rechecks that evidence against the saved escalation and
refuses missing or conflicting proof.
The flow must be quiet, with a clean task checkout at the saved HEAD and a
clean integration checkout on the saved target branch. A failed integration
stage owned by another job can stay pinned during recovery.

The evidence directories must exist. `DF_WT` must resolve to the parent
of the saved task checkout. The run registry must contain a sibling run
linked to a saved assignment in the same flow. Its journal must match that
assignment's workspace, outcome, and integration target. The run path
recorded in the registry must be under `DF_DOCS`, and the journal must name
an existing worker log under `DF_WT/reports`. Keep the original registry,
journals, and launch logs available.

Any matching run folder, registry entry, journal, or launch report blocks
recovery. Another blocked first-attempt handoff timeout can be recovered
in a separate invocation.

The command reconstructs the first worker's `df-task` arguments and runs
them with `--dry-run`. It requires the exact ambiguous merge base error
and rechecks the Git pins, evidence roots, and absence of run evidence
before saving `handoff_recovery` on the job. The record includes the
controller proof, the operator attestation and reason, the original
timeout, the task and integration revisions, the merge bases, the registry
and sibling journal and log paths, the dry-run command and result, and the
released lease.
A single atomic state update clears the selected job's uncertainty and
resource reservation. The job stays `blocked` at attempt 1.

Coordinate main sync and any later rearm with the supervisor. The recovered
job requires a separate rearm decision after the branch relationship is
resolved. A repeat invocation refuses an already recovered job.

For new worker dispatches, the controller checks for multiple merge bases
before starting `df-task`. Existing run journals can still be adopted.
