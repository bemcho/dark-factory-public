"""Operator entry point. Workers and reviewers hand off JSON; no worker launcher."""
import argparse
import fcntl
import json
from pathlib import Path
import sys


PUBLIC_EVENTS = {
    "assign_agent", "annotate_worker_model", "claim", "progress", "candidate", "review", "approve",
    "interrupt", "resume", "block", "cancel", "rebase",
    "qa_offer", "qa_claim", "qa_result", "qa_release",
}


def read_object(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeError) as error:
        raise ValueError(f"invalid JSON in {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError("handoff must be a JSON object")
    return value


def show(value):
    print(json.dumps(value, indent=2, sort_keys=True))


def deliver(store, task_id, integration_merge=None, *, expected=None):
    from .promotion import verify_delivery

    # Serialize transitions as well as adapter writes, so two operator
    # invocations cannot race a receipt or retry a newly blocked operation.
    with (store.root / "delivery.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        task = store.snapshot()["tasks"][task_id]
        if task["status"] == "delivered":
            record = task["delivery_record"] | task["receipt"]
            if expected is not None and task["delivery_record"] != expected:
                raise ValueError("queued delivery changed")
            if verify_delivery(record):
                return task["receipt"]
            raise ValueError("previous delivery no longer verifies")
        return deliver_pending(store, task_id, task["status"], integration_merge, expected)


def deliver_pending(store, task_id, status, integration_merge=None, expected=None):
    from .promotion import reconcile_delivery, stage_delivery, verify_staged_delivery

    record = store.begin_delivery(task_id, expected=expected)
    if integration_merge is not None:
        record = record | {"integration_merge": integration_merge}
    try:
        result = reconcile_delivery(record)
        if result["status"] == "pending" and status != "blocked":
            result = stage_delivery(record)
        if result["status"] == "delivered" and verify_staged_delivery(record | result):
            receipt = result | {"verified": True}
            store.finish_delivery(task_id, receipt, verify=verify_staged_delivery)
            return receipt
        reason = result.get("reason", "delivery needs operator reconciliation")
        raise ValueError(reason)
    except (OSError, ValueError) as error:
        store.block_delivery(task_id, f"delivery effect uncertain: {error}")
        raise


def record(store, event):
    from .state import launch_observation

    kind = event["type"]
    if kind not in {"claim", "rebase"} and launch_observation(event).get("phase") != "start":
        return store.append(event)

    from .registry import RunRegistry

    # Repair admission uses the catalog lock while scanning for writers and
    # saving its lease. These events can add an occupant to a visible run.
    with RunRegistry().locked():
        if kind != "rebase":
            return store.append(event)

        from .promotion import verify_stale_git_base

        with (store.root / "delivery.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return store.repin_git_delivery(event, verify_stale_git_base)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("project", type=Path)
    register = commands.add_parser("register", help="register an initialized run in the local catalog")
    register.add_argument("--allow-temp", action="store_true",
                          help="also register a run under a temporary directory (skipped by default)")
    unregister = commands.add_parser("unregister", help="drop a run from the local catalog; the run itself stays")
    unregister.add_argument("run", help="run id or absolute run directory")
    commands.add_parser("status")
    performance = commands.add_parser("performance", help="derive worker and reviewer metrics from registered journals")
    performance.add_argument("--by", choices=("entity", "kind", "role"), default="entity")
    performance.add_argument("--since", help="include tasks with journal activity on or after YYYY-MM-DD")
    performance.add_argument("--json", action="store_true")
    recommend = commands.add_parser("recommend", help="rank entities for a task kind (advice only)")
    recommend.add_argument("--kind", required=True)
    recommend.add_argument("--role", choices=("worker", "reviewer"), default="worker")
    watch = commands.add_parser("watch", help="list running attempts that have stopped (exit 3 if any)")
    watch.add_argument("--stale-after", type=int, default=None, metavar="SECONDS",
                       help="quiet journal that counts as stopped (default 1200)")
    watch.add_argument("--all-runs", action="store_true", help="look at every registered run, not --run-dir")
    beat = commands.add_parser("heartbeat", help="record a worker's heartbeat (a file, not a journal event)")
    beat.add_argument("task")
    beat.add_argument("attempt")
    beat.add_argument("--pid", type=int)
    beat.add_argument("--runtime", help="pi, codex, claude, ...")
    beat.add_argument("--activity-at", help="ISO time the worker last produced output")
    beat.add_argument("--exit-code", type=int, help="the worker ended with this code")
    commands.add_parser("packet").add_argument("task")
    commands.add_parser("record").add_argument("event", type=Path)
    merging = commands.add_parser("merge-queue", help="preview the next approved Git delivery")
    merging.add_argument("plan", type=Path)
    merging.add_argument("--apply", action="store_true", help="advance at most one approved queue entry")
    merging.add_argument("--watch", action="store_true", help="wait for review and approval, then drain the pinned plan")
    merging.add_argument("--notify", nargs=2, metavar=("PROJECT", "LANE"), help="alert one supervisor on a blocked watch")
    delivering = commands.add_parser("deliver")
    delivering.add_argument("task")
    delivering.add_argument(
        "--integration-merge", metavar="SHA",
        help="verify a task already merged with others as one integration merge on the target branch")
    monitor = commands.add_parser("monitor", help="read-only loopback task board")
    monitor.add_argument("--port", type=int, default=8765)
    monitor.add_argument("--operator-verdicts", action="store_true",
                         help="allow explicit local operator feedback without QA claims")
    monitor.add_argument("--human-qa", action="store_true", help="opt in to local QA actions")
    monitor.add_argument("--qa-key-file", type=Path, help="private operator-created access key file")
    opener = commands.add_parser("open-qa", help="open a local QA-enabled browser without printing the key")
    opener.add_argument("--port", type=int, default=8765)
    opener.add_argument("--qa-key-file", type=Path, required=True)
    queue = commands.add_parser("pwq",
                                help="optional priority work queue: checks, tests, builds and verification")
    queue_commands = queue.add_subparsers(dest="queue_action", required=True)
    submit = queue_commands.add_parser("submit", help="reserve and submit a pinned request")
    submit.add_argument("task")
    submit.add_argument("attempt")
    submit.add_argument("request")
    submit.add_argument("arguments", nargs=argparse.REMAINDER,
                        help="check, test, gate, build, verify or walk followed by pwq options")
    attach = queue_commands.add_parser("attach-media", help="retain existing exact candidate recording and screenshots")
    attach.add_argument("task")
    attach.add_argument("attempt")
    attach.add_argument("request")
    attach.add_argument("revision")
    attach.add_argument("binary_sha256")
    attach.add_argument("--video", required=True)
    attach.add_argument("--image", action="append", default=[])
    queue_commands.add_parser("status", help="refresh a recorded queue job").add_argument("request")
    queue_commands.add_parser("list", help="inspect retained queue requests")
    args = parser.parse_args(argv)
    try:
        if args.command == "merge-queue":
            from .merge_queue import advance, supervise
            plan = read_object(args.plan)
            if args.watch:
                if not args.apply:
                    raise ValueError("--watch requires --apply")
                return supervise(args.plan, plan, args.notify, deliver)
            if args.notify:
                raise ValueError("--notify requires --watch")
            result = advance(plan, args.apply, deliver)
            show(result)
            return int(result["status"] == "blocked")
        if args.command == "performance":
            from .performance import performance, format_table
            result = performance(by=args.by, since=args.since, run_dir=args.run_dir)
            if args.json:
                show(result)
            else:
                print(format_table(result))
            return 0
        if args.command == "recommend":
            from .performance import performance, format_recommendations
            result = performance(by="kind", run_dir=args.run_dir)
            print(format_recommendations(result, args.kind, args.role))
            return 0
        if args.command == "unregister":
            from .registry import RunRegistry
            show({"unregistered": RunRegistry().unregister(args.run)})
            return 0
        all_runs = args.command == "watch" and args.all_runs
        if args.run_dir is None:
            parser.error("--run-dir is required for this command")
        if args.command == "init":
            event = {"type": "init", "project": read_object(args.project)}
        elif args.command == "record":
            event = read_object(args.event)
            if event.get("type") not in PUBLIC_EVENTS:
                raise ValueError("not a public event")
        if args.command != "init" and not all_runs and not (args.run_dir / "events.json").is_file():
            raise ValueError("run not initialized")

        from .state import RunStore
        store = RunStore(args.run_dir)
        if args.command in {"init", "record"}:
            result = {"sequence": record(store, event)}
            if args.command == "init":
                from .registry import RunRegistry
                try:
                    ident = RunRegistry().register(store.root, automatic=True)
                    if ident:
                        result["run_id"] = ident
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                    print(f"dark_factory: run initialized; catalog registration failed: {error}", file=sys.stderr)
            show(result)
        elif args.command == "register":
            from .registry import RunRegistry
            ident = RunRegistry().register(store.root, automatic=not args.allow_temp)
            show({"run_id": ident} if ident else
                 {"run_id": None, "skipped": "temporary directory; pass --allow-temp to register it"})
        elif args.command == "status":
            from .work_queue import with_job_view
            from .watch import with_attention
            show(with_attention(store, with_job_view(store, store.snapshot())))
        elif args.command == "heartbeat":
            from .watch import write_heartbeat
            if args.task not in store.snapshot()["tasks"]:
                raise ValueError("Unknown task")
            show(write_heartbeat(store, args.attempt, task_id=args.task, pid=args.pid, runtime=args.runtime,
                                 activity_at=args.activity_at, exit_code=args.exit_code))
        elif args.command == "watch":
            from .watch import DEFAULT_STALE_AFTER, watch_runs
            stalled = watch_runs(store.root if not all_runs else None, args.stale_after if args.stale_after is not None else DEFAULT_STALE_AFTER)
            show(stalled)
            return 3 if stalled else 0
        elif args.command == "packet":
            show(store.task_packet(args.task))
        elif args.command == "deliver":
            show(deliver(store, args.task, args.integration_merge))
        elif args.command == "monitor":
            from .monitor import serve
            serve(store, args.port, human_qa=args.human_qa, qa_key_file=args.qa_key_file,
                  operator_verdicts=args.operator_verdicts)
        elif args.command == "open-qa":
            from .qa_http import open_browser
            open_browser(args.port, args.qa_key_file)
        elif args.command == "pwq":
            from .work_queue import WorkQueue, enabled
            if not enabled(store.snapshot()):
                raise ValueError("This run has not opted in to the work queue")
            adapter = WorkQueue(store)
            if args.queue_action == "submit":
                result = adapter.submit(args.task, args.attempt, args.request, args.arguments)
                show(result)
                return int(result["submission"] != "submitted")
            if args.queue_action == "attach-media":
                show(adapter.attach_media(args.task, args.attempt, args.request, args.revision,
                                          args.binary_sha256, args.video, args.image))
            elif args.queue_action == "status":
                show(adapter.status(args.request))
            else:
                show(adapter.list_jobs())
        return 0
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"dark_factory: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
