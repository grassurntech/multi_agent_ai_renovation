/* Upload page: one request per file, progress, and a retry for each file that fails.
 *
 * A phone on a weak connection loses some requests. Each file is its own POST, so a failure
 * affects only that file; "Retry" sends just it again, and the server answers "already
 * uploaded" for a file that did arrive. Files go up two at a time. Server answers are read as
 * text and never inserted as HTML. The page works without this script (a plain form post).
 */
(function () {
  "use strict";
  var form = document.getElementById("upload-form");
  if (!form) return;
  var input = document.getElementById("files");
  var list = document.getElementById("upload-list");
  var summary = document.getElementById("upload-summary");
  var retryBtn = document.getElementById("upload-retry");
  var sendBtn = document.getElementById("upload-send");
  // Absent once the unit is past the stages an assessor run is allowed in.
  var assessBtn = document.getElementById("assess-send");
  var hasBefore = assessBtn !== null && !assessBtn.hidden; // the server knows what is stored
  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var maxPhoto = Number(form.dataset.maxPhotoMb) * 1048576;
  var maxVideo = Number(form.dataset.maxVideoMb) * 1048576;
  var maxItems = Number(form.dataset.maxItems);
  var PARALLEL = 2;
  var AUTO_RETRIES = 2;
  var items = [];
  var running = 0;

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function setState(item, state, message) {
    item.state = state;
    item.row.dataset.state = state;
    item.msg.textContent = message;
    item.bar.hidden = state !== "sending";
    item.retry.hidden = !(state === "failed" || (state === "rejected" && item.retryable));
    // Only a file that isn't on its way to the server, and isn't already there, can be removed.
    item.drop.hidden = !(state === "ready" || state === "rejected" || state === "failed");
    item.room.disabled = state === "sending" || state === "stored" || state === "duplicate";
    summarise();
  }

  function summarise() {
    var done = items.filter(function (i) { return i.state === "stored" || i.state === "duplicate"; }).length;
    var failed = items.filter(function (i) { return i.state === "failed" || i.state === "rejected"; }).length;
    summary.textContent = items.length ? done + " of " + items.length + " uploaded" +
      (failed ? ", " + failed + " need attention" : "") : "";
    retryBtn.hidden = !items.some(function (i) { return i.state === "failed" || (i.state === "rejected" && i.retryable); });
    nextStep();
  }

  // "Upload" while there is something to send; "Assess the unit" once nothing is left to send.
  function nextStep() {
    var busy = items.some(function (i) { return i.state === "waiting" || i.state === "sending"; });
    var ready = items.some(function (i) { return i.state === "ready"; });
    sendBtn.hidden = busy || !ready;
    if (assessBtn) assessBtn.hidden = busy || ready || !hasBefore;
  }

  function tooBig(file) {
    var video = file.type.indexOf("video/") === 0;
    var limit = video ? maxVideo : maxPhoto;
    return file.size > limit ? "Too large (limit " + Math.round(limit / 1048576) + " MB)" : "";
  }

  function addFiles(files) {
    Array.prototype.forEach.call(files, function (file) {
      var waiting = items.filter(function (i) { return i.state !== "stored" && i.state !== "duplicate"; });
      if (waiting.length >= maxItems) return;
      var row = el("li", "upload-row");
      var name = el("span", "upload-name", file.name);
      var room = document.getElementById("room").cloneNode(true);
      room.removeAttribute("id");
      room.name = "";
      room.value = document.getElementById("room").value;
      room.setAttribute("aria-label", "Room for " + file.name);
      var bar = el("progress");
      bar.max = 100; bar.value = 0; bar.hidden = true;
      var msg = el("span", "upload-msg");
      var retry = el("button", "btn btn-ghost btn-sm", "Retry");
      retry.type = "button"; retry.hidden = true;
      var drop = el("button", "btn btn-ghost btn-sm", "Remove");
      drop.type = "button";
      drop.setAttribute("aria-label", "Remove " + file.name);
      var buttons = el("span", "upload-buttons");
      buttons.append(retry, drop);
      row.append(name, room, bar, msg, buttons);
      list.appendChild(row);
      var item = { file: file, row: row, room: room, bar: bar, msg: msg, retry: retry, drop: drop, state: "ready", tries: 0, retryable: false };
      retry.addEventListener("click", function () { item.tries = 0; queue(item); pump(); });
      drop.addEventListener("click", function () { removeItem(item); });
      items.push(item);
      var problem = tooBig(file);
      if (problem) setState(item, "rejected", problem);
      else setState(item, "ready", "Ready");
    });
  }

  function removeItem(item) {
    items.splice(items.indexOf(item), 1);
    item.row.remove();
    summarise();
    input.focus(); // the button that had focus is gone
  }

  function queue(item) { setState(item, "waiting", "Waiting"); }

  function send(item) {
    running += 1;
    item.tries += 1;
    var data = new FormData();
    var phase = document.getElementById("phase").value;
    data.append("phase", phase);
    data.append("room", item.room.value);
    data.append("file", item.file, item.file.name);
    var xhr = new XMLHttpRequest();
    xhr.open("POST", form.dataset.url);
    xhr.setRequestHeader("X-CSRF-Token", csrf);
    xhr.setRequestHeader("HX-Request", "true");
    xhr.upload.onprogress = function (e) {
      if (e.lengthComputable) item.bar.value = Math.round((100 * e.loaded) / e.total);
    };
    function finish(state, message) { running -= 1; setState(item, state, message); pump(); }
    function lost() {
      if (item.tries <= AUTO_RETRIES) {
        setState(item, "sending", "Connection lost, trying again");
        running -= 1;
        setTimeout(function () { queue(item); pump(); }, 1500 * item.tries);
      } else {
        finish("failed", "Not sent. Check the connection and tap Retry.");
      }
    }
    xhr.onerror = lost;
    xhr.ontimeout = lost;
    xhr.onload = function () {
      var doc = new DOMParser().parseFromString(xhr.responseText, "text/html");
      var row = doc.querySelector("[data-state]");
      var text = doc.querySelector(".upload-msg") || doc.querySelector(".alert");
      var note = text ? text.textContent.trim() : "";
      if (xhr.status === 200 && row) {
        if (phase === "before") hasBefore = true;
        finish(row.dataset.state === "duplicate" ? "duplicate" : "stored", note || "Stored");
      } else if (xhr.status >= 500 || xhr.status === 0) {
        lost();
      } else if (xhr.status === 401) {
        finish("failed", "Your session ended. Sign in again, then reload this page and add the files again.");
      } else {
        // Only a transient refusal is worth sending again ("cut off", "timed out").
        item.retryable = xhr.status === 422 && /cut off|timed out/.test(note);
        finish("rejected", note || "Refused (" + xhr.status + ")");
      }
    };
    setState(item, "sending", "Uploading");
    item.bar.value = 0;
    xhr.send(data);
  }

  function pump() {
    items.forEach(function (item) {
      if (running < PARALLEL && item.state === "waiting") send(item);
    });
  }

  input.addEventListener("change", function () {
    addFiles(input.files);
    input.value = "";
    summarise();
  });
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    items.forEach(function (item) { if (item.state === "ready") queue(item); });
    pump();
  });
  nextStep();
  retryBtn.addEventListener("click", function () {
    items.forEach(function (item) {
      if (item.state === "failed" || (item.state === "rejected" && item.retryable)) { item.tries = 0; queue(item); }
    });
    pump();
  });
})();
