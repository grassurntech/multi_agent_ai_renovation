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

  // Undoing the change takes the warning away.
  function settle() {
    if (!unsaved()) warning.hidden = true;
  }
  form.addEventListener("input", settle);
  form.addEventListener("change", settle);

  // Forms that start an assessor run carry data-assessor-run: the run buttons and the Retry of a
  // failed run. Capture on the document, so this runs before htmx sends them.
  document.addEventListener("submit", function (e) {
    if (!e.target.hasAttribute("data-assessor-run")) return;
    if (!unsaved()) {
      warning.hidden = true;
      return;
    }
    e.preventDefault();
    e.stopPropagation();
    list.open = true;
    warning.hidden = false;
    form.querySelector('button[type="submit"]').focus();
  }, true);
})();
