"""Read-only monitor view of historical, verified Git delivery receipts."""
import json
from pathlib import Path
from threading import Lock

from .promotion import GIT_OBJECT_ID, _git, verify_delivery


def _target_tip(destination, branch):
    if not isinstance(destination, str) or not isinstance(branch, str) or not branch:
        raise ValueError("Missing Git destination or target branch")
    repo = Path(destination)
    if not repo.is_absolute() or repo.resolve() != repo or not (repo / ".git").exists():
        raise ValueError("Target repository is unavailable")
    # show-ref --verify accepts an exact ref, not revision expressions.
    tip = _git(repo, "show-ref", "--verify", "--hash", "refs/heads/" + branch)
    if not GIT_OBJECT_ID.fullmatch(tip):
        raise ValueError("Target branch is unavailable")
    return tip


def _verified_metadata(record):
    if not verify_delivery(record):
        return None
    merge = record["promoted_identity"]
    fields = _git(Path(record["destination"]), "--no-replace-objects",
                  "show", "-s", "--format=%H%x00%s%x00%cI", merge).split("\0")
    if len(fields) != 3 or fields[0] != merge:
        raise ValueError("Merge metadata did not match the verified receipt")
    return {"merge": fields[0], "subject": fields[1], "timestamp": fields[2]}


class MergeHistory:
    """Cache verification by receipt and observed target ref, not journal status.

    The inexpensive exact-ref lookup runs once per repository/branch per poll.
    A changed receipt or target tip requires independent historical verification.
    """

    def __init__(self):
        self._cache = {}
        self._lock = Lock()

    def describe(self, snapshot):
        with self._lock:
            results = {"merged_main": [], "other_git": [],
                       "unverified": [], "non_git": []}
            cache = {}
            tips = {}
            for task_id, task in snapshot["tasks"].items():
                if task.get("status") != "delivered":
                    continue
                spec = task["spec"]
                delivery = spec["delivery"]
                adapter = delivery["adapter"]
                row = {
                    "task_id": task_id, "name": spec.get("name") or task_id,
                    "agent_id": task.get("agent_id"),
                    "destination": delivery.get("destination"),
                    "target_branch": delivery.get("target_branch"),
                    "adapter": adapter,
                }
                receipt = task.get("receipt")
                if adapter != "git":
                    row["recorded_identity"] = (receipt or {}).get("promoted_identity")
                    results["non_git"].append(row)
                    continue

                approved = task.get("delivery_record")
                if not isinstance(approved, dict) or not isinstance(receipt, dict):
                    row["reason"] = "Missing Git delivery receipt"
                    results["unverified"].append(row)
                    continue
                if (approved.get("adapter") != "git"
                        or receipt.get("status") != "delivered"
                        or any(key in receipt and receipt[key] != value
                               for key, value in approved.items())):
                    row["reason"] = "Receipt conflicts with the approved delivery"
                    results["unverified"].append(row)
                    continue
                record = approved | receipt
                destination, branch = record.get("destination"), record.get("target_branch")
                row.update(destination=destination, target_branch=branch,
                           recorded_identity=record.get("promoted_identity"))
                try:
                    ref = (destination, branch)
                    if ref not in tips:
                        try:
                            tips[ref] = _target_tip(destination, branch)
                        except (ValueError, OSError, TypeError):
                            tips[ref] = None
                    tip = tips[ref]
                    if tip is None:
                        raise ValueError("Target repository or branch is unavailable")
                    key = (json.dumps(record, sort_keys=True), tip)
                    previous = self._cache.get(task_id)
                    if previous is not None and previous[0] == key:
                        metadata = previous[1]
                    else:
                        metadata = _verified_metadata(record)
                        # If a concurrent merge moved the target while the
                        # receipt was checked, re-evaluate on the next poll.
                        if _target_tip(destination, branch) != tip:
                            raise ValueError("Target changed during verification")
                    cache[task_id] = (key, metadata)
                    if metadata is None:
                        raise ValueError("Receipt does not verify in target history")
                    row.update(metadata, target_tip=tip)
                    bucket = "merged_main" if branch in ("main", "master") else "other_git"
                    results[bucket].append(row)
                except (ValueError, OSError, KeyError, TypeError) as error:
                    row["reason"] = str(error)
                    results["unverified"].append(row)
            self._cache = cache
            return results
