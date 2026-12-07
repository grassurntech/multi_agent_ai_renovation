/* Plan page: Submit waits for the page's own saves.
 *
 * Each change is saved as it is made, and the page learns what is stored only when that save
 * answers. Submitting before then, on a slow connection, can be refused as out of date. So
 * while a save is on its way, Submit is held and sent once the form is quiet. The server still
 * checks every submit, and the page works without this script (the PM may be asked to reload).
 */
(function () {
  "use strict";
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
