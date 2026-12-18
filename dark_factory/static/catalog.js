"use strict";

(() => {
  const list = document.getElementById("catalog-runs");
  const notice = document.getElementById("catalog-notice");
  const healthSummary = document.getElementById("catalog-heartbeats");
  const tabs = document.getElementById("project-tabs");
  const filters = [...document.querySelectorAll("[data-run-filter]")];
  const filterLabels = new Map(filters.map(button => [button.dataset.runFilter, button.textContent.trim()]));
  const filterHelp = {
    active: "Live runs plus all Managed work, including code review, integration checks, builds, playtests and queue waits. Counts overlap with Managed.",
    managed: "The worker has stopped and the controller still owns the next step. These runs also appear in Active.",
    waiting: "Stopped runs that need attention or have uncertain ownership. For jobs waiting on a queue slot, look in Active.",
    outside: "Stopped runs whose tasks are absent from the controller’s current job list. They may belong to a previous batch.",
    all: "Every registered run in this section, counted once, including history and unavailable runs.",
    history: "Finished, cancelled, verified or superseded runs. Verification can finish before delivery to main.",
    unavailable: "The monitor could not read these run records, so their current status is unknown.",
  };
  for (const button of filters) withHelp(button, filterHelp[button.dataset.runFilter]);

  function matches(run, filter) {
    return filter === "all" || run.state === filter || (filter === "active" && run.state === "managed");
  }

  // Only direct owners of a live job share its status. Inherited revisions and
  // the last successful job are historical context.
  function queueActivity(queue) {
    const activity = new Map();
    const operations = {test: "Testing", build: "Building", check: "Checking", gate: "Quality gate", verify: "Integration checks"};
    for (const kind of ["waiting", "build", "playtest"]) {
      for (const job of queue?.[kind] || []) {
        let label = operations[job.operation] || job.operation;
        if (kind === "playtest") label = "Playtesting";
        if (kind === "waiting") label = "Queued · " + (job.operation === "verify" ? "integration checks" : job.operation);
        for (const owner of job.tasks || []) {
          activity.set(owner.run + "/" + owner.task, {label, kind});
        }
      }
    }
    return activity;
  }

  function activityBadge(run, activity) {
    if (!matches(run, "active")) return null;
    for (const task of run.tasks || []) {
      const job = activity.get(run.id + "/" + task.id);
      if (job) return withHelp(element("span", job.label, "pill activity-" + job.kind),
        workHelp[job.kind === "waiting" ? "Waiting" : job.kind === "playtest" ? "Current playtest" : "Current build"]);
    }
    // The monitor exposes the phase only in the display note. It never determines filter membership.
    const phase = run.note?.match(/^Managed by flow · (\w+)$/)?.[1];
    if (phase && Object.hasOwn(flowPhases, phase)) {
      const [label, help] = flowPhases[phase];
      return withHelp(element("span", label[0].toUpperCase() + label.slice(1), "pill activity-" + phase), help);
    }
    return null;
  }

  let catalog;
  let projectRuns = [];
  let shared = [];
  let selectedFilter = "active";
  let loading = false;

  function element(tag, text, className) {
    const item = document.createElement(tag);
    if (text !== undefined) item.textContent = text;
    if (className) item.className = className;
    return item;
  }

  function render() {
    if (!catalog) return;
    const runs = shared;
    let activeCount = 0;
    for (const button of filters) {
      const key = button.dataset.runFilter;
      const count = runs.filter(run => matches(run, key)).length;
      if (key === "active") activeCount = count;
      button.textContent = filterLabels.get(key) + " (" + count + ")";
      button.setAttribute("aria-pressed", String(key === selectedFilter));
    }
    const hasLanes = lastJobs?.lanes?.length;
    const heading = document.querySelector("#run-catalog .catalog-heading");
    if (heading) heading.textContent = hasLanes ? "Shared integration · Runs" : "Runs";
    renderRunLists(list, runs, selectedFilter, queueActivity(lastJobs));
    if (hasLanes && selectedFilter === "active" && !activeCount) {
      list.replaceChildren(element("p", "No active shared runs. See each agent’s Runs below for lane tasks.", "empty"));
    }
  }

  globalThis.laneRunList = function() {
    const node = element("details", undefined, "panel run-catalog");
    node.open = true;
    const heading = element("summary", "Runs", "catalog-heading");
    withHelp(heading, "Runs assigned to this agent’s branch. Choose a filter or select a run to inspect its tasks and evidence.");
    const delivery = element("section");
    const pinned = element("div", undefined, "catalog-runs");
    delivery.hidden = true;
    delivery.append(withHelp(element("p", "Open delivery", "task-meta"),
      "A pending merge to main stays visible even when it falls outside the current filter."), pinned);
    const buttons = element("div", undefined, "catalog-filters");
    const cards = element("div", undefined, "catalog-runs");
    node.append(heading, delivery, buttons, cards);
    let selected = "active";
    let runs = [];
    let activity = new Map();
    function renderLane() {
      for (const button of buttons.children) {
        const key = button.value;
        const count = runs.filter(run => matches(run, key)).length;
        button.textContent = filterLabels.get(key) + " (" + count + ")";
        button.setAttribute("aria-pressed", String(key === selected));
      }
      renderRunLists(cards, runs, selected, activity, pinned);
    }
    for (const key of filterLabels.keys()) {
      const button = element("button");
      button.type = "button";
      button.value = key;
      withHelp(button, filterHelp[key]);
      button.addEventListener("click", () => { selected = key; renderLane(); });
      buttons.append(button);
    }
    return {node, update(next, queue) {
      runs = next;
      activity = queueActivity(queue);
      renderLane();
    }};
  };

  function hasOpenDelivery(run) {
    return run.tasks?.some(task => typeof task.id === "string" && task.id.startsWith("merge-lanes-") &&
      ["main", "master"].includes(task.git?.target_branch) && task.status &&
      !["delivered", "completed", "cancelled"].includes(task.status));
  }

  function renderRunLists(list, runs, selectedFilter, activity, pinned) {
    const container = pinned ? list.parentElement : list;
    const focused = container.contains(document.activeElement) && document.activeElement?.dataset.runId;
    const visibleRun = run => matches(run, selectedFilter);
    if (pinned) {
      renderCards(pinned, runs.filter(run => !visibleRun(run) && hasOpenDelivery(run)), activity);
      pinned.parentElement.hidden = !pinned.children.length;
    }
    list.dataset.category = selectedFilter;
    const visible = runs.filter(visibleRun);
    if (pinned) visible.sort((a, b) => Number(hasOpenDelivery(b)) - Number(hasOpenDelivery(a)));
    renderCards(list, visible, activity);
    if (!list.children.length) {
      const hasWaiting = pinned && selectedFilter === "active" && runs.some(run => matches(run, "waiting"));
      list.append(element("p", hasWaiting ? "No active runs. Select Waiting to see runs that need attention."
        : "No runs in this category.", "empty"));
    }
    if (focused) [...container.querySelectorAll("[data-run-id]")]
      .find((card) => card.dataset.runId === focused)?.focus({preventScroll: true});
  }

  function renderCards(list, runs, activity) {
    list.replaceChildren();
    for (const run of runs) {
      if (!/^[0-9a-f]{64}$/.test(run.id)) continue;
      const card = element("a", undefined, "catalog-run");
      card.href = "/runs/" + run.id + "/";
      card.dataset.runId = run.id;
      if (run.id === factoryRunId) card.setAttribute("aria-current", "page");
      const heading = element("div", undefined, "catalog-run-heading");
      heading.append(element("strong", run.name || "Unnamed run"),
        withHelp(element("span", run.id === factoryRunId ? "Viewing" : filterLabels.get(run.state), "pill catalog-" + run.state),
          run.id === factoryRunId ? "This run is open in the task board and detail panels below." : filterHelp[run.state]));
      const badge = activityBadge(run, activity);
      const revision = run.revision ? "Revision " + run.revision : "Unavailable";
      const tasks = run.tasks || [];
      const total = tasks.length;
      const reconciled = tasks.filter(task => task.status === "completed").length;
      card.append(heading, element("p", revision + (run.state !== "unavailable"
        ? " · " + run.delivered + "/" + total + " delivered" + (reconciled ? " · " + reconciled + " reconciled" : "") : ""), "task-meta"));
      if (badge) card.append(badge);
      const group = run.flow_group || run.project_group?.id;
      if (matches(run, "active") && group) {
        const clock = withHelp(element("small", undefined, "catalog-controller"),
          "Last report from the controller for " + group + ". The worker below can stop while checks or code review continue.");
        clock.dataset.group = group;
        clock.hidden = !run.flow_group && run.state !== "managed" && !controllerBeats.has(group);
        updateControllerBeat(clock, controllerBeats.get(group));
        card.append(clock);
      }
      if (run.note && !(badge && run.state === "managed")) card.append(element("p", run.note, "task-meta"));
      const taskList = element("ul", undefined, "catalog-tasks");
      for (const task of tasks) {
        const row = element("li");
        const health = taskHeartbeat(task);
        const status = taskDisplayStatus(task) || "unknown";
        row.append(taskHeading("span", task.name || task.id, task.agent_id, "catalog-task-name", health),
          element("span", taskStatusLabel(status), "pill " + status));
        if (task.stall_reason) row.append(element("small", "Stalled: " + task.stall_reason));
        if (task.worker) {
          const worker = element("small");
          if (matches(run, "active")) {
            const status = {healthy: "Worker live", unhealthy: "Worker stalled", stopped: "Worker stopped",
              "awaiting-supervisor": "Worker stopped", unknown: "Worker heartbeat unknown"};
            worker.append(element("strong", status[health]), " · ");
          }
          worker.append(workersWithHeartbeats(task, health));
          row.append(worker);
        }
        for (const job of task.queue_jobs || []) {
          row.append(element("small", "PWQ " + job.phase + " · " + job.state + " · " + job.id.slice(0, 8)));
        }
        taskList.append(row);
      }
      if (total) card.append(taskList);
      card.addEventListener("click", (event) => {
        if (run.id === factoryRunId && plainLinkClick(event)) {
          event.preventDefault();
          revealPanel("selected-run");
          return;
        }
        confirmRunSwitch(event);
      });
      list.append(card);
    }
  }

  function renderHeartbeatSummary() {
    const counts = {healthy: 0, unhealthy: 0, "awaiting-supervisor": 0, inactive: 0};
    for (const run of projectRuns) {
      for (const task of run.tasks) {
        const health = task.stall_reason ? "unhealthy" : taskHeartbeat(task);
        counts[Object.hasOwn(counts, health) ? health : "inactive"]++;
      }
    }
    healthSummary.replaceChildren();
    for (const [label, count] of Object.entries(counts)) {
      const item = element("span");
      const icon = heartbeat("Tasks", label === "inactive" ? "stopped" : label);
      icon.setAttribute("aria-hidden", "true");
      icon.removeAttribute("title");
      item.append(icon, count + " " + taskStatusLabel(label).toLowerCase());
      healthSummary.append(item);
    }
  }

  function renderProjects() {
    const projects = new Map();
    for (const run of catalog.runs) {
      const {id, name} = run.project_group;
      if (!projects.has(id)) projects.set(id, {id, name, runs: []});
      projects.get(id).runs.push(run);
    }
    const current = catalog.runs.find(run => run.id === factoryRunId);
    const selected = current?.project_group.id;
    projectRuns = projects.get(selected)?.runs || [];
    renderHeartbeatSummary();
    const focused = document.activeElement?.dataset.projectGroup;
    tabs.replaceChildren();
    for (const project of [...projects.values()].sort((a, b) => a.name.localeCompare(b.name))) {
      const link = element("a", project.name);
      link.dataset.projectGroup = project.id;
      withHelp(link, project.id === selected ? "Currently selected project. Assignments above the runs cover all projects." :
        "Open this project’s most recent active run, or its latest run if none are active.");
      link.href = (project.id === selected ? current : project.runs[0]).url;
      if (project.id === selected) {
        link.setAttribute("aria-current", "true");
        link.addEventListener("click", event => { if (plainLinkClick(event)) event.preventDefault(); });
      } else {
        link.addEventListener("click", confirmRunSwitch);
      }
      tabs.append(link);
    }
    tabs.hidden = !projects.size;
    if (focused) [...tabs.children].find(link => link.dataset.projectGroup === focused)
      ?.focus({preventScroll: true});
    refreshSharedRuns();
  }

  function refreshSharedRuns() {
    if (!catalog) return;
    shared = sharedRuns(projectRuns, lastJobs?.lanes);
    renderWork({runs: projectRuns, shared, error: catalog.error});
    render();
  }

  globalThis.refreshSharedRuns = refreshSharedRuns;

  async function refreshCatalog() {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch("/api/runs", {cache: "no-store", signal: AbortSignal.timeout(30000)});
      if (!response.ok) throw new Error("Run registry unavailable");
      const data = await response.json();
      if (JSON.stringify(data) !== JSON.stringify(catalog)) {
        catalog = data;
        renderProjects();
      }
      notice.textContent = data.error || "";
    } catch (error) {
      notice.textContent = (catalog ? "Showing previous run catalog. " : "") + error.message;
    } finally { loading = false; }
  }

  for (const button of filters) button.addEventListener("click", () => {
    selectedFilter = button.dataset.runFilter;
    render();
  });
  document.getElementById("refresh")?.addEventListener("click", refreshCatalog);
  refreshCatalog();
  setInterval(refreshCatalog, 5000);
})();
