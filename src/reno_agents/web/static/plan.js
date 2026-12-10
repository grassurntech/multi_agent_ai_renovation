/* Plan page: a failed line save keeps its card, and nothing leaves the page while a tick is
 * still being saved.
 *
 * Each tick is saved as it is made, and the page learns what is stored only when that save
 * answers; a second tick waits its turn behind the first. Anything else sent meanwhile (Submit,
 * a line's save, the view controls, the budget) could drop a waiting tick by loading a new
 * page, or be refused as out of date. So one such send is held, and goes once the saving is
 * done; if the save fails, it doesn't go. The server still checks every request, and the page
 * works without this script (the PM may be asked to reload).
 */
(function () {
  "use strict";

  // A line's save swaps its answer over the line's card, which holds the "include" checkbox.
  // An answer that is neither the card nor one of the app's own errors (which say where to go,
  // with HX-Retarget), such as a proxy's error page, must not replace it: the next submit would
  // leave the line out.
  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event.detail.target;
    var xhr = event.detail.xhr;
    if (!target || target.id.indexOf("line-") !== 0) return;
    if (xhr.getResponseHeader("HX-Retarget")) return;
    if (xhr.responseText.indexOf('id="' + target.id + '"') !== -1) return;
    event.detail.shouldSwap = false;
    var note = document.createElement("p");
    note.className = "alert alert-error";
    note.setAttribute("role", "alert");
    note.textContent = "The save didn't go through. Reload the page and try again.";
    target.prepend(note);
  });

  var plan = document.querySelector("form.plan-form");
  if (!plan) return;
  var CHECK_MS = 100;
  var GIVE_UP_MS = 15000;
  // The one send waiting its turn. Only one: a browser keeps just the last of two forms sent
  // together, so a Submit could overtake the save pressed before it.
  var held = null;
  var off = []; // the submit buttons this script has switched off

  function switchOff() {
    Array.prototype.forEach.call(
      document.querySelectorAll('button[type="submit"]'),
      function (button) {
        if (button.disabled) return;
        button.disabled = true;
        off.push(button);
      }
    );
  }

  function switchOn() {
    off.forEach(function (button) {
      button.disabled = false;
    });
    off = [];
  }

  // A line's form, as opposed to the plan form that saves the ticks.
  function savesALine(element) {
    return String(element.id).indexOf("edit-") === 0;
  }

  // htmx marks a form with this class from the moment its save leaves until it has answered:
  // the plan form for a tick, a line's form for a line saved in place.
  function saving() {
    return document.querySelector("form.htmx-request") !== null;
  }

  // Keeps `send` until the saving is done. Every submit button waits with it.
  function hold(send, leavesThePage) {
    switchOff();
    held = { send: send, leavesThePage: leavesThePage, over: false };
    look(held, Date.now() + GIVE_UP_MS, 0);
  }

  // Two quiet looks in a row, so a save queued behind the last one has had time to start.
  function look(waiting, deadline, quiet) {
    if (held !== waiting || waiting.over) return;
    var seen = saving() ? 0 : quiet + 1;
    if (seen >= 2) {
      var send = waiting.send;
      // If it loads a new page, the buttons stay off until then, so nothing can overtake it.
      if (waiting.leavesThePage) waiting.over = true;
      else release();
      send();
    } else if (Date.now() >= deadline) {
      giveUp();
    } else {
      setTimeout(function () {
        look(waiting, deadline, seen);
      }, CHECK_MS);
    }
  }

  function release() {
    held = null;
    switchOn();
  }

  // What was waiting is not sent: it was pressed on the understanding that the save worked.
  function giveUp() {
    release();
    var total = document.getElementById("plan-total");
    if (!total) return;
    var note = document.createElement("p");
    note.className = "alert alert-error";
    note.setAttribute("role", "alert");
    note.textContent =
      "The last save didn't go through, so nothing else was sent. Reload the page and try again.";
    total.before(note);
    note.scrollIntoView({ block: "nearest" });
  }

  // Forms the browser sends itself. One that htmx has taken over is already prevented.
  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented) return;
    if (!held && !saving()) return;
    event.preventDefault();
    if (held) return;
    var form = event.target;
    hold(function () {
      HTMLFormElement.prototype.submit.call(form);
    }, true);
  });

  // htmx's own requests, such as a line saved in place. The ticks are left to htmx to queue.
  document.addEventListener("htmx:confirm", function (event) {
    if (event.detail.elt === plan || (!held && !saving())) return;
    event.preventDefault();
    if (held) return;
    hold(function () {
      event.detail.issueRequest(true);
    }, false);
  });

  // A line saved in place can answer by reloading the page, which would throw away anything
  // pressed meanwhile. So nothing can be pressed until it has answered.
  document.addEventListener("htmx:beforeRequest", function (event) {
    if (savesALine(event.detail.elt)) switchOff();
  });

  document.addEventListener("htmx:afterRequest", function (event) {
    var xhr = event.detail.xhr;
    if (xhr && xhr.getResponseHeader("HX-Refresh")) {
      // The page is reloading: the buttons stay off, and what was waiting is dropped.
      if (held) held.over = true;
    } else if (held) {
      if (!held.over && !event.detail.successful) giveUp();
    } else if (savesALine(event.detail.elt)) {
      switchOn();
    }
  });

  // Coming back with the browser's Back button can restore the page as it was left.
  window.addEventListener("pageshow", release);
})();
