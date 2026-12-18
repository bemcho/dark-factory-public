"""Read-only performance projection. No counters are persisted."""
import json
from collections import Counter, defaultdict
from datetime import date
from functools import lru_cache
from pathlib import Path
from statistics import median
from textwrap import wrap

from .registry import RunRegistry, read_run
from .state import launch_observation, review_observation

IDENTITY = ("runtime", "model", "reasoning_effort")
ACCEPTED = {"accept", "accept-with-nits"}
FIXED_BY_OTHER = "fixed by another entity"


def entity(record):
    return tuple(record.get(key) for key in IDENTITY)


@lru_cache(maxsize=256)
def log_cost(path, mtime):
    """total_cost_usd of the last `result` event in a stream-json log, or None."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - (1 << 20)))
            lines = handle.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        cost = record.get("total_cost_usd") if isinstance(record, dict) and record.get("type") == "result" else None
        if type(cost) in (int, float) and cost >= 0:
            return cost
    return None


def launch_cost(launch):
    """Actual cost the journal holds for a launch: an explicit `cost_usd`, else the
    result event of the launch's recorded `log` (hook: df-launch may journal `log`)."""
    cost = launch.get("cost_usd")
    if type(cost) in (int, float) and cost >= 0:
        return cost
    log = launch.get("log")
    if isinstance(log, str) and log and launch.get("phase") == "end":
        try:
            return log_cost(log, Path(log).stat().st_mtime_ns)
        except OSError:
            return None
    return None


def task_records(events):
    """Yield task specifications and their ordered event histories."""
    tasks = next(e["project"]["tasks"] for e in events if e["type"] == "init")
    histories = defaultdict(list)
    for event in events:
        if event["type"] != "init":
            histories[event.get("task_id")].append(event)
    for task in tasks:
        yield task, histories[task["id"]]


def observations(events):
    """Pair launches by ID and retain review rounds, including lifecycle reviews."""
    launches, claims, rounds = {}, {}, []
    contributors, round_links = {}, {}
    recorded_start, processes = {}, {}
    worker_starts = defaultdict(list)
    candidate_records = defaultdict(list)
    for index, event in enumerate(events):
        attempt = event.get("attempt_id")
        kind = event["type"]
        process = event.get("process")
        pid = process.get("pid") if isinstance(process, dict) else None
        if kind == "claim":
            claims[attempt] = dict(event)
        elif kind == "annotate_worker_model":
            target = (contributors.setdefault((attempt, event["contributor"]), {})
                      if event.get("contributor") else claims[attempt])
            target.update({k: event[k] for k in IDENTITY if k in event})
        if launch := launch_observation(event):
            key = attempt, launch["id"]
            launches.setdefault(key, {"attempt": attempt}).update(launch)
            if launch["phase"] == "start":
                if launch["role"] == "worker":
                    recorded_start[attempt] = key
                    worker_starts[attempt].append((index, key))
                if type(pid) is int:
                    processes[attempt, pid] = key
        elif kind == "candidate":
            # Preserve the original attempt participation/activity accounting.
            if attempt in recorded_start:
                launches[recorded_start[attempt]]["activity"] = True
            candidate_records[attempt, event["identity"]].append(index)
        elif kind == "progress" and type(pid) is int:
            key = processes.get((attempt, pid))
            if key:
                launches[key]["activity"] = True
        record = review_observation(event)
        if record or kind == "review":
            linked = launches.get((attempt, record.get("launch_id")), {})
            if linked:
                linked["activity"] = True
            review = linked | {k: event[k] for k in (*IDENTITY, "reference", "report") if k in event} | record
            review.update(attempt=attempt, index=index,
                          verdict=record.get("verdict", event.get("decision")),
                          candidate_identity=record.get("candidate_identity", event.get("identity")),
                          structured=bool(record), backfill=event.get("backfill") is True,
                          reviewer=event.get("reviewer") or record.get("label") or linked.get("label"))
            identity = entity(review)
            reviewer = identity if any(identity) else event.get("reviewer")
            link = (attempt, "launch", record["launch_id"]) if record.get("launch_id") else (
                attempt, "candidate", review["candidate_identity"], reviewer, review["verdict"])
            previous = round_links.get(link)
            if previous is None:
                rounds.append(review)
                round_links[link] = review
            elif kind == "review":
                # Fill missing display evidence without changing the first
                # round's verdict or already recorded findings.
                for field in ("candidate_identity", "reviewer", "report", "reference"):
                    if not previous.get(field) and review.get(field):
                        previous[field] = review[field]
    # A review note can be the only record of a rejected candidate. Prefer
    # actual submissions when present; otherwise use its first named round.
    for review in rounds:
        if review["candidate_identity"]:
            candidate_records.setdefault((review["attempt"], review["candidate_identity"]),
                                         [review["index"]])
    candidate_launches = {}
    for (attempt, identity), indices in candidate_records.items():
        # Credit the latest worker launch in this attempt with a start before
        # the candidate record and no did-not-start outcome. End-only and
        # failed starts cannot displace it; no qualifying start means no sample.
        candidate_launches[attempt, identity] = {
            next((key for start, key in reversed(worker_starts[attempt])
                  if start < index and launches[key].get("outcome") != "did-not-start"), None)
            for index in indices}
    for launch in launches.values():
        cost = launch_cost(launch)
        if cost is not None:
            launch["cost_usd"] = cost
    return launches, claims, contributors, rounds, candidate_launches


def false_accepts(task, events, rounds):
    """Only later negative evidence bound to the exact candidate counts."""
    required = {check["id"] for check in task.get("qa_checks", []) if check["required"]}
    failures = [(r["index"], r["candidate_identity"]) for r in rounds if r["verdict"] == "reject"]
    for index, event in enumerate(events):
        if (event["type"] == "operator_verdict" and event.get("verdict") == "needs-rework"
                or event["type"] == "qa_result" and event.get("result") == "fail"
                and event.get("check_id") in required):
            failures.append((index, event.get("identity")))
    return {r["index"] for r in rounds if r["verdict"] in ACCEPTED and r["candidate_identity"]
            and any(index > r["index"] and identity == r["candidate_identity"]
                    for index, identity in failures)}


def new_row(role, ident, kind):
    row = {"role": role, "entity": dict(zip(IDENTITY, ident)) if ident is not None else None,
           "kind": kind, "tasks": 0, "launches": 0, "failed_launches": 0,
           "launch_outcomes": 0, "not_recorded": Counter(), "_seconds": [],
           "cost_usd": None, "costed_launches": 0}
    if role == "worker":
        row.update(attempts=0, candidates=0, deliveries=0, one_fix_accepts=0,
                   candidate_reviews={"known": 0, "first_pass": 0, "one_fix": 0},
                   first_pass={"accepted": 0, "known": 0, "not_recorded": 0},
                   fix_rounds={"total": 0, "deliveries": 0, "not_recorded": 0})
    else:
        row.update(review_rounds=0, accepts=0, accepts_with_nits=0, rejects=0,
                   blocking_findings=0, false_accepts=0, accepts_with_identity=0)
    return row


def worked(launch):
    return launch.get("outcome") == "exited" or (
        "outcome" not in launch and launch.get("activity", False))


def add_launch(row, launch):
    row["launches"] += 1
    for key in IDENTITY:
        if not launch.get(key):
            row["not_recorded"][f"launch_{key}"] += 1
    if "outcome" in launch:
        row["launch_outcomes"] += 1
        row["failed_launches"] += int(launch["outcome"] == "did-not-start" or launch.get("exit_code", 0) != 0)
    else:
        row["not_recorded"]["launch_outcomes"] += 1
        if not worked(launch):
            row["failed_launches"] += 1
            row["launch_outcomes"] += 1
    if "cost_usd" in launch:
        row["cost_usd"] = (row["cost_usd"] or 0) + launch["cost_usd"]
        row["costed_launches"] += 1
    if "seconds" in launch:
        row["_seconds"].append(launch["seconds"])
    else:
        row["not_recorded"]["launch_seconds"] += 1


def add_worker(row, events, rounds, complete, attempts, missing):
    rounds = [r for r in rounds if not r["backfill"]]  # written after the fact: never rated
    row["attempts"] += len(attempts)
    row["not_recorded"]["launch_attempts"] += missing
    row["candidates"] += sum(e["type"] == "candidate" and e.get("attempt_id") in attempts for e in events)
    delivered = any(e["type"] == "finish_delivery" for e in events)
    row["deliveries"] += delivered
    first = row["first_pass"]
    if complete and rounds:
        first["known"] += 1
        first["accepted"] += rounds[0]["verdict"] in ACCEPTED
        first_accept = next((i for i, r in enumerate(rounds) if r["verdict"] in ACCEPTED), None)
        row["one_fix_accepts"] += first_accept == 1
    else:
        first["not_recorded"] += 1
    if delivered:
        fix = row["fix_rounds"]
        accepted = [r for r in rounds if r["verdict"] in ACCEPTED]
        if complete and accepted:
            fix["deliveries"] += 1
            fix["total"] += sum(r["verdict"] == "reject" and r["index"] < accepted[-1]["index"] for r in rounds)
        else:
            fix["not_recorded"] += 1


def add_review(row, review, false):
    row["review_rounds"] += 1
    for key in IDENTITY:
        if not review.get(key):
            row["not_recorded"][f"review_{key}"] += 1
    if not review.get("report") and not review.get("reference"):
        row["not_recorded"]["review_report"] += 1
    verdict = review["verdict"]
    row[{"accept": "accepts", "accept-with-nits": "accepts_with_nits", "reject": "rejects"}[verdict]] += 1
    if "blocking" in review:
        row["blocking_findings"] += review["blocking"]
    else:
        row["not_recorded"]["blocking_findings"] += 1
    if verdict in ACCEPTED:
        if review["backfill"]:
            row["not_recorded"]["backfilled_rounds"] += 1
        elif review["candidate_identity"]:
            row["accepts_with_identity"] += 1
            row["false_accepts"] += review["index"] in false
        else:
            row["not_recorded"]["false_accept_candidate"] += 1
    if not review["structured"]:
        row["not_recorded"]["review_round_history"] += 1


def accumulate(rows, task, events, by, task_ref=None):
    launches, claims, contributors, rounds, candidate_launches = observations(events)
    false = false_accepts(task, events, rounds)
    workers = defaultdict(set)
    missing = Counter()
    task_rows = {}

    def keys(role, ident, kind=None):
        kinds = ([kind] if kind else task.get("kinds") or [None]) if by == "kind" else [None]
        return [(role, ident if by != "role" else None, kind) for kind in kinds]

    def row(key, participated=True):
        if key not in rows:
            rows[key] = new_row(*key)
        result = rows[key]
        touched.add(key)
        if participated and key not in task_rows:
            task_rows[key] = result
            result["tasks"] += 1
            if not task.get("kinds"):
                result["not_recorded"]["task_kinds"] += 1
        return result

    touched = set()
    worker_attempts = set()
    linked = {(r["attempt"], r.get("launch_id")) for r in rounds if r.get("launch_id")}
    for key, launch in launches.items():
        role = launch["role"]
        for group in keys(role, entity(launch)):
            add_launch(row(group, worked(launch)), launch)
            if role == "worker":
                worker_attempts.add(key[0])
                if worked(launch):
                    workers[group].add(key[0])
            elif key not in linked and worked(launch):
                row(group)["not_recorded"]["review_rounds"] += 1
    for attempt, claim in claims.items():
        if attempt not in worker_attempts:
            for group in keys("worker", entity(claim)):
                workers[group].add(attempt)
                missing[group] += 1
                for key in IDENTITY:
                    if not claim.get(key):
                        row(group)["not_recorded"][f"claim_{key}"] += 1

    for (attempt, _), contributor in contributors.items():
        for group in keys("worker", entity(contributor)):
            workers[group].add(attempt)
            missing[group] += 1
            for key in IDENTITY:
                if not contributor.get(key):
                    row(group)["not_recorded"][f"contributor_{key}"] += 1

    # Candidate coverage and opaque progress matter even when no reviewer
    # launches were recorded. Only launch-linked confirmation notes are
    # exempt from the opaque progress rule, as are notes marked `backfill`
    # (written after the fact; such rounds are never rated, see below).
    candidates = {(e.get("attempt_id"), e["identity"]) for e in events if e["type"] == "candidate"}
    reviewed = {(r["attempt"], r["candidate_identity"]) for r in rounds if r["structured"]}
    # A round naming a commit nobody submitted as a `candidate` is a sub-candidate
    # (one plan sub-task inside the delivery unit), bound to its producing launch.
    sub_candidates = {(r["attempt"], r["candidate_identity"]) for r in rounds
                      if r["candidate_identity"]} - candidates
    last_review = max((i for i, e in enumerate(events)
                       if e["type"] in ("candidate", "review") or review_observation(e)), default=-1)
    def confirmation(event):
        process = event.get("process")
        return (isinstance(process, dict) and isinstance(process.get("launch_id"), str)
                and (event.get("attempt_id"), process["launch_id"]) in launches)

    opaque = any(e["type"] == "progress" and not launch_observation(e)
                 and not review_observation(e) and not confirmation(e) and e.get("backfill") is not True
                 for e in events[:last_review + 1])
    complete = (bool(candidates | sub_candidates) and candidates <= reviewed and not opaque
                and set(claims) <= worker_attempts and all(r["structured"] for r in rounds)
                and all(review_observation(e) for e in events if e["type"] == "review")
                and all(key in linked for key, launch in launches.items()
                        if launch["role"] == "reviewer" and worked(launch)))
    for group, attempts in workers.items():
        if not complete:
            row(group)["not_recorded"]["task_review_history"] += 1
        add_worker(row(group), events, rounds, complete, attempts, missing[group])
    # Shared participation is not rating attribution. Only reviews naming
    # a candidate produced by this entity contribute to its task sample: one
    # per task, or one per producing launch for sub-candidates.
    if complete:
        own_rounds = defaultdict(list)
        ambiguous = set()
        # A launch that also submitted a real candidate keeps the task-level sample.
        submitted_by = {key for ident in candidates for key in candidate_launches.get(ident, ())}
        unit_of = {}  # sub-task launch -> the launch whose sample its rounds join
        rejected = {}  # attempt -> (unit, producer) of the sub-task still awaiting an accept
        for review in rounds:
            if review["backfill"]:
                continue
            attempt = review["attempt"]
            producing_launches = candidate_launches.get((attempt, review["candidate_identity"]), ())
            producers = {entity(launches[key]) for key in producing_launches if key is not None}
            if len(producers) == 1 and None not in producing_launches:
                launch, producer = next(iter(producing_launches)), next(iter(producers))
                unit = None
                sub = (attempt, review["candidate_identity"]) in sub_candidates
                if launch in unit_of or sub:
                    # A fix is usually a new launch: its rounds join the rejected sub-task chain
                    # (one-fix for the same entity, no first-pass sample for another one), even
                    # when the fixing launch also submitted the delivery candidate.
                    if launch not in unit_of:
                        held = rejected.get(attempt)
                        unit_of[launch] = (FIXED_BY_OTHER if held and held[1] != producer
                                           else None if launch in submitted_by
                                           else held[0] if held else launch)
                    unit = unit_of[launch]
                    if review["verdict"] in ACCEPTED:
                        rejected.pop(attempt, None)
                    else:
                        rejected[attempt] = unit, producer
                if unit is not FIXED_BY_OTHER:
                    for group in keys("worker", producer, review.get("kind")):
                        own_rounds[group, unit].append(review)
            else:
                for producer in producers:
                    ambiguous.update(keys("worker", producer, review.get("kind")))
        for (group, _), own in own_rounds.items():
            if group in ambiguous:
                continue
            counts = row(group, participated=False)["candidate_reviews"]
            counts["known"] += 1
            first_accept = next((i for i, r in enumerate(own) if r["verdict"] in ACCEPTED), None)
            counts["first_pass"] += first_accept == 0
            counts["one_fix"] += first_accept == 1
    for review in rounds:
        for group in keys("reviewer", entity(review), review.get("kind")):
            add_review(row(group), review, false)
            if (review["attempt"], review.get("launch_id")) not in launches:
                row(group)["not_recorded"]["review_launch_links"] += 1
    if task_ref is not None:
        for key in touched:
            rows[key].setdefault("task_refs", []).append(task_ref)
    return complete


def rating(row):
    """Score known reviewed tasks (worker) or identity-bound accepts (reviewer).

    Return the supporting counts even below the three-sample threshold.
    Launch failures are independent of either score.
    """
    if row["role"] == "worker":
        counts = row["candidate_reviews"]
        denominator = counts["known"]
        numerator = counts["first_pass"] + .5 * counts["one_fix"]
    else:
        denominator = row["accepts_with_identity"]
        numerator = denominator - row["false_accepts"]
    ident = row["entity"]
    reason = ("population" if ident is None else
              "unidentified" if not all(ident.get(key) for key in IDENTITY) else None)
    score = {"value": 100 * numerator / denominator if not reason and denominator >= 3 else None,
             "numerator": numerator, "denominator": denominator, "samples": denominator}
    if reason:
        score["reason"] = reason
        score["tasks"] = row["tasks"]
        if row["role"] == "reviewer":
            score["review_rounds"] = row["review_rounds"]
        else:
            score["candidates"] = row["candidates"]
    return score


def finish_rows(rows):
    result = []
    for key in sorted(rows, key=lambda k: (k[0], str(k[1]), str(k[2]))):
        row = rows[key]
        seconds = row.pop("_seconds")
        row["median_seconds"] = median(seconds) if seconds else None
        row["timed_launches"] = len(seconds)
        row["rating"] = rating(row)
        result.append(row)
    return result


def costed_runs(journals, paths):
    """Summed actual launch cost of each journal that reports any, with its path."""
    result = []
    for events, path in zip(journals, paths):
        costs = [launch["cost_usd"] for _, history in task_records(events)
                 for launch in observations(history)[0].values() if "cost_usd" in launch]
        if costs:
            result.append({"cost_usd": sum(costs), "costed_launches": len(costs), "path": path})
    return result


def derive(journals, *, by="entity", since=None):
    """Pure projection over ordered, replayed event lists; dates select task cohorts."""
    if by not in {"entity", "kind", "role"}:
        raise ValueError("Unknown performance grouping")
    if since is not None:
        since = date.fromisoformat(since).isoformat()
    rows = {}
    for events in journals:
        for task, history in task_records(events):
            if since and not any(e.get("timestamp", "")[:10] >= since for e in history):
                continue
            accumulate(rows, task, history, by)
    return {"by": by, "since": since, "rows": finish_rows(rows)}


def performance(*, by="entity", since=None, run_dir=None, registry=None):
    """Read the registered journals once each, listing unavailable runs."""
    paths = [Path(run_dir).resolve()] if run_dir is not None else [
        Path(record["path"]) for record in (registry or RunRegistry()).records()]
    journals, read, unavailable = [], [], []
    for path in dict.fromkeys(paths):
        try:
            journals.append(read_run(path)["events"])
            read.append(str(path))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            unavailable.append({"path": str(path), "error": str(error)})
    result = derive(journals, by=by, since=since)
    return result | {"runs_read": len(journals), "unavailable": unavailable,
                     "run_costs": costed_runs(journals, read)}


def entity_name(ident):
    if ident is None:
        return "all entities (population)"
    name = " / ".join(ident[key] or "not recorded" for key in IDENTITY)
    return name if all(ident.get(key) for key in IDENTITY) else f"unidentified: {name}"


def format_table(result):
    lines = [f"Performance by {result['by']} — {result['runs_read']} run(s) read"]

    def table_row(name, values, widths):
        # Wrap identity rather than truncating long provider/model names.
        chunks = wrap(name, widths[0]) or [""]
        lines.append(f"{chunks[0]:<{widths[0]}}" +
                     "".join(f" {str(value):>{width}}" for value, width in zip(values, widths[1:])))
        lines.extend(chunks[1:])

    for role in ("worker", "reviewer"):
        rows = [row for row in result["rows"] if row["role"] == role]
        if not rows:
            continue
        lines.append(f"\n{role.title()}s")
        if role == "worker":
            headers = ("Tasks", "Att", "Cand", "Launch", "Failed", "Med s(n)", "1st pass", "Fix/del", "Del")
            widths = (31, 5, 4, 4, 6, 9, 15, 10, 10, 5)
        else:
            headers = ("Tasks", "Rounds", "Accept", "Nits", "Reject", "Blocking", "False acc")
            widths = (35, 5, 6, 6, 5, 6, 8, 10)
        table_row("Entity" if result["by"] != "kind" else "Kind / entity", headers, widths)
        for row in rows:
            ident = row["entity"]
            name = entity_name(ident)
            if result["by"] == "kind":
                name = f"{row['kind'] or 'kind not recorded'}: {name}"
            unknown = dict(row["not_recorded"])
            if role == "worker":
                first, fix = row["first_pass"], row["fix_rounds"]
                seconds = row["median_seconds"]
                timing = f"{seconds:.1f} ({row['timed_launches']})" if seconds is not None else "- (0)"
                values = (row["tasks"], row["attempts"], row["candidates"], row["launches"],
                          f"{row['failed_launches']}/{row['launch_outcomes']}", timing,
                          f"{first['accepted']}/{first['known']}", f"{fix['total']}/{fix['deliveries']}",
                          row["deliveries"])
                unknown.update(first_pass=first["not_recorded"], fix_rounds=fix["not_recorded"])
            else:
                values = (row["tasks"], row["review_rounds"], row["accepts"], row["accepts_with_nits"],
                          row["rejects"], row["blocking_findings"],
                          f"{row['false_accepts']}/{row['accepts_with_identity']}")
            table_row(name, values, widths)
            if row["cost_usd"] is not None:
                lines.append(f"  Cost: ${row['cost_usd']:.2f} over {row['costed_launches']} of {row['launches']} launches")
            gaps = "; ".join(f"{metric.replace('_', ' ')}: {count}" for metric, count in sorted(unknown.items()) if count)
            if gaps:
                lines.extend(wrap("Not recorded: " + gaps, 120, initial_indent="  ", subsequent_indent="    "))
    for run in result.get("run_costs", []):
        lines.append(f"\nRun cost: ${run['cost_usd']:.2f} over {run['costed_launches']} launches ({run['path']})")
    for record in result["unavailable"]:
        lines.extend(wrap(f"Unavailable: {record['path']} ({record['error']})", 120))
    return "\n".join(lines)


def rating_text(score):
    value = score["value"]
    label = score.get("reason", "not enough data") if value is None else f"{value:.1f}/100"
    counts = f"{score['numerator']:g}/{score['denominator']}; n={score['samples']}"
    if score.get("reason"):
        history = (f"{score['review_rounds']} review rounds" if "review_rounds" in score
                   else f"{score['candidates']} candidates")
        counts += f"; {score['tasks']} tasks; {history}"
    return f"{label} ({counts})"


def format_recommendations(result, kind, role):
    lines = [f"Recommendations for {kind} — {role} (advice only)"]
    rows = [row for row in result["rows"] if row["kind"] == kind and row["role"] == role]
    scored = [(row, rating(row)) for row in rows]
    ranked = [(row, score) for row, score in scored if not score.get("reason")]
    history = [(row, score) for row, score in scored if score.get("reason")]
    ranked.sort(key=lambda pair: (pair[1]["value"] is None, -(pair[1]["value"] or 0)))
    if not any(score["value"] is not None for _, score in ranked):
        lines.append("not enough data to rank entities")
    def describe(row, score):
        return (f"{entity_name(row['entity'])}: {rating_text(score)}; "
                f"failed launches {row['failed_launches']}/{row['launch_outcomes']}")

    lines.extend(describe(row, score) for row, score in ranked)
    if history:
        lines.append("Unranked history:")
        lines.extend(describe(row, score) for row, score in history)
    for record in result["unavailable"]:
        lines.append(f"Unavailable: {record['path']}")
    return "\n".join(lines)


def task_rating_detail(task, events, complete):
    launches, claims, contributors, rounds, _ = observations(events)
    launched_attempts = {attempt for (attempt, _), launch in launches.items() if launch["role"] == "worker"}
    legacy = [claim for attempt, claim in claims.items() if attempt not in launched_attempts]
    legacy += [record | {"worker": name} for (_, name), record in contributors.items()]
    rejects = sum(review["verdict"] == "reject" for review in rounds)
    return {"kinds": task.get("kinds", []), "launches": list(launches.values()), "reviews": rounds,
            "claims": legacy, "fix_rounds": rejects if complete else None, "recorded_rejects": rejects}


def board_performance(catalog, run_id, scope):
    """Project cohort from the same catalog as the tabs, with details for one run."""
    description = catalog.poll_snapshot()
    current = next((run for run in description["runs"] if run["id"] == run_id), None)
    if current is None:
        raise ValueError("Unknown run")
    overall, kinds, details, unavailable = {}, {}, {}, []
    runs_read = 0
    selected = [run for run in description["runs"] if run["id"] == run_id or
                (scope == "project" and run["project_group"]["id"] == current["project_group"]["id"])]
    paths = catalog.resolve_many(run["id"] for run in selected)
    for run in selected:
        path = paths.get(run["id"])
        try:
            if path is None:
                raise ValueError("Unavailable run")
            state = read_run(path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unavailable.append(run["name"])
            continue
        runs_read += 1
        for task, events in task_records(state["events"]):
            ident = task["id"]
            ref = {"run": run["id"], "run_name": run["name"], "task": ident,
                   "task_name": task.get("name") or ident, "result": state["tasks"][ident]["status"]}
            complete = accumulate(overall, task, events, "entity", ref)
            accumulate(kinds, task, events, "kind", ref)
            if run["id"] == run_id:
                details[ident] = task_rating_detail(task, events, complete)

    for detail in details.values():
        for role, records in (("worker", detail["claims"]), ("reviewer", detail["reviews"]),
                              (None, detail["launches"])):
            for record in records:
                key = (role or record["role"], entity(record))
                fallback = overall.get((*key, None))
                choices = []
                for kind in [record.get("kind")] if record.get("kind") else detail["kinds"] or [None]:
                    specific = kinds.get((*key, kind)) if kind else None
                    score = rating(specific) if specific else None
                    use_kind = score is not None and (score["value"] is not None or score.get("reason"))
                    choices.append({"kind": kind, "scope": "kind" if use_kind else "overall",
                                    "rating": score if use_kind else rating(fallback) if fallback else None,
                                    "kind_rating": score})
                record["ratings"] = choices
    return {"overall": finish_rows(overall), "by_kind": finish_rows(kinds), "details": details,
            "runs_read": runs_read, "unavailable": unavailable, "error": description["error"]}

