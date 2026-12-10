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
  const notes = [];
  const timers = [];
  const forms = [];
  const onDocument = {};
  const onWindow = {};
  let now = 0;
  function listen(into) {
    return (type, f) => { (into[type] = into[type] || []).push(f); };
  }
  function element(name) {
    const listeners = {};
    // A line's own form is the one saved in place; its id starts "edit-".
    const form = { name, id: name.startsWith("card") ? "edit-" + name : "", listeners, dataset: {},
      saving: false, button: { disabled: false },
      addEventListener: listen(listeners),
      submit() { sent.push(name); } };
    form.querySelector = () => form.button;
    form.classList = { contains: (c) => c === "htmx-request" && form.saving };
    forms.push(form);
    return form;
  }
  const plan = element("plan");
  const document = {
    addEventListener: listen(onDocument),
    querySelector(sel) {
      if (sel === "form.plan-form") return plan;
      if (sel === "form.htmx-request") return forms.find((f) => f.saving) || null;
      return null;
    },
    querySelectorAll: (sel) => (sel === 'button[type="submit"]' ? forms.map((f) => f.button) : []),
    getElementById: (id) => (id === "plan-total" ? { before: (n) => notes.push(n.textContent) } : null),
    createElement: () => ({ setAttribute() {}, scrollIntoView() {} }),
  };
  const window = { addEventListener: listen(onWindow) };
  const HTMLFormElement = { prototype: { submit() { sent.push(this.name); } } };
  vm.runInNewContext(SRC, { document, window, HTMLFormElement,
    Date: { now: () => now }, setTimeout: (f) => timers.push(f) });

  const fire = (from, type, event) => { for (const f of from[type] || []) f(event); };

  /* The browser sending a form: the form's listeners, then the document's. */
  function submit(form, prevented) {
    const e = { target: form, submitter: form.button, defaultPrevented: !!prevented,
      preventDefault() { this.defaultPrevented = true; } };
    fire(form.listeners, "submit", e);
    fire(onDocument, "submit", e);
    if (!e.defaultPrevented) sent.push(form.name);
  }
  /* htmx about to send a request for a form. */
  function request(form) {
    const go = () => {
      fire(onDocument, "htmx:beforeRequest", { detail: { elt: form } });
      form.saving = true;
      sent.push("htmx " + form.name);
    };
    const e = { defaultPrevented: false, preventDefault() { this.defaultPrevented = true; },
      detail: { elt: form, issueRequest: go } };
    fire(onDocument, "htmx:confirm", e);
    if (!e.defaultPrevented) go();
  }
  /* The answer to a form's request: "ok", "failed", or one that reloads the page. */
  function answer(form, how) {
    // htmx leaves the class on, and `successful` unset, when the answer reloads the page.
    form.saving = how === "refresh";
    fire(onDocument, "htmx:afterRequest", { detail: { elt: form,
      successful: how === "ok" ? true : how === "failed" ? false : undefined,
      xhr: { getResponseHeader: (h) => (how === "refresh" && h === "HX-Refresh" ? "true" : null) } } });
  }
  /* Let `n` looks go by, 100 ms apart. */
  function wait(n) {
    for (let i = 0; i < n && timers.length; i += 1) {
      now += 100;
      timers.shift()();
    }
  }
  const tick = () => { plan.saving = true; };
  const saved = () => { answer(plan, "ok"); wait(10); };
  const disabled = () => forms.map((f) => f.button.disabled);
  const back = () => fire(onWindow, "pageshow", {});
  return { sent, notes, plan, element, submit, request, answer, wait, tick, saved, disabled, back };
}

let p = page();
let controls = p.element("controls");
p.submit(controls);
check("nothing saving: the view controls go at once", p.sent, ["controls"]);

for (const name of ["controls", "a line's save with a reload", "the budget", "plan"]) {
  p = page();
  const other = p.element("other");
  const form = name === "plan" ? p.plan : p.element(name);
  p.tick();
  p.submit(form);
  p.wait(5);
  check(name + ": held while a tick is saving", p.sent, []);
  check(name + ": every submit button waits", p.disabled().every(Boolean), true);
  p.submit(form);
  p.saved();
  check(name + ": sent once, after the save", p.sent, [name]);
}

// One thing at a time: a browser keeps only the last of two sends, so Submit must not
// overtake a save that was pressed first.
for (const first of ["the budget", "a line's save with a reload"]) {
  p = page();
  const form = p.element(first);
  p.tick();
  p.submit(form);
  p.submit(p.plan);
  p.submit(p.element("controls"));
  p.saved();
  check(first + ", then Submit and Apply: only the first is sent", p.sent, [first]);
}

p = page();
let row = p.element("row");
p.tick();
p.submit(row);
p.request(p.element("card"));
p.saved();
check("a row save, then a card save: only the first is sent", p.sent, ["row"]);

p = page();
let card = p.element("card");
p.tick();
p.request(card);
p.wait(5);
check("a card saved in place waits too", p.sent, []);
p.submit(p.plan);
p.saved();
check("and goes alone, ahead of a Submit pressed after it", p.sent, ["htmx card"]);
check("and nothing else can be pressed until it answers", p.disabled().every(Boolean), true);
p.submit(p.plan);
p.wait(5);
check("Submit waits for a card still saving", p.sent, ["htmx card"]);
p.answer(card, "ok");
p.wait(10);
check("and goes once it is saved", p.sent, ["htmx card", "plan"]);

// An in-place save can answer by reloading the page, throwing away anything pressed meanwhile.
for (const [how, off] of [["ok", false], ["failed", false], ["refresh", true]]) {
  p = page();
  card = p.element("card");
  p.element("card two");
  p.request(card);
  check(how + ": while a line saves, every button is off", p.disabled().every(Boolean), true);
  p.answer(card, how);
  p.wait(10);
  check(how + ": buttons after the answer are " + (off ? "still off" : "back"),
    off ? p.disabled().every(Boolean) : p.disabled().some(Boolean), off);
}

p = page();
p.element("card");
p.request(p.plan);
check("a tick saving leaves the buttons alone", p.disabled().some(Boolean), false);

p = page();
controls = p.element("controls");
p.tick();
p.submit(controls);
p.answer(p.plan, "failed");
p.wait(10);
check("the tick didn't save: what was waiting is not sent", p.sent, []);
check("the page says so", p.notes.length, 1);
check("and the buttons come back", p.disabled().some(Boolean), false);

p = page();
card = p.element("card");
p.request(card);
p.submit(p.plan);
p.answer(card, "failed");
p.wait(10);
check("a line that was refused stops the Submit behind it", p.sent, ["htmx card"]);

p = page();
card = p.element("card");
p.request(card);
p.submit(p.plan);
p.answer(card, "refresh");
p.wait(200);
check("an answer that reloads the page: nothing else is sent", p.sent, ["htmx card"]);
check("and nothing is reported as failed", p.notes, []);

p = page();
p.tick();
p.submit(p.element("controls"));
p.wait(200);
check("a save that never answers: nothing is sent", p.sent, []);
check("and the page says so", p.notes.length, 1);
check("with the buttons back", p.disabled().some(Boolean), false);

p = page();
p.tick();
p.submit(p.element("controls"));
p.request(p.plan);
check("the next tick is left to htmx, which queues it", p.sent, ["htmx plan"]);

p = page();
controls = p.element("controls");
p.tick();
p.submit(controls);
p.saved();
p.submit(p.plan);
check("while the next page loads, another press does nothing", p.sent, ["controls"]);
p.back();
check("back to this page: the buttons work again", p.disabled().some(Boolean), false);

p = page();
p.request(p.element("card"));
check("nothing saving: a card saves at once", p.sent, ["htmx card"]);

p = page();
p.tick();
p.submit(p.element("htmx form"), true);
p.saved();
check("a form htmx has taken over is not sent a second time", p.sent, []);

process.exit(failures ? 1 : 0);
