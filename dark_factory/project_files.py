"""Browse the selected task's immutable Git snapshot, separately from verdicts."""
from pathlib import PurePosixPath
import subprocess
from urllib.parse import parse_qs, urlsplit

from .preview_content import (
    _canonical, _git, _layout, _object_id, _read_declared_regular,
    _scope, _value, _verified_scope,
)


MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 512 * 1024
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}
# Git tree modes for regular files only; exclude symbolic links and gitlinks.
REGULAR_MODES = ("100644", "100755")


def _safe_path(name):
    relative = PurePosixPath(name)
    if (relative.is_absolute() or str(relative) != name or not relative.parts
            or any(part in ("", ".", "..", ".git") for part in relative.parts)
            or "\\" in name or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("Invalid project file path")
    return relative


def _browse_scope(task):
    delivery = task["spec"]["delivery"]
    if delivery["adapter"] == "files":
        return _verified_scope(task)
    if delivery["adapter"] != "git":
        raise ValueError("Unsupported project adapter")
    base = _object_id(delivery["expected_base"])
    if task["status"] in ("ready", "pending"):
        repo = _canonical(delivery["destination"])
        _layout(repo)
        spec, revision = task["spec"], base
    else:
        spec, repo, revision = _scope(task)
    _object_id(revision)
    if (_value(repo, "cat-file", "-t", revision) != "commit"
            or _value(repo, "cat-file", "-t", base) != "commit"
            or _value(repo, "merge-base", base, revision) != base):
        raise ValueError("No verified committed project snapshot")
    return spec, repo, revision


def _entries(data):
    for entry in data.split(b"\0"):
        if not entry:
            continue
        try:
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            name = path.decode("utf-8")
            _safe_path(name)
            if mode in REGULAR_MODES and kind == "blob":
                yield name, _object_id(oid)
        except (ValueError, UnicodeError):
            continue


def _scope_unchanged(handler, task_id, scope):
    # Check a fresh journal too, not only the initially captured task state.
    if _browse_scope(handler.run_snapshot()["tasks"][task_id]) != scope:
        raise ValueError("Project snapshot has changed; refresh the file list")


def _blob(repo, revision, name):
    data, _ = _git(repo, "ls-tree", "-rz", "--full-tree", revision, "--",
                   ":(literal)" + name)
    for path, oid in _entries(data):
        if path == name:
            return oid
    raise ValueError("Not a regular tracked file")


def _read_file(repo, revision, name, image=False):
    path = _safe_path(name)
    oid = _blob(repo, revision, name)
    suffix = path.suffix.lower()
    limit = MAX_IMAGE_BYTES if image else MAX_SOURCE_BYTES
    size = int(_value(repo, "cat-file", "-s", oid))
    if image:
        if suffix not in IMAGES or size > limit:
            raise ValueError("Unsupported or oversized chart image")
        data, _ = _git(repo, "cat-file", "blob", oid, limit=limit)
        return data, IMAGES[suffix]
    if suffix in IMAGES:
        return {"kind": "image"}
    data, truncated = _git(repo, "cat-file", "blob", oid, limit=limit, truncate=True)
    return _text_preview(data, truncated)


def _text_preview(data, truncated):
    if b"\0" in data:
        raise ValueError("Binary file; no source preview")
    # A truncated tail can split a single UTF-8 character.
    if truncated:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            if error.end != len(data) or error.reason != "unexpected end of data":
                raise
            text = data[:error.start].decode("utf-8")
    else:
        text = data.decode("utf-8")
    return {"kind": "text", "text": text, "truncated": truncated}


def _read_declared_file(repo, name, image=False):
    suffix = _safe_path(name).suffix.lower()
    limit = MAX_IMAGE_BYTES if image else MAX_SOURCE_BYTES
    data = _read_declared_regular(repo, name, 0 if suffix in IMAGES and not image else limit)
    if data is None:
        raise ValueError("Not a regular declared artifact")
    if image:
        if suffix not in IMAGES or len(data) > limit:
            raise ValueError("Unsupported or oversized chart image")
        return data, IMAGES[suffix]
    if suffix in IMAGES:
        return {"kind": "image"}
    return _text_preview(data[:limit], len(data) > limit)


def _list_files(spec, repo, revision):
    if spec["delivery"]["adapter"] == "files":
        names = []
        for name in spec["artifacts"]:
            try:
                if _read_declared_regular(repo, name, 0) is not None:
                    names.append(name)
            except (ValueError, OSError, UnicodeError):
                continue
        return names, False
    data, truncated = _git(repo, "ls-tree", "-rz", "--full-tree", revision,
                           limit=MAX_INDEX_BYTES, truncate=True)
    if truncated:
        data = data[:data.rfind(b"\0") + 1]
    return [name for name, _ in _entries(data)], truncated


def project_files(handler, route_path):
    try:
        url = urlsplit(route_path)
        index = url.path == "/api/project-files"
        image = url.path == "/api/project-image"
        fields = {"task"} if index else {"task", "path", "revision"}
        query = parse_qs(url.query, strict_parsing=True, max_num_fields=len(fields))
        if set(query) != fields or any(len(value) != 1 for value in query.values()):
            raise ValueError("Invalid file browser query")
        task_id = query["task"][0]
        task = handler.run_snapshot()["tasks"][task_id]
        scope = _browse_scope(task)
        spec, repo, revision = scope
        if index:
            names, truncated = _list_files(spec, repo, revision)
            result = {"revision": revision, "files": names, "truncated": truncated}
        else:
            if query["revision"][0] != revision:
                raise ValueError("Project snapshot has changed; refresh the file list")
            name = query["path"][0]
            if spec["delivery"]["adapter"] == "git":
                result = _read_file(repo, revision, name, image)
            elif name in spec["artifacts"]:
                result = _read_declared_file(repo, name, image)
            else:
                raise ValueError("Not a declared artifact")
        _scope_unchanged(handler, task_id, scope)
        if image:
            data, content_type = result
            handler.respond(200, data, content_type, csp="default-src 'none'; sandbox; frame-ancestors 'none'")
        else:
            handler.json_response(200, result)
    except (KeyError, ValueError, OSError, TypeError, UnicodeError, subprocess.SubprocessError):
        handler.json_response(404, {"error": "File or committed project snapshot unavailable."})
