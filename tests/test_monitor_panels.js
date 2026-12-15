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

function dashboard({scripts = [], storage = new Map(), run = runId, prefix = "", navigation = "reload", hash = ""} = {}) {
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
  const window = {scrollY: 210, scrollTo() {}, addEventListener(event, callback) {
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
    sessionStorage: {
      getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    history: {replaceState(state) { this.state = state; }},
    fetch: url => new Promise(resolve => requests.push({url, resolve})),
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
