/* "Not being renovated" with unsaved changes: don't start an assessor run without them.
 *
 * The run buttons are separate forms, so a run started now would read the saved list, cost a model
 * call, and the typed changes would be lost. Without this script the saved list is used.
 */
(function () {
  "use strict";
  var list = document.querySelector("details.ignore-list");
  if (!list) return;
  var form = list.querySelector("form");
  var warning = list.querySelector("[data-unsaved]");

  function unsaved() {
    return Array.prototype.some.call(form.elements, function (field) {
      if (field.type === "checkbox") return field.checked !== field.defaultChecked;
      if (field.type === "textarea") return field.value !== field.defaultValue;
      return false;
    });
  }

  // Capture on the document, so this runs before htmx sends the issues page's run button.
  document.addEventListener("submit", function (e) {
    var action = e.target.getAttribute("action") || "";
    if (!/\/assess$/.test(action) || !unsaved()) return;
    e.preventDefault();
    e.stopPropagation();
    list.open = true;
    warning.hidden = false;
    form.querySelector('button[type="submit"]').focus();
  }, true);
})();
