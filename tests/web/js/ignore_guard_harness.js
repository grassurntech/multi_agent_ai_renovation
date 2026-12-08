/* Drives src/reno_agents/web/static/ignore-guard.js against a minimal DOM.
 * Run: node tests/web/js/ignore_guard_harness.js   (exit code 1 on any failed check) */
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const SRC = fs.readFileSync(
  path.join(__dirname, "../../../src/reno_agents/web/static/ignore-guard.js"), "utf8");

let failures = 0;
function check(name, got, want) {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) failures += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : " got " + JSON.stringify(got) + " want " + JSON.stringify(want)));
}

function page() {
  const box = { type: "checkbox", checked: false, defaultChecked: false };
  const note = { type: "textarea", value: "saved", defaultValue: "saved" };
  const hidden = { type: "hidden", value: "1", defaultValue: "" };
  const warning = { hidden: true };
  const save = { focused: false, focus() { this.focused = true; } };
  const form = { elements: [hidden, box, note], querySelector: () => save };
  const list = { open: false, querySelector: (sel) => (sel === "form" ? form : warning) };
  let listener, capture;
  const edits = [];
  form.addEventListener = (type, f) => { if (type === "input" || type === "change") edits.push(f); };
  const document = {
    querySelector: () => list,
    addEventListener(type, f, c) { if (type === "submit") { listener = f; capture = c; } },
  };
  vm.runInNewContext(SRC, { document });
  function submit(run) {
    const e = { prevented: false, stopped: false,
      target: { hasAttribute: (name) => run && name === "data-assessor-run" },
      preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; } };
    listener(e);
    return [e.prevented, e.stopped];
  }
  const edit = () => edits.forEach((f) => f());
  return { box, note, warning, save, list, submit, edit, capture: () => capture };
}

let p = page();
check("listens in the capture phase, ahead of htmx", p.capture(), true);
check("nothing changed: run goes", p.submit(true), [false, false]);
p.note.value = "typed";
check("typed note: run stopped", p.submit(true), [true, true]);
check("list opened, warned, Save focused", [p.list.open, p.warning.hidden, p.save.focused], [true, false, true]);
check("a form that starts no assessor run (Save, sign out, planner retry) goes", p.submit(false), [false, false]);
check("and it leaves the warning up", p.warning.hidden, false);
p.note.value = "saved";
check("change undone: run goes", p.submit(true), [false, false]);
check("and the warning is gone", p.warning.hidden, true);
p.box.checked = true;
check("ticked box: run stopped", p.submit(true), [true, true]);
p.box.checked = false;
p.edit();
check("unticking takes the warning away at once", p.warning.hidden, true);
p.box.checked = true;
p.submit(true);
p.edit();
check("an edit that leaves changes keeps the warning", p.warning.hidden, false);

process.exit(failures ? 1 : 0);
