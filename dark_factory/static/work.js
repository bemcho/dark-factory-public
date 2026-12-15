"use strict";

const workEl = (id) => document.getElementById(id);
function workText(tag, text, cls) {
  const el = document.createElement(tag);
  el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function taskLink(run, id, label) {
  const a = workText("a", label);
  a.href = "/runs/" + run + "/#task=" + encodeURIComponent(id);
  a.addEventListener("click", event => {
    confirmRunSwitch(event);
    if (plainLinkClick(event) && a.pathname === location.pathname && a.hash === location.hash) revealTask(id);
  });
  return a;
}
function workId(kind, id, length) {
  const value = workText("span", id.slice(0, length), "work-id");
  value.title = kind + " " + id;
  return value;
}
function workTime(value) {
  const time = workText("time", displayTime(value), "work-time");
  const date = new Date(value);
  if (Number.isFinite(date.getTime())) time.dateTime = date.toISOString();
  return time;
}
function jobSummary(job, label) {
  const row = workText("p", "", "task-meta");
  row.append(label + " " + job.lane + " · " + job.operation + " · ",
    workId("Revision", job.revision, 12), " · ", workId("Job", job.id, 8));
  return row;
}
function deliverySummary({time, identity, adapter}) {
  const row = workText("p", "", "task-meta");
  row.append(workTime(time), adapter === "git" ? " · Git · " : " · File delivery · ",
    workId("Delivery", identity, 12));
  return row;
}
let finishedTasks = [];
function showHistory() {
  const match = workEl("history-search").value.trim().toLowerCase();
  const rows = workEl("history-rows");
  rows.replaceChildren();
  for (const {task, run} of finishedTasks) {
    const {checks, identity} = task.completed;
    if (![run.name, task.name, task.id, identity, task.worker, workerLabel(task), ...contributorEntries(task).map(([name]) => name), ...checks.map(c => c.name + " " + c.method)]
      .join(" ").toLowerCase().includes(match)) continue;
    const row = document.createElement("article");
    row.append(taskLink(run.id, task.id, task.name), workText("p", run.name === task.name ? task.id : run.name, "task-meta"),
      deliverySummary(task.completed));
    if (task.worker) row.append(workText("p", workerLabel(task), "task-meta"));
    if (checks.length) {
      const details = document.createElement("details");
      const list = document.createElement("ul");
      for (const check of checks) list.append(workText("li", check.name + " — " + check.method));
      const summary = workText("summary", checks.length + " passed checks");
      summary.ariaDescription = "Checks that passed before delivery and the method used for each one.";
      details.append(summary, list);
      row.append(details);
    }
    rows.append(row);
  }
  if (!rows.children.length) rows.append(workText("p", match ? "No matching tasks." : "No recorded deliveries.", "task-meta"));
}
// Use the server's actual lane membership, including explicit legacy assignments.
function sharedRuns(runs, lanes) {
  if (!lanes?.length) return runs;
  const assigned = new Map();
  for (const lane of lanes) {
    for (const run of lane.runs) {
      if (!assigned.has(run.id)) assigned.set(run.id, new Set());
      for (const task of run.tasks) assigned.get(run.id).add(task.id);
    }
  }
  return runs.flatMap(run => {
    const ids = assigned.get(run.id);
    if (!ids) return [run];
    const tasks = run.tasks.filter(task => !ids.has(task.id));
    const delivered = tasks.filter(task => task.status === "delivered").length;
    return tasks.length ? [{...run, tasks, delivered}] : [];
  });
}

function renderWork(catalog) {
  const nextRuns = new Set(catalog.runs.map(run => run.id));
  const nextQueue = catalog.runs.some(run => run.roadside_queue || run.tasks.some(task => task.git));
  const nextProject = catalog.runs.find(run => run.id === factoryRunId)?.project_group.id;
  if (nextProject !== workProject || nextQueue !== projectUsesQueue || nextRuns.size !== workRunIds.size ||
      [...nextRuns].some(id => !workRunIds.has(id))) {
    workRunIds = nextRuns;
    workProject = nextProject;
    projectUsesQueue = nextQueue;
    if (lastJobs) renderJobs(lastJobs);
    else {
      workEl("work-queue").hidden = !projectUsesQueue;
      refreshJobs();
    }
  }
  const tasks = (catalog.shared || catalog.runs).flatMap(run => run.tasks.map(task => ({task, run})));
  const rework = tasks.filter(({task}) => task.rework?.length);
  workEl("rework-count").textContent = rework.length;
  const rows = workEl("work-rework");
  rows.replaceChildren();
  for (const {task, run} of rework) {
    const row = document.createElement("article");
    row.append(taskLink(run.id, task.id, task.name), workText("p", run.name + " · " +
      task.status.replaceAll("-", " "), "task-meta"));
    if (task.worker) row.append(workText("p", workerLabel(task), "task-meta"));
    for (const issue of task.rework) {
      row.append(workText("p", issue.reason), workText("p", [issue.source, issue.actor,
        displayTime(issue.time), issue.reference].filter(Boolean).join(" · "), "task-meta"));
    }
    rows.append(row);
  }
  if (!rework.length) rows.append(workText("p", "No outstanding rework recorded.", "task-meta"));
  finishedTasks = tasks.filter(({task}) => task.completed).sort((a, b) =>
    Date.parse(b.task.completed.time) - Date.parse(a.task.completed.time));
  workEl("completed-count").textContent = finishedTasks.length;
  if (workEl("work-history").open) showHistory();
  const missing = catalog.runs.filter(run => run.state === "unavailable").length;
  workEl("work-coverage").textContent = [catalog.error, missing ? missing +
    (missing === 1 ? " registered journal is unavailable." : " registered journals are unavailable.") : ""].filter(Boolean).join(" ");
  const repos = workEl("history-repo");
  const previous = repos.value;
  const choices = new Map();
  let currentRepo;
  for (const {run, task} of tasks) {
    if (!task.git) continue;
    const label = task.git.destination + " · " + task.git.target_branch;
    if (run.id === factoryRunId) currentRepo = label;
    if (!choices.has(label)) choices.set(label, "/runs/" + run.id + "/api/commit-history?task=" + encodeURIComponent(task.id));
  }
  repos.replaceChildren();
  for (const [label, url] of choices) repos.append(new Option(label, url));
  if ([...choices.values()].includes(previous)) repos.value = previous;
  else if (currentRepo) repos.value = choices.get(currentRepo);
  if (repos.value !== previous && workEl("work-commits").open) fetchCommits();
}

let commitPage = 0;
let commitTip;
let commitRequest = 0;
async function fetchCommits(page = 0) {
  const request = ++commitRequest;
  const url = workEl("history-repo").value;
  const rows = workEl("commit-rows");
  workEl("history-more").hidden = true;
  workEl("history-first").hidden = !page;
  rows.textContent = url ? "Loading commits…" : "No registered Git destinations.";
  if (!url) return;
  try {
    const response = await fetch(url + "&page=" + page + (page ? "&tip=" + commitTip : ""));
    const data = await response.json();
    if (request !== commitRequest) return;
    if (!response.ok) throw new Error(data.error);
    commitPage = page;
    commitTip = data.tip;
    const list = document.createElement("ul");
    for (const item of data.commits) list.append(workText("li",
      item.subject + " · " + item.sha.slice(0, 10) + " · " + displayDate(item.date)));
    rows.replaceChildren(list);
    workEl("history-more").hidden = !data.more;
  } catch (error) {
    if (request === commitRequest) rows.textContent = error.message;
  }
}
workEl("work-history").addEventListener("toggle", () => { if (workEl("work-history").open) showHistory(); });
workEl("history-search").addEventListener("input", showHistory);
workEl("work-commits").addEventListener("toggle", () => { if (workEl("work-commits").open) fetchCommits(); });
workEl("history-repo").addEventListener("change", () => fetchCommits());
workEl("history-first").addEventListener("click", () => fetchCommits());
workEl("history-more").addEventListener("click", () => fetchCommits(commitPage + 1));

let workRunIds = new Set();
let workProject;
let projectUsesQueue = false;
let lastJobs;
let jobsSignature;
let checkingJobs = false;

const binaryCommand = workEl("work-binary-command");
const copyStatus = workEl("work-binary-copy-status");
function renderBinaryInfo(label, binary, {compact = false, newest = false, shared = false, empty = ""} = {}) {
  if (!binary?.command) {
    if (label.textContent !== empty) label.textContent = empty;
    return;
  }
  const fields = [];
  if (Number.isFinite(binary.ended)) {
    const built = workText("span", "Built ");
    built.append(workTime(binary.ended * 1000));
    fields.push(built);
  }
  if (binary.revision) {
    const revision = workText("span", "Revision ");
    revision.append(workId("Revision", binary.revision, compact ? 10 : undefined));
    fields.push(revision);
  }
  const verified = shared ? "Verify passed" : "Verified";
  const fallback = shared ? "Built only (fallback)" : "Unverified";
  const status = newest ? "Newest verified" : binary.verified ? verified : fallback;
  const tone = newest ? "newest" : binary.verified ? "verified" : "unverified";
  fields.push(workText("span", status, "build-status " + tone),
    workText("span", binary.digest_available ? "SHA-256 checked at launch" : "Legacy receipt without SHA-256"),
    workText("span", binary.reusable ? "Reusable · follows latest verified build" : "Pinned to this job"));
  // Avoid re-announcing an unchanged status on every poll.
  const text = fields.map(field => field.textContent).join(" ");
  if (label.textContent === text) return;
  label.replaceChildren(fields[0]);
  for (const field of fields.slice(1)) label.append(" ", field);
}
function renderLatestBinary(binary, empty = "No retained project binary available.") {
  const command = binary?.command || "";
  if (binaryCommand.value !== command) {
    binaryCommand.value = command;
    copyStatus.textContent = "";
  }
  workEl("work-binary-controls").hidden = !command;
  renderBinaryInfo(workEl("work-binary-status"), binary, {shared: true, empty});
}
workEl("work-binary-copy").addEventListener("click", async () => {
  const command = binaryCommand.value;
  if (!command) return;
  try {
    await navigator.clipboard.writeText(command);
    if (binaryCommand.value === command) copyStatus.textContent = "Copied.";
  } catch {
    if (binaryCommand.value !== command) return;
    binaryCommand.focus();
    binaryCommand.select();
    copyStatus.textContent = "Command selected. Copy it manually.";
  }
});

function jobTaskList(tasks) {
  const list = document.createElement("ul");
  for (const task of tasks) {
    if (task.run && !workRunIds.has(task.run)) continue;
    const li = document.createElement("li");
    li.append(task.run ? taskLink(task.run, task.task, task.name) : workText("strong", task.name),
      " · " + task.kind);
    if (task.worker) li.append(workText("small", " · " + workerLabel(task)));
    list.append(li);
  }
  return list;
}
function renderJobs(jobs) {
  const queue = workEl("work-queue");
  queue.hidden = !projectUsesQueue;
  if (!projectUsesQueue) {
    globalThis.renderLanePanels?.([]);
    return;
  }
  const shared = jobs.latest_binary?.project === workProject ? jobs.latest_binary : null;
  if (typeof renderLanePanels === "function") {
    workEl("shared-lane").hidden = !!jobs.agent_view;
    workEl("work-heading").textContent = jobs.lanes?.length ? "Shared integration · Work summary" : "Work summary";
    renderLanePanels(jobs.lanes || [], jobs.agent_view ? null : shared);
  }
  renderLatestBinary(shared);
  const openHistory = new Set([...queue.querySelectorAll("details[data-job][open]")].map(el => el.dataset.job));
  for (const lane of ["build", "playtest", "waiting"]) {
    const section = workEl("work-" + lane);
    section.replaceChildren();
    const current = jobs[lane];
    const latest = jobs.latest?.[lane];
    if (!current.length) {
      const empty = lane === "waiting" ? "No jobs waiting." : "No " + lane + " running.";
      section.append(workText("p", jobs.error || empty, "task-meta"));
      if (latest) section.append(workText("strong", "Last successful " + lane + " · " +
        displayTime(latest.ended * 1000)));
    }
    for (const job of current.length ? current : latest ? [latest] : []) {
      section.append(jobSummary(job, "Lane"));
      if (job.wait_reason) section.append(workText("p", job.wait_reason, "task-meta"));
      const owners = jobTaskList(job.tasks);
      const inherited = jobTaskList(job.inherited_tasks || []);
      if (owners.children.length) section.append(owners);
      else if (current.length) section.append(workText("p", "No current task owner identified.", "task-meta"));
      if (inherited.children.length) {
        const details = document.createElement("details");
        details.dataset.job = job.id;
        details.open = openHistory.has(job.id);
        const count = inherited.children.length;
        const summary = workText("summary", count + (count === 1 ? " inherited task revision" : " inherited task revisions"));
        summary.ariaDescription = "Earlier task revisions included through Git history. They do not own this job.";
        details.append(summary, inherited);
        section.append(details);
      }
      if (!current.length && !owners.children.length && !inherited.children.length) {
        section.append(workText("p", "No task revisions matched in this project.", "task-meta"));
      }
    }
  }
}

async function refreshJobs() {
  if (!projectUsesQueue || checkingJobs) return;
  checkingJobs = true;
  try {
    const response = await fetch(factoryUrl("/api/current-jobs"), {cache: "no-store", signal: AbortSignal.timeout(30000)});
    if (!response.ok) throw new Error("Queue status unavailable.");
    const jobs = await response.json();
    const signature = JSON.stringify(jobs);
    workEl("queue-notice").hidden = true;
    if (jobsSignature === signature) return;
    jobsSignature = signature;
    lastJobs = jobs;
    renderJobs(jobs);
    globalThis.refreshSharedRuns?.();
  } catch (error) {
    if (lastJobs) {
      const notice = workEl("queue-notice");
      notice.textContent = "Queue refresh failed. Showing the last known jobs and lane assignments.";
      notice.hidden = false;
      return;
    }
    globalThis.renderLanePanels?.([]);
    lastJobs = null;
    globalThis.refreshSharedRuns?.();
    jobsSignature = undefined;
    renderLatestBinary(null, "Queue status unavailable.");
    for (const lane of ["build", "playtest", "waiting"]) workEl("work-" + lane).textContent = "Queue status unavailable.";
  } finally { checkingJobs = false; }
}
workEl("refresh").addEventListener("click", refreshJobs);
setInterval(refreshJobs, 5000);
