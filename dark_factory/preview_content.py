"""Read-only, bounded previews of the current attempt's actual implementation.

Only immutable Git objects or identity-checked declared text files are shown.
The monitor never previews an uncommitted workspace or a browser-supplied path.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import selectors
import stat
import subprocess
import time

from .promotion import GIT_OBJECT_ID, _directory_identity, verify_delivery


MAX_PREVIEW_BYTES = 96 * 1024
GIT_TIMEOUT = 8
TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".rst", ".json", ".csv", ".tsv",
                 ".yaml", ".yml", ".toml", ".html", ".xml"}
ACTIVE_CHECKPOINT = {"running", "interrupted", "blocked"}
REVIEWABLE_STATES = ACTIVE_CHECKPOINT | {
    "review", "revision-required", "awaiting-approval", "accepted",
    "delivering", "delivered",
}


def _git(repo, *args, limit=4096, truncate=False):
    # Disable replacement objects, lazy fetching, optional writes and executable
    # diff drivers. Never invoke the shell or inherit repository overrides.
    env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
               GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat")
    command = ["git", "--no-replace-objects", "--no-optional-locks",
               "-C", str(repo), *args]
    deadline = time.monotonic() + GIT_TIMEOUT
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        data = bytearray()
        try:
            with selectors.DefaultSelector() as readable:
                readable.register(child.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not readable.select(remaining):
                        raise ValueError("Git preview timed out")
                    block = os.read(child.stdout.fileno(), min(8192, limit + 1 - len(data)))
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > limit:
                        if not truncate:
                            raise ValueError("Git metadata exceeds preview budget")
                        # The truncated prefix is labelled as such; no command
                        # output beyond the configured byte budget is retained.
                        return bytes(data[:limit]), True
            if child.wait(timeout=max(0.01, deadline - time.monotonic())) != 0:
                raise ValueError("Git inspection failed")
            return bytes(data), False
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def _value(repo, *args):
    data, _ = _git(repo, *args)
    return data.decode("utf-8", errors="strict").strip()


def _canonical(value):
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("Noncanonical or unavailable preview scope")
    return path


def _layout(repo):
    if Path(_value(repo, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("Preview must use a checkout root")
    return tuple(Path(_value(repo, "rev-parse", "--path-format=absolute", flag)).resolve()
                 for flag in ("--git-dir", "--git-common-dir"))


def _object_id(value):
    if not isinstance(value, str) or not GIT_OBJECT_ID.fullmatch(value):
        raise ValueError("Full immutable object identity required")
    return value


def _scope(task):
    """Resolve only the current attempt, never a superseded attempt's evidence."""
    attempts = task.get("attempts", [])
    if task["status"] not in REVIEWABLE_STATES:
        raise ValueError("No current reviewable implementation")
    if not attempts or attempts[-1]["attempt_id"] != task.get("current_attempt"):
        raise ValueError("No current attempt")
    attempt = attempts[-1]
    spec = task["spec"]
    delivery = spec["delivery"]
    if attempt["workspace"] != spec["workspace"] or delivery["source"] != attempt["workspace"]:
        raise ValueError("Delivery source is not the claimed workspace")
    candidate = attempt.get("candidate")
    identity = candidate["identity"] if candidate else None
    if not candidate and task["status"] not in ACTIVE_CHECKPOINT:
        raise ValueError("No current candidate")
    if task["status"] == "delivered":
        record = task["delivery_record"]
        receipt = task["receipt"]
        if (record != {**delivery, "identity": identity}
                or receipt.get("status") != "delivered"
                or any(k in receipt and receipt[k] != v for k, v in record.items())
                or not verify_delivery({**record, **receipt})):
            raise ValueError("Delivery identity does not verify")
        return spec, _canonical(delivery["destination"]), identity
    source = _canonical(delivery["source"])
    if delivery["adapter"] == "git":
        destination = _canonical(delivery["destination"])
        if source == destination or source in destination.parents or destination in source.parents:
            raise ValueError("Overlapping checkout scopes")
        git_dir, common = _layout(source)
        _, target_common = _layout(destination)
        if git_dir == common or common != target_common:
            raise ValueError("Preview requires the linked task checkout")
        branch = delivery["branch"]
        if (not branch or branch == delivery["target_branch"]
                or _value(source, "symbolic-ref", "--quiet", "HEAD") != "refs/heads/" + branch):
            raise ValueError("Task branch changed")
        head = _object_id(_value(source, "rev-parse", "--verify", "HEAD"))
        if identity is not None and identity != head:
            raise ValueError("Recorded candidate does not match current HEAD")
        if identity is None:
            # A fresh rework attempt on an unchanged previous candidate has
            # not produced a new implementation checkpoint yet.
            if any(old.get("candidate", {}).get("identity") == head for old in attempts[:-1]):
                raise ValueError("Previous attempt checkpoint")
            identity = head
    elif delivery["adapter"] == "files":
        if identity is None:
            raise ValueError("No identity-verified file candidate")
    else:
        raise ValueError("Unknown preview adapter")
    return spec, source, identity


def _verified_scope(task):
    spec, source, identity = _scope(task)
    delivery = spec["delivery"]
    _object_id(identity)
    if delivery["adapter"] == "git":
        base = _object_id(delivery["expected_base"])
        if (base == identity or _value(source, "cat-file", "-t", identity) != "commit"
                or _value(source, "cat-file", "-t", base) != "commit"
                or _value(source, "merge-base", base, identity) != base):
            raise ValueError("No committed change descended from the exact approved base")
    elif len(identity) != 64 or (task["status"] != "delivered"
                                 and _directory_identity(source) != identity):
        # The delivered path was already identity-checked by verify_delivery.
        raise ValueError("File identity changed")
    return spec, source, identity


def current_revision(store, task):
    """Return the actual, current pinned candidate or active committed checkpoint."""
    try:
        return _verified_scope(task)[2]
    except (KeyError, ValueError, TypeError, OSError, UnicodeError, subprocess.SubprocessError):
        return None


def _read_declared_regular(root, name, limit):
    relative = PurePosixPath(name)
    if (relative.is_absolute() or str(relative) != name or not relative.parts
            or any(part in ("", ".", "..") or part.startswith(".") or "\\" in part
                   for part in relative.parts)):
        return None
    # Open each component relative to the already-open parent, without following
    # symlinks, even if a cooperating worker changes the tree during the read.
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        child = os.open(relative.parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=descriptor)
        with os.fdopen(child, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            return handle.read(limit + 1)
    finally:
        os.close(descriptor)


def _declared_text(root, name):
    if PurePosixPath(name).suffix.lower() not in TEXT_SUFFIXES:
        return None
    data = _read_declared_regular(root, name, MAX_PREVIEW_BYTES)
    if data is None:
        return None
    truncated = len(data) > MAX_PREVIEW_BYTES
    data = data[:MAX_PREVIEW_BYTES]
    if b"\x00" in data:
        return None
    # A truncation may fall inside a multibyte UTF-8 code point.
    text = data.decode("utf-8", errors="ignore" if truncated else "strict")
    if not text.strip():
        return None
    return _label_truncation(text, truncated)


def _label_truncation(text, truncated):
    if truncated:
        text += "\n\n[Preview truncated after 96 KiB; additional content omitted.]"
    return text


def _make_preview(kind, title, reference, revision, text):
    result = {"kind": kind, "title": title, "reference": reference,
              "revision": revision, "text": text}
    result["digest"] = hashlib.sha256(
        json.dumps(result, sort_keys=True, ensure_ascii=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()
    return result


def preview_content(store, task):
    """Actual candidate diff or declared text, with stable content binding."""
    try:
        spec, repo, revision = _verified_scope(task)
        delivery = spec["delivery"]
        if delivery["adapter"] == "git":
            base = delivery["expected_base"]
            data, truncated = _git(
                repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "--unified=3",
                base, revision, "--", limit=MAX_PREVIEW_BYTES, truncate=True,
            )
            text = data.decode("utf-8", errors="replace")
            if not text.strip() or not text.startswith("diff --git "):
                return None
            preview = _make_preview(
                "diff", "Committed implementation changes",
                f"{base}..{revision}", revision, _label_truncation(text, truncated))
        else:
            preview = None
            # Prefer prose artifacts rather than incidental machine-readable data.
            names = sorted(spec["artifacts"],
                           key=lambda name: PurePosixPath(name).suffix.lower()
                           not in (".md", ".markdown", ".txt", ".rst"))
            for name in names:
                try:
                    text = _declared_text(repo, name)
                except (OSError, ValueError, UnicodeError):
                    continue
                if text:
                    preview = _make_preview("text", "Declared candidate artifact",
                                            name, revision, text)
                    break
        # Verify identity again after reading: a mutable workspace, changed
        # branch or rewritten receipt must never yield stale preview content.
        if preview and _verified_scope(task)[1:] == (repo, revision):
            return preview
    except (KeyError, ValueError, TypeError, OSError, UnicodeError, subprocess.SubprocessError):
        pass
    return None
