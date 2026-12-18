"use strict";

const byId = (id) => document.getElementById(id);
const groups = [
  ["To do", ["pending", "ready"], "No queued tasks"],
  ["Current", ["running", "delivering"], "No tasks in progress"],
  ["Needs attention", ["awaiting-supervisor", "review", "revision-required", "awaiting-approval", "accepted", "blocked", "interrupted"], "No tasks waiting for attention"],
  ["Done", ["delivered", "completed"], "No finished tasks"],
  ["Cancelled", ["cancelled"], ""],
];
let snapshot;
let restoredView = window.darkFactoryReloadView;
function linkedTask() {
  return new URLSearchParams(location.hash.slice(1)).get("task");
}
let initialTask = restoredView?.hash === location.hash ? null : linkedTask();
let selected = initialTask || restoredView?.selected || linkedTask();
window.addEventListener("hashchange", () => {
  const id = linkedTask();
  if (!snapshot) {
    initialTask = id;
    selected = id || restoredView?.selected;
  } else {
    initialTask = null;
    revealTask(id);
  }
});
let refreshing = false;

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

const label = (value) => String(value).replaceAll("-", " ").replaceAll("_", " ");
const attemptOf = (task) => task.attempts.at(-1);
const latestProgress = (task, events) => task.status === "running" && events.findLast(
  (event) => event.type === "progress" && event.task_id === task.spec.id && event.attempt_id === task.current_attempt);

function pill(status) {
  return node("span", taskStatusLabel(status), "pill " + status);
}

function fields(entries) {
  const list = node("dl", undefined, "fields");
  for (const [key, value, kind] of entries) {
    if (value === undefined || value === null) continue;
    const item = node("dd", undefined, kind);
    item.append(value instanceof Node ? value : typeof value === "object" ? JSON.stringify(value) : String(value));
    list.append(node("dt", key), item);
  }
  return list;
}

const sectionHelp = {
  "To do": "Tasks that are pending or ready for a worker in this run.",
  "Current": "Tasks recorded as running or delivering. Use the heartbeat to check worker activity.",
  "Needs attention": "Tasks awaiting a decision, review, fix, approval or delivery, including blocked and interrupted attempts.",
  "Done": "Delivered tasks and verified assignments reconciled after reaching local main. Reconciliation records completion without granting delivery approval.",
  "Cancelled": "Tasks closed without delivery.",
  "Assignment": "Who owns the selected task, where they work, and what they must produce.",
  "Workers": "Launch history, worker selection and review rounds for this task.",
  "Work queue": "Queue jobs linked to the selected task, with the exact revision and attempt.",
  "Latest worker update": "Most recent progress message from the current attempt.",
  "Acceptance checks": "Required evidence for this task and how the reviewer assessed each check.",
  "Delivery": "Where the change goes, who reviewed or approved it and which revision was delivered.",
  "Attempt history": "Previous and current attempts with their candidates, evidence and review results.",
  "Latest recorded issue": "The most recent reason recorded for a problem with this task.",
};

function section(title, content) {
  const container = node("section", undefined, "detail-section");
  container.append(withHelp(node("h3", title), sectionHelp[title]), content);
  return container;
}

function selectTask(id) {
  selected = id;
  for (const button of byId("board").querySelectorAll(".task")) {
    button.setAttribute("aria-pressed", String(button.dataset.taskId === selected));
  }
  renderDetail();
  if (typeof renderOperatorVerdict === "function") renderOperatorVerdict(snapshot, selected);
  if (typeof renderProjectFiles === "function") renderProjectFiles(snapshot, selected);
}

function revealTask(id) {
  if (!snapshot?.tasks[id]) return;
  selectTask(id);
  revealPanel("task-detail");
}

function renderBoard(tasks, events, attention = []) {
  const board = byId("board");
  const focused = document.activeElement?.dataset.taskId;
  board.replaceChildren();
  const counts = [];
  for (const [title, statuses, empty] of groups) {
    const matches = tasks.filter((task) => statuses.includes(taskDisplayStatus(task)));
    if (!matches.length && !empty) continue;
    counts.push(matches.length + " " + title.toLowerCase());
    const column = node("div", undefined, "column");
    if (statuses.includes("cancelled")) column.classList.add("cancelled-column");
    const heading = node("div", undefined, "column-heading");
    heading.append(withHelp(node("h3", title), sectionHelp[title]), node("span", matches.length, "count"));
    column.append(heading);
    const items = node("div", undefined, "column-items");
    for (const task of matches) {
      const id = task.spec.id;
      const attempt = attemptOf(task);
      const card = node("button", undefined, "task");
      card.type = "button";
      withHelp(card, "Select this task to inspect its evidence, implementation and available files in the panels below.");
      card.dataset.taskId = id;
      card.setAttribute("aria-pressed", String(id === selected));
      const health = taskHeartbeat(task);
      const meta = node("span", undefined, "task-meta");
      if (attempt) {
        meta.append(workersWithHeartbeats(attempt, health), " · " + task.attempts.length +
          (task.attempts.length === 1 ? " attempt" : " attempts"));
      } else {
        meta.textContent = task.spec.depends_on.length
          ? "Depends on " + task.spec.depends_on.join(", ") : task.spec.checks.length + " required checks";
      }
      card.append(taskHeading("span", task.spec.name || id, task.agent_id, "task-name", health),
        pill(taskDisplayStatus(task)), meta);
      const stalled = attention.find((entry) => entry.task_id === id);
      if (stalled) card.append(node("span", "stalled: " + stalled.reason, "pill blocked"));
      const verdict = attempt?.operator_verdicts?.at(-1);
      if (verdict) {
        const earlier = verdict.identity !== (attempt?.candidate?.identity || null) ||
          verdict.promoted_identity !== (task.receipt?.promoted_identity || null);
        const title = (earlier ? "Earlier operator: " : "Operator: ") +
          (verdict.verdict === "ok" ? "OK" : "Needs rework");
        card.append(node("span", title, "pill verdict-" + verdict.verdict));
      }
      const progress = latestProgress(task, events);
      if (progress) card.append(node("span", progress.message, "task-meta"));
      card.addEventListener("click", () => selectTask(id));
      items.append(card);
    }
    if (!matches.length) items.append(node("p", empty, "empty"));
    column.append(items);
    board.append(column);
  }
  panelSummary("task-board", counts.join(" · "));
  if (focused) {
    const button = [...board.querySelectorAll(".task")].find((item) => item.dataset.taskId === focused);
    button?.focus({preventScroll: true});
  }
}

function renderChecks(task, attempt) {
  const checks = node("div", undefined, "checks");
  for (const id of task.spec.checks) {
    const evidence = attempt?.candidate?.evidence.find((item) => item.check_id === id);
    const review = attempt?.review?.checks[id];
    const row = node("div", undefined, "check");
    const result = evidence?.result || "pending";
    row.append(node("span", label(id), "check-name"),
      node("span", "Worker: " + result + " · Review: " + (review || "pending"), "check-result " + (review || result)));
    if (evidence) {
      row.append(node("p", [evidence.method, evidence.reference, evidence.source, displayTime(evidence.timestamp)].join(" · "), "check-meta"));
    }
    checks.append(row);
  }
  return checks;
}

function workerFields(attempt, health) {
  const rows = [["Worker", attempt ? workerWithHeartbeat(attempt.worker, attempt.worker, health) : "Unassigned"]];
  const contributors = contributorEntries(attempt);
  if (attempt && (!contributors.length || attempt.model || attempt.reasoning_effort)) {
    rows.push(["Worker model", attempt.model || "Unrecorded"],
      ["Reasoning effort", attempt.reasoning_effort || "Unrecorded"]);
  }
  for (const [name, {model, reasoning_effort}] of contributors) {
    rows.push([name, workerWithHeartbeat(name, [model || "Model unrecorded", effortLabel(reasoning_effort)].join(" · "),
      name === attempt.worker ? health : undefined)]);
  }
  return rows;
}

function renderDetail(state = snapshot) {
  const target = byId("detail");
  const task = state.tasks[selected];
  if (!task) {
    panelSummary("task-detail", "No tasks in this run");
    target.replaceChildren(node("p", "No tasks in this run.", "empty"));
    return;
  }
  const openAttempts = new Set([...target.querySelectorAll("details[open]")].map((detail) => detail.dataset.attemptId));
  for (const id of restoredView?.attempts || []) openAttempts.add(id);
  const attempt = attemptOf(task);
  const spec = task.spec;
  const health = taskHeartbeat(task);
  const status = taskDisplayStatus(task);
  const stalled = state.attention?.find((entry) => entry.task_id === spec.id);
  panelSummary("task-detail", [spec.name || spec.id, taskStatusLabel(status), stalled && "stalled"]
    .filter(Boolean).join(" · "));
  const header = node("div", undefined, "detail-header");
  header.append(taskHeading("h3", spec.name || spec.id, task.agent_id, "", health), pill(status));
  if (stalled) header.append(node("span", "Stalled: " + stalled.reason, "pill blocked"));
  const children = [header, section("Assignment", fields([
    ["Agent", agentLabel(task.agent_id)],
    ...workerFields(attempt, health),
    ["Worker activity", status === "awaiting-supervisor" ? "Exit acknowledged. Journal status is running." : undefined],
    ["Attempt", attempt?.attempt_id || "—", "code"], ["Workspace", spec.workspace, "code"],
    ["Dependencies", spec.depends_on.join(", ") || "None"],
    ["Expected artifacts", spec.artifacts.join(", "), "code"],
    ["Candidate", attempt?.candidate?.identity, "code"],
  ]))];
  if (typeof renderWorkers === "function") children.push(section("Workers", renderWorkers(spec.id)));
  if (task.queue_jobs?.length) {
    const jobs = node("div");
    for (const job of task.queue_jobs) jobs.append(fields([
      ["Phase", job.phase], ["Queue state", job.state], ["Job ID", job.id, "code"],
      ["Revision", job.revision, "code"], ["Attempt", job.attempt_id, "code"],
    ]));
    children.push(section("Work queue", jobs));
  }
  const progress = latestProgress(task, state.events);
  if (progress) children.push(section("Latest worker update", fields([
    ["Progress", progress.message], ["Recorded", displayTime(progress.timestamp)],
  ])));
  children.push(section("Acceptance checks", renderChecks(task, attempt)));
  const delivered = task.receipt;
  children.push(section("Delivery", fields([
    ["Adapter", spec.delivery.adapter], ["Source", spec.delivery.source, "code"],
    ["Destination", spec.delivery.destination, "code"], ["Base", spec.delivery.expected_base, "code"],
    ["Branch", spec.delivery.branch], ["Target branch", spec.delivery.target_branch],
    ["Reviewer", attempt?.review?.reviewer], ["Decision", attempt?.review?.decision],
    ["Approved by", attempt?.approval?.approver],
    ["Approval", task.status === "awaiting-approval" ? "Awaiting approval" : undefined],
    ["Reconciled on main", task.assignment_completion?.proof?.verified_head, "code"],
    ["Delivered revision", delivered?.promoted_identity, "code"], ["Verified", delivered ? String(delivered.verified) : undefined],
  ])));
  if (task.attempts.length) {
    const history = node("div");
    for (const record of [...task.attempts].reverse()) {
      const detail = node("details", undefined, "attempt");
      detail.dataset.attemptId = record.attempt_id;
      detail.open = openAttempts.has(record.attempt_id);
      detail.append(withHelp(node("summary", record.attempt_id + " · " + (record.review?.decision || (record.candidate ? "candidate" : "claimed"))),
        "Show this attempt’s worker, candidate and review evidence."),
        fields([...workerFields(record, record.attempt_id === task.current_attempt ? health : "stopped"),
          ["Workspace", record.workspace, "code"], ["Candidate", record.candidate?.identity, "code"],
          ["Reviewer", record.review?.reviewer], ["Decision", record.review?.decision],
          ["Review checks", record.review?.checks, "code"], ["Approved by", record.approval?.approver]]));
      if (record.candidate) detail.append(renderChecks(task, record));
      history.append(detail);
    }
    children.push(section("Attempt history", history));
  }
  const recent = state.events.findLast((event) => event.task_id === selected &&
    !["assign_agent", "annotate_worker_model", "queue_job"].includes(event.type));
  if (recent?.reason) children.push(section("Latest recorded issue", node("p", recent.reason, "notice")));
  target.replaceChildren(...children);
}

function renderActivity(events) {
  const activity = byId("activity");
  const last = events.at(-1);
  panelSummary("run-activity", last
    ? `${events.length} recorded · latest #${last.seq} ${label(last.type)}` : "No events");
  activity.replaceChildren();
  for (const event of [...events].reverse()) {
    const item = node("li");
    const title = label(event.type) + (event.task_id ? " · " + event.task_id : "");
    item.append(node("p", title, "event-title"), node("p", "#" + event.seq + " · " + displayTime(event.timestamp), "event-time"));
    const extra = [event.agent_id ? agentLabel(event.agent_id) : null, event.worker, event.contributor, event.model, event.reasoning_effort && event.reasoning_effort + " effort", (event.model || event.reasoning_effort) && event.attempt_id, event.reviewer, event.decision, event.approver, event.actor, event.check_id, event.result, event.verdict, event.notes, event.preview?.reference, event.reason, event.message].filter(Boolean);
    if (extra.length) item.append(node("p", extra.join(" · "), "event-description"));
    activity.append(item);
  }
}

function render(state) {
  const project = state.project;
  const tasks = Object.values(state.tasks);
  if (!state.tasks[selected]) {
    selected = (tasks.find((task) => ["running", "delivering"].includes(task.status)) || tasks[0])?.spec.id;
  }
  const done = tasks.filter((task) => task.status === "delivered").length;
  const reconciled = tasks.filter(task => task.status === "completed").length;
  panelSummary("selected-run", `${project.name} · ${done}/${tasks.length} delivered` +
    (reconciled ? ` · ${reconciled} reconciled` : ""));
  byId("project-id").textContent = project.id + " · revision " + project.revision;
  byId("project-name").textContent = project.name;
  byId("outcome").textContent = project.outcome;
  byId("progress-count").textContent = done + " / " + tasks.length;
  byId("progress").max = tasks.length || 1;
  byId("progress").value = done;
  const last = state.events.at(-1);
  byId("last-event").textContent = last ? "Event " + last.seq + " · " + displayTime(last.timestamp) : "No events";
  renderBoard(tasks, state.events, state.attention || []);
  renderDetail(state);
  renderActivity(state.events);
  const inputs = Object.entries(project.inputs);
  panelSummary("project-scope", `Revision ${project.revision} · ${inputs.length} ${inputs.length === 1 ? "input" : "inputs"}`);
  byId("project-details").replaceChildren(fields([
    ["Scope", project.scope], ["Approval policy", project.approval_policy],
    ["Budget", project.budget, "code"], ...inputs.map(([key, value]) => [label(key), value, "code"]),
  ]));
  snapshot = state;
  if (typeof renderOperatorVerdict === "function") renderOperatorVerdict(state, selected);
  if (typeof renderProjectFiles === "function") renderProjectFiles(state, selected);
  if (initialTask && state.tasks[initialTask]) {
    initialTask = null;
    restoredView = undefined;
    revealPanel("task-detail");
  } else if (restoredView) {
    const scroll = restoredView.scroll || 0;
    restoredView = undefined;
    requestAnimationFrame(() => window.scrollTo(0, scroll));
  }
}

async function refreshFlows() {
  try {
    const response = await fetch(factoryUrl("/api/flows"), {cache: "no-store", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error("Flow status unavailable");
    const {flows, activity} = await response.json();
    renderFlows(flows, activity);
  } catch {
    refreshControllerBeats([]);
    // Flow state is independent of the run journal and may no longer be current.
    const panel = byId("flow-assignments");
    panel.hidden = false;
    panel.replaceChildren(node("p", "Agent assignments unavailable"));
    panelSummary("flow-jobs", "Flow status unavailable");
  }
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  const flows = refreshFlows();
  const notice = byId("notice");
  const connection = byId("connection");
  try {
    const response = await fetch(factoryUrl("/api/status"), {cache: "no-store", signal: AbortSignal.timeout(10000)});
    const state = await response.json();
    if (!response.ok) throw new Error(state.error || "Monitor request failed");
    // Keep selection, focus and expanded details stable on unchanged journals.
    const core = (value) => value && {...value, pwq_jobs: undefined};
    if (JSON.stringify(core(state)) !== JSON.stringify(core(snapshot))) render(state);
    else snapshot = state;
    renderRoadside(runQueueJobs(state));
    if (typeof renderHumanQA === "function") renderHumanQA(state);
    connection.textContent = (typeof qaAccess !== "undefined" && qaAccess.authorized)
      ? "Live · QA actions" : (typeof verdictEnabled !== "undefined" && verdictEnabled)
        ? "Live · operator feedback" : document.getElementById("approval-inbox")?.hidden === false
          ? "Live · scope approvals" : "Live · read-only";
    connection.classList.add("live");
    notice.hidden = true;
  } catch (error) {
    connection.classList.remove("live");
    connection.textContent = "Disconnected";
    notice.textContent = (snapshot ? "Showing last successful snapshot. " : "Run unavailable. ") + error.message;
    notice.hidden = false;
  } finally {
    await flows;
    refreshing = false;
  }
}

byId("refresh").addEventListener("click", refresh);
refresh();
setInterval(refresh, 3000);
// Catch up immediately after connectivity loss or browser timer throttling.
window.addEventListener("online", refresh);
window.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
