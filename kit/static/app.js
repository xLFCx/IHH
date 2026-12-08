// A form with data-wait="<id>" disables its button and shows that element on submit.
document.addEventListener("submit", function (event) {
  var form = event.target;
  if (!form.hasAttribute("data-wait")) { return; }
  var button = form.querySelector("button");
  if (button) { button.disabled = true; }
  var note = document.getElementById(form.getAttribute("data-wait"));
  if (note) { note.hidden = false; }
});

// A button with data-copy="<id>" copies that element's text.
document.addEventListener("click", function (event) {
  var button = event.target.closest("[data-copy]");
  if (!button) { return; }
  var source = document.getElementById(button.getAttribute("data-copy"));
  if (!source) { return; }
  var done = function () { button.textContent = "Copied"; };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(source.value).then(done, function () { source.select(); });
  } else {
    source.select();
    document.execCommand("copy");
    done();
  }
});

// A table too wide for the screen scrolls inside its .tablewrap box. Keyboard users can
// only scroll a box that takes focus, so a box that overflows becomes a named, focusable
// region (WCAG 2.1.1; axe "scrollable-region-focusable"). One that fits stays out of the tab order.
function markScrollingTables() {
  document.querySelectorAll(".tablewrap").forEach(function (box) {
    if (box.scrollWidth > box.clientWidth + 1) {
      var caption = box.querySelector("caption");
      var heading = box.previousElementSibling;
      while (heading && !/^H[1-6]$/.test(heading.tagName)) { heading = heading.previousElementSibling; }
      var name = caption ? caption.textContent : heading ? heading.textContent : "Table";
      box.setAttribute("tabindex", "0");
      box.setAttribute("role", "region");
      box.setAttribute("aria-label", name.trim() + " (scrolls sideways)");
    } else if (box.getAttribute("role") === "region") {
      box.removeAttribute("tabindex");
      box.removeAttribute("role");
      box.removeAttribute("aria-label");
    }
  });
}
document.addEventListener("DOMContentLoaded", markScrollingTables);
window.addEventListener("resize", markScrollingTables);

// The "Move this referral" form carries extra fields for some moves (clinical sign-off and
// patient agreement for accepting, a reason for declining or withdrawing, placement details).
// Show only the ones for the stage picked. A hidden set is also disabled, so its required
// fields cannot block saving and its values are not sent. Without JavaScript every set
// stays visible, and the server checks each move either way.
var STAGE_FIELDS = {
  "clinical-signoff": "accepted",
  "agreement": "accepted",
  "outcome-decline": "declined",
  "outcome-place": "placed",
  "outcome-withdraw": "withdrawn"
};
function showStageFields(form) {
  var select = form.querySelector('select[name="stage"]');
  if (!select) { return; }
  Object.keys(STAGE_FIELDS).forEach(function (cls) {
    form.querySelectorAll("fieldset." + cls).forEach(function (set) {
      var on = select.value === STAGE_FIELDS[cls];
      set.hidden = !on;
      set.disabled = !on;
    });
  });
}
document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll('form[action$="/stage"]').forEach(function (form) {
    showStageFields(form);
    form.querySelector('select[name="stage"]').addEventListener("change", function () {
      showStageFields(form);
    });
  });
});
