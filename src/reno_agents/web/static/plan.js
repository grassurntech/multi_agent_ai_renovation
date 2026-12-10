/* Plan page: a failed line save keeps its card, and nothing leaves the page while a tick is
 * still being saved.
 *
 * Each tick is saved as it is made, and the page learns what is stored only when that save
 * answers; a second tick waits its turn behind the first. Anything else sent meanwhile (Submit,
 * a line's save, the view controls, the budget) could drop a waiting tick by loading a new
 * page, or be refused as out of date. So it is held, and sent once the saving is done. The
 * server still checks every request, and the page works without this script (the PM may be
 * asked to reload).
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

  // htmx marks the form with this class from the moment a save leaves until it has answered.
  function saving() {
    return plan.classList.contains("htmx-request");
  }

  // Two quiet looks in a row, so a save queued behind the last one has had time to start.
  function whenQuiet(send, deadline, quiet) {
    var seen = saving() ? 0 : quiet + 1;
    if (seen < 2 && Date.now() < deadline) {
      setTimeout(function () {
        whenQuiet(send, deadline, seen);
      }, CHECK_MS);
      return;
    }
    send();
  }

  // Holds one form's send until the saving is done. A second press meanwhile does nothing.
  function hold(form, button, send) {
    if (form.dataset.held) return;
    form.dataset.held = "yes";
    if (button) button.disabled = true;
    whenQuiet(function () {
      delete form.dataset.held;
      if (button) button.disabled = false;
      send();
    }, Date.now() + GIVE_UP_MS, 0);
  }

  // Forms the browser sends itself. One that htmx has taken over is already prevented.
  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented || !saving()) return;
    event.preventDefault();
    var form = event.target;
    hold(form, event.submitter, function () {
      HTMLFormElement.prototype.submit.call(form);
    });
  });

  // htmx's own requests, such as a line saved in place. The ticks are left to htmx to queue.
  document.addEventListener("htmx:confirm", function (event) {
    var form = event.detail.elt;
    if (form === plan || !saving()) return;
    event.preventDefault();
    hold(form, null, function () {
      event.detail.issueRequest(true);
    });
  });
})();
