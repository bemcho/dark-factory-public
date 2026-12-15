"""Select retained queue binaries using submission-time integration evidence."""

import re
from posixpath import basename


AGENT_BRANCH = re.compile(r"integration(-agent[1-9][0-9]*)")
AGENT_PROJECT = re.compile(r"(.+)(-agent[1-9][0-9]*)")


def _pin(job):
    branch = job.get("checkout_branch")
    if "checkout_branch" not in job:
        checkout = job.get("checkout")
        if isinstance(checkout, str) and basename(checkout.rstrip("/")) == "integration":
            branch = "integration"
    group = job.get("resource_group")
    if isinstance(branch, str) and (group is None or isinstance(group, str)):
        return job["common"], job["revision"], branch, group
    return None


def select_binaries(builds, verifies, project) -> list[dict]:
    """Return one retained binary per branch for a caller-scoped project.

    The caller supplies passed jobs paired with their validated launch command,
    or None for a verify that only supplies evidence.
    Shared integration sorts first, followed by the numbered agent branches.
    """
    if not project:
        return []
    agent_project = AGENT_PROJECT.fullmatch(project)
    parent, requested_agent = agent_project.groups() if agent_project else (project, None)

    verified_at, verify_binaries = {}, []
    for job, command in verifies:
        if (pin := _pin(job)) is not None:
            ended = job["ended"]
            verified_at[pin] = max(ended, verified_at.get(pin, ended))
            if command:
                verify_binaries.append((pin, job, command))

    selected = {}

    def consider(agent, job, command, branch, verified):
        rank = (verified, job["ended"], job["id"])
        if agent not in selected or rank > selected[agent][0]:
            selected[agent] = (rank, {"id": job["id"], "revision": job["revision"], "verified": verified,
                                      "ended": job["ended"], "digest_available": "executable_sha256" in job,
                                      "command": command, "branch": branch, "project": project})

    verified_builds = set()
    for job, command in builds:
        if (pin := _pin(job)) is None:
            continue
        _, _, branch, group = pin
        if branch == "integration" and requested_agent is None and group in (None, "", parent):
            agent = ""
        elif match := AGENT_BRANCH.fullmatch(branch):
            agent = match[1]
            if requested_agent not in (None, agent) or group not in (parent, parent + agent):
                continue
        else:
            continue

        ended = job["ended"]
        verified = verified_at.get(pin, ended) > ended
        if verified:
            verified_builds.add(pin)
        consider(agent, job, command, branch, verified)

    for pin, job, command in verify_binaries:
        _, _, branch, group = pin
        if pin in verified_builds or not (match := AGENT_BRANCH.fullmatch(branch)):
            continue
        agent = match[1]
        if requested_agent not in (None, agent) or group not in (None, "", parent, parent + agent):
            continue
        consider(agent, job, command, branch, True)

    # Canonical positive decimal suffixes sort numerically by width and then value.
    return [selected[agent][1] for agent in sorted(selected, key=lambda agent: (len(agent), agent))]
