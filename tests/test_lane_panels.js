"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

function dashboard() {
  const document = {activeElement: null};
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.nodes = [];
      this.dataset = {};
      this.attributes = {};
      this.listeners = {};
      this.classList = new Set();
      this.open = false;
      this.hidden = false;
      this.inputValue = "";
    }
    get children() { return this.nodes.filter(node => node instanceof Element); }
    get parentElement() { return this.parent; }
    hasChildNodes() { return this.nodes.length > 0; }
    get nextElementSibling() {
      const siblings = this.parent.children;
      return siblings[siblings.indexOf(this) + 1];
    }
    get isConnected() { return document.body.contains(this); }
    get textContent() { return this.nodes.map(node => node instanceof Element ? node.textContent : node).join(""); }
    set textContent(value) { this.replaceChildren(String(value)); }
    set innerHTML(_) { assert.fail("Render API data as text"); }
    get value() {
      return this.tag === "select" ? this.selected?.value || this.children[0]?.value || "" : this.inputValue;
    }
    set value(value) {
      if (this.tag === "select") this.selected = this.children.find(option => option.value === value);
      else this.inputValue = value;
    }
    append(...nodes) {
      for (const node of nodes) {
        if (node instanceof Element) {
          node.remove();
          node.parent = this;
        }
        this.nodes.push(node);
      }
    }
    insert(node, offset) {
      node.remove();
      this.parent.nodes.splice(this.parent.nodes.indexOf(this) + offset, 0, node);
      node.parent = this.parent;
    }
    before(node) { this.insert(node, 0); }
    after(node) { this.insert(node, 1); }
    remove() {
      if (!this.parent) return;
      if (this.contains(document.activeElement)) document.activeElement = document.body;
      this.parent.nodes.splice(this.parent.nodes.indexOf(this), 1);
      this.parent = undefined;
    }
    replaceChildren(...nodes) {
      for (const child of this.children) child.remove();
      this.nodes = [];
      this.selected = undefined;
      this.append(...nodes);
    }
    contains(node) { return this === node || this.children.some(child => child.contains(node)); }
    focus() { document.activeElement = this; }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(event, callback) { this.listeners[event] = callback; }
    querySelectorAll(selector) {
      const matches = {
        "details[data-row-key][open]": node => node.tag === "details" && node.dataset.rowKey && node.open,
        "details[data-row-key]": node => node.tag === "details" && node.dataset.rowKey,
        "[data-focus-key]": node => node.dataset.focusKey,
        "[data-run-id]": node => node.dataset.runId,
      };
      return descendants(this).filter(matches[selector]);
    }
  }
  document.createElement = tag => new Element(tag);
  document.createElementNS = (_, tag) => new Element(tag);
  document.createTextNode = text => text;
  document.querySelector = () => null;
  const filters = Object.entries({active: "Active", waiting: "Waiting", managed: "Managed", outside: "Outside flow",
    all: "All", history: "History", unavailable: "Unavailable"}).map(([key, label]) => {
    const button = new Element("button");
    button.dataset.runFilter = key;
    button.textContent = label;
    return button;
  });
  document.querySelectorAll = selector => selector === "[data-run-filter]" ? filters :
    selector === ".catalog-controller" ? descendants(document.body).filter(el => el.className === "catalog-controller") : [];
  document.body = new Element("body");
  document.activeElement = document.body;
  const shared = new Element("section");
  shared.id = "shared-lane";
  const following = new Element("section");
  document.body.append(shared, following);
  const other = new Map();
  document.getElementById = id => {
    if (id === shared.id) return shared;
    if (!other.has(id)) other.set(id, new Element("div"));
    return other.get(id);
  };
  const clipboard = [];
  const requests = [];
  const location = {pathname: "/runs/example/"};
  const confirmRunSwitch = test.mock.fn(event => event.preventDefault());
  const context = vm.createContext({document, location, window: {addEventListener() {}}, AbortSignal, setInterval() {},
    Option: function (label, value) {
      const option = new Element("option");
      option.textContent = label;
      option.value = value;
      return option;
    },
    navigator: {clipboard: {async writeText(command) { clipboard.push(command); }}},
    fetch: url => url === "/api/runs" ? Promise.resolve({ok: false}) : new Promise(resolve => requests.push({
      url, respond(data, ok = true) { resolve({ok, json: async () => data}); },
    })),
  });
  for (const script of ["frontend.js", "work.js", "lane-panels.js", "catalog.js"]) {
    vm.runInContext(fs.readFileSync(require.resolve("../dark_factory/static/" + script), "utf8"), context);
  }
  context.confirmRunSwitch = confirmRunSwitch;
  return {render: context.renderLanePanels, beats: context.refreshControllerBeats, document, shared, following, clipboard, requests, location, confirmRunSwitch};
}

function descendants(node) {
  return node.children.flatMap(child => [child, ...descendants(child)]);
}
const all = (node, tag) => descendants(node).filter(child => child.tag === tag);
const find = (node, tag, label) => all(node, tag).find(child => child.textContent.startsWith(label));
function open(details) {
  details.open = true;
  details.listeners.toggle?.();
}
const settle = () => new Promise(resolve => setImmediate(resolve));
const sha = "27176b7f262e62e580d657e39f8f7b373392e9c8";
const binary = {command: "cd '/lane/<game>' && ./game", revision: sha, verified: true, reusable: true};
const lane = (agent, data = {}) => ({branch: "integration-agent" + agent, label: "Agent " + agent,
  build: [], playtest: [], waiting: [], runs: [], latest_binary: null, error: null, ...data});
const run = (id, tasks, group = "project") => ({id, name: "Run " + id, project_group: {id: group}, tasks});
const task = (id, target = "integration-agent1", data = {}) => ({
  id, name: "Task " + id, status: "delivered", worker: "Worker", rework: [],
  git: {destination: "/project/" + target, branch: "task/" + id, target_branch: target}, ...data,
});
const completed = (time, method) => ({time, identity: sha, adapter: "git", checks: [{name: "Check", method}]});
const owner = {run: "branch-run", task: "owner/&", name: "<img onerror=alert(1)>", kind: "Queue task", worker: "Worker"};
const inherited = {...owner, task: "earlier", name: "Earlier task", kind: "Earlier task revision"};
const job = (id, slot) => ({id, lane: slot, operation: "verify", revision: sha, tasks: [owner], inherited_tasks: [inherited]});

test("inserts full independent panels after the shared summary, including empty lanes", async () => {
  const {render, document, shared, following, clipboard, confirmRunSwitch} = dashboard();
  const delivery = task("delivery", "integration-agent1", {completed: completed("2026-12-12", "cargo test")});
  const repair = task("repair", "integration-agent1", {status: "needs-rework", rework: [
    {reason: "Fix <script> rendering", source: "Review", actor: "Reviewer", time: "2026-12-13", reference: "receipt"},
  ]});
  const unavailable = {...run("unavailable", []), state: "unavailable"};
  render([lane(1, {build: [job("build-job", "a")], playtest: [job("playtest-job", "b")],
    waiting: [job("waiting-job", "c")], runs: [run("branch-run", [delivery, repair]), unavailable], latest_binary: binary}),
  lane(2, {error: "Queue unavailable <script>"})]);
  const [before, first, second, after] = document.body.children;
  assert.equal(before, shared);
  assert.equal(after, following);
  assert.deepEqual(shared.children, []);
  assert.equal(document.body.children.length, 4);
  assert.equal(first.children[1].children[0].textContent, "Agent 1 · integration-agent1");
  assert.equal(second.children[1].children[0].textContent, "Agent 2 · integration-agent2");
  for (const panel of [first, second]) {
    assert.equal(panel.className, "lane-layout");
    assert.equal(panel.children[0].tag, "details");
    assert.deepEqual(all(panel, "h3").map(heading => heading.textContent), ["Current build", "Current playtest", "Waiting"]);
    assert.deepEqual(panel.children[1].children.filter(node => node.tag === "details").map(node => node.children[0].textContent),
      panel === first ? ["Rework 1", "Completed work 1", "Git history"] : ["Rework 0", "Completed work 0", "Git history"]);
    assert.ok(descendants(panel).every(node => !node.id));
  }
  assert.match(first.textContent, /Fix <script> renderingReview · Reviewer · .+ · receipt/);
  assert.match(first.textContent, /1 registered journal is unavailable/);
  assert.match(first.textContent, /Queue slot c · verify · 27176b7f262e · waiting-/);
  assert.equal(find(first, "span", "waiting-").title, "Job waiting-job");
  assert.match(second.textContent, /No jobs waiting/);
  assert.match(second.textContent, /Queue unavailable <script>/);
  assert.equal(find(second, "p", "No latest binary").hidden, false);
  assert.equal(find(first, "p", "No latest binary").hidden, true);
  assert.equal(find(first, "code", "cd ").textContent, binary.command);
  assert.match(first.textContent, /Legacy receipt without SHA-256/);
  assert.match(first.textContent, /Verified/);
  assert.match(first.textContent, /Reusable · follows latest verified build/);
  assert.equal(find(first, "a", "<img").href, "/runs/branch-run/#task=owner%2F%26");
  const click = {preventDefault() { this.defaultPrevented = true; }};
  find(first, "a", "<img").listeners.click(click);
  assert.equal(confirmRunSwitch.mock.callCount(), 1);
  assert.equal(click.defaultPrevented, true);
  await find(first, "button", "Copy").listeners.click();
  assert.deepEqual(clipboard, [binary.command]);
  assert.ok(find(first, "span", "Copied"));
});

test("keeps disclosure state, search and focus, and clipboard feedback across changed polls", async () => {
  const {render, document, shared} = dashboard();
  const firstDelivery = task("first", undefined, {completed: completed("2026-12-12", "old"), contributors: {Pat: {}}});
  const nextDelivery = task("second", undefined, {completed: completed("2026-12-13", "new")});
  const queued = job("moving-job", "b");
  const initial = lane(1, {build: [queued], latest_binary: binary, runs: [run("branch-run", [firstDelivery])]});
  render([initial, lane(2)]);
  const panel = shared.nextElementSibling;
  const completedPanel = find(panel, "details", "Completed work");
  const rework = find(panel, "details", "Rework");
  const jobDetails = find(panel, "details", "1 inherited");
  open(jobDetails);
  open(completedPanel);
  rework.open = false;
  find(completedPanel, "details", "1 passed").open = true;
  const search = all(completedPanel, "input")[0];
  search.value = " Pat ";
  search.listeners.input();
  search.focus();
  const copy = find(panel, "button", "Copy");
  await copy.listeners.click();
  const next = {...initial, build: [], waiting: [queued], runs: [run("branch-run", [firstDelivery, nextDelivery])]};
  render([next, lane(2)]);
  assert.equal(shared.nextElementSibling, panel);
  assert.equal(document.activeElement, search);
  assert.equal(search.value, " Pat ");
  assert.equal(completedPanel.open, true);
  assert.equal(rework.open, false);
  assert.equal(find(panel, "details", "1 inherited").open, true);
  assert.equal(find(completedPanel, "details", "1 passed").open, true);
  assert.deepEqual(all(completedPanel, "a").map(link => link.textContent), ["Task first"]);
  assert.equal(find(panel, "button", "Copy"), copy);
  assert.ok(find(panel, "span", "Copied"));

  const summary = find(panel, "summary", "1 inherited");
  summary.focus();
  render([{...next, waiting: [{...queued, lane: "c"}]}, lane(2)]);
  assert.equal(document.activeElement, find(panel, "summary", "1 inherited"));
  assert.notEqual(document.activeElement, summary);

  search.value = "";
  search.listeners.input();
  assert.deepEqual(all(completedPanel, "a").map(link => link.textContent), ["Task second", "Task first"]);
  render([{...next, latest_binary: {...binary, command: "./another-game", verified: false, digest_available: true}}, lane(2)]);
  assert.ok(!find(panel, "span", "Copied"));
  assert.equal(find(panel, "span", "Unverified").className, "build-status unverified");
  assert.match(panel.textContent, /SHA-256 checked at launch/);
});

test("uses each lane's target task and pins Git pagination to that lane's tip", async () => {
  const {render, shared, requests} = dashboard();
  const common = {destination: "/same-repository", branch: "integration-agent1"};
  const wrong = task("wrong", undefined, {git: {...common, target_branch: "main"}});
  const first = task("task/a &", undefined, {git: {...common, target_branch: "integration-agent1"}});
  const alternative = task("alternative");
  const second = task("task-b", undefined, {git: {...common, target_branch: "integration-agent2"}});
  const one = lane(1, {runs: [run("first-run", [wrong, first, alternative])]});
  const two = lane(2, {runs: [run("second-run", [wrong, second])]});
  render([one, two]);
  const git1 = find(shared.nextElementSibling, "details", "Git history");
  const git2 = find(shared.nextElementSibling.nextElementSibling, "details", "Git history");
  assert.equal(requests.length, 0);
  open(git1);
  open(git2);
  const endpoint = "/runs/first-run/api/commit-history?task=task%2Fa%20%26";
  assert.deepEqual(requests.map(request => request.url), [
    endpoint + "&page=0", "/runs/second-run/api/commit-history?task=task-b&page=0",
  ]);
  const commit = subject => ({subject, sha, date: "2026-12-13"});
  requests[1].respond({tip: "tip-two", commits: [commit("Second lane")], more: false});
  requests[0].respond({tip: "tip-one", commits: [commit("First lane")], more: true});
  await settle();
  const older = find(git1, "button", "Older commits");
  older.listeners.click();
  assert.equal(requests[2].url, endpoint + "&page=1&tip=tip-one");
  requests[2].respond({tip: "tip-one", commits: [commit("Older <commit>")], more: false});
  await settle();
  const newerRun = run("newer-run", [task("newest", undefined, {git: first.git})]);
  render([{...one, runs: [newerRun, ...one.runs]}, two]);
  assert.equal(requests.length, 3);
  assert.match(git1.textContent, /Older <commit>/);
  assert.match(git2.textContent, /Second lane/);
  assert.equal(older.hidden, true);
  find(git1, "button", "Newest commits").listeners.click();
  const select = all(git1, "select")[0];
  select.value = alternative.git.destination;
  select.listeners.change();
  requests[4].respond({tip: "alt-tip", commits: [commit("Other repository")], more: false});
  requests[3].respond({tip: "tip-one", commits: [commit("Outdated response")], more: true});
  await settle();
  assert.match(requests[4].url, /task=alternative&page=0$/);
  assert.match(git1.textContent, /Other repository/);
  assert.doesNotMatch(git1.textContent, /Outdated response/);
});

test("clears state and ignores late history responses when switching projects", async () => {
  const {render, shared, following, location, requests} = dashboard();
  const one = lane(1, {runs: [run("old-run", [task("one")])]});
  render([one]);
  const old = shared.nextElementSibling;
  const git = find(old, "details", "Git history");
  open(git);
  const completedPanel = find(old, "details", "Completed work");
  open(completedPanel);
  all(completedPanel, "input")[0].value = "previous project";

  location.pathname = "/runs/another/";
  render([lane(1)]);
  const fresh = shared.nextElementSibling;
  assert.notEqual(fresh, old);
  assert.equal(find(fresh, "details", "Completed work").open, false);
  assert.equal(all(fresh, "input")[0].value, "");
  assert.equal(find(fresh, "details", "Git history").open, false);
  requests[0].respond({tip: sha, commits: [{subject: "Old project", sha, date: "2026-12-13"}], more: false});
  await settle();
  assert.doesNotMatch(git.textContent, /Old project/);
  render([]);
  assert.equal(shared.nextElementSibling, following);
});

const catalogRun = (digit, state, task, delivered = 0) => ({...run(digit.repeat(64), task ? [task] : []),
  name: "Run " + digit, state, delivered, revision: "test"});

test("each lane opens on Active even when idle and keeps a manual choice during polling", () => {
  const {render, shared} = dashboard();
  const update = () => render([lane(1, {runs: [catalogRun("a", "waiting", task("task", "main"))]})]);
  update();
  const runs = shared.nextElementSibling.children[0];
  const active = find(runs, "button", "Active");
  const waiting = find(runs, "button", "Waiting");
  assert.equal(active.attributes["aria-pressed"], "true");
  assert.equal(active.textContent, "Active (0)");
  assert.equal(waiting.attributes["aria-pressed"], "false");
  assert.equal(waiting.textContent, "Waiting (1)");
  assert.match(runs.textContent, /No active runs\. Select Waiting/);
  assert.equal(all(runs, "a").length, 0);
  waiting.listeners.click();
  update();
  assert.equal(waiting.attributes["aria-pressed"], "true");
  assert.equal(all(runs, "a").length, 1);
  active.listeners.click();
  render([lane(1)]);
  assert.match(runs.textContent, /No runs in this category/);
  assert.doesNotMatch(runs.textContent, /Select Waiting/);
});

test("keeps a merge visible with its real status when Active changes to Waiting", () => {
  const {render, document, shared, confirmRunSwitch} = dashboard();
  const merge = task("merge-lanes-release", "main", {status: "running", heartbeat: "healthy", agent_id: 1});
  render([lane(1, {runs: [catalogRun("a", "active", merge)]})]);
  const runs = shared.nextElementSibling.children[0];
  const delivery = find(runs, "section", "Open delivery");
  const active = find(runs, "button", "Active");
  assert.equal(delivery.hidden, true);
  assert.equal(active.textContent, "Active (1)");
  const card = all(runs, "a")[0];
  assert.match(card.textContent, /Active.*0\/1 delivered/);
  assert.equal(all(card, "span").filter(node => node.dataset.health === "healthy").length, 2);
  card.focus();

  const stopped = {...merge, heartbeat: "stopped", awaiting_supervisor: true};
  render([lane(1, {runs: [catalogRun("a", "waiting", stopped)]})]);
  assert.equal(active.attributes["aria-pressed"], "true");
  assert.equal(active.textContent, "Active (0)");
  assert.equal(find(runs, "button", "Waiting").textContent, "Waiting (1)");
  assert.equal(delivery.hidden, false);
  assert.ok(runs.children.indexOf(delivery) < runs.children.findIndex(node => node.dataset.category === "active"));
  assert.match(runs.textContent, /No active runs\. Select Waiting/);
  const [pinned] = all(runs, "a");
  assert.deepEqual(all(delivery, "a"), [pinned]);
  assert.equal(document.activeElement, pinned);
  assert.equal(pinned.href, card.href);
  assert.match(pinned.textContent, /Waiting.*0\/1 delivered.*Awaiting supervisor/);
  assert.equal(all(pinned, "span").filter(node => node.dataset.health === "awaiting-supervisor").length, 2);
  pinned.listeners.click({preventDefault() { this.defaultPrevented = true; }});
  assert.equal(confirmRunSwitch.mock.callCount(), 1);
});

test("preserves manual filters, pins only recognized open merges, and removes completed pins", () => {
  const {render, shared} = dashboard();
  const merge = task("merge-lanes-release", "master", {status: "accepted"});
  const ignored = [task("release", "main", {status: "accepted", name: "merge-lanes-by-name"}),
    task("merge-lanes", "main", {status: "accepted"}),
    task("other-merge-lanes-release", "main", {status: "accepted"}),
    task("merge-lanes-feature", "integration-agent1", {status: "accepted"}),
    task("merge-lanes-missing-git", "main", {status: "accepted", git: null}),
    task("merge-lanes-missing-target", "main", {status: "accepted", git: {}}),
    task(undefined, "main", {status: "accepted"}),
    task("merge-lanes-missing-status", "main", {status: undefined})];
  const other = ignored.map((item, index) => catalogRun(String(index), "waiting", item));
  const update = (state, task, delivered) => render([lane(1, {runs: [...other, catalogRun("b", state, task, delivered)]})]);
  update("waiting", merge);
  const runs = shared.nextElementSibling.children[0];
  const delivery = find(runs, "section", "Open delivery");
  const button = label => find(runs, "button", label + " (");
  const mergeCards = () => all(runs, "a").filter(link => link.href === "/runs/" + "b".repeat(64) + "/");
  for (const label of ["All", "Waiting"]) {
    button(label).listeners.click();
    assert.equal(delivery.hidden, true);
    assert.equal(mergeCards().length, 1);
    assert.equal(all(runs, "a")[0], mergeCards()[0]);
  }
  for (const label of ["History", "Managed", "Outside flow", "Unavailable", "Active"]) {
    button(label).listeners.click();
    assert.equal(delivery.hidden, false);
    assert.deepEqual(all(delivery, "a"), mergeCards());
    assert.equal(mergeCards().length, 1);
  }
  for (const [status, delivered] of [["delivered", 1], ["cancelled", 0]]) {
    button("Active").listeners.click();
    update("waiting", merge);
    assert.equal(delivery.hidden, false);
    update("history", {...merge, status}, delivered);
    assert.equal(button("Active").attributes["aria-pressed"], "true");
    assert.equal(delivery.hidden, true);
    assert.equal(mergeCards().length, 0);
    button("History").listeners.click();
    assert.equal(button("History").textContent, "History (1)");
    assert.equal(mergeCards().length, 1);
    assert.match(mergeCards()[0].textContent, new RegExp(delivered + "/1 delivered.*" + status));
  }
});

test("run commands show local build dates and refresh without changing the command", () => {
  const {render, document} = dashboard();
  const list = document.getElementById("lane-binary-list");
  const ended = 1797305694.095;
  const built = seconds => "Built " + new Date(seconds * 1000).toLocaleString("en-GB");
  render([lane(1, {latest_binary: {...binary, ended}})], {...binary, ended: ended - 86400});
  assert.ok(list.children[0].textContent.includes(built(ended)));
  assert.equal(find(list, "time", "").dateTime, new Date(ended * 1000).toISOString());
  assert.equal(find(list, "span", sha.slice(0, 10)).title, "Revision " + sha);
  assert.equal(find(list, "span", "Newest verified").className, "build-status newest");
  assert.ok(list.children[1].textContent.includes(built(ended - 86400)));
  const panel = document.body.children[1];
  assert.ok(panel.textContent.includes(built(ended)));
  render([lane(1, {latest_binary: {...binary, ended: ended + 60}})]);
  assert.ok(list.textContent.includes(built(ended + 60)));
  assert.ok(panel.textContent.includes(built(ended + 60)));
  render([lane(1, {latest_binary: binary})]);
  assert.doesNotMatch(list.textContent, /Built |Invalid Date/);
});

test("latest commands stay grouped by lane and only verified builds compete for newest", async () => {
  const {render, document, clipboard} = dashboard();
  const section = document.getElementById("lane-binaries");
  const list = document.getElementById("lane-binary-list");
  const lanes = [
    lane(1, {latest_binary: {...binary, ended: 8}}),
    lane(2, {latest_binary: {...binary, ended: 12, command: "./agent2"}}),
    lane(3, {latest_binary: {...binary, ended: 20, verified: false, command: "./agent3"}}),
    lane(4),
  ];
  render(lanes);
  assert.equal(section.hidden, false);
  assert.deepEqual(all(list, "strong").map(el => el.textContent), ["Agent 1", "Agent 2", "Agent 3", "Agent 4"]);
  assert.deepEqual(list.children.filter(el => el.className === "newest-binary"), [list.children[1]]);
  assert.ok(list.children[1].textContent.includes("Newest verified"));
  assert.ok(list.children[2].textContent.includes("Unverified"));
  assert.equal(find(list.children[3], "p", "No latest binary").hidden, false);
  const copy = all(list, "button")[1];
  assert.equal(copy.textContent, "Copy command");
  assert.equal(copy.attributes["aria-label"], "Copy run command for Agent 2");
  await copy.listeners.click();
  assert.deepEqual(clipboard, ["./agent2"]);
  render(lanes);
  assert.equal(all(list, "button")[1], copy);
  render(lanes, {...binary, ended: 15, command: "./shared"});
  assert.equal(list.children[4].className, "newest-binary");
  render([lanes[2]]);
  assert.equal(list.children.length, 1);
  assert.ok(!list.textContent.includes("Newest verified"));
  render([]);
  assert.ok(section.hidden);
  assert.equal(list.children.length, 0);
});

test("Active includes managed work and follows the live queue without counting inherited tasks", () => {
  const {render, shared} = dashboard();
  const stopped = task("owner", undefined, {status: "running", heartbeat: "stopped"});
  const review = {...catalogRun("a", "managed", stopped), note: "Managed by flow · reviewing"};
  const verify = {...catalogRun("b", "managed", stopped), note: "Managed by flow · verifying"};
  const runs = [review, verify, catalogRun("c", "active"), catalogRun("d", "waiting"),
    catalogRun("e", "history"), catalogRun("f", "outside")];
  const check = {...job("batch", "a"), operation: "test", tasks: [{...owner, run: verify.id, task: stopped.id}],
    inherited_tasks: [{...owner, run: review.id, task: stopped.id}]};
  const update = queue => render([lane(1, {runs, ...queue})]);
  update({waiting: [check]});
  const list = shared.nextElementSibling.children[0];
  const button = label => find(list, "button", label);
  assert.equal(button("Active").textContent, "Active (3)");
  assert.equal(button("Managed").textContent, "Managed (2)");
  assert.equal(button("All").textContent, "All (6)");
  assert.equal(all(list, "a").length, 3);
  assert.match(find(list, "a", "Run a").textContent, /Code review/);
  assert.match(find(list, "a", "Run b").textContent, /Queued · test/);
  update({waiting: [{...check, operation: "verify"}]});
  assert.match(find(list, "a", "Run b").textContent, /Queued · integration checks/);
  update({build: [check]});
  assert.match(find(list, "a", "Run b").textContent, /Testing/);
  assert.doesNotMatch(find(list, "a", "Run b").textContent, /Queued/);
  button("Managed").listeners.click();
  update({playtest: [check]});
  assert.equal(all(list, "a").length, 2);
  assert.match(find(list, "a", "Run b").textContent, /Playtesting/);
  update({});
  assert.match(find(list, "a", "Run b").textContent, /Integration checks/);
  assert.equal(button("Managed").attributes["aria-pressed"], "true");
});

test("lane sections and every run filter explain their scope", () => {
  const {render, shared} = dashboard();
  render([lane(1)]);
  const panel = shared.nextElementSibling;
  const filters = all(panel.children[0], "button");
  assert.equal(filters.length, 7);
  for (const control of [...filters, ...all(panel, "summary"), ...all(panel, "h2"), ...all(panel, "h3")]) {
    assert.ok(control.attributes["aria-description"]?.length > 20, control.textContent);
  }
  assert.match(filters[0].attributes["aria-description"], /Managed/);
  assert.notEqual(filters[1].attributes["aria-description"], find(panel, "h3", "Waiting").attributes["aria-description"]);
});

test("Active shows the matching controller even after worker exit and recovers without a queue refresh", () => {
  const {render, shared, beats, document} = dashboard();
  const stopped = task("owner", undefined, {status: "running", heartbeat: "stopped", awaiting_supervisor: true});
  const run = {...catalogRun("b", "managed", stopped), flow_group: "project-agent1"};
  render([lane(1, {runs: [run]})]);
  const card = all(shared.nextElementSibling, "a")[0];
  assert.match(card.textContent, /No fresh controller heartbeat/);
  card.focus();
  const report = {group: run.flow_group, controller_heartbeat: 1797300000};
  beats([report]);
  const clock = document.querySelectorAll(".catalog-controller")[0];
  assert.match(clock.textContent, /Controller heartbeat · /);
  assert.equal(clock.dataset.health, "healthy");
  assert.match(card.textContent, /Worker stopped/);
  assert.match(card.textContent, /Awaiting supervisor/);
  const old = clock.textContent;
  beats([{...report, controller_heartbeat: report.controller_heartbeat + 5}]);
  assert.notEqual(clock.textContent, old);
  assert.equal(document.activeElement, card);
  beats([{...report, group: "project"}, {...report, group: "other-agent1"}]);
  assert.equal(clock.dataset.health, "unknown");
  beats([report]);
  find(shared.nextElementSibling, "button", "Managed").listeners.click();
  assert.match(all(shared.nextElementSibling, "a")[0].textContent, /Controller heartbeat · /);
  beats([]);
  assert.match(all(shared.nextElementSibling, "a")[0].textContent, /No fresh controller heartbeat/);
});

test("a shared Active run can discover its controller after the first catalog response", () => {
  const {render, beats, document} = dashboard();
  render([lane(1, {runs: [catalogRun("a", "active")]})]);
  const clock = document.querySelectorAll(".catalog-controller")[0];
  assert.ok(clock.hidden);
  beats([{group: "project", controller_heartbeat: 1797300000}]);
  assert.equal(clock.hidden, false);
  assert.equal(clock.dataset.health, "healthy");
  beats([]);
  assert.equal(clock.dataset.health, "unknown");
});
