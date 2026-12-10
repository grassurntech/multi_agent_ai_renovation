/* Plan page: a failed line save keeps its card, and Submit waits for the page's own saves.
 *
 * Each change is saved as it is made, and the page learns what is stored only when that save
 * answers. Submitting before then, on a slow connection, can be refused as out of date. So
 * while a save is on its way, Submit is held and sent once the form is quiet. The server still
 * checks every submit, and the page works without this script (the PM may be asked to reload).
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

  var form = document.querySelector("form.plan-form");
  if (!form) return;
  var button = form.querySelector('button[type="submit"]');
  var CHECK_MS = 100;
  var GIVE_UP_MS = 15000;

  // htmx marks the form with this class from the moment a save leaves until it has answered.
  function saving() {
    return form.classList.contains("htmx-request");
  }

  // Two quiet looks in a row, so a save queued behind the last one has had time to start.
  function sendWhenQuiet(deadline, quiet) {
    var seen = saving() ? 0 : quiet + 1;
    if (seen < 2 && Date.now() < deadline) {
      setTimeout(function () {
        sendWhenQuiet(deadline, seen);
      }, CHECK_MS);
      return;
    }
    button.disabled = false;
    form.submit();
  }

  form.addEventListener("submit", function (event) {
    if (!saving()) return;
    event.preventDefault();
    if (button.disabled) return;
    button.disabled = true;
    sendWhenQuiet(Date.now() + GIVE_UP_MS, 0);
  });
})();
