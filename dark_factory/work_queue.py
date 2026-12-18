"""Optional durable handoff to the priority work queue (`integrations/roadside/pwq`; first named the Roadside queue).

Stored names keep the first name so earlier runs replay: the run's `roadside-queue/` folder and the
`roadside_queue` manifest key (accepted beside `work_queue`).
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .promotion import _git, _git_layout
from .state import require


OPERATIONS = {"check", "test", "gate", "build", "walk", "verify"}
TERMINAL = {"passed", "failed", "interrupted"}
STATES = TERMINAL | {"queued", "running", "walking"}
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
JOB_ID = re.compile(r"[a-f0-9]{32}")
JSON_LIMIT = 1024 * 1024
# Controller state retains the history of every job in the lane.
FLOW_STATE_LIMIT = 16 * JSON_LIMIT
MEDIA_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".mp4": "video/mp4"}


def queued_wait(job):
    """Expose the current queue admission reason without revealing raw logs."""
    if job.get("state") != "queued":
        return ""
    for key in ("wait_reason", "admission_wait"):
        reason = job.get(key)
        if isinstance(reason, str) and reason.isprintable():
            return reason[:240]
    return "waiting for queue admission (worker has not reported a reason)"


def enabled(snapshot):
    project = snapshot.get("project") or {}
    integrations = project.get("integrations")
    # `roadside_queue` is the key's first name; manifests of earlier runs carry it.
    return isinstance(integrations, dict) and (integrations.get("work_queue") is True
                                               or integrations.get("roadside_queue") is True)


def pin_task(snapshot, task_id, attempt_id):
    task = snapshot["tasks"].get(task_id)
    require(task is not None, f"Unknown task: {task_id}")
    require(task["status"] == "running" and task["writer_pending"]
            and task["current_attempt"] == attempt_id,
            "Queue submission requires the current running attempt")
    delivery = task["spec"]["delivery"]
    workspace = Path(task["attempts"][-1]["workspace"])
    require(delivery["adapter"] == "git" and str(workspace) == delivery["source"],
            "The work queue requires the claimed Git task workspace")
    git_dir, common = _git_layout(workspace)
    _, destination_common = _git_layout(Path(delivery["destination"]))
    require(git_dir != common and common == destination_common
            and _git(workspace, "branch", "--show-current") == delivery["branch"],
            "Queue candidate must be the claimed linked task worktree")
    require(not _git(workspace, "status", "--porcelain", "--untracked-files=all"),
            "Commit the candidate before queueing")
    return str(workspace), _git(workspace, "rev-parse", "HEAD"), str(common)


def local_json(path, *, limit=JSON_LIMIT):
    """Read only a bounded, canonical local JSON file, including incomplete writes."""
    try:
        if path.resolve() != path or not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            return None
        record = json.loads(data)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def durable_json(path, record, *, capture_stat=False):
    """Atomically publish JSON, optionally returning the pre-rename file stat."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(record, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            written = os.fstat(handle.fileno()) if capture_stat else None
            os.replace(temporary, path)
            sync_directory(path.parent)
            return written
        finally:
            temporary.unlink(missing_ok=True)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def retain_file(source, destination):
    """Copy a confirmed artifact privately, preserving its capture timestamp."""
    if destination.exists():
        return
    info = source.stat()
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            with source.open("rb") as original:
                shutil.copyfileobj(original, handle)
            handle.flush()
            os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.fsync(handle.fileno())
            os.replace(temporary, destination)
            sync_directory(destination.parent)
        finally:
            temporary.unlink(missing_ok=True)


def capture_details(path):
    if not path.is_absolute() or path.resolve() != path or not path.is_file():
        raise ValueError("Capture must be a canonical regular file")
    content_type = MEDIA_TYPES.get(path.suffix)
    info = path.stat()
    limit = 1024 ** 3 if path.suffix == ".mp4" else 16 * 1024 ** 2
    if not content_type or not 0 < info.st_size <= limit:
        raise ValueError("Unsupported or oversized capture")
    with path.open("rb") as handle:
        header = handle.read(12)
        valid = ((path.suffix == ".jpg" and header.startswith(b"\xff\xd8\xff"))
                 or (path.suffix == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
                 or (path.suffix == ".mp4" and header[4:8] == b"ftyp"))
        if not valid:
            raise ValueError("Capture content does not match its approved media type")
    return {"modified": str(info.st_mtime_ns),
            "captured_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
            "bytes": info.st_size, "content_type": content_type}


def file_hash(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class WorkQueue:
    """Factory request IDs are idempotent reservations, not queue job IDs."""

    def __init__(self, store, *, cli=None, queue_root=None):
        self.store = store
        self.root = store.root.resolve() / "roadside-queue"
        # The queue ships in this repository; WORK_QUEUE_CLI names another copy.
        self.cli = Path(cli or os.environ.get("WORK_QUEUE_CLI") or
                        Path(__file__).resolve().parent.parent / "queue/pwq")
        self.queue_root = Path(queue_root or Path.home() /
                               ".local/state/roadside-queue").resolve()

    @contextmanager
    def locked(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        require(self.root.resolve() == self.root, "Non-canonical queue request folder")
        with (self.root / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def directory(self, request_id):
        require(isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id),
                "Request ID must contain 1–64 letters, digits, hyphens or underscores")
        path = self.root / request_id
        require(path.resolve() == path, "Non-canonical queue request path")
        return path

    def environment(self):
        env = dict(os.environ, ROADSIDE_QUEUE_HOME=str(self.queue_root))
        # This adapter already pins the task and holds its journal lock on submit.
        env.pop("DF_TASK", None)
        env.pop("DF_ATTEMPT", None)
        # Agent shells can omit the current user's already running session bus.
        runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        if (runtime / "bus").is_socket():
            env.setdefault("XDG_RUNTIME_DIR", str(runtime))
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
        return env

    def pin(self, snapshot, task_id, attempt_id):
        require(enabled(snapshot), "This run has not opted in to the work queue")
        workspace, revision, _ = pin_task(snapshot, task_id, attempt_id)
        return workspace, revision

    def submit(self, task_id, attempt_id, request_id, arguments):
        require(arguments and arguments[0] in OPERATIONS,
                "Choose a pwq check, test, gate, build, walk or verify operation")
        require(all(isinstance(arg, str) for arg in arguments), "Queue arguments must be strings")
        directory = self.directory(request_id)
        with self.locked():
            if directory.exists():
                previous = local_json(directory / "request.json")
                require(previous is not None, "Incomplete existing reservation; inspect before retry")
                require(previous["task_id"] == task_id and previous["attempt_id"] == attempt_id
                        and previous["arguments"] == arguments,
                        "Request ID is already reserved for a different submission")
                return self.view(directory, previous)
            # Prevent a concurrent task transition between claim verification
            # and external submission. The call only registers a queue job,
            # with a bounded wait; it never holds this lock during a build.
            with self.store._locked():
                checkout, revision = self.pin(self.store._load(), task_id, attempt_id)
                require(self.cli.is_file(), f"Work queue CLI unavailable: {self.cli}")
                directory.mkdir(mode=0o700)
                sync_directory(self.root)
                request = {"request_id": request_id, "task_id": task_id,
                           "attempt_id": attempt_id, "checkout": checkout,
                           "revision": revision, "kind": arguments[0],
                           "arguments": arguments,
                           "created_at": datetime.now(timezone.utc).isoformat()}
                durable_json(directory / "request.json", request)
                # Preserve stdout even if the operator process dies between
                # external registration and recording the returned receipt.
                result = {}
                with (directory / "submit.stdout").open("xb") as out, (
                        directory / "submit.stderr").open("xb") as err:
                    try:
                        submitted = subprocess.run([str(self.cli), "-C", checkout, *arguments],
                                                   stdout=out, stderr=err, env=self.environment(),
                                                   timeout=30)
                        result["returncode"] = submitted.returncode
                    except (OSError, subprocess.TimeoutExpired) as error:
                        result["error"] = str(error)
                    out.flush()
                    err.flush()
                    os.fsync(out.fileno())
                    os.fsync(err.fileno())
                durable_json(directory / "submission.json", result)
            return self.view(directory, request)

    def attach_media(self, task_id, attempt_id, request_id, revision, binary_sha, video, images):
        """Retain operator-selected existing captures; never create a fake queue job."""
        require(re.fullmatch(r"[0-9a-f]{64}", binary_sha), "Full captured executable SHA-256 required")
        require(len(images) <= 200, "At most 200 screenshot attachments per recording")
        directory = self.directory(request_id)
        inputs = [Path(video), *(Path(image) for image in images)]
        require(inputs[0].suffix == ".mp4" and all(path.suffix in (".png", ".jpg") for path in inputs[1:]),
                "Attach one MP4 and optional PNG/JPEG screenshots")
        with self.locked():
            if directory.exists():
                previous = local_json(directory / "request.json")
                require(previous is not None and previous.get("recording_source") == "worker"
                        and previous.get("task_id") == task_id and previous.get("attempt_id") == attempt_id
                        and previous.get("revision") == revision and previous.get("binary_sha256") == binary_sha
                        and [item["source"] for item in previous["media_files"]] == [str(path) for path in inputs],
                        "Request is reserved for different or incomplete media")
                return self.view(directory, previous)
            with self.store._locked():
                checkout, pinned = self.pin(self.store._load(), task_id, attempt_id)
                require(pinned == revision, "Capture revision does not match the current clean candidate")
                media = []
                for index, path in enumerate(inputs):
                    details = capture_details(path)
                    name = "recording.mp4" if index == 0 else f"shot-{index:03d}{path.suffix}"
                    media.append(details | {"name": name, "label": path.stem[:80],
                                            "source": str(path), "sha256": file_hash(path)})
                directory.mkdir(mode=0o700)
                sync_directory(self.root)
                retained = directory / "media"
                retained.mkdir(mode=0o700)
                for item, path in zip(media, inputs):
                    destination = retained / item["name"]
                    retain_file(path, destination)
                    require(file_hash(destination) == item["sha256"], "Capture changed while retaining it")
                request = {"request_id": request_id, "task_id": task_id,
                           "attempt_id": attempt_id, "checkout": checkout, "revision": revision,
                           "kind": "walk", "recording_source": "worker", "binary_sha256": binary_sha,
                           "media_files": media, "created_at": datetime.now(timezone.utc).isoformat()}
                durable_json(directory / "request.json", request)
            return self.view(directory, request)

    def valid_job(self, job, request):
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):
            return False
        if not JOB_ID.fullmatch(job["id"]):
            return False
        root = self.queue_root / job["id"]
        return (job.get("job") == str(root) and job.get("log") == str(root / "run.log")
                and job.get("revision") == request["revision"]
                and job.get("checkout") == request["checkout"]
                and job.get("kind") == request["kind"] and job.get("state") in STATES)

    def view(self, directory, request, *, include_media=True):
        if request.get("recording_source") == "worker":
            result = dict(request, submission="recorded", available=True,
                          note="Existing worker recording attached to the exact candidate; no queue execution or verdict.")
            if include_media:
                result["media"] = self.media_view(result)
                if not result["media"]["recording"]:
                    result["available"] = False
                    result["note"] = "Attached recording unavailable or changed; no queue execution or verdict."
            return result
        result = dict(request, submission="uncertain", available=False,
                      submission_stdout=str(directory / "submit.stdout"),
                      submission_stderr=str(directory / "submit.stderr"))
        submission = local_json(directory / "submission.json") or {}
        result["submission_returncode"] = submission.get("returncode")
        receipt = local_json(directory / "submit.stdout")
        if not self.valid_job(receipt, request):
            result["note"] = ("Queue receipt unavailable or inconsistent. Inspect the retained "
                              "submission output; the reserved request will not resubmit.")
            return result
        result["submission"] = "submitted"
        observed = local_json(directory / "observation.json")
        if not self.valid_job(observed, request) or observed["id"] != receipt["id"]:
            observed = None
        live = local_json(self.queue_root / receipt["id"] / "job.json")
        if self.valid_job(live, request) and live["id"] == receipt["id"]:
            result["available"] = True
            # A CLI status can reconcile a vanished unit as interrupted even
            # if the on-disk worker record still says queued or running.
            result["job"] = (observed if observed and observed["state"] == "interrupted"
                             and live["state"] not in TERMINAL else live)
        else:
            result["job"] = observed or receipt
            result["note"] = "Live queue status unavailable; showing last recorded status."
        if (directory / "run.log").is_file():
            result["retained_log"] = str(directory / "run.log")
        if include_media and request["kind"] == "walk":
            result["media"] = self.media_view(result)
        return result

    def media_assets(self, view):
        """Only exact outputs of this recorded walk, never supplied local paths."""
        if view.get("recording_source") == "worker":
            retained = self.directory(view["request_id"]) / "media"
            assets = {}
            for item in view["media_files"]:
                name = item["name"]
                if not re.fullmatch(r"(?:recording|shot-[0-9]{3})\.(?:mp4|png|jpg)", name):
                    continue
                path = retained / name
                try:
                    details = capture_details(path)
                    if details["bytes"] != item["bytes"] or details["modified"] != item["modified"]:
                        continue
                except (OSError, ValueError):
                    continue
                assets[name] = (path, details | {
                    "name": name, "label": item["label"],
                    "url": f"/api/pwq-media/{view['request_id']}/{name}",
                    "sha256": item["sha256"],
                })
            return assets
        job = view.get("job") or {}
        if job.get("kind") != "walk":
            return {}
        ident = job["id"]
        root = self.queue_root / ident / "walk"
        if job.get("walk_output") != str(root) or root.resolve() != root:
            return {}
        retained = self.directory(view["request_id"]) / "media"
        names = []
        if job.get("watch") is True:
            names.append("watch.jpg")
        if job.get("video") is True and job.get("state") in TERMINAL:
            names.append(f"{ident}.mp4")
        labels = job.get("named_shots") or []
        if not isinstance(labels, list):
            labels = []
        shots = job.get("shots", 0)
        if isinstance(shots, int):
            labels = labels[:200] + list(range(max(0, min(shots, 200))))
        for label in labels[:200]:
            if REQUEST_ID.fullmatch(str(label)):
                names.append(f"{ident}-{label}.png")
        assets = {}
        for name in names:
            for path in (root / name, retained / name):
                try:
                    if path.resolve() != path or not path.is_file():
                        continue
                    info = path.stat()
                    limit = 1024 ** 3 if path.suffix == ".mp4" else 16 * 1024 ** 2
                    if not 0 < info.st_size <= limit:
                        continue
                    with path.open("rb") as handle:
                        header = handle.read(12)
                    if not ((path.suffix == ".jpg" and header.startswith(b"\xff\xd8\xff"))
                            or (path.suffix == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
                            or (path.suffix == ".mp4" and header[4:8] == b"ftyp")):
                        continue
                except OSError:
                    continue
                assets[name] = (path, {
                    "name": name, "url": f"/api/pwq-media/{view['request_id']}/{name}",
                    "modified": str(info.st_mtime_ns),
                    "captured_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
                    "bytes": info.st_size, "content_type": MEDIA_TYPES[path.suffix],
                })
                break
        return assets

    def media_view(self, view):
        assets = self.media_assets(view)
        if view.get("recording_source") == "worker":
            return {"latest": None, "recording": assets.get("recording.mp4", (None, None))[1],
                    "screenshots": [details for _, details in assets.values()
                                    if details["content_type"].startswith("image/")],
                    "requested_watch": False, "requested_video": True}
        job = view["job"]
        return {"latest": assets.get("watch.jpg", (None, None))[1],
                "recording": assets.get(f"{job['id']}.mp4", (None, None))[1],
                "screenshots": [details for _, details in assets.values()
                                if details["content_type"] == "image/png"],
                "requested_watch": job.get("watch") is True,
                "requested_video": job.get("video") is True}

    def media_file(self, request_id, name):
        directory = self.directory(request_id)
        request = local_json(directory / "request.json")
        if not request:
            return None
        view = self.view(directory, request, include_media=False)
        return self.media_assets(view).get(name)

    def list_jobs(self):
        if not self.root.is_dir() or self.root.resolve() != self.root:
            return []
        results = []
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir() or directory.resolve() != directory:
                continue
            request = local_json(directory / "request.json")
            try:
                if request is not None:
                    results.append(self.view(directory, request))
                    continue
            except (KeyError, TypeError, ValueError):
                pass
            if REQUEST_ID.fullmatch(directory.name):
                results.append({"request_id": directory.name, "submission": "uncertain",
                                "available": False, "note": "Incomplete reservation; inspect before retry."})
        return results

    def status(self, request_id):
        directory = self.directory(request_id)
        require(directory.is_dir(), "Unknown queue request")
        with self.locked():
            request = local_json(directory / "request.json")
            require(request is not None, "Incomplete queue reservation; inspect before retry")
            current = self.view(directory, request)
            if current["submission"] != "submitted" or not current["available"]:
                return current
            ident = current["job"]["id"]
            try:
                result = subprocess.run([str(self.cli), "status", ident], capture_output=True,
                                        text=True, check=True, env=self.environment(), timeout=15)
                observed = json.loads(result.stdout)
                require(self.valid_job(observed, request) and observed["id"] == ident,
                        "Queue status conflicts with the pinned request")
                durable_json(directory / "observation.json", observed)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                return current | {"available": False, "note": f"Queue refresh unavailable: {error}"}
            if observed["state"] in TERMINAL:
                source = self.queue_root / ident / "run.log"
                if source.is_file() and source.resolve() == source:
                    retain_file(source, directory / "run.log")
                if request["kind"] == "walk":
                    retained = directory / "media"
                    retained.mkdir(mode=0o700, exist_ok=True)
                    require(retained.resolve() == retained, "Non-canonical retained media folder")
                    for name, (path, _) in self.media_assets(self.view(directory, request)).items():
                        retain_file(path, retained / name)
            return self.view(directory, request)


def with_job_view(store, snapshot):
    """Add adapter requests and live, directly linked tasks when present."""
    from .task_queue import live_jobs, pending_jobs

    if enabled(snapshot):
        snapshot["pwq_jobs"] = WorkQueue(store).list_jobs()
    for task_id, jobs in live_jobs(store.root.resolve(), pending_jobs(snapshot["tasks"])).items():
        snapshot["tasks"][task_id]["queue_jobs"] = jobs
    return snapshot
