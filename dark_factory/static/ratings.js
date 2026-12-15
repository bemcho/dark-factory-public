"use strict";

let ratingData;
let ratingSignature;
let ratingsLoading = false;
let ratingsStale = false;
let ratingDescending = true;
let openRatingRow = null;
let ratingCount = 0;
const ratingKind = byId("ratings-kind");
const ratingSort = byId("ratings-sort");

const recorded = value => value ?? "not recorded";
const ratingKey = row => JSON.stringify([row.role, row.entity?.runtime ?? null,
  row.entity?.model ?? null, row.entity?.reasoning_effort ?? null]);
function ratingEntity(entity) {
  const identity = [entity?.runtime, entity?.model, entity?.reasoning_effort];
  return (identity.every(Boolean) ? "" : "unidentified: ") + identity.map(recorded).join(" / ");
}

function ratingLabel(score) {
  if (!score) return "not recorded";
  const value = score.reason || (score.value === null ? "Too few" : score.value.toFixed(1) + " / 100");
  const history = score.reason ? "; " + score.tasks + " tasks; " +
    (score.review_rounds !== undefined ? score.review_rounds + " review rounds" : score.candidates + " candidates") : "";
  return value + " (" + score.numerator + "/" + score.denominator + "; n=" + score.samples + history + ")";
}

function ratingChoices(record) {
  const list = node("ul", undefined, "rating-choices");
  for (const choice of record.ratings || []) {
    const name = choice.rating?.reason ? (choice.kind || "Overall") + " history" :
      choice.scope === "kind" ? choice.kind :
      choice.kind ? choice.kind + " → overall (kind too few)" : "Overall (no kind)";
    const specific = choice.kind && choice.scope === "overall" && choice.kind_rating
      ? "; kind: " + ratingLabel(choice.kind_rating) : "";
    list.append(node("li", name + ": " + ratingLabel(choice.rating) + specific));
  }
  return list;
}

function renderWorkers(taskId) {
  const box = node("div", undefined, "worker-rating-detail");
  box.id = "worker-rating-detail";
  const detail = ratingData?.details[taskId];
  if (!detail) {
    box.append(node("p", ratingData ? "No task history available." : "Loading worker history…", "task-meta"));
    return box;
  }
  box.append(node("p", "Kinds: " + (detail.kinds.join(", ") || "not recorded") +
    " · Fix rounds: " + recorded(detail.fix_rounds) +
    (detail.fix_rounds === null ? " (" + detail.recorded_rejects + " recorded rejections)" : ""), "task-meta"));
  box.append(withHelp(node("h4", "Launches"), "Worker and reviewer starts recorded for this task."));
  if (!detail.launches.length) box.append(node("p", "Launches not recorded.", "task-meta"));
  detail.launches.forEach((launch, index) => {
    const entry = node("article", undefined, "rating-event");
    entry.append(node("strong", (index + 1) + ". " + launch.role + " · " + ratingEntity(launch)),
      fields([["Label", recorded(launch.label)], ["Outcome", recorded(launch.outcome) +
        (launch.exit_code === undefined ? "" : " (exit " + launch.exit_code + ")")],
      ["Duration", launch.seconds === undefined ? "not recorded" : launch.seconds.toFixed(1) + " s"]]),
      ratingChoices(launch));
    box.append(entry);
  });
  if (detail.claims.length) {
    box.append(withHelp(node("h4", "Recorded assignments"), "Past worker selections and the rating data available when each choice was made."));
    for (const claim of detail.claims) {
      const entry = node("article", undefined, "rating-event");
      entry.append(node("strong", recorded(claim.worker) + " · " + ratingEntity(claim)),
        node("p", "Launch details not recorded", "task-meta"), ratingChoices(claim));
      box.append(entry);
    }
  }
  box.append(withHelp(node("h4", "Review rounds"), "Review decisions and fixes across attempts on this task."));
  if (!detail.reviews.length) box.append(node("p", "Reviews not recorded.", "task-meta"));
  detail.reviews.forEach((review, index) => {
    const entry = node("article", undefined, "rating-event");
    entry.append(node("strong", (index + 1) + ". " + recorded(review.verdict)),
      fields([["Reviewer", recorded(review.reviewer ?? review.label)],
        ["Entity", ratingEntity(review)], ["Blocking findings", recorded(review.blocking)],
        ["Report path", recorded(review.report ?? review.reference), "code"]]), ratingChoices(review));
    box.append(entry);
  });
  return box;
}

function ratingCell(row, text) {
  row.append(node("td", text));
}

function updateRatingsSummary() {
  if (!ratingData) {
    panelSummary("ratings-panel", "Ratings unavailable");
    return;
  }
  const unavailable = ratingData.unavailable.length;
  panelSummary("ratings-panel", [ratingKind.value || "Overall",
    ratingCount + (ratingCount === 1 ? " entity" : " entities"),
    ratingsStale ? "showing previous ratings" : ratingData.error ? "coverage incomplete" :
      unavailable ? unavailable + " unavailable" : ""].filter(Boolean).join(" · "));
}

function renderRatingTable() {
  if (!ratingData) return;
  const kind = ratingKind.value;
  const kindRows = new Map(ratingData.by_kind.filter(row => row.kind === kind).map(row => [ratingKey(row), row]));
  const rows = ratingData.overall.map(overall => ({overall, specific: kindRows.get(ratingKey(overall))}))
    .filter(row => !kind || row.specific);
  ratingCount = rows.length;
  updateRatingsSummary();
  const score = row => (kind ? row.specific : row.overall).rating.value;
  rows.sort((a, b) => (score(a) === null) - (score(b) === null) ||
    (ratingDescending ? -1 : 1) * ((score(a) ?? 0) - (score(b) ?? 0)));
  byId("ratings-kind-heading").hidden = !kind;
  ratingSort.textContent = ratingDescending ? "Rating ↓" : "Rating ↑";
  ratingSort.setAttribute("aria-label", "Sort rating " + (ratingDescending ? "ascending" : "descending"));
  const target = byId("ratings-rows");
  target.replaceChildren();
  for (const {overall, specific} of rows) {
    const row = node("tr");
    const metric = specific || overall;
    const key = ratingKey(overall);
    const expanded = key === openRatingRow;
    const cell = node("td");
    const button = node("button", ratingEntity(overall.entity), "rating-entity");
    button.type = "button";
    withHelp(button, "Expand the recorded evidence behind this worker or reviewer rating.");
    button.setAttribute("aria-expanded", String(expanded));
    cell.append(button, node("div", overall.role, "task-meta"));
    row.append(cell);
    ratingCell(row, ratingLabel(overall.rating));
    if (kind) ratingCell(row, ratingLabel(specific.rating));
    const first = metric.first_pass;
    const fix = metric.fix_rounds;
    ratingCell(row, first ? first.accepted + "/" + first.known : "—");
    ratingCell(row, fix?.deliveries ? (fix.total / fix.deliveries).toFixed(1) + " (n=" + fix.deliveries + ")" : "—");
    ratingCell(row, metric.failed_launches + "/" + metric.launch_outcomes);
    button.addEventListener("click", () => {
      openRatingRow = expanded ? null : key;
      renderRatingTable();
      [...target.querySelectorAll(".rating-entity")].find(item => item.dataset.ratingKey === key)
        ?.focus({preventScroll: true});
    });
    button.dataset.ratingKey = key;
    row.className = "rating-summary";
    row.addEventListener("click", event => {
      if (event.target !== button) button.click();
    });
    target.append(row);
    if (expanded) {
      const extra = node("tr");
      const content = node("td");
      content.colSpan = kind ? 6 : 5;
      content.append(node("strong", "Recorded tasks · " + (kind || "overall")));
      const tasks = node("ul", undefined, "rating-task-list");
      for (const ref of metric.task_refs) {
        const li = node("li");
        if (/^[0-9a-f]{64}$/.test(ref.run)) {
          const link = taskLink(ref.run, ref.task, ref.task_name);
          if (ref.run === factoryRunId) link.href = "#task=" + encodeURIComponent(ref.task);
          li.append(link);
        } else li.append(ref.task_name);
        li.append(" · " + ref.run_name + " · " + ref.result);
        tasks.append(li);
      }
      content.append(tasks);
      extra.append(content);
      target.append(extra);
    }
  }
  if (!rows.length) {
    const row = node("tr"), cell = node("td", "No recorded entities for this selection.", "task-meta");
    cell.colSpan = kind ? 6 : 5;
    row.append(cell);
    target.append(row);
  }
}

async function refreshRatings() {
  if (ratingsLoading) return;
  ratingsLoading = true;
  try {
    const response = await fetch(factoryUrl("/api/worker-ratings?scope=project"),
      {cache: "no-store", signal: AbortSignal.timeout(10000)});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Ratings unavailable");
    const signature = JSON.stringify(data);
    ratingsStale = false;
    if (signature !== ratingSignature) {
      ratingData = data;
      ratingSignature = signature;
      const previous = ratingKind.value;
      const kinds = [...new Set(data.by_kind.map(row => row.kind).filter(Boolean))].sort();
      ratingKind.replaceChildren(new Option("Overall", ""), ...kinds.map(kind => new Option(kind, kind)));
      if (kinds.includes(previous)) ratingKind.value = previous;
      renderRatingTable();
      byId("worker-rating-detail")?.replaceWith(renderWorkers(selected));
    } else updateRatingsSummary();
    byId("ratings-coverage").textContent = data.runs_read + " run(s) read" +
      (data.unavailable.length ? " · Unavailable: " + data.unavailable.join(", ") : "") +
      (data.error ? " · " + data.error : "");
  } catch (error) {
    ratingsStale = true;
    updateRatingsSummary();
    byId("ratings-coverage").textContent = (ratingData ? "Showing previous ratings. " : "") + error.message;
  } finally { ratingsLoading = false; }
}

ratingKind.addEventListener("change", renderRatingTable);
ratingSort.addEventListener("click", () => {
  ratingDescending = !ratingDescending;
  renderRatingTable();
});
// Ratings aggregate every project journal. Keep that scan off the three-second task poll.
byId("refresh").addEventListener("click", refreshRatings);
setInterval(refreshRatings, 30000);
refreshRatings();
