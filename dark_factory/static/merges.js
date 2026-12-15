"use strict";

(() => {
  let previous;
  let refreshing = false;
  const target = document.getElementById("merge-history");
  const notice = document.getElementById("merge-notice");

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function identity(entry) {
    const wrapper = element("div");
    const line = element("div", undefined, "merge-identity");
    line.append(element("code", entry.merge.slice(0, 12), "merge-sha"));
    const copy = element("button", "Copy SHA", "merge-copy");
    copy.type = "button";
    withHelp(copy, "Copy the complete Git commit ID for this merge.");
    const full = element("details", undefined, "merge-full");
    full.dataset.mergeId = entry.task_id;
    full.append(withHelp(element("summary", "Full commit SHA"), "Show the complete Git commit ID for this merge."), element("code", entry.merge));
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(entry.merge);
        copy.textContent = "Copied";
        setTimeout(() => { copy.textContent = "Copy SHA"; }, 1500);
      } catch { full.open = true; }
    });
    line.append(copy);
    wrapper.append(line, full);
    return wrapper;
  }

  function deliveryRow(entry, openIds) {
    const row = element("article", undefined, "merge-row");
    const task = element("div");
    task.append(taskHeading("h3", entry.name, entry.agent_id), element("p", entry.task_id, "task-meta"));
    const detail = element("div");
    if (entry.merge) {
      detail.append(element("h3", entry.subject), element("p",
        displayTime(entry.timestamp), "task-meta"));
      const sha = identity(entry);
      if (openIds.has(entry.task_id)) sha.querySelector("details").open = true;
      row.append(task, detail, sha);
    } else {
      if (entry.reason) detail.append(element("p", entry.reason, "merge-warning"));
      if (entry.recorded_identity) {
        detail.append(element("p", "Recorded identity: " + entry.recorded_identity, "code"));
      }
      row.append(task, detail);
    }
    detail.append(element("p", entry.destination || "Destination unavailable", "code"));
    if (entry.target_branch) detail.append(element("p", "Target: " + entry.target_branch, "task-meta"));
    else detail.append(element("p", "Adapter: " + entry.adapter, "task-meta"));
    return row;
  }

  function list(entries, openIds) {
    const result = element("div", undefined, "merge-list");
    for (const entry of entries) result.append(deliveryRow(entry, openIds));
    return result;
  }

  function render(data) {
    const opens = new Set([...target.querySelectorAll("details[open]")].map((node) => node.dataset.mergeId));
    const sections = [data.merged_main.length
      ? list(data.merged_main, opens)
      : element("p", "No verified merges into local main yet.", "empty")];
    for (const [key, title, help] of [
      ["unverified", "Recorded Git deliveries needing verification", "The monitor could not confirm these deliveries in local Git history."],
      ["other_git", "Verified merges into other target branches", "These deliveries reached a different branch, such as an agent’s integration branch."],
      ["non_git", "Other recorded deliveries", "Deliveries through another method, such as copying a file."],
    ]) {
      if (!data[key].length) continue;
      const subsection = element("section", undefined, "merge-subsection");
      subsection.append(withHelp(element("h3", title), help), list(data[key], opens));
      sections.push(subsection);
    }
    target.replaceChildren(...sections);
  }

  function updateSummary(data, stale = false) {
    if (!data) {
      panelSummary("merge-panel", "History unavailable");
      return;
    }
    const other = data.other_git.length + data.non_git.length;
    panelSummary("merge-panel", [data.merged_main.length + " verified",
      data.unverified.length && data.unverified.length + " unverified",
      other && other + " other deliveries",
      stale && "showing previous history"].filter(Boolean).join(" · "));
  }

  async function refreshMerges() {
    if (refreshing || !target) return;
    refreshing = true;
    try {
      const response = await fetch(factoryUrl("/api/merges"), {cache: "no-store", signal: AbortSignal.timeout(10000)});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Merge history unavailable");
      if (JSON.stringify(data) !== JSON.stringify(previous)) render(data);
      previous = data;
      updateSummary(data);
      notice.hidden = true;
    } catch (error) {
      notice.textContent = (previous ? "Showing previous merge information. " : "") + error.message;
      notice.hidden = false;
      updateSummary(previous, true);
    } finally { refreshing = false; }
  }

  document.getElementById("refresh")?.addEventListener("click", refreshMerges);
  refreshMerges();
  setInterval(refreshMerges, 3000);
})();
