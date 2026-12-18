"""One pre-authorized alternative for a scoped job. Never reopen a terminal job."""
import hashlib
from pathlib import Path
import re

from dark_factory.promotion import _git, _git_layout, _require_quiet
from dark_factory.state import require


def validate(job):
    if "plan_recovery" not in job:
        return
    policy = job["plan_recovery"]
    require(isinstance(policy, dict) and policy.keys() == {"plan", "strategy", "brief_sha256"}
            and all(isinstance(policy[k], str) and policy[k].isprintable()
                    and policy[k].strip() and len(policy[k]) <= 500 for k in ("plan", "strategy"))
            and isinstance(policy["brief_sha256"], str)
            and re.fullmatch("[0-9a-f]{64}", policy["brief_sha256"]),
            f"{job['name']}: plan_recovery needs plan, strategy and brief_sha256")
    require(job.get("write_scope") and all(path.isprintable() and path != "." for path in job["write_scope"])
            and not job.get("repair_for") and not job.get("run_name"),
            f"{job['name']}: plan recovery needs exact write_scope files and a regular flow job")


def check_brief(job, data):
    require(hashlib.sha256(data).hexdigest() == job["plan_recovery"]["brief_sha256"],
            "approved plan brief changed")


def checkout(manifest, job, record, revision):
    """Pin the original linked task branch and verify each later candidate against it."""
    path = Path(job["cwd"])
    git_dir, common = _git_layout(path)
    branch = _git(path, "branch", "--show-current")
    require(git_dir != common and common == _git_layout(Path(manifest["integration"]))[1]
            and branch.startswith("task/") and branch != job["target"],
            "plan recovery requires a linked task branch in the integration repository")
    _require_quiet(path)
    check_brief(job, Path(job["brief"]).read_bytes())
    original = record.get("plan_origin")
    if not original:
        require(not record.get("attempt") and not record.get("plan_repair"), "missing plan origin")
        return {"branch": branch, "revision": revision}
    require(branch == original["branch"], "plan task branch changed")
    base = original["revision"]
    _git(path, "merge-base", "--is-ancestor", base, revision)
    recovery = record.get("plan_repair", {})
    if recovery and revision != recovery["candidate"]:
        _git(path, "merge-base", "--is-ancestor", recovery["candidate"], revision)
        if target := recovery.get("integration"):
            _git(path, "merge-base", "--is-ancestor", target, revision)
            base = target
    # Keep path bytes intact, including spaces, and check both sides of renames.
    from df_stage import _git as git
    paths = git(path, "diff", "--no-renames", "--name-only", "-z", base, revision).stdout
    require(set(paths.rstrip("\0").split("\0") if paths else ()) <= set(job["write_scope"]),
            "candidate outside approved plan files")
    return original


def eligible(job, record, state):
    return (job.get("plan_recovery") and job["approved"] and job["independent"]
            and not job.get("blocked") and record.get("plan_origin") and not record.get("plan_repair")
            and not record.get("uncertain_dispatch") and not record.get("retry_reserved")
            and job["name"] in state.get("leases", {}) and record.get("attempt", 0) > 0)


def reserve(record, cause, **evidence):
    record["plan_repair"] = dict(cause=cause, candidate=record["revision"],
                                 attempt=record["attempt"], run=record["run_name"],
                                 receipt=record.get("job_id", ""), **evidence)
    record.update(phase="repair", reason=f"approved plan recovery after {cause}")


def pending(record):
    repair = record.get("plan_repair")
    return bool(isinstance(repair, dict) and record.get("plan_origin") and record["phase"] == "repair"
                and repair.get("attempt") == record["attempt"] and repair.get("candidate") == record["revision"]
                and repair.get("run") == record.get("run_name") and not record.get("uncertain_dispatch"))


def instructions(job, record):
    policy, repair = job["plan_recovery"], record["plan_repair"]
    text = (f"Approved plan: {policy['plan']}\nUse this alternative once: {policy['strategy']}\n"
            f"Edit only these files: {', '.join(job['write_scope'])}. "
            "Preserve design, tests and owner gates. Stop and report if wider authority is needed.")
    if failure := repair.get("failure"):
        text += f"\nFailed check: {failure}"
    if target := repair.get("integration"):
        text += (f"\nResolve the preflight conflict on the task branch by merging {target}. "
                 f"Conflicted files: {', '.join(repair['conflicts'])}. Do not edit the integration checkout.")
    return text
