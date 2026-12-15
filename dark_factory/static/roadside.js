"use strict";

const queueCards = new Map();
const linkedQueue = () => location.hash === "#roadside-jobs";
let queueLinkPending = linkedQueue() && window.darkFactoryReloadView?.hash !== location.hash;

function revealLinkedQueue() {
  if (!queueLinkPending || document.getElementById("roadside-jobs").hidden) return;
  queueLinkPending = false;
  revealPanel("roadside-jobs");
}

function queueElement(tag, content, className) {
  const item = document.createElement(tag);
  if (content !== undefined) item.textContent = content;
  if (className) item.className = className;
  return item;
}

function makeQueueCard() {
  const card = queueElement("article", undefined, "queue-card");
  const heading = queueElement("div", undefined, "queue-card-heading");
  const title = queueElement("h3");
  const state = queueElement("span", undefined, "pill");
  heading.append(title, state);
  const metadata = queueElement("dl", undefined, "fields");
  const note = queueElement("p", undefined, "task-meta");
  card.append(heading, metadata, note);
  const watch = queueElement("section", undefined, "watch-area");
  watch.hidden = true;
  const latest = queueElement("div", undefined, "watch-latest");
  const preview = queueElement("img");
  preview.alt = "Most recently captured game window";
  preview.hidden = true;
  const caption = queueElement("p", undefined, "task-meta");
  latest.append(preview, caption);
  const video = queueElement("video");
  video.controls = true;
  video.preload = "metadata";
  video.hidden = true;
  const gallery = queueElement("div", undefined, "watch-gallery");
  watch.append(withHelp(queueElement("h4", "Watch playtest"), "Latest captured frames and recording from this playtest, when available."), latest, video, gallery);
  card.append(watch);
  return {card, title, state, metadata, note, watch, preview, caption, video, gallery};
}

function updateQueueCard(items, request) {
  const job = request.job || {};
  const state = job.state || request.submission;
  items.title.textContent = request.request_id + (request.recording_source === "worker"
    ? " · recorded playtest" : (request.kind ? " · " + request.kind : ""));
  items.state.textContent = state || "unavailable";
  items.state.className = "pill queue-" + state;
  const metadata = [
    ["Task", request.task_id], ["Attempt", request.attempt_id],
    ["Pinned revision", request.revision], ["Command", request.arguments?.join(" ")],
    ["Captured binary SHA-256", request.binary_sha256],
    ["Queue job", job.id], ["Profile", job.profile],
    ["Queue exit code", job.exit_code], ["Submission exit code", request.submission_returncode],
    ["Queue log", job.log], ["Retained log", request.retained_log],
  ];
  const signature = JSON.stringify(metadata);
  if (items.metadata.dataset.signature !== signature) {
    items.metadata.replaceChildren();
    for (const [label, value] of metadata) {
      if (value === undefined || value === null) continue;
      items.metadata.append(queueElement("dt", label), queueElement("dd", String(value), "code"));
    }
    items.metadata.dataset.signature = signature;
  }
  items.note.textContent = request.note || "Queue execution result; acceptance remains in Factory review.";
  items.watch.hidden = request.kind !== "walk" || request.native === true;
  if (items.watch.hidden) return;
  const media = request.media || {};
  const latest = media.latest;
  items.preview.hidden = !latest;
  if (latest && items.preview.dataset.modified !== latest.modified) {
    items.preview.src = factoryUrl(latest.url) + "?frame=" + latest.modified;
    items.preview.dataset.modified = latest.modified;
  }
  if (latest) {
    const prefix = state === "walking" && request.available ? "Latest captured frame" : "Last captured frame";
    items.caption.textContent = prefix + " · " + displayTime(latest.captured_at);
  } else {
    items.caption.textContent = media.requested_watch || job.watch
      ? (["queued", "running", "walking"].includes(state) ? "Waiting for the first game frame…" : "No watch frame available")
      : "Live frame capture was not requested";
  }
  const recording = media.recording;
  items.video.hidden = !recording;
  if (recording && items.video.dataset.url !== recording.url) {
    items.video.src = factoryUrl(recording.url);
    items.video.dataset.url = recording.url;
  }
  const photos = media.screenshots || [];
  const gallerySignature = JSON.stringify(photos);
  if (items.gallery.dataset.signature !== gallerySignature) {
    items.gallery.replaceChildren();
    for (const photo of photos) {
      const link = queueElement("a");
      link.href = factoryUrl(photo.url);
      link.target = "_blank";
      link.rel = "noopener";
      const image = queueElement("img");
      image.src = factoryUrl(photo.url);
      image.alt = photo.label || photo.name.slice(33, -4);
      image.loading = "lazy";
      link.append(image, queueElement("span", image.alt, "task-meta"));
      items.gallery.append(link);
    }
    items.gallery.dataset.signature = gallerySignature;
  }
}

// Native task links and adapter requests can refer to the same queue job.
// Keep the richer adapter card (including any captured playtest media).
function runQueueJobs(state) {
  if (state.pwq_jobs === undefined) return undefined;
  const requests = [...state.pwq_jobs];
  const seen = new Set(requests.map(request => request.job?.id));
  for (const [taskId, task] of Object.entries(state.tasks)) {
    for (const job of task.queue_jobs || []) {
      if (seen.has(job.id)) continue;
      seen.add(job.id);
      requests.push({
        request_id: "linked:" + job.id, native: true, task_id: taskId, attempt_id: job.attempt_id,
        kind: job.phase, revision: job.revision, job,
      });
    }
  }
  return requests;
}

function renderRoadside(jobs) {
  const section = document.getElementById("roadside-jobs");
  const list = document.getElementById("roadside-job-list");
  section.hidden = jobs === undefined;
  if (section.hidden) return;
  revealLinkedQueue();
  let running = 0;
  let queued = 0;
  for (const request of jobs) {
    const state = request.job?.state || request.submission;
    if (state === "queued") queued++;
    if (state === "running" || state === "walking") running++;
  }
  panelSummary("roadside-jobs", [jobs.length + (jobs.length === 1 ? " job" : " jobs"),
    running && running + " running", queued && queued + " queued"].filter(Boolean).join(" · "));
  if (!jobs.length) {
    queueCards.clear();
    list.replaceChildren(queueElement("p", "No work queue jobs submitted.", "empty"));
    return;
  }
  list.querySelector(".empty")?.remove();
  const present = new Set(jobs.map((request) => request.request_id));
  for (const [id, items] of queueCards) {
    if (!present.has(id)) {
      items.card.remove();
      queueCards.delete(id);
    }
  }
  const sorted = [...jobs].sort((a, b) => Number(b.kind === "walk") - Number(a.kind === "walk"));
  for (const request of sorted) {
    if (!queueCards.has(request.request_id)) {
      const items = makeQueueCard();
      queueCards.set(request.request_id, items);
      if (request.kind === "walk") list.prepend(items.card);
      else list.append(items.card);
    }
    updateQueueCard(queueCards.get(request.request_id), request);
  }
}

window.addEventListener("hashchange", () => {
  queueLinkPending = linkedQueue();
  revealLinkedQueue();
});

function assignmentHeading(tag, title, text) {
  const heading = queueElement("div", undefined, "assignment-heading");
  const label = tag === "h2" ? "Copy all text" : "Copy text";
  const copy = queueElement("button", label, "merge-copy");
  copy.type = "button";
  copy.setAttribute("aria-label", label + " for " + title);
  const status = queueElement("span", "", "task-meta");
  status.setAttribute("role", "status");
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(text);
      status.textContent = "Copied";
    } catch {
      status.textContent = "Text selected. Copy it manually.";
      const field = queueElement("textarea");
      field.readOnly = true;
      field.value = text;
      field.setAttribute("aria-label", title);
      heading.append(field);
      field.focus();
      field.select();
      field.addEventListener("blur", () => {
        field.remove();
        status.textContent = "";
      }, {once: true});
    }
  });
  const name = withHelp(queueElement(tag, title), tag === "h2"
    ? "Unfinished tasks across all projects, including queued and blocked work. Active shows registered runs in progress for one lane."
    : "This controller’s unfinished tasks. Its heartbeat shows when the controller last reported, even while workers are idle.");
  withHelp(copy, tag === "h2" ? "Copy every agent’s assignments and wait reasons as plain text." :
    "Copy this agent’s tasks and wait reasons, including collapsed tasks.");
  heading.append(name, copy, status);
  return heading;
}

let lastAssignmentText;
function renderAssignments(flows) {
  const panel = document.getElementById("flow-assignments");
  // Update clocks independently of task text, including while copying a selection.
  refreshControllerBeats(flows);
  for (const row of panel.querySelectorAll(".controller-beat")) {
    updateControllerBeat(row, controllerBeats.get(row.dataset.group));
  }
  // A refresh must not clear a selection between dragging and pressing Ctrl+C.
  const selection = window.getSelection?.();
  if (selection && !selection.isCollapsed && selection.containsNode(panel, true)) return;
  const reports = [];
  const expanded = new Set([...panel.querySelectorAll("details[open]")].map(node => node.dataset.group));
  const grid = queueElement("div", undefined, "assignment-grid");
  const priority = {working: 0, reviewing: 0, checking: 0, verifying: 0, verify: 1, stage: 2, blocked: 4};
  for (const flow of flows || []) {
    const match = /^(.+)-agent([1-9][0-9]*)$/.exec(flow.group);
    if (!match) continue;
    const card = queueElement("article", undefined, "queue-card");
    const title = `${match[1]} · Agent ${match[2]}`;
    const clock = queueElement("small", undefined, "controller-beat");
    clock.dataset.group = flow.group;
    updateControllerBeat(clock, flow.controller_heartbeat);
    card.append(clock);
    const lines = [title];
    function note(row, tag, text, style) {
      lines.push(text);
      row.append(queueElement(tag, text, style));
    }
    const names = new Set(flow.assignments);
    const jobs = (flow.jobs || []).filter(job => names.has(job.name))
      .sort((a, b) => (priority[a.phase] ?? 3) - (priority[b.phase] ?? 3));
    if (!flow.assignments) {
      note(card, "p", flow.state_unavailable ? "Flow state unavailable" : "No fresh assignment data");
    } else {
      if (!jobs.length) note(card, "p", "No pending tasks");
      if (flow.sync_conflict) note(card, "p", "Main sync conflict", "assignment-conflict");
      if (flow.lane_wait) note(card, "p", flow.lane_wait, "task-meta");
    }
    const extra = queueElement("details");
    extra.dataset.group = flow.group;
    extra.open = expanded.has(flow.group);
    if (jobs.length > 4) extra.append(withHelp(queueElement("summary", `${jobs.length - 4} more tasks`), "Show the remaining unfinished tasks for this agent."));
    jobs.forEach((job, index) => {
      const row = index < 4 ? card : extra;
      const phase = job.wait_reason && job.phase === "ready" ? "waiting" : job.phase;
      const task = queueElement("p");
      const [label, help] = Object.hasOwn(flowPhases, phase) ? flowPhases[phase] : [phase, "Current phase reported by the controller."];
      const state = withHelp(queueElement("span", label, "assignment-phase"), help);
      state.dataset.phase = phase;
      task.append(state, " ", queueElement("span", job.name, "assignment-name"));
      row.append(task);
      lines.push(label + " " + job.name);
      if (job.wait_reason) note(row, "small", job.wait_reason, "task-meta");
    });
    if (jobs.length > 4) card.append(extra);
    const text = lines.join("\n");
    reports.push(text);
    card.prepend(assignmentHeading("h3", title, text));
    grid.append(card);
  }
  const text = reports.join("\n\n");
  if (text === lastAssignmentText && panel.querySelector(".assignment-grid")) return;
  lastAssignmentText = text;
  panel.hidden = !grid.children.length;
  panel.replaceChildren(assignmentHeading("h2", "Agent assignments · all projects", text), grid);
}

function renderFlows(flows) {
  renderAssignments(flows);
  const section = document.getElementById("flow-jobs");
  const list = document.getElementById("flow-job-list");
  section.hidden = !flows?.length;
  if (section.hidden) return;
  list.replaceChildren();
  let verified = 0;
  let total = 0;
  for (const flow of flows) {
    verified += flow.throughput.verified;
    total += flow.throughput.total;
    const card = queueElement("article", undefined, "queue-card");
    card.append(withHelp(queueElement("h3", flow.group), "Controller history for this group, including completed jobs and prerequisites."));
    card.append(queueElement("p", `Throughput: ${flow.throughput.verified}/${flow.throughput.total} verified`, "task-meta"));
    const jobs = queueElement("ul");
    if (flow.refill) {
      const {ready, status, created} = flow.refill;
      card.append(queueElement("p", `Next batch requested · ${ready} ready · ${status} · ${displayTime(created * 1000)}`));
    }
    if (flow.lane_wait) card.append(queueElement("p", flow.lane_wait, "task-meta"));
    for (const edge of flow.upstream || []) {
      const pin = edge.revision.slice(0, 10);
      const label = edge.cycle ? "Dependency cycle" :
        edge.status === "verified" ? "Verified prerequisite" : "Waiting on";
      card.append(queueElement("p", `${label} · ${edge.source}@${pin} (${edge.status}) → ${edge.job}`, "task-meta"));
    }
    for (const job of flow.jobs) {
      const attempt = job.attempt ? ` · attempt ${job.attempt}` : "";
      const minutes = Math.max(0, Math.floor((Date.now() / 1000 - job.wait_since) / 60));
      const elapsed = job.wait_since ? ` (${minutes ? minutes + " min" : "<1 min"})` : "";
      const reason = job.wait_reason ? ` · ${job.wait_reason}${elapsed}` : "";
      const label = Object.hasOwn(flowPhases, job.phase) ? flowPhases[job.phase][0] : job.phase;
      jobs.append(queueElement("li", `${job.name}: ${label}${attempt}${reason}`));
    }
    card.append(jobs);
    if (flow.last_activity) {
      const kind = flow.last_activity.item_type ? ` · ${flow.last_activity.item_type}` : "";
      card.append(queueElement("p", `Last meaningful work · ${flow.last_activity.job}${kind}`,
        "task-meta"));
    } else {
      card.append(queueElement("p", "No meaningful launch activity recorded.", "task-meta"));
    }
    list.append(card);
  }
  panelSummary("flow-jobs", `${flows.length} ${flows.length === 1 ? "flow" : "flows"} · ${verified}/${total} verified`);
}
