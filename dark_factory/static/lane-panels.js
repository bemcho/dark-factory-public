"use strict";

(() => {
  const panels = new Map();
  let projectPath;
  let projectGroup;

  const meta = text => workText("p", text, "task-meta");
  function button(label, className) {
    const node = workText("button", label, className);
    node.type = "button";
    return withHelp(node, label === "Copy command" ? "Copy the launch command to paste into a terminal. This does not start the app." :
      label === "Newest commits" ? "Return to the latest commits on this branch." : "Show the next page of older commits.");
  }
  function disclosure(label, rows, open = false) {
    const node = document.createElement("details");
    const count = workText("span", "", "count");
    const summary = workText("summary", label + " ");
    node.open = open;
    withHelp(summary, workHelp[label]);
    summary.append(count);
    node.append(summary, rows);
    return {node, count};
  }
  function link(run, id, label, key) {
    const node = taskLink(encodeURIComponent(run), id, label);
    node.dataset.focusKey = JSON.stringify([key, run, id]);
    return node;
  }

  // The controls stay mounted. Restore nested disclosures and task-link focus
  // when their rows change, including jobs moving between queue columns.
  function replaceRows(scope, render) {
    const open = new Set([...scope.querySelectorAll("details[data-row-key][open]")]
      .map(node => node.dataset.rowKey));
    const focus = scope.contains(document.activeElement) && document.activeElement.dataset.focusKey;
    render();
    for (const node of scope.querySelectorAll("details[data-row-key]")) {
      node.open = open.has(node.dataset.rowKey);
    }
    if (focus) [...scope.querySelectorAll("[data-focus-key]")]
      .find(node => node.dataset.focusKey === focus)?.focus({preventScroll: true});
  }

  function jobTasks(tasks, key) {
    const list = document.createElement("ul");
    for (const task of tasks) {
      const item = document.createElement("li");
      item.append(task.run ? link(task.run, task.task, task.name, key) : workText("strong", task.name),
        " · " + task.kind);
      if (task.worker) item.append(workText("small", " · " + workerLabel(task)));
      list.append(item);
    }
    return list;
  }
  function jobRow(job) {
    const row = document.createElement("article");
    row.append(jobSummary(job, "Queue slot"));
    if (job.wait_reason) row.append(meta(job.wait_reason));
    const owners = jobTasks(job.tasks, job.id + ":owners");
    row.append(owners.children.length ? owners : meta("No current task owner identified."));
    const inherited = jobTasks(job.inherited_tasks || [], job.id + ":inherited");
    const count = inherited.children.length;
    if (count) {
      const details = document.createElement("details");
      details.dataset.rowKey = job.id;
      const summary = workText("summary", count + (count === 1 ? " inherited task revision" : " inherited task revisions"));
      summary.dataset.focusKey = job.id;
      details.append(withHelp(summary, "Earlier task revisions included in this build through Git history. They do not own this job."), inherited);
      row.append(details);
    }
    return row;
  }

  function binaryControl(label, newest = false) {
    const node = document.createElement("div");
    const command = workText("code", "", "task-meta retained-command");
    const copy = button("Copy command", "merge-copy");
    copy.setAttribute("aria-label", label ? "Copy run command for " + label : "Copy run latest binary command");
    const feedback = workText("span", "", "task-meta");
    feedback.setAttribute("role", "status");
    const line = document.createElement("p");
    line.append(command, " ", copy, " ", feedback);
    const info = workText("p", "", "task-meta binary-info");
    const missing = meta("No latest binary available for this lane.");
    if (newest) node.className = "newest-binary";
    node.append(withHelp(workText("strong", label || "Run latest binary"), workHelp["Run latest binary"]), info, line, missing);
    let version = 0;
    copy.addEventListener("click", async () => {
      const attempt = ++version;
      let message;
      try {
        await navigator.clipboard.writeText(command.textContent);
        message = "Copied";
      } catch {
        message = "Clipboard unavailable. Select and copy the command.";
      }
      if (attempt === version) feedback.textContent = message;
    });
    return {
      node,
      update(binary) {
        const nextCommand = binary?.command || "";
        if (nextCommand !== command.textContent) {
          version++;
          feedback.textContent = "";
          command.textContent = nextCommand;
        }
        line.hidden = info.hidden = !nextCommand;
        missing.hidden = Boolean(nextCommand);
        renderBinaryInfo(info, binary, {compact: Boolean(label), newest});
      },
    };
  }

  function queueColumns() {
    const node = workText("div", "", "work-columns");
    const binary = binaryControl();
    const columns = [
      ["build", "Current build", "No build running."],
      ["playtest", "Current playtest", "No playtest running."],
      ["waiting", "Waiting", "No jobs waiting."],
    ].map(([kind, label, empty]) => {
      const section = document.createElement("section");
      const rows = document.createElement("div");
      rows.setAttribute("role", "status");
      const heading = withHelp(workText("h3", label), workHelp[label]);
      section.append(heading, rows);
      if (kind === "build") section.append(binary.node);
      node.append(section);
      return {kind, rows, empty, signature: undefined};
    });
    return {
      node,
      update(lane) {
        const changes = columns.map(column => ({column, jobs: lane[column.kind],
          signature: JSON.stringify(lane[column.kind])})).filter(({column, signature}) => signature !== column.signature);
        if (changes.length) replaceRows(node, () => {
          for (const {column, jobs, signature} of changes) {
            column.rows.replaceChildren(...(jobs.length ? jobs.map(jobRow) : [meta(column.empty)]));
            column.signature = signature;
          }
        });
        binary.update(lane.latest_binary);
      },
    };
  }

  function taskRow({task, run}, description) {
    const row = document.createElement("article");
    row.append(link(run.id, task.id, task.name), meta(description));
    return row;
  }
  function reworkRow(record) {
    const {task, run} = record;
    const row = taskRow(record, run.name + " · " + task.status.replaceAll("-", " "));
    if (task.worker) row.append(meta(workerLabel(task)));
    for (const issue of task.rework) {
      row.append(workText("p", issue.reason), meta([issue.source, issue.actor, displayTime(issue.time),
        issue.reference].filter(Boolean).join(" · ")));
    }
    return row;
  }
  function completedRow(record) {
    const {task, run} = record;
    const {checks} = task.completed;
    const row = taskRow(record, run.name === task.name ? task.id : run.name);
    row.append(deliverySummary(task.completed));
    if (task.worker) row.append(meta(workerLabel(task)));
    if (checks.length) {
      const details = document.createElement("details");
      details.dataset.rowKey = JSON.stringify([run.id, task.id]);
      const list = document.createElement("ul");
      for (const check of checks) list.append(workText("li", check.name + " — " + check.method));
      const summary = workText("summary", checks.length + " passed checks");
      summary.dataset.focusKey = details.dataset.rowKey;
      details.append(withHelp(summary, "Checks that passed before delivery and the method used for each one."), list);
      row.append(details);
    }
    return row;
  }
  function searchable({task, run}) {
    const {identity, checks} = task.completed;
    return [run.name, task.name, task.id, identity, task.worker, workerLabel(task),
      ...contributorEntries(task).map(([name]) => name), ...checks.map(check => check.name + " " + check.method)]
      .join(" ").toLowerCase();
  }
  function completedWork() {
    const rows = document.createElement("div");
    const {node, count} = disclosure("Completed work", rows);
    const search = document.createElement("input");
    search.type = "search";
    withHelp(search, workHelp["Completed work"]);
    search.autocomplete = "off";
    const label = workText("label", "Find a completed task");
    label.append(search);
    rows.before(label);
    let records = [];
    function show() {
      const match = search.value.trim().toLowerCase();
      const matches = records.filter(record => !match || searchable(record).includes(match));
      replaceRows(rows, () => rows.replaceChildren(...(matches.length ? matches.map(completedRow) :
        [meta(match ? "No matching tasks." : "No recorded deliveries.")])));
    }
    search.addEventListener("input", show);
    return {
      node,
      update(tasks) {
        records = tasks.filter(({task}) => task.completed).sort((a, b) =>
          Date.parse(b.task.completed.time) - Date.parse(a.task.completed.time));
        count.textContent = records.length;
        show();
      },
    };
  }

  function gitHistory(branch) {
    const node = document.createElement("details");
    const select = withHelp(document.createElement("select"), "Choose the repository to inspect for this branch.");
    const label = workText("label", "Repository and branch");
    label.append(select);
    const rows = meta("No registered Git destinations for this branch.");
    rows.setAttribute("aria-live", "polite");
    const newest = button("Newest commits");
    const older = button("Older commits");
    newest.hidden = older.hidden = true;
    node.append(withHelp(workText("summary", "Git history"), workHelp["Git history"]), label, rows, newest, older);
    let choices = new Map();
    let request = 0;
    let page = 0;
    let tip;
    let url;

    function pagination(first, more) {
      newest.hidden = !first;
      older.hidden = !more;
      if (document.activeElement === newest && newest.hidden) (more ? older : select).focus();
      if (document.activeElement === older && older.hidden) (first ? newest : select).focus();
    }
    async function load(next = 0) {
      const pending = ++request;
      if (!url) {
        rows.textContent = "No registered Git destinations for this branch.";
        pagination(false, false);
        return;
      }
      rows.textContent = "Loading commits…";
      try {
        const response = await fetch(url + "&page=" + next + (next ? "&tip=" + encodeURIComponent(tip) : ""));
        const data = await response.json();
        if (pending !== request || !node.isConnected) return;
        if (!response.ok) throw new Error(data.error || "Git history unavailable.");
        page = next;
        tip = data.tip;
        const list = document.createElement("ul");
        for (const item of data.commits) list.append(workText("li",
          item.subject + " · " + item.sha.slice(0, 10) + " · " + displayDate(item.date)));
        rows.replaceChildren(list);
        pagination(page > 0, data.more);
      } catch (error) {
        if (pending !== request || !node.isConnected) return;
        rows.textContent = error.message;
        pagination(next > 0, false);
      }
    }
    function selectDestination() {
      const next = choices.get(select.value);
      if (url === next) return;
      url = next;
      request++;
      page = 0;
      tip = undefined;
      pagination(false, false);
      if (node.open) load();
    }
    node.addEventListener("toggle", () => { if (node.open) load(); });
    select.addEventListener("change", selectDestination);
    newest.addEventListener("click", () => load());
    older.addEventListener("click", () => load(page + 1));
    return {
      node,
      update(tasks) {
        const next = new Map();
        for (const {task, run} of tasks) {
          if (task.git?.target_branch !== branch) continue;
          const {destination} = task.git;
          const endpoint = "/runs/" + encodeURIComponent(run.id) + "/api/commit-history?task=" + encodeURIComponent(task.id);
          if (!next.has(destination) || choices.get(destination) === endpoint) next.set(destination, endpoint);
        }
        const selected = select.value;
        const addedOrRemoved = next.size !== choices.size || [...next.keys()].some(key => !choices.has(key));
        choices = next;
        if (addedOrRemoved) {
          select.replaceChildren(...[...choices.keys()].map(repo => new Option(repo + " · " + branch, repo)));
          if (choices.has(selected)) select.value = selected;
        }
        selectDestination();
      },
    };
  }

  function createPanel(branch) {
    const section = workText("section", "", "lane-layout");
    const runs = laneRunList();
    const summary = workText("div", "", "panel work-panel");
    section.append(runs.node, summary);
    const heading = withHelp(workText("h2", ""), "Work on this agent’s integration branch. Several tasks may share a build or playtest.");
    const queue = queueColumns();
    const reworkRows = document.createElement("div");
    const rework = disclosure("Rework", reworkRows, true);
    const completed = completedWork();
    const history = gitHistory(branch);
    const coverage = meta("");
    coverage.setAttribute("role", "status");
    summary.append(heading, queue.node, rework.node, completed.node, history.node, coverage);
    let runsSignature;
    let unavailable = "";
    return {
      section,
      update(lane) {
        const title = lane.label + " · " + branch;
        if (heading.textContent !== title) {
          heading.textContent = title;
          section.setAttribute("aria-label", title);
        }
        queue.update(lane);
        const signature = JSON.stringify([lane.runs, lane.build, lane.playtest, lane.waiting]);
        if (signature !== runsSignature) {
          runsSignature = signature;
          runs.update(lane.runs, lane);
          const tasks = lane.runs.flatMap(run => run.tasks.map(task => ({task, run})));
          const issues = tasks.filter(({task}) => task.rework?.length);
          rework.count.textContent = issues.length;
          replaceRows(reworkRows, () => reworkRows.replaceChildren(...(issues.length
            ? issues.map(reworkRow) : [meta("No outstanding rework recorded.")])));
          completed.update(tasks);
          history.update(tasks);
          const missing = lane.runs.filter(run => run.state === "unavailable").length;
          unavailable = missing ? missing + (missing === 1 ? " registered journal is unavailable." :
            " registered journals are unavailable.") : "";
        }
        const notice = [lane.error, unavailable].filter(Boolean).join(" ");
        if (coverage.textContent !== notice) coverage.textContent = notice;
        coverage.hidden = !notice;
      },
    };
  }

  // The refresh caller can pass [] to clear the current project's lane panels.
  let binarySignature;
  function renderBinaries(lanes, shared) {
    const items = lanes.map(lane => [lane.label, lane.latest_binary]);
    if (lanes.length && shared?.command) items.push(["Shared", shared]);
    const signature = JSON.stringify(items);
    if (signature === binarySignature) return;

    const newest = items.map(([, binary]) => binary)
      .filter(binary => binary?.command && binary.verified && Number.isFinite(binary.ended))
      .sort((a, b) => b.ended - a.ended)[0];
    workEl("lane-binaries").hidden = !items.length;
    workEl("lane-binary-list").replaceChildren(...items.map(([label, binary]) => {
      const control = binaryControl(label, Boolean(newest) && newest === binary);
      control.update(binary);
      return control.node;
    }));
    binarySignature = signature;
  }

  globalThis.renderLanePanels = function renderLanePanels(lanes, shared) {
    renderBinaries(lanes, shared);
    let after = workEl("shared-lane");
    if (!after) return;
    const path = location.pathname;
    const group = lanes.flatMap(lane => lane.runs).find(run => run.project_group?.id)?.project_group.id;
    if (path !== projectPath || (group && projectGroup && group !== projectGroup) || !lanes.length) {
      for (const panel of panels.values()) panel.section.remove();
      panels.clear();
      projectGroup = undefined;
    }
    projectPath = path;
    projectGroup = group || projectGroup;
    const branches = new Set(lanes.map(lane => lane.branch));
    for (const [branch, panel] of panels) {
      if (branches.has(branch)) continue;
      panel.section.remove();
      panels.delete(branch);
    }
    for (const lane of lanes) {
      if (!panels.has(lane.branch)) panels.set(lane.branch, createPanel(lane.branch));
      const panel = panels.get(lane.branch);
      if (after.nextElementSibling !== panel.section) {
        const focus = panel.section.contains(document.activeElement) && document.activeElement;
        after.after(panel.section);
        if (focus && focus !== document.activeElement) focus.focus({preventScroll: true});
      }
      panel.update(lane);
      after = panel.section;
    }
  };
})();
