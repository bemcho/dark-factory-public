"use strict";

// The write key is local to this tab. Non-secret claim IDs survive reload so
// the user can finish a claim without re-claiming after a browser restart.
function qaGet(storage, key) {
  try { return storage.getItem(key); } catch { return null; }
}
function qaSet(storage, key, value) {
  try {
    if (value === null) storage.removeItem(key);
    else storage.setItem(key, value);
  } catch { /* Browser storage is optional. */ }
}
const qaKeyStorage = "dark-factory-qa-key:" + factoryRunId;
let qaKey = qaGet(sessionStorage, qaKeyStorage) || "";
if (!qaKey && !factoryRunPrefix) {
  // Upgrade the previous default-run tab without lending its key to a
  // different registered run.
  qaKey = qaGet(sessionStorage, "dark-factory-qa-key") || "";
  if (qaKey) qaSet(sessionStorage, qaKeyStorage, qaKey);
  qaSet(sessionStorage, "dark-factory-qa-key", null);
}
if (location.hash.startsWith("#qa=")) {
  try { qaKey = decodeURIComponent(location.hash.slice(4)); } catch { qaKey = ""; }
  qaSet(sessionStorage, qaKeyStorage, qaKey);
  history.replaceState(null, "", location.pathname + location.search);
}
let qaAccess = {enabled: false, authorized: false};
let qaSnapshot;
let qaFingerprint;
let qaBusy = false;
let qaMessage = "";
const qaDrafts = new Map();
const qaDirtyDrafts = new Set();
window.darkFactoryQaCanReload = () => !qaBusy && !qaDirtyDrafts.size &&
  !document.getElementById("qa-key")?.value;
const qaOwned = new Set();
function qaMarkDirty(key) {
  qaDirtyDrafts.add(key);
  document.getElementById("qa-discard").hidden = false;
}

function qaElement(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function qaButton(text, fn, className = "qa-btn") {
  const button = qaElement("button", text, className);
  button.type = "button";
  withHelp(button, {
    "Report pass": "Submit a successful result for the version you checked.",
    "Report fail": "Submit the problem you observed for this version.",
    "Release claim": "Return this check so someone else can claim it.",
    "Claim for myself": "Reserve this manual check for yourself.",
  }[text]);
  button.disabled = qaBusy;
  button.addEventListener("click", fn);
  return button;
}

function qaField(label, value, onInput, multiline = false) {
  const wrapper = qaElement("label", label, "qa-field");
  const control = document.createElement(multiline ? "textarea" : "input");
  if (multiline) control.rows = 2;
  else control.type = "text";
  control.value = value;
  control.maxLength = multiline ? 6000 : 1000;
  control.addEventListener("input", () => onInput(control.value));
  wrapper.append(control);
  return wrapper;
}

async function qaCheckAccess() {
  try {
    const response = await fetch(factoryUrl("/api/qa-access"), {
      cache: "no-store", headers: {"X-Dark-Factory-QA": qaKey},
    });
    qaAccess = response.ok ? await response.json() : {enabled: false, authorized: false};
  } catch {
    qaAccess = {enabled: false, authorized: false};
  }
  qaRender();
}

function qaClaimKey(claim) {
  const project = qaSnapshot.project;
  return ["dark-factory-claim", factoryRunId, project.id, project.revision, claim.claim_id].join(":");
}
function qaOwns(claim) {
  const key = qaClaimKey(claim);
  if (qaOwned.has(key) || qaGet(localStorage, key) === claim.actor) return true;
  // A pre-catalog claim was stored for this server's sole run. Migrate it
  // only with authorized access to the default run and an exact claim ID.
  if (qaAccess.authorized) {
    const project = qaSnapshot.project;
    const legacy = ["dark-factory-claim", project.id, project.revision, claim.claim_id].join(":");
    if (qaGet(localStorage, legacy) === claim.actor) {
      qaSet(localStorage, key, claim.actor);
      qaSet(localStorage, legacy, null);
      return true;
    }
  }
  return false;
}

async function qaSend(event) {
  if (qaBusy) return;
  qaBusy = true;
  qaMessage = "Saving QA action…";
  qaRender();
  try {
    const response = await fetch(factoryUrl("/api/qa"), {
      method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/json", "X-Dark-Factory-QA": qaKey},
      body: JSON.stringify(event), signal: AbortSignal.timeout(10000),
    });
    const reply = await response.json();
    if (!response.ok) {
      if (response.status === 403) {
        qaAccess.authorized = false;
        qaSet(sessionStorage, qaKeyStorage, null);
        qaKey = "";
      }
      throw new Error(reply.error || "QA action rejected");
    }
    const draftKey = event.type === "qa_claim" ? qaDraftKey(event.task_id, event.check_id, event.attempt_id) : event.claim_id;
    qaDrafts.delete(draftKey);
    qaDirtyDrafts.delete(draftKey);
    qaMessage = event.type === "qa_claim" ? "Claim saved." :
      event.type === "qa_release" ? "Claim released." : "QA observation recorded.";
  } catch (error) {
    qaMessage = error.message + " · Refresh to confirm current state before retrying.";
  } finally {
    qaBusy = false;
    await refresh();
    qaRender();
  }
}

function qaRecordStatus(record) {
  if (record.result) return record.result.result === "pass" ? "Passed" : "Failed";
  if (record.release) return "Released";
  return "Claimed";
}

function qaDraftKey(taskId, checkId, attemptId) {
  return JSON.stringify([taskId, checkId, attemptId]);
}

function qaScope(claim) {
  return claim.promoted_identity ? "Delivered version · " + claim.promoted_identity :
    "Candidate · " + claim.identity;
}

function qaHistory(task, check, attemptId) {
  const records = task.attempts.flatMap((attempt) => (attempt.qa || [])
    .filter((record) => record.claim.check_id === check.id)
    .map((record) => ({attempt, record}))).reverse();
  if (!records.length) return null;
  const history = qaElement("details", undefined, "qa-history");
  history.dataset.qaHistory = task.spec.id + ":" + check.id;
  history.append(withHelp(qaElement("summary", "QA history (" + records.length + ")"), "Earlier claims and reported results for this check."));
  for (const {attempt, record} of records) {
    const status = qaRecordStatus(record);
    const stale = attempt.attempt_id !== attemptId;
    const item = qaElement("div", undefined, "qa-history-item");
    item.append(qaElement("strong", status + (stale ? " · previous attempt" : "") + " · " + record.claim.actor),
      qaElement("p", qaScope(record.claim), "code"));
    const end = record.result || record.release || record.claim;
    item.append(qaElement("p", displayTime(end.timestamp) + " · " + attempt.attempt_id, "task-meta"));
    if (record.result) {
      item.append(qaElement("p", record.result.notes),
        qaElement("p", "Evidence: " + record.result.reference, "code"));
    }
    history.append(item);
  }
  return history;
}

function qaCard(task, check) {
  const attempt = task.attempts.at(-1);
  const identity = attempt?.candidate?.identity;
  const promoted = task.status === "delivered" ? task.receipt.promoted_identity : null;
  const available = !!identity && (check.required ? task.status === "review" :
    ["review", "awaiting-approval", "accepted", "delivering", "delivered"].includes(task.status));
  const records = (attempt?.qa || []).filter((record) => record.claim.check_id === check.id);
  const last = records.at(-1);
  const active = last && !last.result && !last.release ? last : undefined;
  const current = records.filter((record) => record.claim.promoted_identity === (check.required ? null : promoted)).at(-1);
  const final = current?.result?.result === "pass";
  const status = active ? (available ? "Claimed by " + active.claim.actor : "Inactive claim · candidate unavailable") : current?.result ? qaRecordStatus(current) :
    available ? "Available" : identity ? "Unavailable" : "Waiting for candidate";
  const card = qaElement("article", undefined, "qa-card");
  card.dataset.qaCheck = check.id;
  const meta = qaElement("div", undefined, "qa-card-header");
  const heading = qaElement("div");
  heading.append(qaElement("p", task.spec.id + " · " + (check.required ? "Required" : "Optional"), "task-meta"),
    qaElement("h3", check.title));
  meta.append(heading, qaElement("span", status, "pill " + (active && available ? "running" : final ? "delivered" :
    current?.result?.result === "fail" ? "blocked" : available ? "ready" : "pending")));
  card.append(meta, qaElement("p", check.instructions, "qa-instructions"));
  if (identity) card.append(qaElement("p", active ? qaScope(active.claim) :
    qaScope({identity, promoted_identity: check.required ? null : promoted}), "code"));
  if (document.getElementById("roadside-jobs") && qaSnapshot.pwq_jobs?.some(
    (record) => record.task_id === task.spec.id && record.kind === "walk")) {
    const watch = qaElement("a", "Watch playtest / inspect run", "qa-watch");
    watch.href = "#roadside-jobs";
    watch.addEventListener("click", event => {
      if (plainLinkClick(event) && location.hash === watch.hash) revealPanel("roadside-jobs");
    });
    card.append(watch);
  }
  if (active && available && qaOwns(active.claim) && qaAccess.authorized) {
    const draftKey = active.claim.claim_id;
    if (!qaDrafts.has(draftKey)) qaDrafts.set(draftKey, {notes: "", reference: ""});
    const draft = qaDrafts.get(draftKey);
    const form = qaElement("div", undefined, "qa-form");
    form.append(qaField("Observed result / notes", draft.notes, (text) => {draft.notes = text; qaMarkDirty(draftKey);}, true),
      qaField("Evidence or reference (file, URL, measurement)", draft.reference, (text) => {draft.reference = text; qaMarkDirty(draftKey);}));
    const fields = {...active.claim};
    delete fields.seq;
    delete fields.timestamp;
    const report = (result) => {
      if (!draft.notes.trim() || !draft.reference.trim()) {
        qaMessage = "Enter both observation notes and an evidence reference.";
        qaRender();
        return;
      }
      qaSend({...fields, type: "qa_result", result, notes: draft.notes.trim(), reference: draft.reference.trim()});
    };
    const actions = qaElement("div", undefined, "qa-actions");
    actions.append(qaButton("Report pass", () => report("pass"), "qa-btn primary"),
      qaButton("Report fail", () => report("fail")),
      qaButton("Release claim", () => qaSend({...fields, type: "qa_release"})));
    form.append(actions);
    card.append(form);
  } else if (active && available && !qaOwns(active.claim)) {
    card.append(qaElement("p", "This check is reserved in another browser or session.", "task-meta"));
  } else if (available && !active && !final && qaAccess.authorized) {
    const draftKey = qaDraftKey(task.spec.id, check.id, attempt.attempt_id);
    if (!qaDrafts.has(draftKey)) qaDrafts.set(draftKey, {actor: qaGet(localStorage, "dark-factory-qa-actor") || ""});
    const draft = qaDrafts.get(draftKey);
    const form = qaElement("div", undefined, "qa-form");
    form.append(qaField("Your name or reviewer label", draft.actor, (text) => {draft.actor = text; qaMarkDirty(draftKey);}),
      qaButton("Claim for myself", () => {
        const actor = draft.actor.trim();
        if (!actor) {
          qaMessage = "Enter your name or reviewer label to claim this check.";
          qaRender();
          return;
        }
        const claim = {type: "qa_claim", task_id: task.spec.id, attempt_id: attempt.attempt_id,
          identity, promoted_identity: promoted, check_id: check.id, actor, claim_id: crypto.randomUUID()};
        const key = qaClaimKey(claim);
        qaOwned.add(key);
        qaSet(localStorage, key, actor);
        qaSet(localStorage, "dark-factory-qa-actor", actor);
        qaSend(claim);
      }, "qa-btn primary"));
    card.append(form);
  }
  const history = qaHistory(task, check, attempt?.attempt_id);
  if (history) card.append(history);
  return card;
}

function qaRender() {
  if (!qaSnapshot) return;
  const container = document.getElementById("qa-checks");
  const existingOpen = new Set([...container.querySelectorAll("details[open]")].map((el) => el.dataset.qaHistory));
  container.replaceChildren();
  let count = 0;
  for (const task of Object.values(qaSnapshot.tasks)) {
    for (const check of [...(task.spec.qa_checks || []), ...(task.qa_offers || [])]) {
      container.append(qaCard(task, check));
      count++;
    }
  }
  if (!count) container.append(qaElement("p", "No human QA checks offered for this run.", "empty"));
  for (const detail of container.querySelectorAll("details")) detail.open = existingOpen.has(detail.dataset.qaHistory);
  panelSummary("human-qa", count + (count === 1 ? " check" : " checks") +
    (qaAccess.authorized ? " · Actions enabled" : " · View only"));
  document.getElementById("qa-key-form").hidden = !qaAccess.enabled || qaAccess.authorized;
  document.getElementById("qa-message").textContent = qaMessage;
  document.getElementById("qa-discard").disabled = qaBusy;
  document.getElementById("qa-discard").hidden = !qaDirtyDrafts.size;
  const connection = document.getElementById("connection");
  if (connection.classList.contains("live")) connection.textContent = qaAccess.authorized ? "Live · QA actions" : "Live · read-only";
}

function renderHumanQA(state) {
  qaSnapshot = state;
  const walks = (state.pwq_jobs || []).filter((record) => record.kind === "walk").map((record) => record.task_id);
  const fingerprint = JSON.stringify([state.project.id, state.project.revision, state.tasks, walks]);
  if (fingerprint === qaFingerprint) return;
  qaFingerprint = fingerprint;
  qaRender();
}

document.getElementById("qa-discard").addEventListener("click", () => {
  if (qaBusy) return;
  qaDrafts.clear();
  qaDirtyDrafts.clear();
  document.getElementById("qa-key").value = "";
  qaMessage = "Unsent text discarded. Saved claims and observations are unchanged.";
  qaRender();
});

document.getElementById("qa-enable").addEventListener("click", async () => {
  const input = document.getElementById("qa-key");
  qaKey = input.value.trim();
  await qaCheckAccess();
  if (qaAccess.authorized) {
    qaSet(sessionStorage, qaKeyStorage, qaKey);
    input.value = "";
    qaMessage = "QA action mode enabled.";
  } else {
    qaMessage = "Access key unavailable or invalid.";
    qaKey = "";
    qaSet(sessionStorage, qaKeyStorage, null);
  }
  qaRender();
});
qaCheckAccess();
