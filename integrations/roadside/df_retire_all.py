"""Discover registered Git repositories for the periodic retirement sweep."""
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
import os
import sys

from dark_factory.work_queue import durable_json
from dark_factory.registry import read_run, registration_task_scope, run_identity
from df_retire import INPUT_ERRORS, absolute, layout, lock, read_json, report, signature, sweep, worktrees


def upgrade_ownership(registry, pending):
    """Publish one batch without resurrecting unregistered runs or replacing changed entries."""
    with ExitStack() as locks:
        lock(locks, registry.root / "registry.lock")
        records = registry.records()
        changed = False
        for row in records:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            update = pending.get(row["id"])
            if not update or row != update[0]:
                continue
            _, journal, stamp, scope = update
            try:
                if journal.resolve() != journal or signature(journal.lstat()) != stamp:
                    continue
            except OSError:
                continue
            row["task_scope"] = scope
            changed = True
        if changed:
            registry.write(records)


def repositories(registry, *, apply=False):
    """Return one checkout per common Git directory and discovery warnings."""
    records = read_json(registry.path, optional=True)
    if records is None and not os.path.lexists(registry.path):
        return {}, []
    if not isinstance(records, list):
        raise ValueError("invalid run registry")
    pending, cache = {}, {}
    locations = set()
    warnings = set()
    for row in records:
        try:
            path = absolute(row["path"])
            if row["id"] != run_identity(path):
                raise ValueError("invalid run identity")
            upgrade = apply and "task_scope" not in row
            journal = path / "events.json"
            if upgrade:
                stamp = signature(journal.lstat())
            state = read_run(path)
            if upgrade and (scope := registration_task_scope(state, cache)):
                pending[row["id"]] = (row, journal, stamp, scope)
            for task in state["tasks"].values():
                delivery = task["spec"]["delivery"]
                if delivery["adapter"] == "git":
                    locations.add(absolute(delivery["destination"]))
        except INPUT_ERRORS as error:
            label = row.get("path", "<unknown>") if isinstance(row, dict) else "<unknown>"
            warnings.add(f"run {label!r}: {error}")
    if pending:
        upgrade_ownership(registry, pending)
    repos = {}
    for location in sorted(locations):
        try:
            _, common = layout(location)
            if common in repos:
                continue
            primary = worktrees(location)[0].path
            # A bare primary has no checkout and cannot identify the sweep.
            if (primary / ".git").exists():
                if layout(primary) != (common, common):
                    raise ValueError("primary checkout differs from the registered repository")
                location = primary
            repos[common] = location
        except INPUT_ERRORS as error:
            warnings.add(f"checkout {str(location)!r}: {error}")
    return repos, sorted(warnings)


def retire_repositories(registry, *, apply=False, verbose=False, compare_unmerged=False, daily_report=False):
    started = datetime.now(timezone.utc).isoformat()
    results, errors, totals = {}, [], Counter()
    try:
        repos, warnings = repositories(registry, apply=apply)
    except INPUT_ERRORS as error:
        if not daily_report:
            raise
        repos, warnings = {}, []
        errors.append(f"registry: {error}")
        print(f"df-retire: {errors[-1]}", file=sys.stderr)
    for warning in warnings:
        print(f"df-retire: could not discover repository from {warning}", file=sys.stderr)
    status = 2 if errors else 0
    for common, repo in sorted(repos.items()):
        print(f"Repository {str(repo)!r}", flush=True)
        config = common / "df-retirement.json"
        try:
            decisions = sweep(repo, apply=apply, registry=registry, compare_unmerged=compare_unmerged or daily_report,
                              reconcile_config=config if os.path.lexists(config) else None)
            status = max(status, report(decisions, apply=apply, verbose=verbose or daily_report))
            if daily_report:
                totals.update(item.action for item in decisions)
                results[str(repo)] = [dict(path=str(item.path), action=item.action, reason=item.reason)
                                      for item in decisions]
        except INPUT_ERRORS as error:
            errors.append(f"{str(repo)!r}: {error}")
            print(f"df-retire: {errors[-1]}", file=sys.stderr)
            status = 2
    if not repos and not errors:
        print("No registered Git repositories found")
    if daily_report:
        registry.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = registry.root / ("retirement-daily.json" if apply else "retirement-preview.json")
        durable_json(path, dict(started=started, finished=datetime.now(timezone.utc).isoformat(),
                                apply=apply, exit_code=status, totals=totals, errors=errors,
                                discovery_warnings=warnings, repositories=results))
        print(f"Retirement report {path}  {dict(totals)}")
    return status
