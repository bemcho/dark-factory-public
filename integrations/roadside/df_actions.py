"""Worker and read-only review actions for the opt-in df-flow controller."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace

from dark_factory import approvals
from dark_factory.promotion import _git as _read_git, _git_layout, _require_quiet
from dark_factory.state import GIT_COMMIT_ID, RunStore, require
from dark_factory.watch import BEAT_LATE, parse_time, process_alive, read_heartbeat
from dark_factory.work_queue import local_json
from df_common import HANDOFF_TIMEOUT_REASON
from df_launch_progress import CAPACITY as CODEX_CAPACITY
import df_heartbeat
import df_stage
import df_plan

HERE = Path(__file__).resolve().parent
launch_process = subprocess.Popen
PYTHON = os.environ.get("DF_PYTHON", "/usr/bin/python3")

MAX_ATTEMPTS = 3
SOL = "gpt-6.2-sol"
LUNA = "gpt-6-luna"
CAPACITY = re.compile(r"capacity|overloaded|rate.?limit|temporarily unavailable|\b(429|503)\b", re.I)
VERDICT = re.compile(r"(?m)^VERDICT: (PASS|REPAIR)$")
HANDOFF_TIMEOUT = 180
CHECKOUT_RETRY_DELAY = 15
CHECKOUT_RETRY_REASON = "source checkout busy; waiting for one automatic handoff retry"
MISSING_VERDICT = "review completed without a structured PASS or REPAIR verdict in "
REREVIEW_LABEL = "flow-evidence-review-"
REREVIEW_REASONS = {"worker exited without a new commit", "review requested repair; retry limit reached",
                    "attempt limit reached"}
CAPACITY_DIAGNOSTICS = ("error ", "turn.failed ", "reconnecting", "selected model is at capacity")


def _now():
    return int(time.time())


def _record(job, state):
    """Accept df-flow's full state and the older flat action-test shape."""
    jobs = state.get("jobs") if isinstance(state, dict) else None
    if isinstance(jobs, dict):
        record = jobs.get(job["name"])
        if not isinstance(record, dict):
            raise ValueError(f"missing df-flow state for {job['name']}")
        return record
    return state


def _attempt_name(job, attempt):
    return job["name"] if attempt == 1 else f"{job['name']}-retry-{attempt}"


def _paths(manifest, job, attempt):
    integration = Path(manifest["integration"])
    if not integration.is_absolute():
        raise ValueError("manifest integration must be an absolute checkout")
    if not integration.is_dir():
        raise ValueError(f"integration checkout is unavailable: {integration}")
    git_dir = Path(_git(integration, "rev-parse", "--git-dir"))
    common_dir = Path(_git(integration, "rev-parse", "--git-common-dir"))
    git_dir = (integration / git_dir).resolve() if not git_dir.is_absolute() else git_dir.resolve()
    common_dir = (integration / common_dir).resolve() if not common_dir.is_absolute() else common_dir.resolve()
    if git_dir == common_dir:
        raise ValueError(f"integration must be a linked checkout: {integration}")
    if not os.environ.get("DF_DOCS") or not os.environ.get("DF_WT"):
        raise ValueError("set DF_DOCS and DF_WT for df-flow")
    docs = Path(os.environ["DF_DOCS"]).resolve()
    wt = Path(os.environ["DF_WT"]).resolve()
    name = job.get("run_name") or _attempt_name(job, attempt)
    run = _existing_run(docs, name)
    return integration.resolve(), docs, wt, name, (run or docs / f"{date_today()}-{name}-factory")


def _existing_run(docs, name):
    runs = sorted(docs.glob(f"*-{name}-factory"))
    if len(runs) > 1:
        raise ValueError(f"ambiguous run folders for {name}: {runs}")
    return runs[0] if runs else None


def date_today():
    return datetime.now().astimezone().date().isoformat()


def _git(cwd, *args):
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {error}") from error
    return result.stdout.strip()


def _clean_revision(cwd, expected=None):
    try:
        cwd = Path(cwd).resolve(strict=True)
    except OSError as error:
        raise RuntimeError(f"worktree is unavailable: {cwd}: {error}") from error
    if _git(cwd, "status", "--porcelain", "--untracked-files=all"):
        raise RuntimeError(f"worktree is not clean: {cwd}")
    revision = _git(cwd, "rev-parse", "HEAD")
    if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
        raise RuntimeError(f"invalid pinned revision in {cwd}")
    if expected and revision != expected:
        raise RuntimeError(f"worktree revision changed: expected {expected}, found {revision}")
    return revision


def _events(run):
    path = Path(run) / "run" / "events.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise ValueError(f"invalid run journal: {path}")
    return records


def _launches(run, name):
    launches = {}
    attempt_id = f"{name}-attempt-1"
    for event in _events(run):
        launch = event.get("launch")
        if event.get("task_id") != name or event.get("attempt_id") != attempt_id or not isinstance(launch, dict):
            continue
        ident = launch.get("id")
        if not isinstance(ident, str) or not ident:
            continue
        current = launches.setdefault(ident, {"start": None, "end": None})
        current[launch.get("phase")] = event
    return list(launches.values())


def _run_exists(run):
    return (Path(run) / "run" / "events.json").is_file()


def _review_round(record, label):
    observed = record.get("label", "")
    if not isinstance(observed, str):
        return False
    if label:
        return observed in {label, label + "; OpenAI capacity fallback"}
    return not observed.startswith(REREVIEW_LABEL)


def _launch_result(run, name, role, label=""):
    matching = []
    for launch in _launches(run, name):
        event = launch["end"] or launch["start"]
        record = event.get("launch", {}) if event else {}
        if record.get("role") == role and (role != "reviewer" or _review_round(record, label)):
            if record.get("fallback_reason"):
                matching.append((None, None))
            else:
                matching.append((launch, record if launch["end"] else None))
    return matching[-1] if matching else (None, None)


def worker_capacity_stall(docs, name):
    """Return Codex capacity evidence, {} when resolved, or None when unavailable."""
    try:
        run = _existing_run(docs, name)
        if run is None:
            return None
        launch, result = _launch_result(run, name, "worker")
        if result is not None:
            return {}
        if not launch or not launch["start"]:
            return None
        start = launch["start"]["launch"]
        if start.get("runtime") != "codex":
            return {}
        attempt = f"{name}-attempt-1"
        beat = read_heartbeat(SimpleNamespace(root=run / "run"), attempt) or {}
        if (beat.get("launch_id") != start["id"] or beat.get("task_id") != name
                or beat.get("runtime") != "codex"):
            return None
        if beat.get("exit_code") is not None or beat.get("startup_error"):
            return {}
        pid = beat.get("pid")
        if type(pid) is not int or pid <= 0 or not process_alive(pid):
            return None
        log = Path(start.get("log", ""))
        if not log.is_absolute() or log.name != "events.jsonl":
            return None
        path = log.with_name("progress.json")
        if path.resolve() != path or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(4097)
        progress = json.loads(raw) if len(raw) <= 4096 else None
        if not isinstance(progress, dict) or progress.get("schema") != 1 or progress.get("runtime") != "codex":
            return None
        now = time.time()
        updated = progress.get("updated_at")
        if (type(updated) not in (int, float) or not 0 <= now - updated < BEAT_LATE
                or not 0 <= now - parse_time(beat["beat"]).timestamp() < BEAT_LATE):
            return None
        last = progress.get("last_progress_at")
        retry = progress.get("retry_reason")
        count = progress.get("retry_count")
        stalled = progress.get("stalled")
        if type(stalled) is not bool or type(count) is not int or count < 0:
            return None
        if last is not None and (type(last) not in (int, float) or not 0 < last <= updated
                                 or not isinstance(progress.get("last_progress"), dict)):
            return None
        # A work item can contain capacity-related text. Use only a diagnostic from the tracker.
        if (last is None or not stalled or not count or not isinstance(retry, str)
                or not retry.lower().startswith(CAPACITY_DIAGNOSTICS) or not CODEX_CAPACITY.search(retry)):
            return {}
        return {"launch_id": start["id"], "last_progress_at": last}
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, OverflowError):
        return None


def _succeeded(result):
    if not result or result.get("outcome") != "exited":
        return False
    code = result.get("returncode", result.get("exit_code"))
    return type(code) is int and code == 0


def _read_only_review(launch, result, label):
    start = launch["start"]["launch"] if launch and launch["start"] else {}
    return (_succeeded(result) and result.get("sandbox") == start.get("sandbox") == "read-only"
            and result.get("label", "") == start.get("label", "")
            and start.get("role") == "reviewer" and _review_round(start, label))


def _launch_text(run, event):
    launch = event.get("launch", {})
    paths = [launch.get("log"), launch.get("report")]
    for path in [Path(item) for item in paths if isinstance(item, str)]:
        for candidate in (path, path.parent / "supervisor.log", path.parent / "systemd.log"):
            try:
                yield candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _capacity_failure(run, event):
    message = str(event.get("message", ""))
    launch = event.get("launch", {})
    code = launch.get("returncode", launch.get("exit_code"))
    return code in (429, 503) or CAPACITY.search(message) is not None or any(
        CAPACITY.search(text) for text in _launch_text(run, event))


def _worker_command(manifest, job, name, model, brief=None):
    effort = "high" if model == LUNA else job.get("worker_effort", "high")
    runtime = job.get("worker_runtime", "codex")
    command = [PYTHON, str(HERE / "df-task"), name, f"--runtime={runtime}", f"--model={model}", f"--effort={effort}",
               f"--group={manifest['group']}", f"--flow-job={job['name']}"]
    command.extend(f"--{key}={brief if key == 'brief' and brief else job[key]}"
                   for key in ("cwd", "brief", "destination", "target", "outcome"))
    command += ["--check=review", "--detach"]
    if runtime == "codex" and manifest.get("openai_capacity_fallback") is True:
        command.append("--openai-capacity-fallback")
    return command


def worker_environment():
    return os.environ.copy() | {"DF_FACTORY": str(HERE.parents[1]), "DF_PYTHON": PYTHON,
                                "PYTHONDONTWRITEBYTECODE": "1"}


def worker_merge_bases(cwd, target):
    bases = _read_git(cwd, "merge-base", "--all", "HEAD", f"refs/heads/{target}").splitlines()
    if not bases or len(set(bases)) != len(bases) or not all(map(GIT_COMMIT_ID.fullmatch, bases)):
        raise ValueError("invalid worker merge-base evidence")
    return sorted(bases)


def ambiguous_worker_base(branch, target):
    return f"{branch!r} and {target!r} must have one unambiguous merge base"


def _review_brief(run, job, revision, receipt, worker_proof, *, label, feedback):
    brief = Path(run) / (f"{label}.md" if label else "flow-review.md")
    previous = (f"Prior reviewer feedback is at {feedback}. Reassess it independently on this same revision.\n"
                if feedback else "")
    try:
        brief.write_text(
            f"Review the committed worker result for {job['name']} at exact revision {revision}.\n"
            f"Read the task brief at {job['brief']} and inspect the linked worktree at {Path(job['cwd']).resolve()}.\n"
            f"Worker handoff and proof references are at {worker_proof}. Follow any proof links in the handoff.\n"
            "The controller verified the following completed PWQ receipt. Use this result if the worker report "
            "still describes the same check as pending.\n"
            f"```json\n{json.dumps(receipt, indent=2)}\n```\n"
            "Credit only what the recorded check commands covered. Test-target compilation alone is static evidence.\n"
            "After review PASS, the controller stages the candidate on the integration branch and runs the "
            "configured integration phases on the merged revision. Integration tests and other post-merge "
            "evidence are expected at that stage. Do not demand them for this review or block solely because "
            "they are deferred. Run branch tests only if explicitly allowed by the task or flow, using the "
            "required queue and sandbox. Report sandbox limits and judge the evidence required at this stage. "
            "Review the diff and the test assertions independently.\n"
            f"{previous}"
            "Do not edit files, change branches, or add project directories to the sandbox. Check correctness, regressions, "
            "and whether the requested outcome is met.\n"
            "Use REPAIR for a material issue or missing evidence required at the branch review stage.\n"
            "End your response with exactly one standalone verdict line. Copy only one of the two lines below. "
            "Start at column one, with no Markdown, bullets, surrounding text or trailing punctuation.\n"
            "VERDICT: PASS\n"
            "VERDICT: REPAIR\n",
            encoding="utf-8")
    except OSError as error:
        raise RuntimeError(f"could not write review brief {brief}: {error}") from error
    return brief


def _repair_brief(run, job, state):
    brief = Path(os.environ["DF_WT"]) / "reports" / (
        f"flow-repair-{state.get('run_name', job['name'])}-attempt{state.get('attempt', 0) + 1}.md")
    feedback = []
    if state.get("reason") == "finish-draft":
        feedback.append("Inspect the previous worker’s uncommitted draft against the brief. "
                        "Complete and commit only the reviewed task files. Preserve unrelated work.")
    prior_name = state.get("run_name", job["name"])
    prior_runs = sorted(Path(os.environ["DF_DOCS"]).glob(f"*-{prior_name}-factory"))
    prior_run = prior_runs[-1] if prior_runs else run
    reviewer, result = _launch_result(prior_run, prior_name, "reviewer")
    if reviewer and result:
        report = result.get("report")
        if isinstance(report, str):
            try:
                feedback.append(Path(report).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    for key in ("feedback", "check_evidence", "checks", "job_id", "reason"):
        value = state.get(key)
        if value:
            feedback.append(f"{key}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    try:
        data = Path(job["brief"]).read_bytes()
        if job.get("plan_recovery"):
            df_plan.check_brief(job, data)
        if df_plan.pending(state):
            feedback.append(df_plan.instructions(job, state))
        original = data.decode("utf-8")
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(original + "\n\nRepair feedback and check evidence:\n" +
                         ("\n\n".join(feedback) if feedback else state.get("reason", "Review requested repair.")) + "\n",
                         encoding="utf-8")
    except OSError as error:
        raise RuntimeError(f"could not write repair brief {brief}: {error}") from error
    return brief


def draft_revision(job, state):
    cwd = Path(job["cwd"])
    revision = _git(cwd, "rev-parse", "HEAD")
    if not (cwd / ".git").is_file() or revision != state["revision"]:
        raise RuntimeError("draft requires its original linked checkout and revision")
    status = _git(cwd, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
    for line in status.rstrip("\0").split("\0"):
        code, _, path = line.lstrip().partition(" ")
        if code not in {"M", "??"} or path not in job.get("paths", []):
            raise RuntimeError("draft contains changes outside the approved files or unsupported status")
    if _git(cwd, "diff", "--cached", "--name-only"):
        raise RuntimeError("draft contains staged changes")
    return revision


def check_worker_retry(manifest, job, state):
    """Prove that the authorized attempt stopped on its original clean checkout."""
    attempt = state["attempt"]
    if (manifest.get("retry_workers", {}).get(job["name"]) != attempt
            or not 0 < attempt < manifest["max_attempts"] or state.get("feedback")):
        raise RuntimeError("an unchanged worker retry needs exact prior attempt authorization")
    name = state.get("run_name")
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)
            or name not in (_attempt_name(job, attempt), job.get("run_name"))):
        raise RuntimeError("worker retry requires the original run journal")
    *_, name, run = _paths(manifest, job | {"run_name": name}, attempt)
    if not _run_exists(run):
        raise RuntimeError("worker retry requires the original run journal")
    journal = RunStore(run / "run").snapshot()
    task = journal["tasks"].get(name, {}).get("spec", {})
    delivery = task.get("delivery", {})
    checkout = Path(job["cwd"])
    git_dir, common_dir = _git_layout(checkout)
    branch = _git(checkout, "branch", "--show-current")
    group = journal["project"].get("project_group", {}).get("id")
    if (git_dir == common_dir or task.get("workspace") != str(checkout)
            or delivery.get("source") != str(checkout) or group != manifest["group"]
            or not branch or delivery.get("branch") != branch or delivery.get("target_branch") != job["target"]):
        raise RuntimeError("worker retry requires the original linked checkout, branch and flow")
    launch, result = _launch_result(run, name, "worker")
    if (not _succeeded(result) or not launch["start"]
            or any(item["start"] and not item["end"] for item in _launches(run, name))):
        raise RuntimeError("worker retry requires a confirmed exit and no outstanding launches")
    revision = state["revision"]
    if not GIT_COMMIT_ID.fullmatch(revision):
        raise RuntimeError("worker retry requires a pinned original revision")
    _require_quiet(checkout)
    return _clean_revision(checkout, revision), branch


def admission_pin(manifest, job, evidence):
    """Match the original, still-current owner decision before first dispatch."""
    project, ident = evidence["project"], evidence["approval"]
    channel, lane = df_heartbeat.channel_address(manifest["group"], manifest)
    require(channel == project and job.get("line", lane) == lane,
            "approval project and lane must match the flow")
    decisions = [item for item in approvals.listing(project, include_closed=True)
                 if item["job"] == job["name"] and item["lane"] == lane]
    require(decisions and decisions[-1]["id"] == ident and decisions[-1]["status"] == "approved",
            "current owner approval for this job and lane is required")
    refs = re.findall(r"\bDF approval ([0-9a-f]{8,32})\b", job["outcome"])
    require(len(refs) == 1 and [item["id"] for item in decisions if item["id"].startswith(refs[0])] == [ident],
            "saved assignment must identify this exact DF approval")
    receipt = decisions[-1]
    require(hashlib.sha256(Path(job["brief"]).read_bytes()).hexdigest() == evidence["brief_sha256"],
            "worker brief changed after admission recovery")
    require(receipt["decided"] and int(receipt["decided"]) <= evidence["blocked_at"]
            and sorted(job.get("paths", [])) == receipt["paths"] == sorted(job.get("write_scope", [])),
            "approval must predate the block and cover exactly the saved paths and write scope")
    source = Path(job["cwd"])
    branch = _read_git(source, "branch", "--show-current")
    require(branch and branch != job["target"]
            and evidence["blocked_reason"] == ambiguous_worker_base(branch, job["target"]),
            "expected the original ambiguous merge base rejection on this branch")
    revision = _clean_revision(source, receipt["revision"])
    require(worker_merge_bases(source, job["target"]) == [revision],
            "expected one merge base at the approved task revision")
    return revision, branch


def _start_worker(manifest, job, state, attempt, reason=""):
    if job.get("approved") is not True:
        raise ValueError(f"job {job['name']} is not explicitly approved")
    retry_worker = reason == "retry-worker"
    run_job = job | {"run_name": _attempt_name(job, attempt)} if retry_worker else job
    integration, _docs, _wt, name, run = _paths(manifest, run_job, attempt)
    readmit = attempt == 1 and "admission_recovery" in state
    if readmit:
        revision, branch = admission_pin(manifest, job, state["admission_recovery"])
        require(revision == state["revision"], "recovered worker revision changed")
    elif retry_worker:
        revision, branch = check_worker_retry(manifest, job, state)
    elif reason == "finish-draft":
        if manifest.get("finish_drafts", {}).get(job["name"]) != state["attempt"]:
            raise RuntimeError("draft recovery authorization changed")
        revision = draft_revision(job, state)
        manifest = manifest | {"openai_capacity_fallback": False}
    else:
        pinned = state.get("phase") == "repair" or "checkout_retry_at" in state
        revision = _clean_revision(job["cwd"], state.get("revision") if pinned else None)
    origin = {}
    if job.get("plan_recovery"):
        origin["plan_origin"] = df_plan.checkout(manifest, job, state, revision)
    if df_plan.pending(state):
        target = state["plan_repair"].get("integration")
        if target and _read_git(Path(manifest["integration"]), "rev-parse", "HEAD") != target:
            raise RuntimeError("plan conflict target changed")
        manifest = manifest | {"openai_capacity_fallback": False}
    if (run.exists() or run.is_symlink()) and (
            readmit or retry_worker or origin or "checkout_retry_at" in state or not _run_exists(run)):
        raise RuntimeError(f"incomplete run reservation; inspect before retrying: {run}")
    if _run_exists(run):
        # A previous tick may have started df-task and stopped before saving state.
        return {"phase": "working", "reason": "adopted existing worker run", "attempt": attempt,
                "updated": _now(), "revision": revision, "run_name": name}
    if len(worker_merge_bases(Path(job["cwd"]), job["target"])) > 1:
        branch = _read_git(Path(job["cwd"]), "branch", "--show-current")
        raise ValueError(ambiguous_worker_base(branch, job["target"]))
    model = job.get("worker_model", SOL)
    if reason == "capacity-failover" and model == SOL:
        model = LUNA
    brief = _repair_brief(run, job, state) if state.get("phase") == "repair" and not retry_worker else None
    command = _worker_command(manifest, job, name, model, brief)
    if origin:
        branch = origin["plan_origin"]["branch"]
    if readmit or retry_worker or origin:
        command.extend((f"--expected-head={revision}", f"--expected-branch={branch}"))
    handoff = {}
    if directory := manifest.get("_handoff_state_dir"):
        ident = os.urandom(16).hex()
        command.append(f"--handoff-result={Path(directory) / f'handoff-{ident}.json'}")
        handoff["handoff_result_id"] = ident
    try:
        launch_process(command, cwd=integration,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       start_new_session=True, env=worker_environment())
    except OSError as error:
        raise RuntimeError(f"could not start df-task for {name}: {error}") from error
    return {"phase": "working", "reason": "", "attempt": attempt, "updated": _now(), "revision": revision,
            "run_name": name, **handoff, **origin}


def _handoff_rejection(manifest, state, name):
    directory, ident = manifest.get("_handoff_state_dir"), state.get("handoff_result_id")
    if not directory or not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident):
        return None
    receipt = local_json(Path(directory) / f"handoff-{ident}.json")
    if (receipt and receipt.get("name") == name
            and receipt.get("outcome") == "rejected-before-reservation" and isinstance(receipt.get("reason"), str)):
        reason = " ".join(receipt["reason"].split())
        if reason:
            return reason, receipt.get("code") == "source-checkout-busy"
    return None


def _rereview_label(state):
    return (f"{REREVIEW_LABEL}{state['attempt']}"
            if state.get("rereviewed_attempt") == state["attempt"] else "")


def _feedback_review(run, name, feedback):
    """Find the review that supplied the saved feedback, even after a separate pair review."""
    matches = []
    for launch in _launches(run, name):
        end = launch["end"]
        if not end:
            continue
        record = end["launch"]
        if record.get("role") != "reviewer" or record.get("fallback_reason") or not _review_round(record, ""):
            continue
        if any(str(path) == feedback for path in _review_reports(end, record)):
            matches.append((launch, record))
    if len(matches) != 1:
        raise RuntimeError("evidence re-review requires one prior review matching the saved feedback")
    return matches[0]


def _review_evidence(manifest, job, state, name, run, label):
    revision = state["revision"]
    checkout = Path(job["cwd"]).resolve()
    if not revision:
        raise RuntimeError("review requires a pinned candidate revision")
    _clean_revision(checkout, revision)
    if not _run_exists(run):
        raise RuntimeError(f"worker run disappeared before review: {run}")
    check_name, check_run, feedback = name, run, None
    if label:
        manifest = manifest | {"pwq": str(df_stage.canonical_pwq(manifest))}
        reason = state.get("rereview_reason")
        malformed = reason == f"{MISSING_VERDICT}{run}"
        if not (checkout / ".git").is_file() or (not malformed and reason not in REREVIEW_REASONS):
            raise RuntimeError("evidence re-review requires the original linked checkout and a review blocker")
        # A no-change repair has its own run. The receipt and rejection still
        # belong to the run that produced and checked the unchanged candidate.
        if reason == "worker exited without a new commit":
            attempt = state["attempt"]
            if attempt < 2 or not state.get("feedback"):
                raise RuntimeError("evidence re-review requires prior review feedback")
            check_name = state.get("feedback_run") or (
                job["name"] if attempt == 2 else f"{job['name']}-retry-{attempt - 1}")
            if check_name == name:
                raise RuntimeError("unchanged repair and original candidate must have distinct runs")
            *_, check_name, check_run = _paths(manifest, job | {"run_name": check_name}, attempt)
            _, repair_result = _launch_result(run, name, "worker")
            if not _succeeded(repair_result):
                raise RuntimeError("unchanged repair has no confirmed successful worker exit")
        for folder, task in {(check_run, check_name), (run, name)}:
            if any(item["start"] and not item["end"] for item in _launches(folder, task)):
                raise RuntimeError("evidence re-review requires all prior launches to have ended")
        if not malformed and state.get("feedback"):
            prior, result = _feedback_review(check_run, check_name, state["feedback"])
        else:
            prior, result = _launch_result(check_run, check_name, "reviewer")
        if not _read_only_review(prior, result, ""):
            raise RuntimeError("evidence re-review requires a completed prior read-only review")
        if malformed:
            report = result.get("report")
            if not isinstance(report, str) or not Path(report).is_file():
                raise RuntimeError("no original review report")
            content = Path(report).read_text(errors="replace")
            if content.count("VERDICT:") != 1 or not re.search(r"(?:^|\s)\*\*VERDICT: PASS\*\*\s*\Z", content):
                raise RuntimeError("expected exactly one final bold PASS in the original report")
            # Leave the malformed result out of the fresh review brief.
        else:
            verdict, feedback, content = _review_verdict(check_run, prior["end"], result)
            if (verdict != "REPAIR" or not re.sub(r"(?:\*\*)?VERDICT: REPAIR(?:\*\*)?", "", content).strip()
                    or (state.get("feedback") and state["feedback"] != str(feedback))):
                raise RuntimeError("evidence re-review requires matching REPAIR feedback")

    receipt = df_stage.candidate_check(manifest, state, checkout, check_run, check_name)
    summary = df_stage.candidate_check_summary(manifest, receipt, check_name)
    _, worker = _launch_result(check_run, check_name, "worker")
    proof = (worker.get("report") or worker.get("log")) if worker else None
    return summary, proof or str(check_run / "run" / "events.json"), feedback


def check_rereview(manifest, job, state):
    attempt = state["attempt"]
    run_job = job | {"run_name": state["run_name"]} if state.get("run_name") else job
    *_, name, run = _paths(manifest, run_job, attempt)
    _review_evidence(manifest, job, state | {"rereview_reason": state["reason"]}, name, run,
                     f"{REREVIEW_LABEL}{attempt}")


def _start_review(manifest, job, state, attempt):
    integration, _docs, wt, name, run = _paths(manifest, job, attempt)
    label = _rereview_label(state)
    if label and manifest.get("rereview_candidates", {}).get(job["name"]) != attempt:
        raise RuntimeError("evidence re-review authorization changed before launch")
    receipt, worker_proof, feedback = _review_evidence(manifest, job, state, name, run, label)
    revision = state["revision"]
    launches = _launches(run, name)
    pending = any(item["start"] and not item["end"] and item["start"]["launch"].get("role") == "reviewer"
                  and _review_round(item["start"]["launch"], label) for item in launches)
    if label:
        for item in launches:
            events = (item["start"], item["end"])
            if any(event and event["launch"].get("role") == "reviewer"
                   and _review_round(event["launch"], label) for event in events):
                raise RuntimeError("evidence re-review already has a launch for this attempt")
    elif pending or _launch_result(run, name, "reviewer")[0]:
        reason = "adopted existing reviewer launch" if pending else "review result pending parse"
        return {"phase": "reviewing", "reason": reason, "attempt": attempt,
                "updated": _now(), "revision": revision, "run_name": name}
    brief = _review_brief(run, job, revision, receipt, worker_proof, label=label, feedback=feedback)
    log_path = Path(run) / "flow-review-launch.log"
    model, effort = job.get("reviewer_model", LUNA), job.get("reviewer_effort", "high")
    runtime = job.get("reviewer_runtime", "codex")
    command = [PYTHON, str(HERE / "df-launch"), name, f"--runtime={runtime}", f"--model={model}", f"--effort={effort}",
               "--role=reviewer", "--sandbox=read-only", "--attempt=1", f"--brief={brief}",
               f"--cwd={Path(job['cwd']).resolve()}", f"--add-dir={wt / 'reports'}"]
    if runtime == "claude":
        command.append("--reply-only")
    if label:
        command.append(f"--label={label}")
    if runtime == "codex" and manifest.get("openai_capacity_fallback") is True:
        command.append("--openai-capacity-fallback")
    env = os.environ.copy() | {"DF_FACTORY": str(HERE.parents[1]), "DF_PYTHON": PYTHON,
                               "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        with log_path.open("ab") as log:
            launch_process(command, cwd=integration, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                           start_new_session=True, env=env)
    except OSError as error:
        raise RuntimeError(f"could not start df-launch reviewer for {name}: {error}") from error
    return {"phase": "reviewing", "reason": "", "attempt": attempt, "updated": _now(),
            "revision": revision, "run_name": name}


def _review_reports(event, record):
    report = record.get("report")
    candidates = [Path(report)] if isinstance(report, str) else []
    launch = event.get("launch", {})
    log = launch.get("log")
    if isinstance(log, str):
        candidates.append(Path(log).parent / "result.md")
    return candidates


def _review_verdict(run, event, record):
    for candidate in _review_reports(event, record):
        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # A formatted rejection is safe to route to repair. Never relax PASS.
        if (content.count("VERDICT:") == 1 and
                re.search(r"(?:^|\s)(?:VERDICT: REPAIR|\*\*VERDICT: REPAIR\*\*)\s*\Z", content)):
            return "REPAIR", candidate, content
        matches = VERDICT.findall(content)
        if len(matches) == 1 and content.count("VERDICT:") == 1:
            return matches[0], candidate, content
        if matches:
            raise ValueError(f"review must contain exactly one structured verdict: {candidate}")
    raise ValueError(f"{MISSING_VERDICT}{run}")


def advance(manifest, job, state):
    """Advance a job once; return only fields to merge into its persisted state."""
    state = _record(job, state)
    if state.get("run_name") and (state.get("phase") not in {"ready", "repair"}
                                   or state.get("phase") == "ready" and (
                                       state.get("attempt", 0) == 0 or "checkout_retry_at" in state)):
        job = job | {"run_name": state["run_name"]}
    phase = state.get("phase", "ready")
    attempt = state.get("attempt", 0)
    if type(attempt) is not int or attempt < 0:
        raise ValueError("job attempt must be a non-negative integer")
    if phase == "blocked":
        return {}
    if phase in ("ready", "repair"):
        next_attempt = max(1, attempt) if phase == "ready" else attempt + 1
        if not df_plan.pending(state) and (next_attempt > MAX_ATTEMPTS or state.get("plan_repair")):
            return {"phase": "blocked", "reason": "worker retry limit reached", "updated": _now(),
                    "attempt": attempt}
        return _start_worker(manifest, job, state, next_attempt,
                             state.get("reason", "") if phase in {"ready", "repair"} else "")

    integration, _docs, _wt, name, run = _paths(manifest, job, attempt)
    if not _run_exists(run):
        if (phase == "working" and not (run.exists() or run.is_symlink())
                and (rejection := _handoff_rejection(manifest, state, name))):
            reason, checkout_busy = rejection
            if checkout_busy and attempt == 1 and "checkout_retry_at" not in state:
                return {"phase": "ready", "reason": CHECKOUT_RETRY_REASON,
                        "checkout_retry_at": _now() + CHECKOUT_RETRY_DELAY}
            return {"phase": "blocked", "reason": f"worker handoff rejected before reservation: {reason}",
                    "updated": _now(), "attempt": attempt}
        if _now() - int(state.get("updated", _now())) < HANDOFF_TIMEOUT:
            return {}
        next_phase = "blocked"
        return {"phase": next_phase, "reason": HANDOFF_TIMEOUT_REASON,
                "updated": _now(), "attempt": attempt}
    if phase == "working":
        launch, result = _launch_result(run, name, "worker")
        if result is None:
            if launch is None and _now() - int(state.get("updated", _now())) >= HANDOFF_TIMEOUT:
                next_phase = "blocked"
                return {"phase": next_phase, "reason": "worker launch timed out without an end event",
                        "updated": _now(), "attempt": attempt}
            return {}
        if state.get("plan_repair") and (result.get("outcome") != "exited"
                                         or result.get("returncode", result.get("exit_code", 1)) != 0):
            return {"phase": "blocked", "reason": "plan recovery worker failed", "updated": _now()}
        if result.get("outcome") == "did-not-start" and _capacity_failure(run, launch["end"]):
            if result.get("model") == SOL and attempt < MAX_ATTEMPTS:
                return {"phase": "ready", "reason": "capacity-failover", "updated": _now(),
                        "attempt": attempt + 1, "revision": state.get("revision", "")}
            if attempt >= MAX_ATTEMPTS:
                return {"phase": "blocked", "reason": "worker capacity unavailable; retry limit reached",
                        "updated": _now(), "attempt": attempt}
        if result.get("outcome") != "exited" or result.get("returncode", result.get("exit_code", 1)) != 0:
            if attempt >= MAX_ATTEMPTS or result.get("runtime") == "claude-api":
                return {"phase": "blocked", "reason": "worker failed; automatic retries stopped", "updated": _now(),
                        "attempt": attempt}
            return {"phase": "repair", "reason": "worker launch failed", "updated": _now(), "attempt": attempt,
                    "revision": state.get("revision", "")}
        try:
            revision = _clean_revision(job["cwd"])
            if job.get("plan_recovery"):
                df_plan.checkout(manifest, job, state, revision)
        except (OSError, RuntimeError, ValueError) as error:
            # The worker exit is confirmed even if its checkout disappeared.
            return {"phase": "blocked", "reason": str(error), "updated": _now()}
        if revision == state.get("revision"):
            return {"phase": "blocked", "reason": "worker exited without a new commit", "updated": _now()}
        return {"phase": "check", "reason": "", "updated": _now(), "attempt": attempt, "revision": revision,
                "run_name": name, "feedback": "", "feedback_run": "", "job_id": ""}
    if phase == "review":
        if state.get("plan_repair"):
            manifest = manifest | {"openai_capacity_fallback": False}
        return _start_review(manifest, job, state, attempt)
    if phase == "reviewing":
        label = _rereview_label(state)
        launch, result = _launch_result(run, name, "reviewer", label)
        if result is None:
            if launch is None and _now() - int(state.get("updated", _now())) >= HANDOFF_TIMEOUT:
                return {"phase": "blocked", "reason": "reviewer handoff timed out before journal start",
                        "updated": _now(), "attempt": attempt}
            return {}
        if not (_read_only_review(launch, result, label) if label else _succeeded(result)):
            return {"phase": "blocked", "reason": "read-only review launch failed", "updated": _now(),
                    "attempt": attempt}
        revision = _clean_revision(job["cwd"], state.get("revision"))
        verdict, feedback, _ = _review_verdict(run, launch["end"], result)
        if verdict == "PASS":
            _review_evidence(manifest, job, state, name, run, label)
            return {"phase": "stage", "reason": "review PASS", "updated": _now(), "attempt": attempt,
                    "revision": revision, "run_name": name}
        limit = bool(state.get("plan_repair")) or attempt >= manifest.get("max_attempts", MAX_ATTEMPTS)
        reason = ("evidence re-review requested repair" if label else
                  "review requested repair; retry limit reached" if limit else "review requested repair")
        return {"phase": "blocked" if label or limit else "repair", "reason": reason, "updated": _now(),
                "attempt": attempt, "revision": revision, "run_name": name,
                "feedback": str(feedback), "feedback_run": name}
    raise ValueError(f"unsupported df-actions phase: {phase}")
