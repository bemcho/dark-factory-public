"use strict";

const verdictPanel = document.getElementById("operator-verdict");
const verdictNotes = document.getElementById("verdict-notes");
const verdictActions = document.getElementById("verdict-actions");
const verdictMessage = document.getElementById("verdict-message");
const verdictButtons = [document.getElementById("verdict-ok"), document.getElementById("verdict-rework")];
const previewSelect = document.getElementById("preview-select");
const previewOutput = document.getElementById("preview-output");
const previewHint = document.getElementById("preview-hint");
let verdictTask = null;
let verdictBinding = null;
let currentPreview = null;
let previewOptions = [];
let inspectedPreview = false;
let previewUnavailable = false;
let verdictDraftKey = null;
let verdictEnabled = false;
let verdictSaving = false;
let verdictChecking = false;
let previewChecking = false;
let desiredPreviewBinding = null;

const verdictUrl = (route) => typeof factoryUrl === "function" ? factoryUrl(route) : route;
const previewKey = (preview) => JSON.stringify([preview.kind, preview.reference, preview.revision, preview.digest]);

function verdictStore(key, value) {
  try {
    if (value === undefined) return sessionStorage.getItem(key) || "";
    if (value) sessionStorage.setItem(key, value);
    else sessionStorage.removeItem(key);
  } catch { return ""; }
}

function verdictControls() {
  panelSummary("operator-verdict", currentPreview ? [currentPreview.title,
    previewOptions.length > 1 && previewOptions.length + " previews",
    previewUnavailable && "unavailable"].filter(Boolean).join(" · ") : "No preview");
  verdictActions.hidden = !verdictEnabled || !verdictBinding || !inspectedPreview;
  verdictButtons.forEach((button) => button.disabled = verdictSaving || !currentPreview);
  verdictNotes.disabled = verdictSaving;
  if (verdictSaving) verdictMessage.textContent = "Saving verdict…";
}

function updateDraftKey() {
  const run = typeof factoryRunId === "string" ? factoryRunId : location.pathname;
  const key = currentPreview && verdictBinding && `dark-factory-verdict:${run}:${JSON.stringify(verdictBinding)}:${previewKey(currentPreview)}`;
  if (key !== verdictDraftKey) {
    verdictDraftKey = key;
    verdictNotes.value = key ? verdictStore(key) : "";
    verdictMessage.textContent = "";
  }
}

// Parse only the unified diff syntax produced by the read-only backend.
// Keep every source line verbatim; numbers are display metadata, never part
// of the preview digest or the operator's recorded identity.
function parseUnifiedDiff(text) {
  const files = [];
  let file = null, hunk = null;
  function newFile(header) {
    file = {header, oldPath: "", newPath: "", rows: []};
    files.push(file);
    hunk = null;
  }
  function row(kind, line, oldLine = "", newLine = "") {
    if (!file) newFile("");
    file.rows.push({kind, line, oldLine, newLine});
  }
  function path(value) {
    return value.replace(/\t.*$/, "").replace(/^("?)[ab]\//, "$1");
  }
  const lines = text.split("\n");
  if (lines.at(-1) === "") lines.pop();
  for (const line of lines) {
    if (line.startsWith("diff --git ")) {
      newFile(line);
      row("meta", line);
      continue;
    }
    if (/^\[Preview truncated\b/.test(line)) {
      hunk = null;
      row("notice", line);
      continue;
    }
    const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$/.exec(line);
    if (match) {
      const [old, oldCount, next, newCount] = [
        Number(match[1]), Number(match[2] ?? 1),
        Number(match[3]), Number(match[4] ?? 1),
      ];
      hunk = [old, oldCount, next, newCount].every(Number.isSafeInteger)
        && Number.isSafeInteger(old + oldCount) && Number.isSafeInteger(next + newCount)
        ? {old, oldCount, next, newCount} : null;
      row("hunk", line);
      continue;
    }
    if (line.startsWith("\\ No newline at end of file")) {
      row("meta", line);
      continue;
    }
    if (hunk && (hunk.oldCount || hunk.newCount)) {
      const marker = line[0];
      if (marker === " " && hunk.oldCount && hunk.newCount) {
        row("context", line, hunk.old++, hunk.next++);
        hunk.oldCount--; hunk.newCount--;
        continue;
      }
      if (marker === "-" && hunk.oldCount) {
        row("delete", line, hunk.old++);
        hunk.oldCount--;
        continue;
      }
      if (marker === "+" && hunk.newCount) {
        row("add", line, "", hunk.next++);
        hunk.newCount--;
        continue;
      }
      // Unexpected/malformed or truncated hunk: keep its remaining text,
      // but never invent line numbers.
      hunk = null;
    }
    if (!file) newFile("");
    if (line.startsWith("--- ")) file.oldPath = path(line.slice(4));
    if (line.startsWith("+++ ")) file.newPath = path(line.slice(4));
    if (line.startsWith("rename from ")) file.oldPath = line.slice(12);
    if (line.startsWith("rename to ")) file.newPath = line.slice(10);
    row("meta", line);
  }
  return files;
}

function diffFileName(file, index) {
  const oldPath = file.oldPath === "/dev/null" ? "" : file.oldPath;
  const newPath = file.newPath === "/dev/null" ? "" : file.newPath;
  if (oldPath && newPath && oldPath !== newPath) return oldPath + " → " + newPath;
  // Binary-only and mode-only changes may have no ---/+++ lines.
  // When the two header paths agree, omit their a/ and b/ prefixes.
  const raw = file.header.slice("diff --git ".length);
  const same = /^a\/(.+) b\/\1$/.exec(raw) || /^"a\/(.+)" "b\/\1"$/.exec(raw);
  return newPath || oldPath || same?.[1] || raw || `Changes ${index + 1}`;
}

function renderUnifiedDiff(text) {
  const files = parseUnifiedDiff(text);
  const wrapper = document.createElement("div");
  wrapper.className = "diff-view";
  const toolbar = document.createElement("div");
  toolbar.className = "diff-toolbar";
  const legend = document.createElement("div");
  legend.className = "diff-legend";
  for (const [kind, caption] of [["add", "+ Added"], ["delete", "− Removed"], ["hunk", "@@ Range"]]) {
    const item = document.createElement("span");
    item.className = "diff-key diff-" + kind;
    item.textContent = caption;
    legend.append(item);
  }
  toolbar.append(legend);
  const scroll = document.createElement("div");
  scroll.className = "diff-scroll";
  scroll.tabIndex = 0;
  scroll.setAttribute("aria-label", "Unified implementation diff; scroll to inspect");
  const sections = [];
  if (files.length > 1) {
    const label = document.createElement("label");
    label.className = "diff-jump";
    label.textContent = "Jump to file";
    const chooser = document.createElement("select");
    chooser.setAttribute("aria-label", "Jump to changed file");
    files.forEach((file, index) => {
      const option = document.createElement("option");
      option.value = String(index);
      option.textContent = diffFileName(file, index);
      chooser.append(option);
    });
    chooser.addEventListener("change", () => {
      const section = sections[Number(chooser.value)];
      if (section) { scroll.scrollTop = section.offsetTop; scroll.scrollLeft = 0; }
    });
    label.append(chooser);
    toolbar.append(label);
  }
  files.forEach((file, index) => {
    const section = document.createElement("section");
    section.className = "diff-file";
    const heading = document.createElement("h3");
    heading.className = "diff-file-heading";
    heading.textContent = diffFileName(file, index);
    section.append(heading);
    const table = document.createElement("table");
    table.className = "diff-table";
    table.setAttribute("aria-label", "Changes to " + heading.textContent);
    const header = table.createTHead().insertRow();
    for (const label of ["Old", "New", "Change"]) {
      const th = document.createElement("th");
      th.scope = "col";
      th.textContent = label;
      header.append(th);
    }
    const body = table.createTBody();
    for (const record of file.rows) {
      const tr = body.insertRow();
      tr.className = "diff-" + record.kind;
      const oldNumber = tr.insertCell(), newNumber = tr.insertCell(), content = tr.insertCell();
      oldNumber.className = newNumber.className = "diff-number";
      oldNumber.textContent = record.oldLine;
      newNumber.textContent = record.newLine;
      content.className = "diff-code";
      content.textContent = record.line;
    }
    section.append(table);
    sections.push(section);
    scroll.append(section);
  });
  wrapper.append(toolbar, scroll);
  return wrapper;
}

function showPreview(preview) {
  const previous = currentPreview;
  if (previous && preview && previewKey(previous) === previewKey(preview)) {
    verdictControls();
    return;
  }
  currentPreview = preview;
  inspectedPreview = false;
  previewUnavailable = false;
  previewOutput.replaceChildren();
  previewHint.textContent = "";
  updateDraftKey();
  verdictPanel.hidden = !preview;
  if (!preview) { verdictControls(); return; }
  const checkpoint = !verdictBinding.identity && preview.kind === "diff" ? " · Current committed checkpoint; uncommitted work excluded" : "";
  document.getElementById("verdict-target").textContent = `${verdictTask.spec.name || verdictTask.spec.id} · ${preview.title} · ${preview.revision.slice(0, 12)}${checkpoint}`;
  const markInspected = () => {
    if (currentPreview !== preview) return;
    inspectedPreview = true;
    previewUnavailable = false;
    previewHint.textContent = "Record your verdict on the implementation shown above.";
    verdictControls();
  };
  const markUnavailable = () => {
    if (currentPreview !== preview) return;
    inspectedPreview = false;
    previewUnavailable = true;
    previewHint.textContent = "Preview unavailable. Refresh when the implementation is available.";
    verdictControls();
  };
  if (preview.kind === "video") {
    const video = document.createElement("video");
    video.controls = true;
    video.preload = "metadata";
    video.addEventListener("playing", markInspected);
    video.addEventListener("seeked", () => { if (video.readyState >= 2) markInspected(); });
    video.addEventListener("error", markUnavailable);
    video.src = verdictUrl(preview.url);
    previewOutput.append(video);
    previewHint.textContent = "Play or seek the recording to inspect the implementation.";
  } else if (preview.kind === "image") {
    const image = document.createElement("img");
    image.alt = preview.title;
    image.addEventListener("load", markInspected);
    image.addEventListener("error", markUnavailable);
    image.src = verdictUrl(preview.url);
    previewOutput.append(image);
  } else if (preview.kind === "diff") {
    if (preview.text) {
      previewOutput.append(renderUnifiedDiff(preview.text));
      markInspected();
    }
  } else if (preview.kind === "text") {
    const content = sourceView(preview.text, highlightLanguage(preview.reference));
    previewOutput.append(content);
    if (preview.text) markInspected();
  }
  verdictControls();
}

function updatePreviewOptions(options) {
  const key = currentPreview && previewKey(currentPreview);
  const signature = JSON.stringify(options.map(previewKey));
  if (signature !== JSON.stringify(previewOptions.map(previewKey))) {
    previewOptions = options;
    previewSelect.replaceChildren();
    for (const preview of options) {
      const option = document.createElement("option");
      option.value = previewKey(preview);
      option.textContent = preview.title;
      previewSelect.append(option);
    }
    document.getElementById("preview-options").hidden = options.length <= 1;
  }
  const chosen = options.find((preview) => previewKey(preview) === key) || options[0] || null;
  if (chosen) previewSelect.value = previewKey(chosen);
  showPreview(chosen);
}

async function refreshPreviewOptions() {
  if (previewChecking || !verdictBinding) return;
  const target = desiredPreviewBinding;
  previewChecking = true;
  try {
    const response = await fetch(verdictUrl("/api/implementation-preview?task=" + encodeURIComponent(verdictBinding.task_id)), {
      cache: "no-store", signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("Preview unavailable");
    const data = await response.json();
    if (target !== desiredPreviewBinding) return;
    if (!data.context || Object.keys(verdictBinding).some((key) => verdictBinding[key] !== data.context[key])) {
      updatePreviewOptions([]);
      return;
    }
    const options = (data.previews || []).filter((preview) => !verdictBinding.identity || preview.revision === verdictBinding.identity);
    updatePreviewOptions(options);
  } catch {
    if (target === desiredPreviewBinding) updatePreviewOptions([]);
  } finally {
    previewChecking = false;
    if (target !== desiredPreviewBinding) refreshPreviewOptions();
  }
}

function renderOperatorVerdict(state, id) {
  const task = state?.tasks[id];
  const attempt = task?.attempts.at(-1);
  const identity = attempt?.candidate?.identity || null;
  const promoted = task?.receipt?.promoted_identity || null;
  const next = attempt && !["pending", "ready", "cancelled", "completed"].includes(task.status) && task.current_attempt === attempt.attempt_id ? {
    task_id: id, attempt_id: attempt.attempt_id, identity,
    promoted_identity: promoted, task_status: task.status,
  } : null;
  const fingerprint = JSON.stringify(next);
  verdictTask = task;
  verdictBinding = next;
  if (fingerprint !== desiredPreviewBinding) {
    desiredPreviewBinding = fingerprint;
    updatePreviewOptions([]);
    if (next) refreshPreviewOptions();
  }
  const previous = document.getElementById("verdict-previous");
  const last = attempt?.operator_verdicts?.at(-1);
  previous.hidden = !last;
  if (last) {
    const text = last.verdict === "ok" ? "OK" : "Needs rework";
    const earlier = last.identity !== identity || last.promoted_identity !== promoted;
    previous.textContent = `${earlier ? "Earlier feedback" : "Latest verdict"}: ${text}${last.notes ? " · " + last.notes : ""}`;
    previous.className = "verdict-result verdict-" + last.verdict;
  }
  verdictControls();
}

async function verdictAccess() {
  const response = await fetch(verdictUrl("/api/verdict-access"), {cache: "no-store", signal: AbortSignal.timeout(5000)});
  if (!response.ok) throw new Error("Could not check operator access");
  return response.json();
}

async function refreshVerdictAccess() {
  if (verdictChecking) return;
  verdictChecking = true;
  try { verdictEnabled = (await verdictAccess()).enabled; }
  catch { verdictEnabled = false; }
  finally { verdictChecking = false; verdictControls(); }
}

async function sendVerdict(value) {
  if (!verdictBinding || !currentPreview || !inspectedPreview || verdictSaving) return;
  const binding = verdictBinding;
  const {kind, reference, revision, digest} = currentPreview;
  const draftKey = verdictDraftKey;
  const notes = verdictNotes.value.trim();
  verdictSaving = true;
  verdictControls();
  try {
    const access = await verdictAccess();
    if (!access.enabled) throw new Error("Operator actions are disabled");
    const response = await fetch(verdictUrl("/api/verdict"), {
      method: "POST", cache: "no-store", signal: AbortSignal.timeout(10000),
      headers: {"Content-Type": "application/json", "X-Dark-Factory-Verdict": access.token},
      body: JSON.stringify({...binding, preview: {kind, reference, revision, digest}, verdict: value, notes}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Verdict rejected");
    verdictStore(draftKey, "");
    if (draftKey === verdictDraftKey) verdictNotes.value = "";
    verdictMessage.textContent = (value === "ok" ? "OK" : "Needs rework") + " recorded.";
    await refresh();
  } catch (error) {
    verdictMessage.textContent = error.message;
    await refreshPreviewOptions();
  } finally {
    verdictSaving = false;
    verdictControls();
  }
}

previewSelect.addEventListener("change", () => showPreview(previewOptions.find((preview) => previewKey(preview) === previewSelect.value)));
verdictNotes.addEventListener("input", () => {
  if (verdictDraftKey) verdictStore(verdictDraftKey, verdictNotes.value);
});
verdictButtons[0].addEventListener("click", () => sendVerdict("ok"));
verdictButtons[1].addEventListener("click", () => sendVerdict("needs-rework"));
refreshVerdictAccess();
setInterval(refreshVerdictAccess, 5000);
setInterval(refreshPreviewOptions, 5000);
