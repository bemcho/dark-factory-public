# Dark Factory architecture

Dark Factory turns a project brief and a sequence of worker handoffs into a verifiable delivery. The supervisor dispatches workers, arranges review and records the results. A local Python CLI owns the run journal. A loopback browser monitor reads it, so closing the dashboard or restarting the supervisor preserves the run. The same modules run from a checkout or the standalone ZIP.

## How a task reaches the board

```mermaid
flowchart LR
    Supervisor -->|init or record| CLI
    CLI -->|validate and persist| Journal[Run journal]
    CLI -->|register run path| Catalog[Local run catalog]
    Catalog -->|locate run| Monitor
    Journal -->|replay| Monitor
    Monitor -->|task state and evidence| Browser
    CLI -->|deliver| Adapter[Git or file adapter]
    Adapter -->|merge or publish| Destination
    Destination -->|verify result| Adapter
    Adapter -->|receipt via CLI| Journal
```

A manifest declares the tasks, their dependencies, checks, workspaces and destinations. `init` records it as the first event. A durable run is registered automatically. The monitor resolves its run ID through the catalog and reconstructs its board from the journal. Editing a project's Markdown backlog alone does not create a board entry. A numbered assignment such as Agent 2 can appear while a task is still **Ready**. Each claim records a worker and attempt ID. The journal stores the exact model and reasoning effort independently on each attempt. A later annotation can fill a missing value from runtime evidence. The catalog and monitor read the same replayed values. [CLI](dark_factory/__main__.py) · [Run catalog](dark_factory/registry.py) · [Monitor](dark_factory/monitor.py)

The catalog assigns each run to a tab using the manifest's optional
`project_group`. It falls back to the project folder in the standard review
layout, then to the manifest ID. Git destinations stay on individual tasks, so
one tab can show runs and Git history from several repositories. Selecting a
project opens a run in that group. The browser scopes catalog counts, work
summaries and queue task links to that group, while run routes still bind
the task board and QA access to an individual journal. [Project navigation](dark_factory/static/catalog.js) · [Work summary](dark_factory/static/work.js)

## Where dashboard status comes from

The [dashboard tour](README.md#dashboard-tour) shows several independent
sources of state. Each answers a different question about a task.

```mermaid
flowchart LR
    Flow[Lane controller] -->|assignments and clock| F["/api/flows"]
    Journal[Run journals] -->|attempts and worker activity| R["/api/runs"]
    Queue[Priority work queue] -->|jobs and retained builds| Q["/api/current-jobs"]
    F --> A[Agent assignments]
    F --> C[Run cards]
    R --> C
    Q --> C
    Q --> B[Build and playtest panels]
```

**Assignment and execution.** A controller can assign work before a worker
claims it. A dependency can leave that task waiting. Once the worker exits,
the controller can still own review, integration checks or a queue wait.
The [run filters](dark_factory/static/catalog.js) include those **Managed**
runs in **Active**. Adding their counts together would count them twice.

**Heartbeat recovery.** A running controller publishes a snapshot every five
seconds and checks it on scheduler events. It restores a missing or damaged
snapshot and publishes changes promptly. A report older than 15 seconds is
stale. The [dashboard](dark_factory/static/frontend.js) matches the controller
clock by flow group, while the task heart comes from worker activity. A fresh
clock alone cannot establish that a worker is running.

**Evidence.** [Current jobs](dark_factory/current_jobs.py) matches direct task
owners to pinned queue jobs. Inherited revisions remain visible as history.
A reviewer’s decision, an automated verification result and a delivery receipt
represent separate events. Inspect the [run journal](dark_factory/state.py)
to reconstruct the sequence after an interruption.


## What changes task state

| Handoff | What the factory records |
|---|---|
| Initialize | Tasks with outstanding dependencies start as `pending`. A task becomes `ready` when every dependency has reached `delivered`. |
| Claim | A unique attempt ID, a worker and a workspace move the task to `running`. Progress messages appear in its history. |
| Submit candidate | The worker identifies an exact Git commit or directory digest and attaches evidence keyed to that identity. The task enters `review`. |
| Review and approve | A different reviewer checks the candidate. Rejection permits a fresh attempt. Acceptance requires passing evidence for every named check and any required human QA. The task waits for approval of that identity and destination. |
| Deliver | The CLI records delivery intent, applies or reconciles the external change, verifies it, and records the receipt. Dependent tasks can now become ready. |
| Reconcile an assignment | The [retirement sweep](integrations/roadside/df-retire.md) can close an outstanding writer after the verified integration revision lands on local main. The journal stores the exact attempt and proof as `completed`. Only delivery unlocks dependencies. |

The global timer discovers Git destinations in registered journals and groups
them by their common Git directory. Registry scope records identify unrelated
unavailable runs. Ambiguous ownership blocks removal. Each removal rechecks the
live registry, flow protections, checkout identity and ancestry under locks.

The optional flow controller records a scoped [plan alternative](integrations/roadside/df-flow.md#recover-within-an-approved-plan) before dispatch. It pins the branch and brief, persists one recovery decision and sends each new candidate through checks and independent review. Explicit successor links affect the live blocker list. The predecessor keeps its own evidence and dependency status.

If a Git target advances, a recorded `rebase` updates the pinned base and preserves the earlier history. For a stale-base delivery block, the CLI serializes with delivery and checks the clean linked worktrees and target ancestry before superseding the old delivery record. The current attempt integrates the new base and supplies fresh evidence, review and approval. Use `packet TASK` to see the current delivery specification after a rebase. [State transitions and RunStore](dark_factory/state.py) · [Handoff contract](README.md#local-contract)

## Persistence and recovery

| Location | Role |
|---|---|
| `RUN_DIR/events.json` | Authoritative, ordered event history. On each write, RunStore locks `events.lock`, replays the journal, validates the next event, writes and syncs a replacement, then atomically renames it and syncs the directory. |
| `RUN_DIR/delivery.lock` | Serializes delivery and recovery for that run across CLI processes. |
| `$XDG_STATE_HOME/dark-factory/runs.json` | Catalog of registered run locations. The default is `~/.local/state/dark-factory/runs.json`. A run's ID is derived from its resolved directory path. |
| Manifest workspaces and destinations | Hold the working candidate and the published result. Evidence references can point to files outside the journal. Keep these paths available for later inspection. |
| `RUN_DIR/roadside-queue/` | Optional request records and retained evidence for projects that enable the priority work queue. |

The two delivery adapters use different evidence to recognize an already-completed operation.

- **Git.** The adapter merges the approved candidate into the pinned local target. A receipt identifies the merge and tree. Later verification checks the two parents in order, compares the merge tree with the candidate tree, and checks that the merge remains in the target branch's history. A later commit on that branch leaves the receipt verifiable.
- **Files.** The adapter identifies a directory by hashing entry paths, entry types, regular-file permissions and content. It stages the publication and atomically renames it to a new destination. A retry can recognize a matching directory even if the original process stopped before recording the receipt.

After an interruption, inspect `status` and `packet TASK` in the same run. Retrying `deliver TASK` first compares the recorded intent with the destination. A matching result can receive its missing receipt. A conflicting result leaves the task blocked for reconciliation. The bundled report pilot exercises a crash between file publication and receipt recording. [Delivery adapters](dark_factory/promotion.py) · [Report pilot](examples/report-pilot/README.md)

## Browser and integration boundaries

| Component | Responsibility |
|---|---|
| [Work summary](dark_factory/work_summary.py) and [current jobs](dark_factory/current_jobs.py) | The catalog derives deliveries and outstanding feedback from each journal. The run-scoped monitor selects live jobs and the last successful artifacts across the active project's registered Git repositories, matches their revisions to task commits, and pages older Git history from the recorded destination branch. |
| [Performance ledger](dark_factory/performance.py) | Pure projection over ordered journal events, read on demand from the registry by the CLI and monitor. Optional launch and review-round observations and task tags do not drive state transitions; missing history is explicit. Attempt-scoped round identity deduplicates notes and lifecycle reviews; candidate coverage and opaque progress determine known outcomes, and failed/abandoned launches receive no task credit. Worker rating samples use the producing launch's candidate reviews, determined from ordered starts and outcomes separately from the original shared participation accounting; incomplete identities and role populations expose counts but no numeric rating. One pure rating function serves the ledger, advisory kind-ranked recommend command, and project-scoped board. The board API adds per-entity task references and selected-run launch/review history; it uses the catalog project group, not a browser-supplied path. Optional launch cost (`cost_usd` or a `result` event in the launch `log`) is summed only where recorded. A review round on an unsubmitted commit is a sub-candidate rated per producing launch; `backfill` notes are exempt from the opaque rule but never rated. No separate counters or database. |
| [Monitor](dark_factory/monitor.py) and [browser assets](dark_factory/static/) | Serve the local board and its JSON endpoints. Requests for state, history, and evidence are scoped to the selected run. The default monitor is read-only. |
| [Project files](dark_factory/project_files.py), [preview content](dark_factory/preview_content.py) and [implementation previews](dark_factory/implementation_preview.py) | Resolve source files, diffs and captured media against an identified snapshot. Operator feedback is tied to the exact preview the user saw. |
| [Merge history](dark_factory/merge_history.py) | Verify local Git receipts against the destination history for the merged-work panel. |
| [Human QA](dark_factory/qa_http.py) and [operator verdicts](dark_factory/verdict_http.py) | Required QA participates in candidate acceptance. An operator verdict records feedback on the displayed implementation. |
| [Claude question watcher](dark_factory/claude_questions.py) | One optional watcher follows a bound session from its first registration offset. It maps top-level `AskUserQuestion` calls to stable per-project and per-lane question IDs. Matching tool results close pending mirrors through the same channel API. Dashboard replies use the lane relay. No terminal input is injected. |
| [Agent questions](dark_factory/questions.py) | The same project discovery and five-second inbox poll return pending questions. Optional choices, selection mode and recommended positions are bound to the question token. The channel validates selected labels before storing the reply. A browser reply through `POST /api/questions` or a CLI `answer` closes the question and queues a notice for its sender atomically. The first reply wins. The chat clears on the next successful poll, retaining pending items for unavailable channels. Questions have separate records and cannot authorize a job. |
| [Scope approvals](dark_factory/approvals.py) and [approval HTTP](dark_factory/approval_http.py) | The opt-in inbox discovers channels across runs, including newly created projects when `DF_APPROVAL_PROJECTS='*'`. Each project keeps its own database. A same-origin token binds a pending request to its full contents and monitor instance. One transaction resolves it and writes lane and lead notices. The supervisor verifies the receipt before normal job admission. |
| [Work queue adapter](dark_factory/work_queue.py) | Reserve a request ID for a pinned phase, query the priority work queue shipped in `queue/`, and retain logs or media. Repeating a matching request retrieves the existing job. |

## What ships beside the package

The `dark_factory` package is the generic factory and depends only on the standard library. The generic queue and the Roadside kit (walk, run helpers) are in the repository too; what other places own is drawn outside it:

```mermaid
flowchart LR
    subgraph repo["dark-factory repository"]
        core["dark_factory/<br/>journal, promotion, monitor, watch"]
        subgraph lane["queue/"]
            pwq["pwq<br/>priority work queue"]
            commands["drivers/commands.py<br/>declarative phases"]
            roadside["drivers/roadside.py<br/>game-specific phases"]
        end
        subgraph kit["integrations/roadside/"]
            helpers["df-stream, df-launch,<br/>df-note, df-close<br/>(df_common.py)"]
            legacy["pwq (symlink)"]
            walk["walk/<br/>scripted playtest"]
        end
        skills["skills/"]
        zip["tools/build-zip"]
    end
    subgraph outside["owned elsewhere"]
        x11["X11 input and capture helpers"]
        briefs["brief rules"]
        guard["Git write guard<br/>(never packed)"]
    end
    helpers -- "record, packet, heartbeat" --> core
    core -- "work_queue adapter" --> pwq
    legacy --> pwq
    pwq --> commands
    pwq --> roadside
    roadside --> walk
    walk -- "x11_tools.py" --> x11
    core -. "merge authority" .-> guard
    helpers -. "reads" .-> briefs
    zip -. "archives committed files" .-> skills & core & pwq
```

| Part | Responsibility | Depends on |
|---|---|---|
| [`df_common.py`](integrations/roadside/df_common.py) | The one place the helpers learn where things are (`DF_FACTORY`, `DF_GAME`, `DF_WT`, `DF_DOCS`, `DF_PYTHON`; defaults under `$HOME`), find a run folder and record a numbered handoff (temporary file, journal record, rename under a lock; only exit 1 with a final non-empty stderr line starting with `dark_factory: ` and no traceback removes a refused handoff; uncertain outcomes retain it and warn without blocking later records). | the `dark_factory` CLI |
| `df-stream` | Create the task worktree and run folder, `init`, `claim`. Writes a Roadside manifest. | Git, the CLI |
| `df-launch` | Start a headless `codex`, `pi` or `claude` worker (Claude Code `claude -p` on the subscription, default `sonnet` at `high`), prove it started, write heartbeats, journal start and end, stop and reap the runtime session on SIGTERM/SIGINT. | `dark_factory.watch.write_heartbeat`, `df_common.record` |
| `df-note`, `df-close` | One `progress` line; the `rebase`, `candidate`, `review` and `approve` events from a spec. | the CLI |
| [`queue/pwq`](queue/README.md) | Generic lane for pinned revisions, highest ranked changes first, transient systemd user units, logging and job lifecycle. Committed configuration can select built-ins only. Driver preparation precedes the lane's memory wait. Legacy entrypoint is a symlink. | Git, systemd, selected driver |
| `queue/drivers/commands.py` | Declarative shell commands from committed `pwq.json`, prerequisite phases, memory and disk floors, repository cache and job evidence. | Shell and project's tools |
| `queue/drivers/roadside.py` | Roadside check/test/gate/build/walk, shared target and game evidence. | Cargo, sccache (optional), `walk/walk.sh` |
| [`walk/`](integrations/roadside/walk/README.md) | One scripted playtest of the built game on a headless display. Set `X11_APP_SCREENSHOT` to the directory containing the capture helpers. | Xvfb, the X11 helpers, ffmpeg |
| [Agent skills](skills/README.md) | Operations, lane coordination and maintenance instructions. | Host agent or human operator |
| [Archive builder](tools/build-zip) | Packs the committed tree with `git archive`. The `--core-only` option omits the skills. | Git and Python |

**Names kept from before the rename (2026-12-06).** The queue was the "Roadside queue". Its stored names keep that name so the warm build state and earlier runs stay valid: `~/.local/state/roadside-queue` and the `ROADSIDE_QUEUE_*` variables, the `roadside-queue-<id>` units, a run's `roadside-queue/` folder and the `roadside_queue` manifest key (accepted beside `work_queue`). Nothing is named after the queue's first short name any more.

**Local dependencies.** Keep project briefs, credentials, run journals and
external wrappers on the operator’s machine. The archive builder reads no
project worktrees or external skill directories. [Git promotion](dark_factory/promotion.py)
checks local policy and refuses a protected merge if its guard is unavailable.

For a runnable example, follow the [file delivery pilot](examples/report-pilot/README.md) or the [Git delivery pilot](examples/git-pilot/README.md). Both exercise interrupted delivery and recovery. The [main README](README.md#run-locally) covers startup and CLI commands.
