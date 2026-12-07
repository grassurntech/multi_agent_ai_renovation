/* Add issue: show the chosen photo larger and let the reviewer drag a box around the problem.
 *
 * The box is sent as four hidden fields, fractions of the image from its top-left. It is drawn
 * with SVG attributes only (the CSP forbids inline styles). Without this script the chosen photo
 * is still attached, with no box.
 */
(function () {
  "use strict";
  var form = document.getElementById("add-issue-form");
  if (!form) return;
  var area = form.querySelector(".box-draw");
  if (!area) return;
  var canvas = area.querySelector(".box-canvas");
  var photo = canvas.querySelector("img");
  var rects = canvas.querySelectorAll("rect");
  var clearButton = area.querySelector("[data-box-clear]");
  var fields = ["box_x1", "box_y1", "box_x2", "box_y2"].map(function (name) {
    return form.querySelector('input[name="' + name + '"]');
  });
  var MIN_SIDE = 0.01; // smaller than this is a tap, not a box
  var start = null;
  var saved = null; // the box in the hidden fields, or null

  function show(box) {
    var values = box || [0, 0, 0, 0];
    rects.forEach(function (rect) {
      rect.setAttribute("x", values[0] * 1000);
      rect.setAttribute("y", values[1] * 1000);
      rect.setAttribute("width", (values[2] - values[0]) * 1000);
      rect.setAttribute("height", (values[3] - values[1]) * 1000);
    });
  }

  function save(box) {
    saved = box;
    fields.forEach(function (field, i) {
      field.value = box ? box[i].toFixed(4) : "";
    });
    clearButton.disabled = !box;
    show(box);
  }

  function choose() {
    var picked = form.querySelector('input[name="photo_id"]:checked');
    var thumb = picked ? picked.parentNode.querySelector("img") : null;
    start = null;
    save(null);
    area.hidden = !thumb;
    if (thumb) photo.src = thumb.getAttribute("src");
  }

  function within(value) {
    return Math.min(Math.max(value, 0), 1);
  }

  function point(event) {
    var frame = photo.getBoundingClientRect();
    return [
      within((event.clientX - frame.left) / frame.width),
      within((event.clientY - frame.top) / frame.height),
    ];
  }

  function between(a, b) {
    return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])];
  }

  canvas.addEventListener("pointerdown", function (event) {
    if (event.button !== 0 || !photo.complete || !photo.naturalWidth) return;
    event.preventDefault();
    start = point(event);
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", function (event) {
    if (start) show(between(start, point(event)));
  });
  canvas.addEventListener("pointerup", function (event) {
    if (!start) return;
    var box = between(start, point(event));
    start = null;
    var big = box[2] - box[0] >= MIN_SIDE && box[3] - box[1] >= MIN_SIDE;
    save(big ? box : saved);
  });
  canvas.addEventListener("pointercancel", function () {
    start = null;
    show(saved);
  });
  clearButton.addEventListener("click", function () {
    save(null);
  });
  form.addEventListener("change", function (event) {
    if (event.target.name === "photo_id") choose();
  });
  choose();
})();
