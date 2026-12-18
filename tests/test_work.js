"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.listeners = {};
  }
  append(...children) { this.children.push(...children); }
  get textContent() { return this.children.map(child => child instanceof Element ? child.textContent : child).join(""); }
  set textContent(value) { this.replaceChildren(String(value)); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(event, callback) { this.listeners[event] = callback; }
  querySelectorAll(selector) {
    assert.equal(selector, "details[data-job][open]");
    return this.children.flatMap(child => {
      if (!(child instanceof Element)) return [];
      if (child.tag === "details" && child.dataset.job && child.open) return [child];
      return child.querySelectorAll(selector);
    });
  }
}

function dashboard() {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element("div"));
    return elements.get(id);
  };
  const confirmRunSwitch = test.mock.fn(event => event.preventDefault());
  const requests = [];
  let poll;
  const context = vm.createContext({document: {getElementById: get, createElement: tag => new Element(tag)},
    setInterval(callback, delay) { assert.equal(delay, 5000); poll = callback; },
    confirmRunSwitch, plainLinkClick: event => !event.defaultPrevented, workerLabel: task => task.worker, displayTime: String,
    factoryUrl: route => "/runs/project" + route, AbortSignal,
    fetch: async url => { requests.push(url); return {ok: true, json: async () => context.jobs}; }});
  vm.runInContext(fs.readFileSync(require.resolve("../dark_factory/static/work.js"), "utf8"), context);
  vm.runInContext('projectUsesQueue = true; workRunIds = new Set(["project"]);', context);
  get("work-queue").append(...["build", "playtest", "waiting"].map(lane => get("work-" + lane)));
  return {get, context, poll, requests, confirmRunSwitch};
}

const old = {run: "project", task: "old", name: "Old branch", kind: "Task branch"};
const earlier = {run: "project", task: "earlier", name: "Earlier work", kind: "Earlier task revision"};
const rock = {run: "project", task: "rock/start", name: "rock-start", kind: "DF batch member"};
const roundtrip = {name: "roundtrip", kind: "DF batch member"};
const foreign = {run: "other", task: "foreign", name: "Foreign task", kind: "Candidate"};
function job(id, tasks, inherited_tasks = []) {
  return {id, lane: "a", operation: "test", revision: "27176b7f262e62e580d657e39f8f7b373392e9c8",
    tasks, inherited_tasks};
}

test("shared run command uses the build completion time when available", () => {
  const {context, get} = dashboard();
  const binary = {command: "./game", revision: "abc", verified: true};
  context.renderLatestBinary({...binary, ended: 1234.5});
  const status = get("work-binary-status");
  assert.match(status.textContent, /Built 1234500 Revision abc/);
  const original = status.children[0];
  assert.equal(original.children.find(child => child.tag === "time").dateTime, "1970-01-01T00:20:34.500Z");
  context.renderLatestBinary({...binary, ended: 1234.5});
  assert.equal(status.children[0], original);
  context.renderLatestBinary(binary);
  assert.doesNotMatch(get("work-binary-status").textContent, /Built |Invalid Date/);
});

test("renders queue owners and collapsed history with project-scoped task links", async () => {
  const {get, context, poll, requests, confirmRunSwitch} = dashboard();
  context.jobs = {build: [job("build-job", [rock, roundtrip, foreign], [old, earlier, foreign])],
    playtest: [job("playtest-job", [{...rock, kind: "DF task"}])], waiting: [job("waiting-job", [], [old])]};
  await get("refresh").listeners.click();
  assert.deepEqual(requests, ["/runs/project/api/current-jobs"]);
  const [pin, owners, history] = get("work-build").children;
  assert.match(pin.textContent, /Lane a · test · 27176b7f262e/);
  assert.equal(owners.tag, "ul");
  assert.deepEqual(owners.children.map(item => item.children[0].textContent), ["rock-start", "roundtrip"]);
  const [ownerLink] = owners.children[0].children;
  assert.equal(ownerLink.href, "/runs/project/#task=rock%2Fstart");
  const click = {preventDefault() { this.defaultPrevented = true; }};
  ownerLink.listeners.click(click);
  assert.equal(confirmRunSwitch.mock.callCount(), 1);
  assert.equal(click.defaultPrevented, true);
  assert.equal(owners.children[1].children[0].tag, "strong");
  assert.equal(history.tag, "details");
  assert.equal(history.open, false);
  assert.equal(history.children[0].textContent, "2 inherited task revisions");
  assert.deepEqual(history.children[1].children.map(item => item.children[0].href),
    ["/runs/project/#task=old", "/runs/project/#task=earlier"]);
  assert.equal(get("work-playtest").children[1].children[0].children[0].textContent, "rock-start");
  assert.equal(get("work-waiting").children[1].textContent, "No current task owner identified.");
  assert.equal(get("work-waiting").children[2].children[0].textContent, "1 inherited task revision");

  history.open = true;
  await poll();
  assert.equal(get("work-build").children[2], history);
  context.jobs = {build: [], playtest: [], waiting: [context.jobs.build[0]],
    latest: {playtest: {...job("last-playtest", [], [old]), ended: 1}}};
  await poll();
  assert.equal(get("work-waiting").children[2].open, true);
  assert.match(get("work-playtest").children[1].textContent, /^Last successful playtest/);
  assert.equal(get("work-playtest").children[3].open, false);
});

test("shared runs exclude only the tasks rendered in a numbered lane", () => {
  const {context} = dashboard();
  const first = {id: "first", status: "delivered"};
  const second = {id: "second", status: "running"};
  const mixed = {id: "mixed", tasks: [first, second], delivered: 1};
  const owned = {id: "owned", tasks: [first]};
  const other = {id: "other", tasks: [first]};
  const lanes = [{runs: [owned, {id: "mixed", tasks: [first]}]}];
  const shared = context.sharedRuns([owned, mixed, other], lanes);
  assert.deepEqual(structuredClone(shared), [{...mixed, tasks: [second], delivered: 0}, other]);
  assert.equal(mixed.tasks.length, 2);
  assert.equal(context.sharedRuns([owned], [])[0], owned);
});

test("failed refresh keeps numbered lanes and clears the warning on identical recovery", async () => {
  const {get, context, poll} = dashboard();
  const updates = [];
  context.renderLanePanels = lanes => updates.push(lanes);
  context.jobs = {build: [], playtest: [], waiting: [], lanes: [{runs: []}]};
  const fetch = context.fetch;
  await poll();
  context.fetch = async () => { throw new Error("timeout"); };
  await poll();
  assert.equal(get("queue-notice").hidden, false);
  assert.deepEqual(updates, [context.jobs.lanes]);
  context.fetch = fetch;
  await poll();
  assert.equal(get("queue-notice").hidden, true);
});
