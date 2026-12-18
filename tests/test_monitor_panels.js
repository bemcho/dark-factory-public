"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const read = file => fs.readFileSync(require.resolve("../dark_factory/static/" + file), "utf8");
const html = read("index.html");
const panelIds = [
  "orchestrator-channel", "ratings-panel", "selected-run", "task-board", "operator-verdict", "project-files",
  "merge-panel", "human-qa", "roadside-jobs", "flow-jobs", "task-detail", "run-activity", "project-scope",
];
const settle = () => new Promise(resolve => setImmediate(resolve));
const runId = "fixture";
const viewKey = "dark-factory-reload-view:" + runId;
const hostileText = "<img onerror=alert(1)>";

test("the native panels start independently closed with a summary and retain conditional visibility", () => {
  const panels = [...html.matchAll(/<details\b([^>]*\bcollapsible-panel\b[^>]*)>\s*<summary aria-description="[^"]{24,}">(.*?)<\/summary>/g)];
  assert.deepEqual(panels.map(([, attributes]) => attributes.match(/id="([^"]+)"/)[1]), panelIds);
  for (const [, attributes, summary] of panels) {
    const id = attributes.match(/id="([^"]+)"/)[1];
    assert.doesNotMatch(attributes, /\s(?:open|name)(?:\s|=|$)/);
    assert.equal(/\shidden(?:\s|$)/.test(attributes), ["operator-verdict", "roadside-jobs", "flow-jobs"].includes(id));
    assert.match(summary, new RegExp(`<span id="${id}-summary" class="panel-summary">`));
    assert.doesNotMatch(summary, /<(?:button|a|input|select)\b/);
  }
  assert.match(html, /<details id="run-catalog"[^>]+ open>/);
  assert.match(html, /<p class="notice" id="notice" role="alert" hidden>/);
  assert.match(html, /<dialog id="leave-run-dialog"/);
});

function dashboard({scripts = [], storage = new Map(), run = runId, prefix = "", navigation = "reload", hash = "", audioContext} = {}) {
  class Element {
    constructor(tag, attrs = "") {
      this.tag = tag;
      this.hidden = /\shidden(?:\s|$)/.test(attrs);
      this.open = /\sopen(?:\s|$)/.test(attrs);
      this.children = [];
      this.dataset = {};
      this.listeners = {};
      this.attributes = {};
      this.classList = new Set();
      this.classList.contains = name => this.classList.has(name);
      this.classList.remove = name => this.classList.delete(name);
      this.value = "";
      this.textContent = "";
      this.scrollTop = 0;
    }
    set innerHTML(_) { assert.fail("Monitor data must be rendered as text"); }
    append(...children) {
      for (const child of children) {
        if (child instanceof Element) child.parent = this;
      }
      this.children.push(...children);
    }
    prepend(child) { child.parent = this; this.children.unshift(child); }
    replaceChildren(...children) { this.children = []; this.append(...children); }
    remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(event, callback) { this.listeners[event] = callback; }
    scrollIntoView() { this.scrolled = true; }
    querySelectorAll(selector) {
      const descendants = this.children.flatMap(child => child instanceof Element
        ? [child, ...child.querySelectorAll("*")] : []);
      if (selector === "*") return descendants;
      if (selector === "details") return descendants.filter(child => child.tag === "details");
      if (selector === "details[open]") return descendants.filter(child => child.tag === "details" && child.open);
      if (selector.startsWith(".")) return descendants.filter(child => child.className === selector.slice(1));
      throw new Error("Unexpected selector " + selector);
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  }
  const elements = new Map([...html.matchAll(/<([a-z][\w-]*)\b([^>]*?\bid="([^"]+)"[^>]*)>/g)]
    .map(([, tag, attrs, id]) => [id, Object.assign(new Element(tag, attrs), {id})]));
  const el = id => elements.get(id);
  const listeners = new Map();
  const timers = [];
  const window = {AudioContext: audioContext, scrollY: 210, scrollTo() {}, addEventListener(event, callback) {
    if (!listeners.has(event)) listeners.set(event, []);
    listeners.get(event).push(callback);
  }};
  window.performance = {getEntriesByType: () => [{type: navigation}]};
  const loadedVersion = "a".repeat(64);
  const location = {hash, reload() { location.reloaded = true; }};
  const requests = [];
  const context = vm.createContext({
    window, location, Node: Element,
    document: {
      getElementById: el,
      createElement: tag => new Element(tag),
      createElementNS: (namespaceURI, tag) => Object.assign(new Element(tag), {namespaceURI}),
      createTextNode: String,
      querySelector: selector => {
        if (selector.includes("frontend-version")) return {content: loadedVersion};
        if (selector.includes("run-prefix")) return {content: prefix};
        if (selector.includes("run-id")) return {content: run};
        if (selector.includes("aria-pressed")) return el("board").querySelectorAll(".task")
          .find(child => child.attributes["aria-pressed"] === "true");
        return null;
      },
      querySelectorAll: selector => selector === ".collapsible-panel[id]"
        ? panelIds.map(el) : el("detail").querySelectorAll("details[open]"),
    },
    Option: function (_, value) { this.value = value; },
    localStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
    },
    sessionStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    history: {replaceState(state) { this.state = state; }},
    fetch: (url, options) => new Promise(resolve => requests.push({url, options, resolve})),
    AbortSignal, URLSearchParams, setInterval: callback => timers.push(callback),
    requestAnimationFrame: callback => callback(),
    isMarkdown: () => false, highlightLanguage: () => "", sourceView: String,
  });
  const evaluate = source => vm.runInContext(source, context);
  for (const file of ["frontend.js", ...scripts]) evaluate(read(file));
  return {
    el, window, storage, location, timers, evaluate, requests, loadedVersion,
    summary: id => el(id + "-summary").textContent,
    fire: event => Promise.all((listeners.get(event) || []).map(callback => callback())),
    async respond(url, data, ok = true) {
      const index = requests.findIndex(request => request.url === url);
      assert.notEqual(index, -1, "Expected pending request for " + url + ". " + el("notice").textContent);
      requests.splice(index, 1)[0].resolve({ok, json: async () => data});
      await settle();
    },
  };
}

test("the project channel renders literal wrapped text, newest first, in a closed disclosure", async () => {
  const prefix = "/runs/fixture";
  const route = prefix + "/api/orchestrator-channel";
  const page = dashboard({scripts: ["channel.js"], prefix});
  const panel = page.el("orchestrator-channel");
  const history = page.el("channel-history");
  const date = new Date(2026, 11, 13, 15, 5);
  const latest = {id: "latest", sender: '<Lead "A">', to: "Lane '2' & QA",
    created: date.getTime() / 1000, acked_by: ['Lane "1"', "Lane <2>"],
    text: `${hostileText}\n1 < 2 & "quotes" and 'apostrophes'\n${"x".repeat(200)}`};
  const oldest = {id: "oldest", sender: "Lead B", to: "all", created: latest.created - 60,
    text: "Earlier message", acked_by: []};
  assert.equal(panel.open, false);
  assert.ok(html.indexOf('id="orchestrator-channel"') < html.indexOf('id="shared-lane"'));
  assert.match(html, /<ul id="channel-history" class="channel-list" role="list" aria-label="Recent orchestrator messages" hidden>/);
  assert.match(read("monitor.css"), /\.channel-card\s*\{[^}]*border-radius:[^}]*overflow-wrap: anywhere/);
  assert.match(read("monitor.css"), /\.channel-message\s*\{[^}]*white-space: pre-wrap/);
  assert.deepEqual(page.requests.map(request => request.url), [route]);
  await page.respond(route, {messages: [latest, oldest]});
  assert.equal(page.summary(panel.id), `2 recent messages · Latest from ${latest.sender} to ${latest.to}`);
  assert.equal(history.hidden, false);
  assert.deepEqual(history.children.map(row => row.children[1].textContent), [latest.text, oldest.text]);
  assert.equal(history.children[0].className, "channel-card");
  const [meta, text] = history.children[0].children;
  assert.equal(text.className, "channel-message");
  assert.equal(text.attributes.dir, "auto");
  assert.deepEqual(text.children, []);
  const [routing, timestamp, acknowledgements] = meta.children;
  assert.deepEqual(routing.children.map(child => child.textContent ?? child),
    ["From ", latest.sender, " to ", latest.to]);
  assert.equal(timestamp.tag, "time");
  assert.equal(timestamp.attributes.datetime, date.toISOString());
  assert.match(timestamp.textContent, /^13\/12\/2026/);
  assert.equal(acknowledgements.textContent, `Acknowledged by ${latest.acked_by.join(", ")}`);
  const [broadcast, , unacknowledged] = history.children[1].children[0].children;
  assert.equal(broadcast.children[3].textContent, "all lanes");
  assert.equal(unacknowledged.textContent, "No acknowledgements");
  assert.equal(panel.open, false);
  assert.equal(page.timers.length, 1, "Only the existing frontend version timer is registered");

  panel.open = true;
  panel.listeners.toggle();
  await page.respond(route, {messages: [latest]});
  assert.match(page.summary(panel.id), /^1 recent message · /);
  assert.equal(panel.open, true);
  panel.open = false;
  panel.listeners.toggle();
  assert.equal(page.requests.length, 0);

  const failed = page.el("refresh").listeners.click();
  await page.respond(route, {messages: null});
  await failed;
  assert.equal(page.summary(panel.id), "Unavailable");
  assert.equal(history.hidden, true);
  assert.deepEqual(history.children, []);
  const recovered = page.el("refresh").listeners.click();
  await page.respond(route, {messages: []});
  await recovered;
  assert.equal(page.summary(panel.id), "0 messages");
  assert.equal(page.el("channel-status").textContent, "No orchestrator messages.");
});

test("the selected lane summary and inbox include unread messages outside recent history", async () => {
  const page = dashboard({scripts: ["channel.js"]});
  const message = {id: "old", sender: "agent1", to: "agent2", created: 1797177600,
    acked_by: [], text: hostileText};
  const inbox = {project: "suite", lane: "agent2", unread: 21, messages: [message]};
  await page.respond("/api/orchestrator-channel", {messages: [], inbox});
  assert.equal(page.summary("orchestrator-channel"), "agent2 inbox · 21 unread · 0 messages");
  assert.equal(page.el("channel-inbox").hidden, false);
  assert.match(page.el("channel-inbox-status").textContent, /Showing the oldest 1$/);
  const [messageCard] = page.el("channel-unread").children;
  assert.equal(messageCard.className, "channel-card");
  assert.equal(messageCard.children[1].textContent, hostileText);
  assert.match(page.el("channel-inbox-command").textContent, /--project suite --lane agent2 inbox --limit 100$/);
});

test("automatic reload saves all panel choices per run and still waits on drafts", async () => {
  const page = dashboard({hash: "#task=review"});
  const opened = new Set(["ratings-panel", "task-board", "project-files", "merge-panel", "flow-jobs", "project-scope"]);
  for (const id of opened) page.el(id).open = true;
  const nextVersion = "b".repeat(64);
  page.window.darkFactoryQaCanReload = () => false;
  const firstCheck = page.timers[0]();
  await page.respond("/api/version", {version: nextVersion});
  await firstCheck;
  assert.equal(page.location.reloaded, undefined);
  assert.match(page.el("frontend-update").textContent, /QA draft/);

  page.window.darkFactoryQaCanReload = () => true;
  const nextCheck = page.timers[0]();
  await page.respond("/api/version", {version: nextVersion});
  await nextCheck;
  assert.equal(page.location.reloaded, true);
  assert.deepEqual(JSON.parse(page.storage.get(viewKey)).panels,
    Object.fromEntries(panelIds.map(id => [id, opened.has(id)])));
  const other = dashboard({run: "other-run", storage: page.storage});
  assert.ok(panelIds.every(id => !other.el(id).open));

  const restored = dashboard({storage: page.storage, hash: page.location.hash, scripts: ["roadside.js", "monitor.js"]});
  assert.ok(panelIds.every(id => restored.el(id).open === opened.has(id)));
  await restored.respond("/api/status", snapshot());
  await restored.respond("/api/flows", {flows: []});
  assert.equal(restored.el("task-detail").open, false, "restoring the same fragment respects a collapsed task panel");
  assert.equal(restored.summary("task-detail"), "Review · delivered");

  restored.el("task-board").open = false;
  restored.el("human-qa").open = true;
  await restored.fire("pagehide");
  const refreshed = dashboard({storage: restored.storage});
  assert.equal(refreshed.el("task-board").open, false);
  assert.equal(refreshed.el("human-qa").open, true);
});

function snapshot() {
  const makeTask = (id, name, status) => ({
    spec: {id, name, depends_on: [], checks: [], artifacts: [], delivery: {}}, status, attempts: [],
  });
  return {
    project: {id: "pilot", name: hostileText, revision: "3", inputs: {sample: "source"}},
    tasks: {report: makeTask("report", "Report", "ready"), review: makeTask("review", "Review", "delivered")},
    events: [{type: "init", seq: 1, timestamp: "2026-12-13"}],
    pwq_jobs: [],
  };
}

test("agent assignments stay visible with history closed and distinguish stale, held and active lanes", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js"]});
  const base = {group: "sample-agent1", throughput: {verified: 10, total: 14}, sync_conflict: true,
    pending_clearances: [{job: "tide", acknowledged: true}],
    assignments: ["now", "held"], jobs: [{name: "old", phase: "ready"}, {name: "now", phase: "working"},
      {name: "held", phase: "ready", wait_reason: hostileText}]};
  await page.respond("/api/flows", {flows: [base, {...base, group: "sample-agent2", assignments: null}]});
  const panel = page.el("flow-assignments");
  assert.equal(panel.hidden, false);
  assert.equal(page.el("flow-jobs").open, false);
  const text = panel.querySelectorAll("*").map(row => row.textContent).join(" ");
  assert.match(text, /sample · Agent 1.*working +now.*waiting +held/);
  assert.equal(panel.querySelector(".assignment-phase").dataset.phase, "working");
  assert.equal(panel.querySelector(".assignment-name").textContent, "now");
  assert.ok(text.includes(hostileText));
  assert.match(text, /Main sync conflict/);
  assert.match(text, /Scheduling clearance · tide · acknowledged · start unconfirmed/);
  assert.doesNotMatch(text, /old/);
  assert.match(text, /sample · Agent 2.*No fresh/);
  assert.equal(text.match(/working +now/g).length, 1);
  const backlog = Array.from({length: 6}, (_, i) => ({name: "task" + i, phase: "blocked"}));
  const large = {...base, jobs: backlog, assignments: backlog.map(job => job.name)};
  const render = () => page.evaluate("renderFlows(" + JSON.stringify([large]) + ")");
  render();
  panel.querySelector("details").open = true;
  render();
  assert.ok(panel.querySelector("details").open);
  await page.respond("/api/status", snapshot());
  page.evaluate("refresh()");
  await page.respond("/api/flows", {}, false);
  assert.match(panel.children[0].textContent, /unavailable/);
});

test("assignment copy includes collapsed tasks and waits, and selections survive a poll", async () => {
  const page = dashboard({scripts: ["roadside.js"]});
  page.evaluate("globalThis.navigator = {clipboard: {writeText: async text => { globalThis.copied = text; }}}");
  const jobs = Array.from({length: 5}, (_, i) => ({name: "task" + i, phase: "working"}));
  jobs.push({name: "held", phase: "ready", wait_reason: hostileText});
  const first = {group: "project-agent2", jobs, assignments: jobs.map(job => job.name), lane_wait: "Lane busy"};
  const second = {group: "project-agent3", jobs: [], assignments: []};
  const render = () => page.evaluate("renderAssignments(" + JSON.stringify([first, second]) + ")");
  const panel = page.el("flow-assignments");
  render();
  const clock = panel.querySelector(".controller-beat");
  assert.match(clock.children[1].textContent, /No fresh controller heartbeat/);
  first.controller_heartbeat = 1797300000;
  render();
  assert.equal(clock.children[0].dataset.health, "healthy");
  const time = clock.children[1].textContent;
  first.controller_heartbeat += 5;
  render();
  assert.notEqual(clock.children[1].textContent, time);
  first.controller_heartbeat = null;
  render();
  assert.equal(clock.children[0].dataset.health, "unknown");
  const buttons = () => panel.querySelectorAll("*").filter(node => node.tag === "button");
  const [all, agent, empty] = buttons();
  assert.equal(agent.textContent, "Copy text");
  assert.equal(all.textContent, "Copy all text");
  assert.equal(panel.querySelector("details").open, false);
  const expected = ["project · Agent 2", "Lane busy", ...jobs.slice(0, 5).map(j => "working " + j.name),
    "waiting held", hostileText].join("\n");
  await agent.listeners.click();
  assert.equal(page.evaluate("copied"), expected);
  await empty.listeners.click();
  assert.equal(page.evaluate("copied"), "project · Agent 3\nNo pending tasks");
  await all.listeners.click();
  assert.equal(page.evaluate("copied"), expected + "\n\nproject · Agent 3\nNo pending tasks");
  render();
  assert.equal(buttons()[1], agent);
  page.window.getSelection = () => ({isCollapsed: false, containsNode: node => node === panel});
  first.lane_wait = "Updated";
  render();
  assert.equal(buttons()[1], agent);
  page.window.getSelection = () => null;
  render();
  await buttons()[1].listeners.click();
  assert.equal(page.evaluate("copied"), expected.replace("Lane busy", "Updated"));
});

test("activity reports follow their project and owner without changing controller assignments", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js"]});
  const updated = 1797300000;
  const expires = updated + 60;
  page.evaluate(`Date.now = () => ${updated * 1000}`);
  page.evaluate("globalThis.navigator = {clipboard: {writeText: async text => { globalThis.copied = text; }}}");
  const flow = {group: "first-project-agent3", assignments: ["held"],
    jobs: [{name: "held", phase: "ready", wait_reason: "Needs review"}],
    throughput: {verified: 0, total: 1}, controller_heartbeat: updated};
  const entry = {project: "first-project", owner: "agent3", lane: "DF-orc-2",
    task: "External review", status: "working", note: hostileText, updated, expires};
  const activity = [entry,
    {...entry, task: "Follow-up", status: "planned", note: ""},
    {...entry, project: "second-project", task: "Build assets", status: "waiting"},
    {...entry, owner: "assets_3d", task: "Check meshes", status: "blocked"},
    {...entry, project: "third-project", owner: "audio", task: "Mix effects", status: "done"},
    {...entry, project: "expired-project", task: "Expired report", expires: updated},
  ];
  await page.respond("/api/flows", {flows: [flow, {...flow, group: "second-project-agent3",
    controller_heartbeat: null, assignments: []}], activity});
  const panel = page.el("flow-assignments");
  const cards = panel.querySelectorAll(".queue-card");
  assert.deepEqual(cards.map(card => card.children[0].children[0].textContent),
    ["first-project · Agent 3", "second-project · Agent 3", "first-project · assets_3d", "third-project · audio"]);
  const [first, second, delegated, independent] = cards;
  assert.deepEqual(first.querySelectorAll(".assignment-name").map(node => node.textContent),
    ["External review", "Follow-up", "held"]);
  assert.deepEqual(second.querySelectorAll(".assignment-name").map(node => node.textContent), ["Build assets"]);
  assert.equal(first.querySelector(".controller-beat").children[0].dataset.health, "healthy");
  assert.equal(second.querySelector(".controller-beat").children[0].dataset.health, "unknown");
  assert.ok(second.children.some(node => node.textContent === "No pending controller tasks"));
  const report = first.querySelector(".assignment-activity");
  assert.match(report.children[0].attributes["aria-description"], /no effect on run counts/);
  assert.deepEqual(report.querySelectorAll(".assignment-phase").map(node => node.textContent), ["Working", "Planned"]);
  assert.match(report.querySelector(".assignment-phase").attributes["aria-description"], /reporting lane/);
  assert.equal(second.querySelector(".assignment-phase").textContent, "Waiting");
  assert.equal(first.querySelectorAll(".assignment-phase").at(-1).textContent, "waiting");
  for (const [card, name, status] of [[delegated, "Check meshes", "Blocked"], [independent, "Mix effects", "Done"]]) {
    assert.equal(card.querySelector(".assignment-name").textContent, name);
    assert.equal(card.querySelector(".assignment-phase").textContent, status);
    assert.equal(card.querySelector(".controller-beat"), undefined);
    assert.equal(card.querySelectorAll("*").some(node => node.tag === "a"), false);
  }
  assert.equal(report.querySelector(".assignment-activity-note").textContent, hostileText);
  assert.deepEqual(report.querySelectorAll("*").filter(node => node.tag === "time").map(node => node.attributes.datetime),
    [updated, expires, updated, expires].map(seconds => new Date(seconds * 1000).toISOString()));
  await first.querySelector(".merge-copy").listeners.click();
  const copied = page.evaluate("copied");
  assert.match(copied, /Reported activity\nWorking External review\nReported by DF-orc-2 · Updated .* · Expires /);
  assert.ok(copied.includes(hostileText));
  assert.match(copied, /waiting held\nNeeds review/);
  assert.doesNotMatch(copied, /Build assets/);
  await panel.querySelector(".merge-copy").listeners.click();
  assert.match(page.evaluate("copied"), /third-project · audio\nReported activity\nDone Mix effects/);
  assert.doesNotMatch(page.evaluate("copied"), /Expired report/);
  assert.doesNotMatch(page.el("flow-jobs").querySelectorAll("*").map(row => row.textContent).join(" "), /External review/);
});

test("a report-only dashboard preserves selection and removes expired reports on refresh", () => {
  const page = dashboard({scripts: ["roadside.js"]});
  const panel = page.el("flow-assignments");
  const updated = 1797300000;
  const expires = updated + 60;
  const activity = [{project: "sample", owner: "agent4", lane: "DF-orc-2",
    task: "Investigate", status: "planned", note: "", updated, expires}];
  const render = () => page.evaluate(`renderFlows([], ${JSON.stringify(activity)})`);
  page.evaluate(`Date.now = () => ${updated * 1000}`);
  render();
  assert.equal(panel.hidden, false);
  assert.equal(page.el("flow-jobs").hidden, true);
  const card = panel.querySelector(".queue-card");
  assert.equal(card.children[0].children[0].textContent, "sample · Agent 4");
  assert.equal(card.querySelector(".controller-beat"), undefined);
  render();
  assert.equal(panel.querySelector(".queue-card"), card);
  page.evaluate(`Date.now = () => ${expires * 1000}`);
  page.window.getSelection = () => ({isCollapsed: false, containsNode: node => node === panel});
  render();
  assert.equal(panel.querySelector(".queue-card"), card);
  page.window.getSelection = () => null;
  render();
  assert.equal(panel.hidden, true);
  assert.equal(panel.querySelector(".queue-card"), undefined);
});

test("malformed activity leaves controller cards and valid reports visible", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js"]});
  const updated = 1797300000;
  const entry = {project: "sample", owner: "agent2", lane: "DF-orc-2",
    task: "Valid report", status: "done", updated, expires: updated + 60};
  const flow = {group: "sample-agent2", assignments: ["managed"], jobs: [{name: "managed", phase: "reviewing"}],
    throughput: {verified: 0, total: 1}, controller_heartbeat: updated};
  page.evaluate(`Date.now = () => ${updated * 1000}`);
  await page.respond("/api/flows", {flows: [flow], activity: [
    {...entry, task: "Unknown status", status: "retired"},
    {...entry, task: "Invalid update", updated: "yesterday"},
    {...entry, task: "Invalid expiration", expires: Number.MAX_SAFE_INTEGER},
    null,
    entry,
  ]});
  const card = page.el("flow-assignments").querySelector(".queue-card");
  assert.equal(card.querySelector(".controller-beat").children[0].dataset.health, "healthy");
  assert.deepEqual(card.querySelectorAll(".assignment-name").map(node => node.textContent), ["Valid report", "managed"]);
});

test("reconciled assignments are done without claiming delivery", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js"]});
  const state = snapshot();
  state.tasks.report.status = "completed";
  state.tasks.report.assignment_completion = {proof: {verified_head: "abcd1234"}};
  await page.respond("/api/status", state);
  assert.equal(page.summary("task-board"), "0 to do · 0 current · 0 needs attention · 2 done");
  assert.equal(page.summary("selected-run"), hostileText + " · 1/2 delivered · 1 reconciled");
  assert.equal(page.summary("task-detail"), "Report · completed");
  assert.ok(page.el("detail").querySelectorAll("*").some(row => row.children.includes("abcd1234")));
});

test("journal, selection, queue and flow changes update closed summaries independently", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js"]});
  const state = snapshot();
  await page.respond("/api/status", state);
  await page.respond("/api/flows", {flows: []});
  assert.equal(page.summary("selected-run"), hostileText + " · 1/2 delivered");
  assert.equal(page.summary("task-board"), "1 to do · 0 current · 0 needs attention · 1 done");
  assert.equal(page.summary("project-scope"), "Revision 3 · 1 input");
  assert.equal(page.summary("run-activity"), "1 recorded · latest #1 init");
  assert.equal(page.summary("task-detail"), "Report · ready");
  assert.equal(page.summary("roadside-jobs"), "0 jobs");
  assert.equal(page.el("flow-jobs").hidden, true);

  page.el("task-board").open = true;
  const next = snapshot();
  next.tasks.report.status = "running";
  next.events.push({type: "claim", seq: 2, timestamp: "2026-12-13", task_id: "report"});
  next.pwq_jobs = [{request_id: "check", job: {state: "queued"}}];
  const poll = page.evaluate("refresh()");
  await page.respond("/api/status", next);
  await page.respond("/api/flows", {flows: [{group: "Flow", throughput: {verified: 2, total: 3}, jobs: [],
    upstream: [{source: "agent1/start", revision: "a".repeat(40), status: "verifying", job: "held"}]}]});
  await poll;
  assert.equal(page.el("task-board").open, true);
  assert.match(page.summary("task-board"), /1 current/);
  assert.equal(page.summary("run-activity"), "2 recorded · latest #2 claim");
  assert.equal(page.summary("roadside-jobs"), "1 job · 1 queued");
  assert.ok(page.el("flow-job-list").children[0].children.some(row =>
    row.textContent === "Waiting on · agent1/start@aaaaaaaaaa (verifying) → held"));
  assert.equal(page.summary("flow-jobs"), "1 flow · 2/3 verified");
  assert.ok(!page.el("flow-jobs").open && !page.el("task-detail").open);

  page.location.hash = "#task=review";
  await page.fire("hashchange");
  assert.equal(page.summary("task-detail"), "Review · delivered");
  assert.ok(page.el("task-detail").open && page.el("task-detail").scrolled);
  page.el("task-detail").open = false;
  page.location.pathname = "/runs/fixture/";
  const link = page.evaluate("taskLink('fixture', 'review', 'Review')");
  link.pathname = page.location.pathname;
  link.hash = page.location.hash;
  link.listeners.click({button: 0, ctrlKey: true});
  assert.equal(page.el("task-detail").open, false);
  link.listeners.click({button: 0});
  assert.equal(page.el("task-detail").open, true);

  page.location.hash = "#roadside-jobs";
  await page.fire("hashchange");
  assert.ok(page.el("roadside-jobs").open && page.el("roadside-jobs").scrolled);
});

test("the file summary stays lazy and ignores a pending index from a previous task", async () => {
  const page = dashboard({scripts: ["project-files.js"]});
  const files = page.el("project-files");
  page.evaluate("renderProjectFiles({tasks: {first: {}}}, 'first')");
  assert.equal(page.summary("project-files"), "first · Open to load files");
  assert.equal(page.requests.length, 0);

  files.open = true;
  files.listeners.toggle();
  files.open = false;
  files.listeners.toggle();
  page.evaluate("renderProjectFiles({tasks: {second: {}}}, 'second')");
  await page.respond("/api/project-files?task=first", {revision: "old", files: ["old.md"]});
  assert.equal(page.requests.length, 0);
  assert.equal(page.summary("project-files"), "second · Open to load files");

  files.open = true;
  files.listeners.toggle();
  await page.respond("/api/project-files?task=second", {revision: "new", files: [hostileText]});
  assert.equal(page.summary("project-files"), "new · 1 file · " + hostileText);
  await page.respond("/api/project-file?task=second&path=%3Cimg+onerror%3Dalert%281%29%3E&revision=new",
    {kind: "text", text: "example"});
  files.open = false;
  files.listeners.toggle();
  await page.evaluate("refreshFileIndex()");
  assert.equal(page.requests.length, 0);
  assert.equal(page.summary("project-files"), "Last browsed · new · 1 file · " + hostileText);
});

test("unchanged journal polls do not trigger project-wide ratings scans", async () => {
  const page = dashboard({scripts: ["roadside.js", "work.js", "monitor.js", "ratings.js"]});
  const route = "/api/worker-ratings?scope=project";
  await page.respond(route, {overall: [], by_kind: [], runs_read: 0, unavailable: [], details: {}});
  await page.respond("/api/status", snapshot());
  await page.respond("/api/flows", {flows: []});
  page.evaluate("refresh()");
  await page.respond("/api/status", snapshot());
  await page.respond("/api/flows", {flows: []});
  assert.ok(!page.requests.some(request => request.url === route));
  assert.ok(page.timers.includes(page.evaluate("refreshRatings")));
  page.el("refresh").listeners.click();
  assert.ok(page.requests.some(request => request.url === route));
});

test("closed ratings and merge summaries follow selection, fetch failures and recovery", async () => {
  const page = dashboard({scripts: ["roadside.js", "monitor.js", "ratings.js", "merges.js"]});
  const ratingsUrl = "/api/worker-ratings?scope=project";
  const row = {role: "worker", entity: {model: "fixture"},
    rating: {value: 80, numerator: 4, denominator: 5, samples: 5}, failed_launches: 0, launch_outcomes: 5};
  const ratings = {overall: [row], by_kind: [{...row, kind: hostileText}], runs_read: 1, unavailable: [], details: {}};
  const history = {merged_main: [], unverified: [{name: "Report", task_id: "report"}], other_git: [], non_git: []};
  await page.respond(ratingsUrl, ratings);
  await page.respond("/api/merges", history);
  assert.equal(page.summary("ratings-panel"), "Overall · 1 entity");
  assert.equal(page.summary("merge-panel"), "0 verified · 1 unverified");
  page.el("ratings-kind").value = hostileText;
  page.el("ratings-kind").listeners.change();
  assert.equal(page.summary("ratings-panel"), hostileText + " · 1 entity");

  const failedRatings = page.evaluate("refreshRatings()");
  await page.respond(ratingsUrl, {}, false);
  await failedRatings;
  const failedMerges = page.el("refresh").listeners.click();
  await page.respond("/api/merges", {}, false);
  await failedMerges;
  assert.match(page.summary("ratings-panel"), /showing previous ratings/);
  assert.match(page.summary("merge-panel"), /showing previous history/);

  const nextRatings = page.evaluate("refreshRatings()");
  await page.respond(ratingsUrl, ratings);
  await nextRatings;
  const nextMerges = page.el("refresh").listeners.click();
  await page.respond("/api/merges", {...history, unverified: []});
  await nextMerges;
  assert.equal(page.summary("ratings-panel"), hostileText + " · 1 entity");
  assert.equal(page.summary("merge-panel"), "0 verified");
  assert.ok(!page.el("ratings-panel").open && !page.el("merge-panel").open);
});

test("the preview summary follows media events and ignores the previous task's media", async () => {
  const page = dashboard({scripts: ["verdict.js"]});
  const state = snapshot();
  state.tasks.report.status = "running";
  state.tasks.report.current_attempt = "work";
  state.tasks.report.attempts = [{attempt_id: "work"}];
  page.evaluate("renderOperatorVerdict(" + JSON.stringify(state) + ", 'report')");
  await page.respond("/api/implementation-preview?task=report", {
    context: {task_id: "report", attempt_id: "work", identity: null, promoted_identity: null, task_status: "running"},
    previews: [{kind: "image", title: hostileText, url: "/media/report", revision: "checkpoint"}],
  });
  assert.equal(page.summary("operator-verdict"), hostileText);
  assert.ok(!page.el("operator-verdict").open && !page.el("operator-verdict").hidden);
  const image = page.el("preview-output").children[0];
  image.listeners.error();
  assert.equal(page.summary("operator-verdict"), hostileText + " · unavailable");
  image.listeners.load();
  assert.equal(page.summary("operator-verdict"), hostileText);
  page.evaluate("renderOperatorVerdict(" + JSON.stringify(state) + ", 'review')");
  image.listeners.error();
  assert.equal(page.summary("operator-verdict"), "No preview");
  assert.ok(page.el("operator-verdict").hidden);
});

test("the QA summary follows check offers and access while the QA panel stays closed", async () => {
  const page = dashboard({scripts: ["qa.js"]});
  const state = snapshot();
  state.tasks.report.spec.qa_checks = [{id: "inspect", title: "Inspect the report", required: true}];
  page.evaluate("renderHumanQA(" + JSON.stringify(state) + ")");
  assert.equal(page.summary("human-qa"), "1 check · View only");
  await page.respond("/api/qa-access", {enabled: true, authorized: true});
  assert.equal(page.summary("human-qa"), "1 check · Actions enabled");

  state.tasks.report.qa_offers = [{id: "spot-check", title: "Spot check"}];
  page.evaluate("renderHumanQA(" + JSON.stringify(state) + ")");
  assert.equal(page.summary("human-qa"), "2 checks · Actions enabled");
  assert.equal(page.el("human-qa").open, false);
});

test("priority summary includes live task links once and preserves adapter media", () => {
  const page = dashboard({scripts: ["roadside.js"]});
  const state = snapshot();
  const native = {id: "abc", state: "queued", phase: "check", revision: "123"};
  state.tasks.report.queue_jobs = [native];
  const render = () => page.evaluate(`renderRoadside(runQueueJobs(${JSON.stringify(state)}))`);
  render();
  assert.equal(page.summary("roadside-jobs"), "1 job · 1 queued");
  state.pwq_jobs = [{request_id: "adapter", job: native, media: {requested_watch: true}}];
  state.tasks.report.queue_jobs.push({id: "xyz", state: "running", phase: "test"});
  render();
  assert.equal(page.summary("roadside-jobs"), "2 jobs · 1 running · 1 queued");
  assert.ok(page.evaluate(`runQueueJobs(${JSON.stringify(state)})[0].media.requested_watch`));
  delete state.pwq_jobs;
  render();
  assert.equal(page.el("roadside-jobs").hidden, true);
  state.pwq_jobs = [];
  state.tasks.report.queue_jobs = [{id: "walk", phase: "walk", state: "walking"}];
  render();
  assert.equal(page.evaluate('queueCards.get("linked:walk").watch.hidden'), true);
  delete state.pwq_jobs;
  delete state.tasks.report.queue_jobs;
  render();
  assert.equal(page.el("roadside-jobs").hidden, true);
});

test("a fresh link overrides an older selection even for the same fragment", async () => {
  const hash = "#task=review";
  const storage = new Map([[viewKey, JSON.stringify({hash, selected: "report", panels: {"task-detail": false}})]]);
  const page = dashboard({storage, hash, navigation: "navigate", scripts: ["roadside.js", "monitor.js"]});
  await page.respond("/api/status", snapshot());
  assert.equal(page.el("task-detail").open, true);
  assert.equal(page.summary("task-detail"), "Review · delivered");
});

test("reloading before status arrives preserves pending deep links", async () => {
  for (const hash of ["#task=review", "#roadside-jobs"]) {
    const scripts = ["roadside.js", "monitor.js"];
    const first = dashboard({scripts, hash});
    await first.fire("pagehide");
    const page = dashboard({scripts, hash, storage: first.storage});
    await page.respond("/api/status", snapshot());
    assert.equal(page.el(hash.startsWith("#task") ? "task-detail" : "roadside-jobs").open, true);
    if (hash.startsWith("#task")) assert.equal(page.summary("task-detail"), "Review · delivered");
  }
});

test("switching from an unknown task never discards the next queue choice", async () => {
  const page = dashboard({scripts: ["roadside.js", "monitor.js"], hash: "#task=missing"});
  await page.respond("/api/status", snapshot());
  page.location.hash = "#roadside-jobs";
  await page.fire("hashchange");
  assert.equal(page.el("roadside-jobs").open, true);
  page.el("roadside-jobs").open = false;
  await page.fire("pagehide");
  assert.equal(JSON.parse(page.storage.get(viewKey)).hash, "#roadside-jobs");
});

test("assignment phases distinguish code review from automated integration checks", () => {
  const page = dashboard({scripts: ["roadside.js"]});
  const jobs = ["review", "reviewing", "verify", "verifying"].map(phase => ({name: phase, phase}));
  page.evaluate("renderAssignments(" + JSON.stringify([{group: "project-agent1", jobs,
    assignments: jobs.map(job => job.name)}]) + ")");
  const phases = page.el("flow-assignments").querySelectorAll(".assignment-phase");
  const byPhase = Object.fromEntries(phases.map(item => [item.dataset.phase, item]));
  assert.equal(byPhase.review.textContent, "awaiting code review");
  assert.equal(byPhase.reviewing.textContent, "code review");
  assert.equal(byPhase.verify.textContent, "awaiting integration checks");
  assert.equal(byPhase.verifying.textContent, "integration checks");
  assert.match(byPhase.verifying.attributes["aria-description"], /builds, tests or playtests/);
});

test("approval popup keeps its pinned scope, defers and requires a separate click for each job", async () => {
  const page = dashboard({scripts: ["approvals.js"]});
  const get = name => page.el("approval-" + name);
  const dialog = get("dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.listeners.close(); };
  get("inbox").classList.toggle = () => {};
  const url = "/api/approvals";
  const first = {id: "a", job: "labels", token: "one", project: "demo", lane: "agent4",
    issued: 1234, revision: "a".repeat(40), paths: Array.from({length: 44}, (_, i) => "fixtures/" + i + "/" + "x".repeat(200)), scope: hostileText};
  const second = {...first, id: "b", job: "walk", token: "two"};
  const feed = {enabled: true, requests: [first, second], history: []};
  await page.respond(url, feed);
  assert.equal(dialog.open, true);
  assert.equal(get("scope").textContent, hostileText);
  assert.equal(get("files").textContent, first.paths.join("\n"));
  get("close").onclick();
  assert.equal(page.requests.length, 0);
  get("inbox").onclick();
  get("select").value = second.id;
  get("select").onchange();
  dialog.listeners.close(); // queued close from the previous opening
  assert.equal(get("job").textContent, "walk");
  get("approve").onclick();
  get("approve").onclick();
  assert.equal(page.requests.length, 1);
  const {headers, body} = page.requests[0].options;
  assert.equal(headers["X-Dark-Factory-Approval"], second.token);
  assert.deepEqual(JSON.parse(body), {id: "b", project: "demo", status: "approved", note: ""});
  await page.respond(url, {...second, status: "approved"});
  await page.respond(url, {...feed, requests: [first]});
  assert.equal(get("detail").hidden, true);
  get("next").onclick();
  assert.equal(get("job").textContent, "labels");
  assert.equal(page.requests.length, 0);
});

test("approval chime sounds once per new batch, survives reload and respects mute and autoplay", async () => {
  const tones = [], storage = new Map();
  function browser(state) {
    class AudioContext {
      constructor() { this.state = state; this.currentTime = 1; }
      async resume() { this.state = "running"; }
      createOscillator() {
        return {frequency: {}, connect: gain => gain,
          start() { tones.push(this.frequency.value); }, stop() {}};
      }
      createGain() {
        return {connect() {}, gain: {setValueAtTime() {}, linearRampToValueAtTime() {},
          exponentialRampToValueAtTime() {}}};
      }
    }
    const page = dashboard({scripts: ["approvals.js"], storage, audioContext: AudioContext});
    const get = name => page.el("approval-" + name);
    const dialog = get("dialog");
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; dialog.listeners.close(); };
    get("inbox").classList.toggle = () => {};
    const poll = page.timers.at(-1);
    async function feed(...ids) {
      if (!page.requests.length) poll();
      const requests = ids.map(id => ({id, token: id, project: id, lane: "agent1", job: "test",
        issued: 1234, revision: "a".repeat(40), paths: ["file"], scope: "scope"}));
      await page.respond("/api/approvals", {enabled: true, requests, history: []});
      dialog.close();
    }
    return {get, feed};
  }

  const page = browser("running");
  await page.feed("one", "two");
  await page.feed("one", "two");
  page.get("inbox").onclick();
  page.get("close").onclick();
  assert.deepEqual(tones, [660, 880]);
  const reload = browser("running");
  await reload.feed("one", "two");
  assert.equal(tones.length, 2);
  await reload.feed("three");
  assert.equal(tones.length, 4);
  reload.get("sound").onclick();
  await browser("running").feed("muted");
  assert.equal(tones.length, 4);
  storage.clear();
  const blocked = browser("suspended");
  await blocked.feed("new");
  assert.equal(tones.length, 4);
  assert.equal(blocked.get("sound").textContent, "Enable sound");
  blocked.get("sound").onclick();
  await settle();
  assert.equal(tones.length, 6);
  assert.equal(blocked.get("sound").textContent, "Mute sound");
});

function operatorPage() {
  const page = dashboard({scripts: ["approvals.js"]});
  const get = name => page.el("approval-" + name);
  const chat = name => page.el("question-" + name);
  const dialog = get("dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.listeners.close(); };
  get("inbox").classList.toggle = () => {};
  const poll = page.timers.at(-1);
  async function feed(questions, requests = [], unavailable = []) {
    if (!page.requests.length) poll();
    await page.respond("/api/approvals", {enabled: true, requests, history: [], questions, unavailable});
  }
  return {page, get, dialog, chat, feed, poll};
}

const promptA = {id: "a", token: "one", project: "demo", sender: "agent4", issued: 1234, question: hostileText};
const promptB = {...promptA, id: "b", token: "two", project: "other", question: "Second?"};

test("question chat keeps per-question drafts, minimizes and clears on a CLI answer", async () => {
  const {chat, feed, page} = operatorPage();
  await feed([promptA, promptB]);
  assert.equal(chat("count").textContent, "2");
  assert.equal(chat("text").textContent, hostileText);
  assert.equal(chat("chat").hidden, false);
  chat("reply").value = "first draft";
  chat("minimize").onclick();
  await feed([promptA, promptB]);
  assert.equal(chat("chat").hidden, true);
  chat("toggle").onclick();
  chat("select").value = "b";
  chat("select").onchange();
  assert.equal(chat("reply").value, "");
  chat("reply").value = "second draft";
  await feed([promptA], [], ["other"]);
  assert.equal(chat("send").disabled, true);
  assert.equal(chat("reply").value, "second draft");
  chat("select").value = "a";
  chat("select").onchange();
  assert.equal(chat("send").disabled, false);
  chat("select").value = "b";
  chat("select").onchange();
  assert.equal(chat("send").disabled, true);
  await feed([promptA]);
  assert.equal(chat("reply").value, "first draft");
  assert.equal(chat("count").textContent, "1");
  await feed([]);
  assert.equal(chat("dock").hidden, true);
  assert.equal(chat("chat").hidden, true);
  assert.equal(chat("reply").value, "");
  assert.equal(page.requests.length, 0);
});

test("chat sends one pinned reply, rejects a stale poll and closes after the last answer", async () => {
  const {chat, page, feed, poll} = operatorPage();
  await feed([promptA, promptB]);
  chat("send").onclick();
  assert.equal(page.requests.length, 0);
  chat("reply").value = "Yes";
  poll();
  chat("send").onclick();
  chat("send").onclick();
  assert.equal(page.requests.length, 2);
  assert.deepEqual(JSON.parse(page.requests[1].options.body),
    {id: "a", project: "demo", status: "answered", note: "Yes"});
  assert.equal(page.requests[1].options.headers["X-Dark-Factory-Approval"], "one");
  await page.respond("/api/questions", {status: "answered"});
  assert.equal(chat("text").textContent, "Second?");
  assert.equal(chat("reply").value, "");
  await feed([promptA, promptB]);
  assert.equal(chat("count").textContent, "1");
  await feed([promptB]);
  chat("reply").value = "No";
  chat("send").onclick();
  await page.respond("/api/questions", {error: "Try again"}, false);
  await feed([promptB]);
  assert.equal(chat("reply").value, "No");
  assert.equal(chat("status").textContent, "Try again");
  chat("send").onclick();
  await page.respond("/api/questions", {status: "answered"});
  assert.equal(chat("dock").hidden, true);
  assert.equal(chat("count").textContent, "0");
});

test("approval popup closes on final approval, decline or external resolution", async () => {
  const approval = {...promptA, lane: "agent4", job: "labels", paths: ["file"], scope: "scope"};
  for (const action of ["approve", "decline", "external"]) {
    const {get, dialog, feed, page} = operatorPage();
    await feed([], [approval]);
    assert.equal(dialog.open, true);
    if (action === "external") {
      await feed([], [], ["demo"]);
      assert.equal(dialog.open, true);
      await feed([]);
    } else {
      get(action).onclick();
      await page.respond("/api/approvals", {});
    }
    assert.equal(dialog.open, false);
    assert.equal(get("inbox").textContent, "Approvals · 0");
  }
});

test("choice questions show agent recommendations, never auto-select and keep drafts", async () => {
  const {chat, feed, page} = operatorPage();
  const single = {...promptA, options: [hostileText, "Light"], recommended: [1], multiple: false};
  const multi = {...promptB, options: ["Mint", "Sky", "Rose"], recommended: [1, 3], multiple: true};
  const rows = () => chat("options").children;
  const switchTo = id => { chat("select").value = id; chat("select").onchange(); };
  await feed([single, multi]);
  assert.equal(chat("reply").hidden, true);
  assert.equal(chat("choices").hidden, false);
  assert.equal(rows()[0].children[1].textContent, hostileText);
  assert.equal(rows()[0].children[2].textContent, "Agent recommends");
  assert.equal(rows()[1].children.length, 2);
  assert.ok(rows().every(row => row.children[0].type === "radio" && !row.children[0].checked));
  chat("send").onclick();
  assert.equal(page.requests.length, 0);
  rows()[1].children[0].checked = true;
  switchTo("b");
  assert.ok(rows().every(row => row.children[0].type === "checkbox" && !row.children[0].checked));
  assert.equal(rows()[2].children[2].textContent, "Agent recommends");
  rows()[0].children[0].checked = rows()[2].children[0].checked = true;
  switchTo("a");
  assert.equal(rows()[1].children[0].checked, true);
  switchTo("b");
  await feed([single, multi]);
  chat("send").onclick();
  assert.equal(JSON.parse(page.requests[0].options.body).note, "Mint\nRose");
  await page.respond("/api/questions", {status: "answered"});
  assert.equal(rows()[1].children[0].checked, true);
  await feed([promptB]);
  assert.equal(chat("choices").hidden, true);
  assert.equal(chat("reply").hidden, false);
  assert.equal(chat("reply").value, "");
});
