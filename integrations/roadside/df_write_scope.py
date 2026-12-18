"""Check a standalone writer against the scheduler before its claim or write scope is recorded.

Flow admission and these checks hold the run catalog and the flow state from the check until the record.
Whoever records first is visible to the other, so overlapping writers cannot both win. `df_common` states
the lock order.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import shlex
import sys
from typing import NamedTuple

import df_common as df

# Claims and declarations are recorded in this process, other events by `df.factory`. Import `dark_factory`
# first, so both use DF_FACTORY whatever df_flow adds to the path. This checkout serves only to report an
# unusable DF_FACTORY.
sys.path[:0] = [str(df.FACTORY.resolve()), str(Path(__file__).resolve().parents[2])]
from dark_factory.registry import ephemeral, read_run, run_identity  # noqa: E402
from dark_factory.state import RunStore, require  # noqa: E402
import df_flow as flow  # noqa: E402
from df_resources import (ScopeDeclaration, _active_leases, _record_checkout, _scope_wait, proven_scope,  # noqa: E402
                          reason as admission_wait, scope_repository, write_scope)


# What helps a start or a declaration, by the wait that the flow rules return for it. The first match counts.
REMEDIES = (
    ("waiting for undeclared Git write scope of requesting job", "declare its files with --write-scope"),
    ("waiting for undeclared Git write scope of", "that job has no write_scope to compare with, so leave out "
                                                  "--write-scope or wait until it has ended"),
    ("waiting for overlapping Git write scope", "leave that path out or wait until its owner has ended"),
    ("waiting for Git write scope ownership of", "restore that checkout"),
)


class StandaloneWriter(NamedTuple):
    """A run about to write. `group` and `flow_job` name the flow lease that may cover its launch."""
    task: str
    group: str | None
    flow_job: str | None
    declaration: ScopeDeclaration


def open_writer(folder, task, attempt_id, paths):
    """Describe the open claim of an existing run with the scope it wants to declare."""
    state = read_run(folder / "run")
    require(task in state["tasks"], f"run {folder} has no task {task}")
    record = state["tasks"][task]
    require(record["status"] == "running" and record["writer_pending"], f"{task} has no open claim")
    require(record["current_attempt"] == attempt_id,
            f"{attempt_id} is not the open claim of {task}, which is {record['current_attempt']}; "
            "name it with --attempt")
    delivery = record["spec"]["delivery"]
    return StandaloneWriter(task, group=None, flow_job=None, declaration=ScopeDeclaration(
        folder=folder, checkout=Path(record["attempts"][-1]["workspace"]), branch=delivery.get("branch"),
        target=delivery.get("target_branch"), paths=paths))


def require_admission(registry, writer):
    """Raise ValueError naming the owner when this writer conflicts with the current ones."""
    repository = _proven_repository(writer)
    if _covered_by_lease(registry, writer):
        return
    runs = flow.RepositoryRuns(registry, repository)
    _require_no_conflict(registry, writer, runs, _other_writers(runs, writer))


def record_admitted(registry, writer, label, event):
    """Check the writer and record its claim or scope as one step."""
    folder = writer.declaration.folder

    def append(checked_event):
        with admitted(registry, writer):
            RunStore(folder / "run").append(checked_event)

    df.record_in_process(folder, label, event, append)


@contextmanager
def admitted(registry, writer):
    """Hold the scheduler's locks from the check until the caller has recorded the writer."""
    # No worker takes these locks, so a proof of its files would be no firmer under them.
    repository = _proven_repository(writer)
    with registry.locked():
        if writer.declaration.paths is not None:
            _require_in_catalog(registry, writer)
        # Admission takes the catalog for every lease that could conflict, so the lease needs no flow state lock.
        if _covered_by_lease(registry, writer):
            yield
            return
        runs = flow.RepositoryRuns(registry, repository)
        others = _other_writers(runs, writer)
        with flow.flow_state_lock(registry.root / "flows"):
            _require_no_conflict(registry, writer, runs, others)
            yield


def _require_in_catalog(registry, writer):
    """Other starts read catalogued runs only, so elsewhere a declaration would protect nothing."""
    run = writer.declaration.folder / "run"
    if not any(record.get("id") == run_identity(run) for record in registry.records()):
        register = _factory_command("--run-dir", run, "register", *(["--allow-temp"] if ephemeral(run) else []))
        raise ValueError(f"{writer.task} is not in the run catalog, where other starts look for its write scope; "
                         f"add it with {register}")


def _proven_repository(writer):
    """Return the writer's repository once Git shows that it changed nothing outside a declared scope."""
    claim = writer.declaration
    repository = scope_repository(claim.checkout)
    require(repository, f"cannot read the Git repository of {writer.task}; restore its checkout {claim.checkout}")
    if claim.paths is not None:
        try:
            proven_scope(claim, repository)
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError(f"cannot prove the write scope of {writer.task}: {error}; "
                             f"correct the scope or the checkout {claim.checkout}") from error
    return repository


def _other_writers(runs, writer):
    """Return the open writers, apart from what this run itself declared before."""
    folder = writer.declaration.folder
    with _named_way_out():
        return [other for other in runs.scope_writers()
                if not other.declaration or other.declaration.folder != folder]


@contextmanager
def _named_way_out():
    """Say how to clear an unreadable run out of the way."""
    try:
        yield
    except flow.UnreadableRun as error:
        raise ValueError(f"cannot read every open run that may write in this repository: {error}; "
                         f"if that run has ended, drop it with {_factory_command('unregister', error.path)}") from error


def _require_no_conflict(registry, writer, runs, others):
    claim = writer.declaration
    job = {"name": writer.task, "cwd": str(claim.checkout)}
    if claim.paths is not None:
        job["write_scope"] = claim.paths
    wait = admission_wait({}, job, {}, peers=_flow_states(registry), repository=runs.repository,
                          occupied_workspaces=[other.checkout for other in others])
    require(not wait, f"{wait}; {_remedy(wait)}")
    _require_no_declared_overlap(write_scope(job), runs, others)


def _flow_states(registry):
    for path in flow.flow_state_files(registry.root / "flows"):
        try:
            yield from flow.flow_states([path])
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot read the leases of flow {path.parent.name}: {error}; restore {path}") from error


def _remedy(wait):
    return next((remedy for prefix, remedy in REMEDIES if wait.startswith(prefix)), "wait until its owner has ended")


def _covered_by_lease(registry, writer):
    """Accept a flow's own launch, which passed admission with its lease. Runs in other checkouts do not matter."""
    if not _launched_by_flow(registry, writer):
        return False
    checkout = writer.declaration.checkout
    with _named_way_out():
        writers = flow.registered_checkout_writers(registry, checkout)
    require(not writers, f"{', '.join(other.task for other in writers)} already writes in {checkout}, and a flow "
                         "lease covers one worker; wait until it has ended. If it ended without a record, record an "
                         "`interrupt` with `confirmed_stopped` in its run")
    return True


def _launched_by_flow(registry, writer):
    return any(group == writer.group and flow.runs_job(writer.flow_job, job)
               and _record_checkout(record) == str(writer.declaration.checkout)
               for group, state in _flow_states(registry) for job, _, record in _active_leases(state))


def _require_no_declared_overlap(scope, runs, others):
    """Compare with what other runs declared, proven or not. Undeclared runs only hold back flow jobs."""
    for task, _, declaration in others:
        if not declaration:
            continue
        owner = f"{task} in {declaration.checkout}"
        repository = runs.repository_of(declaration)
        require(repository, f"cannot tell whether {owner} writes in this repository; if that run has ended, drop it "
                            f"with {_factory_command('unregister', declaration.folder / 'run')}")
        if repository == runs.repository:
            wait = _scope_wait(scope, repository, _declared_paths(task, declaration), repository, owner)
            require(not wait, f"{wait}; {_remedy(wait)}")


def _factory_command(*arguments):
    return f"`python3 -m dark_factory {shlex.join(map(str, arguments))}`"


def _declared_paths(task, declaration):
    try:
        return write_scope({"write_scope": declaration.paths})
    except ValueError as error:
        raise ValueError(f"{task} in {declaration.checkout} declared an unusable write scope: {error}; "
                         f"replace it with `df-note {task} REASON --write-scope PATH --apply`") from error


def preview(registry, writer):
    _require_in_catalog(registry, writer)
    require_admission(registry, writer)
    print(f"Would record for {writer.task}: {_summary(writer)}. Repeat with --apply to record it.")


def declare(registry, writer, note):
    """Record the scope on a progress note, which readers that do not know it accept and ignore."""
    # As backfill it neither acknowledges a worker's exit nor hides the attempt's review history.
    event = note | {"write_scope": writer.declaration.paths, "backfill": True,
                    "message": f"{note['message']} ({_summary(writer)})"}
    record_admitted(registry, writer, "write-scope", event)


def _summary(writer):
    return f"write scope {json.dumps(writer.declaration.paths)}"
