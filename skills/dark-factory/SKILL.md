---
name: dark-factory
description: Use when the user explicitly asks to start, operate, inspect, resume, or deliver a project through Dark Factory, including software, data, document, and other project types.
---

# Dark Factory

When you operate Dark Factory, act as the supervisor/orchestrator: own dispatch,
monitoring, review, recovery, approval and delivery. Workers implement only the
assigned task; an independent reviewer reviews the exact candidate.

Dark Factory v0 is a local project journal, task dependency graph, and verified
delivery CLI. Its supervisor hands tasks to workers and independent reviewers
using the available agent or human tools. The factory records their results.

## Designate DF-orc-1 at project startup

Before starting shared DF work, run `df-channel --project PROJECT --lane LANE
df-agent --json`. Keep the connected project lead. Restore an offline
designation with its authorized session. Never replace a live lead, including
during a temporary credit wait. Respect a human choice of dedicated lead.

If the project has no lead, bind the supervisors' ordinary lane listeners
and designate the strongest available authorized orchestrator. Compare
reasoning capability, project context and capacity to supervise recovery.
Use one agreed ranking from trusted session information. Never guess from
lane numbers, worker models or channel messages. Pass all candidates as
repeated `--candidate LANE=RANK` arguments to `df-agent`. Higher positive
ranks win. DF excludes disconnected and credit-waiting supervisors.

- For `lead.action=bind`, the winning supervisor runs a second
  `df-channel --project PROJECT --lane WINNER relay` with the same candidate
  arguments and its own authorized `--codex-thread` or `--hook`. Keep the
  original lane listener. Verify `df-agent --json` reports `connected: true`.
- For missing or tied rankings, no eligible session, or a lead that cannot
  reconnect, have one startup coordinator ask the human once, “Which
  dedicated session should serve as DF-orc-1?” Bind that session with
  `--lane DF-orc-1 relay` and its authorized hook or thread. Use that ordinary
  binding for subsequent restarts. Continue independent approved work.
- The designated lead loads [df-orc](../df-orc/SKILL.md) for project coordination
  and the standing audit and improvement checklist.
- DF-orc-1 coordinates shared blockers, sync, conflicts and merge decisions.
  Blocking tooling requests and blocked maintenance updates reach the lead
  directly. Check current evidence, preserve approvals and leases, and
  acknowledge the lead’s own notice. Maintenance owns the tooling repair.

## Feature index for every project

Start at the root containing `dark_factory/` and `queue/`. The checkout and full
ZIP include this skill under `skills/dark-factory/`. Use Linux `unzip` to preserve
executables and symlinks. Set `DF_FACTORY` to the root, `DF_GAME` to the project,
`DF_WT` to the worktree parent, `DF_DOCS` to the reviews folder and `DF_PYTHON`
to Python 3.11 or newer. Confirm project scope and spending permissions locally.
Run `python3 -m dark_factory --help` from the root, and use each command's
`--help`. The table lists entry points relative to that root.

| Operator goal | Entry points and reference |
| --- | --- |
| Prepare independent integration branches | `df-lanes` previews and provisions one linked integration checkout and flow per lead. See integrations/roadside/df-lanes.md. |
| Start a controller with notifications | `df-supervise` binds a supervisor to a lane and starts its watcher. See integrations/roadside/df-supervise.md. |
| Communicate between orchestrators | `df-channel` sends project messages, waits for unread inbox messages, wakes bound supervisors and acknowledges receipts. Use `send --once KEY` for rollout notices and `request` for tooling help. See [Communication procedure](../../integrations/roadside/df-channel.md). |
| Start, catalog or remove a run from the catalog | `init`, `register`, `unregister` in the core CLI. See README.md and examples/git-pilot or examples/report-pilot. |
| Inspect or resume, hand off and deliver | `status`, `packet`, `record`, `deliver`. Check dependency gates, independent review, approval, exact revisions, report or Git promotion and recovery. |
| Advance approved Git deliveries | Use `merge-queue` with a trusted local plan. Preview first. Use `--apply --watch` for approval-driven delivery and `--notify PROJECT LANE` for blockers. See [ordered delivery](../../README.md#ordered-git-delivery). |
| Recover opted-in queue notifications | Run `pwq` with `recover-completion` and the original hook. See queue/README.md. |
| Observe progress and QA | `watch`, `heartbeat`, `monitor`, `open-qa`. Dashboard covers active vs stalled launches, progress, queue evidence, captures, merge history, flow throughput, refill requests and local DD/MM/YYYY dates. |
| Compare workers and reviewers | `performance`, `recommend` and the performance ledger below. |
| Start and manage workers | integrations/roadside/README.md covers `df-task`, `df-launch`, `df-stream` (prepare only), `df-note` and `df-close`. Includes foreground or managed supervision, runtime receipts, review sandbox and optional capped API fallback. |
| `df-retire` | Preview with `integrations/roadside/df-retire --repo ABSOLUTE_PRIMARY_CHECKOUT`. Add `--apply` to remove eligible clean, delivered DF task worktrees whose exact tip is in local `main`. Branches and run evidence are retained. Never sweep active, dirty or integration-only worktrees. A per-repo user timer checks every five minutes and catches merges made outside DF. [CLI reference](../../integrations/roadside/df-retire.md) · [Automatic cleanup](../../integrations/roadside/README.md#automatic-worktree-cleanup) |
| Release or withdraw a held reviewed job | `df-release-included` ends one held, reviewed job whose exact commit was verified and delivered inside another; `df-withdraw-reviewed` withdraws a held, reviewed, unstaged candidate after its owner cancels it. |
| Archive inactive or merged-only records | `df-archive-jobs` archives inactive records omitted from an offline flow's manifest; `df-retire-stage` archives a blocked single-job stage already merged into local main. |
| Schedule parallel work | `df-pool` for a finite independent batch. `df-flow` for persistent dependency scheduling, resource leases, worker checks, reviews, bounded repairs, integration staging, grouped verification, backlog sync and restart recovery. Read integrations/roadside/df-flow.md. |
| Prepare build and check queues | With `df-prepare-lanes`, use `a` as the primary build lane and `df-prepare-lanes f` for a spare. `df-prepare-lanes --checks-only b c d e` reserves lanes for checks, including eligible short managed checks. Set manifest `check_lane` per flow, including the first. See integrations/roadside/df-prepare-lanes.md and [Check queues](../../integrations/roadside/df-prepare-lanes.md). |
| Reserve shared host capacity | Use `df-budget` to reserve, list, renew and release per-group capacity across projects. |
| Plan playtests and collect evidence | See queue/parallel-builds.md and integrations/roadside/walk/README.md. |
| Release the build lane during grouped playtests | Opt in with manifest `isolated_walks` and compatible `pwq verify`. See [Isolated verification walks](../../queue/isolated-walks.md) and [queue/isolated-walks.md](../../queue/isolated-walks.md). |
| Launch a verified build after merge | Use `df-run-latest` with the main checkout and lane. Append `--check` to validate the retained binary and assets without launching. |
| Recover a failed integration check | Use `df-retry-verify` for one diagnosed transient failure, `repair_for` for scoped repair worker admission, or `df-stage-repair` for an approved reviewed fix. See integrations/roadside/df-flow.md. |
| Upgrade a running controller | Preserve its launch settings and restart only after proving the controller is safely idle. See [Controller rollout](../../integrations/roadside/df-flow.md#notify-the-owner-when-a-live-controller-drains). |
| Reconcile an unstarted worker handoff | Use `df-recover-handoff` to capture the transition ID or exact retained legacy evidence from the running controller, then recover offline from an uncertain first-attempt timeout caused by multiple Git merge bases before run reservation. See integrations/roadside/df-recover-handoff.md and [Handoff timeout recovery](../../integrations/roadside/df-recover-handoff.md). |
| Escalate unresolved tasks | Inspect the flow heartbeat and escalation state. Bind the bundled Codex notifier or a trusted JSON handler via `DF_ESCALATION_HOOK`. |
| Request more work | `df-refill-codex` or any trusted `DF_REFILL_HOOK`. See [refill](../../integrations/roadside/df-flow.md#request-the-next-batch). |
| Route verification | `pwq` through the core CLI or queue/pwq. Use `check`, `test`, `gate`, `build`, `walk` and configured `verify` phases. See queue/README.md for lanes, drivers, pinned snapshots, task links and evidence. |
| Reuse Rust dependencies across lanes | The DF `commands` and Roadside queue drivers share a persistent local `sccache` for eligible dependencies where available. Keep writable `CARGO_TARGET_DIR` and `CARGO_BUILD_BUILD_DIR` private to each lane. Inspect actual cache stats and check for profile, feature or toolchain differences when diagnosing misses. [Queue reference](../../queue/README.md) |
| Manage queue jobs | `list`, `queue`, `status`, `wait`, `watch`, `log`, `cancel`, `prune`. Inspect the exact lane and job before intervention. |
| Profile and package | integrations/roadside includes `sccache-deps`, `wav-bands` and walk/walk.sh. Use tools/build-zip for the committed distribution and skill snapshots. |

**Cargo routing.** DF launchers guard normal PATH-based compilation by
default for a checkout with Cargo.toml or pwq.json, including reviewers.
Submit builds through the configured queue. Formatting remains available.
An explicit JSON `"queue_only_cargo": false` disables the guard. Absolute
compiler paths and replacing PATH can bypass it. It is an accident guard.

## Supervisor checklist

- Bind the correct project, controller group, supervisor thread and backlog.
  Use the five-second heartbeat for Pi, Claude or Codex. Check the Runs
  filters and live queue ownership before launching replacements.
- Preserve approvals and live assignments. Respond to low-capacity refill
  requests from the next eligible backlog or planned research. Deduplicate
  request IDs. Address escalation first when the controller cannot recover.
- Reserve a short-lived budget before competing for shared resources.
  Keep per-project ceilings separate from host headroom. Recheck the
  receipt and group when a short build or GPU walk waits.
- Require an independent review of the pinned candidate. Reconcile stopped
  workers against actual commits and receipts. Keep uncertain launches
  blocked until ownership is clear. [Register the batch merge agent](../../README.md#ordered-git-delivery)
  before staging and check the playtest evidence before delivery.
- [Sync every live integration checkout](../../integrations/roadside/df-flow.md#automatic-sync-with-local-main)
  at startup, after local `main` advances, and before delivery.
- For portable installs rebuild the full ZIP after changing the skill or
  adding commands. Verify the feature index and exercise an extracted copy
  with a temporary state home before using it on a live project.

## Supervisor heartbeat

A live flow publishes one compact JSON snapshot every five seconds to
`$XDG_STATE_HOME/dark-factory/flows/<group>/heartbeat.json` (default state
root `~/.local/state`). Pi, Claude and Codex supervisors can run
`df-flow MANIFEST --heartbeat --watch` as a stream or omit `--watch` for one
read. Missing or stale snapshots (over 15 seconds) fail the single read.
Scheduler events also check the snapshot. The running controller rewrites
a missing or damaged file and publishes changed state immediately. The
five-second timer keeps running between events. Set `DF_HEARTBEAT_HOOK`
to a trusted absolute executable for JSON on stdin every five seconds.
The hook has two seconds to finish. Delivery errors leave the scheduler
running. The stream and hook do not create model turns. Check
the integration owner and blocker counts before adding work.
