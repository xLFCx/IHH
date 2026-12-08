// Workflow map: "Gaps only" filter. The page is complete without it.
document.addEventListener("DOMContentLoaded", function () {
  var bar = document.querySelector("[data-wf-filters]");
  var grid = document.querySelector("[data-wf-grid]");
  if (!bar || !grid) { return; }
  bar.hidden = false;
  bar.addEventListener("click", function (event) {
    var button = event.target.closest("[data-wf-show]");
    if (!button) { return; }
    bar.querySelectorAll("[data-wf-show]").forEach(function (b) {
      b.setAttribute("aria-pressed", b === button ? "true" : "false");
    });
    grid.classList.toggle("wf-gaps-only", button.getAttribute("data-wf-show") === "gap");
  });
});
