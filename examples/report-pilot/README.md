# Non-Git report pilot

From the repository root:

```sh
python3 examples/report-pilot/run.py "$(mktemp -d)/report-pilot"
python3 -m unittest tests.test_report_pilot -v
```

Use a fresh directory outside Git checkouts. The runner copies the immutable
fictional CSV and materializes absolute paths in the brief. It clears PATH
for the entire run; every fault subprocess checks that Git cannot resolve and
that no ancestor is a Git checkout.

The fixture worker groups quantities and deliberately subtracts one from the
first total (9). Independent recomputation (a different grouping algorithm)
rejects both the totals and the brief. The corrected version passes all three
checks. Worker and reviewer roles are separately labeled in handoffs; they
are simulated functions, not two independent people or launched agents.

The first process exits with code 71 after recording accepted status and
before delivery; the next verifies acceptance persisted and terminates with
code 72 after actual file publication but before appending the receipt. The
operator records the uncertain delivery as blocked. A fresh CLI delivery
invocation inspects the existing publication and records its successful
receipt; repeating delivery checks it again without a second publication.
The destination inode and identity are compared before and after both retries.

Files retained under the supplied run directory:

- `input.csv`, `project.json` — original bytes and materialized brief
- `packet-*.json`, `handoffs/` — task packets and versioned attempt handoffs
- `rejected/`, `accepted/`, `candidate/` — exact retained candidate trees
- `evidence/` — observed worker values and independent reviewer findings,
  including absolute candidate paths and their hashes
- `run/events.json`, `*-status.json` — complete journal and snapshots of
  rejected, accepted, interrupted, blocked and delivered status
- `published/v2/` — one verified publication; both delivery invocations'
  returned receipts are retained alongside it as `delivery.json` and
  `repeat-delivery.json`
- `metrics.json` — elapsed wall clock, attempts, reviews, simulated approvals,
  restarts and a direct scripted baseline; no paid calls or actual model usage

Expected output is JSON totals books=7, tools=3, total=10 and a one-page
Markdown brief with the CSV SHA-256. The original input is rechecked after
delivery. The direct baseline deliberately performs the same bad attempt,
review, correction and publication without journal or restart handling; its
timing is not a measured human workflow. Operator actions in the runner
are simulations with zero actual human interventions.

## Observed run

A retained development run (temporary; reproduce if the system clears it)
is at `/tmp/dark-factory-report-evidence-mZvS3l/report`. It measured
1.243 s for the factory (including all CLI processes and two interruptions),
0.001 s for the direct script, two fixture reviews, one simulated approval,
two simulated restarts and zero human interventions. The direct script
does not include handoffs, durable journaling or recovery. These tiny
timings are not representative of real research or document production.

The receipt's accepted and promoted directory identities both equal
`92faa023eca653fe9147221f2a84fcf0238af2f2be68daf831deeb21424394b6`.
The first review independently found expected total 10, observed total 9;
the rejected output's identity was
`e37edb1a5ad86533d61dc0b216042b52d0c12e41e137ad2b00f8e441609b3dd6`.
The unchanged input's SHA-256 was
`f67c96506a73fadbb22e7a91b43ad8989162f03d06dce02b9b90d517c3964ffe`.
The fixture observed one publication and an unchanged directory inode after
both receipt reconciliation and a repeated delivery command.
