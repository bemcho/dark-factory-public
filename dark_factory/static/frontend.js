"use strict";

// Keep API timestamps sortable and render local dates day first.
const displayDate = value => new Date(value).toLocaleDateString("en-GB");
const displayTime = value => new Date(value).toLocaleString("en-GB");

const factoryRunPrefix = document.querySelector('meta[name="dark-factory-run-prefix"]')?.content || "";
const factoryRunId = document.querySelector('meta[name="dark-factory-run-id"]')?.content || "";
const factoryUrl = (path) => factoryRunPrefix + path;
const plainLinkClick = event => !event.defaultPrevented && !event.ctrlKey && !event.metaKey &&
  !event.altKey && !event.shiftKey && event.button === 0;
function confirmRunSwitch(event) {
  if (!plainLinkClick(event) || window.darkFactoryQaCanReload?.() !== false) return;
  const destination = new URL(event.currentTarget.href);
  if (destination.pathname === location.pathname) return;
  event.preventDefault();
  const dialog = document.getElementById("leave-run-dialog");
  if (dialog.open) return;
  dialog.returnValue = "";
  dialog.addEventListener("close", () => {
    if (dialog.returnValue === "leave") location.assign(destination.href);
  }, {once: true});
  dialog.showModal();
}
const agentLabel = (id) => Number.isInteger(id) && id > 0 ? "Agent " + id : "Agent unspecified";
const contributorEntries = (record) => Object.entries(record?.contributors || {});
const effortLabel = (effort) => effort ? effort + " effort" : "Effort unrecorded";
function modelLabel({worker, model, reasoning_effort}) {
  // Agent harnesses often use path-shaped handles. Keep the full handle in
  // task details and use the last named component in compact views.
  const name = worker?.startsWith("/") ? worker.split("/").filter(Boolean).at(-1) || worker : worker;
  return [model || "Model unrecorded", effortLabel(reasoning_effort), name].filter(Boolean).join(" · ");
}
function workerEntries(record) {
  const contributors = contributorEntries(record);
  if (!contributors.length || record.model || record.reasoning_effort) {
    contributors.unshift([record.worker, record]);
  }
  return contributors;
}
function workerLabel(record) {
  return workerEntries(record).map(([worker, metadata]) => modelLabel({worker, ...metadata})).join(" | ");
}
const heartbeatStyles = {
  healthy: ["heartbeat healthy", "M1 8H5L7 6L9 8H11L13 12L15 1L17 14L19 8H21Q23 3 26 8H31"],
  unhealthy: ["heartbeat unhealthy", "M1 8H4L6 3L8 13L10 6L12 10H15L18 2L20 13L22 7H25L27 11L29 5L31 8"],
  stopped: ["worker stopped", "M1 8H31"],
  "awaiting-supervisor": ["worker exit acknowledged", "M1 8H31"],
  unknown: ["no active heartbeat reported", "M1 8H31"],
};
function knownHeartbeat(health) {
  return typeof health === "string" && Object.hasOwn(heartbeatStyles, health) ? health : "unknown";
}
function heartbeat(subject, health) {
  health = knownHeartbeat(health);
  const [status, trace] = heartbeatStyles[health];
  const indicator = document.createElement("span");
  indicator.className = "heartbeat";
  indicator.dataset.health = health;
  indicator.title = subject + " · " + status;
  indicator.setAttribute("role", "img");
  indicator.setAttribute("aria-label", indicator.title);
  const heart = document.createElement("span");
  heart.className = "heartbeat-heart";
  heart.textContent = "\u2665\uFE0E";
  heart.setAttribute("aria-hidden", "true");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.classList.add("heartbeat-trace");
  svg.setAttribute("viewBox", "0 0 32 16");
  svg.setAttribute("aria-hidden", "true");
  const line = document.createElementNS(svg.namespaceURI, "path");
  line.setAttribute("d", trace);
  svg.append(line);
  indicator.append(heart, svg);
  return indicator;
}
// The flow poll and the run catalog finish independently. Refresh clocks in
// place so a new heartbeat never replaces a focused card or a text selection.
let controllerBeats = new Map();
function refreshControllerBeats(flows) {
  controllerBeats = new Map((flows || []).map(flow => [flow.group, flow.controller_heartbeat]));
  for (const row of document.querySelectorAll(".catalog-controller")) {
    if (controllerBeats.has(row.dataset.group)) row.hidden = false;
    updateControllerBeat(row, controllerBeats.get(row.dataset.group));
  }
}

function updateControllerBeat(row, stamp) {
  const fresh = Number.isInteger(stamp);
  const label = fresh ? "Controller heartbeat · " + new Date(stamp * 1000).toLocaleTimeString()
    : "No fresh controller heartbeat";
  if (row.dataset.health !== (fresh ? "healthy" : "unknown")) {
    row.dataset.health = fresh ? "healthy" : "unknown";
    row.replaceChildren(heartbeat("Lane controller", row.dataset.health), document.createElement("span"));
  }
  row.children[1].textContent = " " + label;
}

function workerWithHeartbeat(worker, label, health) {
  const entry = document.createElement("span");
  entry.append(heartbeat(worker, health), " " + label);
  return entry;
}
function workersWithHeartbeats(record, health) {
  const workers = document.createElement("span");
  const entries = workerEntries(record);
  if (!entries.some(([worker]) => worker === record.worker)) entries.unshift([record.worker, record]);
  for (const [worker, metadata] of entries) {
    if (workers.hasChildNodes()) workers.append(" | ");
    workers.append(workerWithHeartbeat(worker, modelLabel({worker, ...metadata}),
      worker === record.worker ? health : undefined));
  }
  return workers;
}
function agentBadge(id) {
  const badge = document.createElement("span");
  badge.className = "agent-badge";
  if (Number.isInteger(id) && id > 0) {
    const color = ((id - 1) % 15) + 1;
    badge.classList.add("agent-color-" + color);
  }
  badge.textContent = agentLabel(id);
  return badge;
}
function taskHeading(tag, title, agentId, className = "", health) {
  const heading = document.createElement(tag);
  heading.className = className;
  if (health !== undefined) heading.append(heartbeat("Task", health), " ");
  heading.append(document.createTextNode(title + " "), agentBadge(agentId));
  return heading;
}

function taskDisplayStatus(task) {
  return task.status === "running" && task.heartbeat === "stopped" && task.awaiting_supervisor === true
    ? "awaiting-supervisor" : task.status;
}
function taskHeartbeat(task) {
  return taskDisplayStatus(task) === "awaiting-supervisor" ? "awaiting-supervisor" : knownHeartbeat(task.heartbeat);
}
function taskStatusLabel(status) {
  return status === "awaiting-supervisor" ? "Awaiting supervisor" : status.replaceAll("-", " ");
}

function panelSummary(id, text) {
  const summary = document.getElementById(id + "-summary");
  if (summary.textContent !== text) summary.textContent = text;
}

function revealPanel(id) {
  const panel = document.getElementById(id);
  if (panel.hidden) return;
  panel.open = true;
  requestAnimationFrame(() => panel.scrollIntoView());
}

(() => {
  const loadedVersion = document.querySelector('meta[name="dark-factory-frontend-version"]')?.content;
  const viewKey = "dark-factory-reload-view:" + factoryRunId;
  const requestedKey = "dark-factory-reload-request:" + factoryRunId;
  let checking = false;
  let storageRequest = null;

  function get(key) {
    try { return sessionStorage.getItem(key); } catch { return null; }
  }

  function set(key, value) {
    try {
      if (value === null) sessionStorage.removeItem(key);
      else sessionStorage.setItem(key, value);
      return true;
    } catch { return false; }
  }

  function requestMarker(version) {
    const stored = set(requestedKey, version);
    let savedInHistory = false;
    try {
      const state = {...history.state};
      if (version === null) delete state.darkFactoryFrontendTarget;
      else state.darkFactoryFrontendTarget = version;
      history.replaceState(state, "");
      savedInHistory = true;
    } catch { /* sessionStorage is sufficient when history is unavailable. */ }
    return stored || savedInHistory;
  }

  try { window.darkFactoryReloadView = JSON.parse(get(viewKey) || "null"); }
  catch { window.darkFactoryReloadView = null; }
  set(viewKey, null);
  const rework = document.getElementById("work-rework-section");
  const runs = document.getElementById("run-catalog");
  const panels = [...document.querySelectorAll(".collapsible-panel[id]")];
  const saved = window.darkFactoryReloadView;
  // A fresh link takes precedence over an earlier selection at the same URL.
  if (saved && window.performance?.getEntriesByType?.("navigation")[0]?.type === "navigate") {
    delete saved.hash;
  }
  // Accept the view saved by the previous frontend on its first reload.
  const panelStates = saved?.panels || {
    "ratings-panel": saved?.ratingsOpen,
    "operator-verdict": saved?.previewOpen,
    "project-files": saved?.fileBrowser?.open,
    "project-scope": saved?.projectOpen,
  };
  for (const panel of panels) {
    const open = panelStates[panel.id];
    if (typeof open === "boolean") panel.open = open;
  }
  if (typeof saved?.reworkOpen === "boolean") rework.open = saved.reworkOpen;
  if (typeof saved?.runsOpen === "boolean") runs.open = saved.runsOpen;

  function saveView() {
    set(viewKey, JSON.stringify({
      selected: document.querySelector(".task[aria-pressed='true']")?.dataset.taskId || saved?.selected,
      attempts: [...document.querySelectorAll("#detail details[open]")]
        .map((detail) => detail.dataset.attemptId).filter(Boolean),
      reworkOpen: rework.open,
      runsOpen: runs.open,
      panels: Object.fromEntries(panels.map(panel => [panel.id, panel.open])),
      fileBrowser: typeof projectFileView === "function" ? projectFileView() : saved?.fileBrowser,
      // Never mark an unresolved deep link as handled during a reload.
      hash: (typeof initialTask !== "undefined" && initialTask) ||
        (typeof queueLinkPending !== "undefined" && queueLinkPending) ? null : location.hash,
      scroll: window.scrollY,
    }));
  }
  window.addEventListener("pagehide", saveView);

  function showUpdate(message) {
    const notice = document.getElementById("frontend-update");
    if (!notice) return;
    notice.hidden = !message;
    notice.textContent = message || "";
  }

  async function checkVersion() {
    if (checking || !loadedVersion) return;
    checking = true;
    try {
      const response = await fetch(factoryUrl("/api/version"), {cache: "no-store", signal: AbortSignal.timeout(5000)});
      if (!response.ok) return;
      const {version} = await response.json();
      if (!/^[0-9a-f]{64}$/.test(version)) return;
      if (version === loadedVersion) {
        requestMarker(null);
        storageRequest = null;
        showUpdate("");
        return;
      }
      if (typeof window.darkFactoryQaCanReload === "function" && !window.darkFactoryQaCanReload()) {
        showUpdate("New version ready · finish or discard QA draft to reload");
        return;
      }
      if ((get(requestedKey) || history.state?.darkFactoryFrontendTarget || storageRequest) === version) {
        // A stale page response after a reload must not create a reload loop.
        showUpdate("New version ready · refresh if the page has not updated");
        return;
      }
      if (!requestMarker(version)) {
        showUpdate("New version ready · refresh to apply");
        return;
      }
      storageRequest = version;
      saveView();
      location.reload();
    } catch {
      // The existing monitor shows disconnects. Preserve all UI/drafts until
      // the server returns successfully; never reload just for a failed poll.
    } finally {
      checking = false;
    }
  }

  setInterval(checkVersion, 3000);
  window.addEventListener("DOMContentLoaded", checkVersion, {once: true});
})();

function withHelp(element, description) {
  if (!description) return element;
  element.setAttribute("aria-description", description);
  if (element.matches?.("h2, h3, h4")) element.tabIndex = 0;
  return element;
}

const workHelp = {
  "Current build": "Builds, automated checks and tests running for this branch. A batch can include several tasks.",
  "Current playtest": "A game or app running through a scripted playtest. Check the queue panel for available recordings.",
  "Waiting": "Jobs queued for a slot or resources. The Waiting tab in Runs shows stopped runs needing attention.",
  "Rework": "Tasks with unresolved feedback. Open a task to see what needs changing and who requested it.",
  "Completed work": "Delivered tasks with their revisions, workers and passed checks. Search by task, worker or revision.",
  "Git history": "Commits on the selected repository and branch, including changes made outside Dark Factory.",
  "Run latest binary": "Copy a terminal command to launch the latest retained executable. Check its build date and verification status.",
};

for (const item of document.querySelectorAll("[data-work-help]")) {
  withHelp(item, workHelp[item.dataset.workHelp]);
}

const flowPhases = {
  ready: ["ready", "Eligible for a worker once dependencies, holds and available capacity allow it."],
  waiting: ["waiting", "The scheduler is waiting for the condition shown below the task."],
  working: ["working", "A worker has been assigned to implement this task. Check its heartbeat for signs of activity."],
  repair: ["repair", "The task needs a fix before it can continue through the workflow."],
  check: ["awaiting checks", "Waiting to submit automated checks on the task branch."],
  checking: ["checking", "Task branch checks have been submitted. The queue shows whether they are waiting or running."],
  review: ["awaiting code review", "The changes are ready for a reviewer to inspect."],
  reviewing: ["code review", "A reviewer is inspecting the changes and their evidence."],
  stage: ["awaiting integration", "Reviewed changes are waiting to be added to the integration branch."],
  verify: ["awaiting integration checks", "Waiting for automated checks on the combined changes, possibly as part of a batch."],
  verifying: ["integration checks", "Automated builds, tests or playtests have been submitted for the combined changes. See Work summary for queue status."],
  blocked: ["blocked", "The task cannot advance. Open Waiting or the task details to inspect the blocker."],
};

// Keep help outside scrollable cards and use the same description for assistive technology.
(() => {
  let target;
  let tip;
  let keyboard;
  function hide() {
    target = null;
    if (tip) tip.hidden = true;
  }
  function show(event) {
    const next = event.target.closest?.("[aria-description]");
    if (!next) return;
    keyboard = event.type === "focusin";
    if (!tip) {
      tip = document.createElement("div");
      tip.className = "dashboard-tooltip";
      tip.setAttribute("role", "tooltip");
      document.body.append(tip);
    }
    target = next;
    tip.textContent = target.getAttribute("aria-description");
    tip.hidden = false;
    position(event.clientX);
  }
  function position(pointerX) {
    const rect = target.getBoundingClientRect();
    if (rect.bottom <= 0 || rect.top >= innerHeight) return hide();
    const left = pointerX ?? rect.left;
    tip.style.left = Math.max(8, Math.min(left, document.documentElement.clientWidth - tip.offsetWidth - 8)) + "px";
    const above = rect.top - tip.offsetHeight - 8;
    tip.style.top = (rect.bottom + tip.offsetHeight + 16 > innerHeight && above >= 8 ? above : rect.bottom + 8) + "px";
  }
  function leave(event) {
    if (target?.contains(event.target) && !target.contains(event.relatedTarget)) hide();
  }
  window.addEventListener("pointerover", show);
  window.addEventListener("focusin", show);
  window.addEventListener("pointerout", leave);
  window.addEventListener("focusout", leave);
  window.addEventListener("keydown", event => { if (event.key === "Escape") hide(); });
  window.addEventListener("pointerdown", hide);
  window.addEventListener("scroll", () => {
    if (target && keyboard) position();
    else hide();
  }, true);
  window.addEventListener("resize", hide);
})();
