"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

test("agent badges use fifteen colors and keep the full assignment number", () => {
  const context = vm.createContext({
    document: {
      querySelector: () => null,
      querySelectorAll: () => [],
      getElementById: () => null,
      createElement: () => ({classList: new Set()}),
    },
    window: {addEventListener() {}},
    setInterval() {},
  });
  vm.runInContext(fs.readFileSync(require.resolve("../dark_factory/static/frontend.js"), "utf8"), context);
  const css = fs.readFileSync(require.resolve("../dark_factory/static/monitor.css"), "utf8");
  for (let id = 1; id <= 15; id++) {
    const color = "agent-color-" + id;
    const badge = context.agentBadge(id);
    assert.equal(badge.textContent, "Agent " + id);
    assert.deepEqual([...badge.classList], [color]);
    assert.ok(css.includes(`.${color} {`));
  }
  const wrapped = context.agentBadge(16);
  assert.equal(wrapped.textContent, "Agent 16");
  assert.deepEqual([...wrapped.classList], ["agent-color-1"]);
});

test("section help follows hover and keyboard focus and dismisses on Escape or blur", () => {
  const events = {};
  const tip = {style: {}, setAttribute() {}, offsetHeight: 40, offsetWidth: 200};
  const context = vm.createContext({
    document: {
      querySelector: () => null, querySelectorAll: () => [], getElementById: () => null,
      createElement: () => tip, body: {append() {}}, documentElement: {clientWidth: 320},
    },
    innerHeight: 600,
    window: {addEventListener(key, listener) { events[key] = listener; }},
    setInterval() {},
  });
  vm.runInContext(fs.readFileSync(require.resolve("../dark_factory/static/frontend.js"), "utf8"), context);
  const target = {
    closest: () => target, contains: item => item === target,
    getAttribute: () => "Active includes Managed runs.",
    getBoundingClientRect: () => ({left: 10, top: 560, bottom: 590}),
  };
  events.pointerover({type: "pointerover", target, clientX: 310});
  assert.equal(tip.textContent, "Active includes Managed runs.");
  assert.equal(tip.style.left, "112px");
  assert.equal(tip.style.top, "512px");
  events.keydown({key: "Escape"});
  assert.ok(tip.hidden);
  events.focusin({type: "focusin", target});
  events.scroll();
  assert.equal(tip.hidden, false);
  events.focusout({target, relatedTarget: null});
  assert.ok(tip.hidden);
});
