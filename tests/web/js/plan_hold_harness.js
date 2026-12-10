/* Drives src/reno_agents/web/static/plan.js against a minimal DOM.
 * Run: node tests/web/js/plan_hold_harness.js   (exit code 1 on any failed check) */
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const SRC = fs.readFileSync(
  path.join(__dirname, "../../../src/reno_agents/web/static/plan.js"), "utf8");

let failures = 0;
function check(name, got, want) {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) failures += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : " got " + JSON.stringify(got) + " want " + JSON.stringify(want)));
}

function page() {
  const sent = [];
  const timers = [];
  let busy = false;
  function element(name) {
    const listeners = {};
    return {
      name,
      dataset: {},
      listeners,
      button: { disabled: false },
      addEventListener(type, f) { (listeners[type] = listeners[type] || []).push(f); },
      querySelector() { return this.button; },
      submit() { sent.push(name); },
    };
  }
  const plan = element("plan");
  plan.classList = { contains: (c) => c === "htmx-request" && busy };
  const onDocument = element("document");
  const document = {
    addEventListener: onDocument.addEventListener,
    querySelector: (sel) => (sel === "form.plan-form" ? plan : null),
    createElement: () => ({ setAttribute() {} }),
  };
  const HTMLFormElement = { prototype: { submit() { sent.push(this.name); } } };
  vm.runInNewContext(SRC, { document, HTMLFormElement, Date, setTimeout: (f) => timers.push(f) });

  /* The browser sending a form: the form's listeners, then the document's. */
  function submit(form, prevented) {
    const e = { target: form, submitter: form.button, defaultPrevented: !!prevented,
      preventDefault() { this.defaultPrevented = true; } };
    for (const f of [...(form.listeners.submit || []), ...(onDocument.listeners.submit || [])]) f(e);
    if (!e.defaultPrevented) sent.push(form.name);
    return e;
  }
  /* htmx about to send a request for an element. */
  function request(elt) {
    const e = { defaultPrevented: false, preventDefault() { this.defaultPrevented = true; },
      detail: { elt, issueRequest: () => sent.push("htmx " + elt.name) } };
    for (const f of onDocument.listeners["htmx:confirm"] || []) f(e);
    if (!e.defaultPrevented) sent.push("htmx " + elt.name);
    return e;
  }
  /* Let up to `n` waiting looks run. */
  function wait(n) {
    for (let i = 0; i < n && timers.length; i += 1) timers.shift()();
  }
  return { sent, plan, element, submit, request, wait, busy: (value) => { busy = value; } };
}

let p = page();
let controls = p.element("controls");
p.submit(controls);
check("nothing saving: the view controls go at once", p.sent, ["controls"]);

for (const name of ["controls", "a line's save with a reload", "the budget", "plan submit"]) {
  p = page();
  const form = name === "plan submit" ? p.plan : p.element(name);
  p.busy(true);
  p.submit(form);
  p.wait(5);
  check(name + ": held while a tick is saving", p.sent, []);
  check(name + ": its button waits", form.button.disabled, true);
  p.submit(form);
  p.busy(false);
  p.wait(10);
  check(name + ": sent once, after the save", p.sent, [name === "plan submit" ? "plan" : name]);
  check(name + ": its button is back", form.button.disabled, false);
}

p = page();
p.busy(true);
p.submit(p.element("first"));
p.submit(p.element("second"));
p.busy(false);
p.wait(10);
check("two different forms are each sent", p.sent.sort(), ["first", "second"]);

p = page();
const row = p.element("card");
p.busy(true);
p.request(row);
p.wait(5);
check("a card saved in place waits too", p.sent, []);
p.request(row);
p.busy(false);
p.wait(10);
check("and is sent once", p.sent, ["htmx card"]);

p = page();
p.busy(true);
p.request(p.plan);
check("the next tick is left to htmx, which queues it", p.sent, ["htmx plan"]);

p = page();
p.request(p.element("card"));
check("nothing saving: a card saves at once", p.sent, ["htmx card"]);

p = page();
p.busy(true);
p.submit(p.element("htmx form"), true);
p.wait(10);
check("a form htmx has taken over is not sent a second time", p.sent, []);

process.exit(failures ? 1 : 0);
