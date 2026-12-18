"""What the df-* helpers share: where things are, and how a run folder is read and written.

Every location has an environment override, so the helpers serve another checkout or another project:

    DF_FACTORY  this repository (default: the checkout these files are in)
    DF_GAME     the project's main checkout (default: the Roadside-Picnic checkout)
    DF_WT       the folder of task worktrees, with `briefs/` and `reports/` beside them
    DF_DOCS     the folder of run folders, each `<date>-<NAME>-factory/{project.json,handoffs/,run/}`
    DF_PYTHON   a Python 3.11 or newer (default: /usr/bin/python3, since an old shell can put an older one first)
"""
import os
import fcntl
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

HOME = Path.home()
FACTORY = Path(os.environ.get("DF_FACTORY", Path(__file__).resolve().parents[2]))
GAME = Path(os.environ.get("DF_GAME", HOME / "Projects/roadside"))
WT = Path(os.environ.get("DF_WT", HOME / ".local/share/dark-factory/worktrees"))
DOCS = Path(os.environ.get("DF_DOCS", HOME / ".local/share/dark-factory/projects/roadside/reviews"))
PY = os.environ.get("DF_PYTHON") or ("/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK) else sys.executable)
DEFAULT_AGENT_CAP = 12
HANDOFF_TIMEOUT_REASON = "worker handoff timed out before journal start"


def run_folder(name):
    """The newest run folder for NAME (a task may be restarted on another day)."""
    folders = sorted(DOCS.glob(f"*-{name}-factory"))
    if not folders:
        sys.exit(f"no run folder for {name} under {DOCS}")
    return folders[-1]


def factory(folder, *args):
    """Run the factory CLI on the run in `folder`; the caller reads the return code."""
    # errors="replace": undecodable output must not raise before the outcome is judged.
    return subprocess.run([PY, "-m", "dark_factory", "--run-dir", str(folder / "run"), *args], cwd=FACTORY,
                          text=True, errors="replace", capture_output=True)


# Lock order for every path that takes more than one of these, counting the locks of a subprocess it waits for:
#
#   1. the source checkout       df_stage.staging_lock, df-task
#   2. the run's record lock     handoffs/.record.lock, below
#   3. the run catalog           dark_factory.registry.RunRegistry.locked
#   4. the flow state            df_flow.flow_state_lock
#   5. the run's own journal     delivery.lock, then events.lock, in dark_factory
#
# `record` takes 2, and its subprocess takes 3 and 5 for a claim, a launch start or a rebase. `record_in_process`
# takes 2, so its `append` can take 3, 4 and 5. Never call either while holding 3 or 4. A path that needs an
# earlier lock later must not wait for it (LOCK_NB).
@contextmanager
def numbered_handoff(folder, label, event):
    """Yield the next numbered handoff for recording. It stays temporary unless the caller succeeds."""
    handoffs = folder / "handoffs"
    # Serialize numbering and recording across helpers.
    with (handoffs / ".record.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = sorted(handoffs.glob("*.json.tmp"))
        for leftover in pending:
            print(f"{leftover} not confirmed in the journal: compare with the journal, then rename it or record it",
                  file=sys.stderr)
        numbers = [int(m.group(1)) for p in [*handoffs.glob("*.json"), *pending]
                   if (m := re.match(r"(\d+)-", p.name))]
        path = handoffs / f"{max(numbers, default=0) + 1:02d}-{label}.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(event, indent=2) + "\n")
        yield temporary
        temporary.rename(path)
        print(f"{path.name} recorded in {folder.name}")


def record_in_process(folder, label, event, append):
    """Record the next numbered handoff through `append`. Any failure is a ValueError that says what became of it."""
    with numbered_handoff(folder, label, event) as temporary:
        try:
            append(event)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            temporary.unlink()  # Refused, as `dark_factory record` reports these.
            raise ValueError(f"{label}: record failed: {described(error)}") from error
        except Exception as error:
            raise ValueError(f"{label}: record failed, event retained at {temporary}: {described(error)}") from error


def described(error):
    """The message of an error we raise ourselves, or the type as well when the message alone says nothing."""
    return str(error) if isinstance(error, (OSError, RuntimeError, ValueError)) else repr(error)


def record(folder, label, event):
    """Record the next numbered handoff, retaining it if the outcome is uncertain."""
    with numbered_handoff(folder, label, event) as temporary:
        try:
            done = factory(folder, "record", str(temporary))
        except OSError as error:
            sys.exit(f"{label}: record failed, event retained at {temporary}: {error}")
        if done.returncode < 0:
            sys.exit(f"{label}: record failed, event retained at {temporary} (signal {-done.returncode}):\n"
                     f"{done.stdout}{done.stderr}")
        if done.returncode > 0:
            lines = [line for line in done.stderr.splitlines() if line.strip()]
            if (done.returncode == 1 and lines and lines[-1].startswith("dark_factory: ")
                    and "Traceback (most recent call last):" not in done.stderr):
                temporary.unlink()
                sys.exit(f"{label}: record failed:\n{done.stdout}{done.stderr}")
            sys.exit(f"{label}: record failed, event retained at {temporary}:\n{done.stdout}{done.stderr}")


def review_round(folder, task, attempt, verdict, *, completed=False, **metadata):
    """Bind a round to the latest reviewer launch, or an explicitly named one."""
    try:
        journal = json.loads((folder / "run" / "events.json").read_text())
    except FileNotFoundError:
        journal = []  # No launch metadata available; the record CLI still validates the run.
    launch_id = metadata.get("launch_id")
    # Never link a round to a launch known not to have started. Close-out
    # additionally requires a completed default reviewer launch.
    launches = {}
    started = set()
    for event in journal:
        record = event.get("launch")
        if (event.get("task_id") == task and event.get("attempt_id") == attempt
                and isinstance(record, dict) and record.get("role") == "reviewer"
                and isinstance(record.get("id"), str) and record["id"]
                and record.get("phase") in ("start", "end")):
            if record["phase"] == "start":
                started.add(record["id"])
            launches.setdefault(record["id"], {}).update(record)
    launch = next((record for record in reversed(list(launches.values()))
                   if record["id"] in started and record.get("outcome") != "did-not-start"
                   and (not completed or launch_id is not None or record.get("outcome") == "exited")
                   and (launch_id is None or record["id"] == launch_id)), {})
    if launch_id and not launch:
        sys.exit(f"unknown reviewer launch {launch_id}")
    if launch and metadata.get("model") is not None and metadata["model"] == launch.get("requested_model"):
        # The caller names the alias it launched with; the end record holds the exact model ID, which stays.
        metadata = {**metadata, "model": launch["model"]}
    if launch and any(metadata.get(key) is not None and metadata[key] != launch.get(key)
                      for key in ("runtime", "model", "reasoning_effort")):
        if launch_id:
            sys.exit(f"reviewer identity disagrees with launch {launch_id}")
        launch = {}  # An explicitly different reviewer is not this launch.
    result = {key: launch[key] for key in ("runtime", "model", "reasoning_effort") if key in launch}
    if launch:
        result["launch_id"] = launch["id"]
    result.update({key: value for key, value in metadata.items() if value is not None})
    return {"verdict": verdict, **result}
