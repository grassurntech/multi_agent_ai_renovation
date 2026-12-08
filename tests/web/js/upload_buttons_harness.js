/* Drives src/reno_agents/web/static/upload.js against a minimal DOM and a fake XMLHttpRequest.
 * Run: node tests/web/js/upload_buttons_harness.js   (exit code 1 on any failed check) */
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const SRC = fs.readFileSync(
  path.join(__dirname, "../../../src/reno_agents/web/static/upload.js"), "utf8");

let failures = 0;
function check(name, got, want) {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) failures += 1;
  console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : " got " + JSON.stringify(got) + " want " + JSON.stringify(want)));
}

function node(extra) {
  return Object.assign({
    hidden: false, value: "", textContent: "", dataset: {}, disabled: false, listeners: {},
    addEventListener(t, f) { this.listeners[t] = f; },
    setAttribute() {}, removeAttribute() {}, append() {}, appendChild() {}, remove() {}, focus() {},
    cloneNode() { return node(); },
    click() { if (!this.hidden) this.listeners.click(); },
  }, extra || {});
}

function page({ canAssess = true, hasBefore = false, phase = "before" } = {}) {
  const els = {
    "upload-form": node({ dataset: { url: "/u", maxPhotoMb: "50", maxVideoMb: "500", maxItems: "100" } }),
    files: node({ files: [] }), "upload-list": node(), "upload-summary": node(),
    "upload-retry": node({ hidden: true }), "upload-send": node(),
    phase: node({ value: phase }), room: node(),
  };
  if (canAssess) els["assess-send"] = node({ hidden: !hasBefore });
  const sent = [];
  const timers = [];
  class XHR {
    constructor() { this.upload = {}; }
    open() {} setRequestHeader() {}
    send() { sent.push(this); }
    reply(status, state, msg) {
      this.status = status; this.responseText = JSON.stringify({ state, msg }); this.onload();
    }
  }
  const ctx = {
    document: {
      getElementById: (id) => els[id] || null,
      querySelector: () => ({ content: "t" }),
      createElement: () => node(),
    },
    XMLHttpRequest: XHR,
    FormData: class { append() {} },
    DOMParser: class {
      parseFromString(text) {
        const r = JSON.parse(text);
        return { querySelector: (sel) => sel === "[data-state]"
          ? (r.state ? { dataset: { state: r.state } } : null)
          : { textContent: r.msg || "" } };
      }
    },
    setTimeout: (f) => timers.push(f),
  };
  vm.runInNewContext(SRC, ctx);
  return {
    els, sent, timers,
    add(...sizes) {
      els.files.files = sizes.map((size, i) => ({ name: "f" + i + ".jpg", size, type: "image/jpeg" }));
      els.files.listeners.change();
    },
    upload() { els["upload-form"].listeners.submit({ preventDefault() {} }); },
    // [Upload visible, Assess visible, Retry visible]
    buttons() {
      return [!els["upload-send"].hidden,
        els["assess-send"] ? !els["assess-send"].hidden : null,
        !els["upload-retry"].hidden];
    },
  };
}

let p = page();
check("no files, nothing stored: no button", p.buttons(), [false, false, false]);
p = page({ hasBefore: true });
check("no files, before file stored: Assess only", p.buttons(), [false, true, false]);
p.add(10);
check("files chosen: Upload only", p.buttons(), [true, false, false]);
p.upload();
check("uploading: neither", p.buttons(), [false, false, false]);
p.sent[0].reply(200, "stored");
check("finished: Assess only", p.buttons(), [false, true, false]);
p.add(10);
check("files added after a finished upload: Upload only", p.buttons(), [true, false, false]);

p = page();
p.add(10, 10); p.upload();
p.sent.forEach((x) => x.reply(422, null, "not a photo"));
check("every file refused, nothing stored: neither", p.buttons(), [false, false, false]);

p = page();
p.add(10); p.upload();
p.sent[0].reply(503);
check("backing off after 503: neither", p.buttons(), [false, false, false]);
p.timers.shift()(); p.sent[1].reply(503); p.timers.shift()(); p.sent[2].reply(503);
check("every try failed, nothing stored: Retry only", p.buttons(), [false, false, true]);

p = page({ phase: "after" });
p.add(10); p.upload(); p.sent[0].reply(200, "stored");
check("only an after file stored: no Assess", p.buttons(), [false, false, false]);

p = page();
p.add(10); p.upload(); p.els.phase.value = "after"; p.sent[0].reply(200, "stored");
check("phase changed mid-flight: the sent phase counts", p.buttons(), [false, true, false]);

p = page({ phase: "after" });
p.add(10); p.upload(); p.els.phase.value = "before"; p.sent[0].reply(200, "stored");
check("phase changed to before mid-flight: still no Assess", p.buttons(), [false, false, false]);

p = page();
p.add(10); p.upload(); p.sent[0].reply(200, "duplicate");
check("duplicate of a before file: Assess", p.buttons(), [false, true, false]);

p = page({ hasBefore: true });
p.add(999 * 1048576);
check("only a too-large file: Assess stays, no Upload", p.buttons(), [false, true, false]);

p = page({ canAssess: false });
p.add(10); p.upload(); p.sent[0].reply(200, "stored");
check("past the assess stages: no error, no Assess", p.buttons(), [false, null, false]);

p = page();
p.add(10, 10, 10); p.upload();
p.sent[0].reply(200, "stored");
check("one done, others still going: neither", p.buttons(), [false, false, false]);

process.exit(failures ? 1 : 0);
