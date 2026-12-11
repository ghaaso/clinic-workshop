/* Clinic: the only script. Same-origin file, no inline code, nothing sent anywhere.
   Every page works without it; it adds three conveniences:
   1. Light and dark theme, chosen with a button. The new theme spreads out in a circle from
      the exact spot that was clicked (View Transitions), or switches at once where the browser
      lacks that or the person asked for reduced motion. The choice is kept in this browser.
   2. Password rules ticked off while the new password is typed, not after sending.
   3. Nothing else: figures, totals and checks always come from the server. */
(function () {
  "use strict";
  var KEY = "clinic-theme";
  var root = document.documentElement;

  function stored() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }
  function system() {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  function apply(theme) {
    root.setAttribute("data-theme", theme);
  }
  // Runs in <head>, before the page paints, so there is no flash of the wrong theme.
  apply(stored() || system());

  function toggle(event) {
    var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    try { localStorage.setItem(KEY, next); } catch (e) { /* private mode: not kept */ }
    var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!document.startViewTransition || still) { apply(next); return; }
    var button = event.currentTarget.getBoundingClientRect();
    // A keyboard press has no pointer position: grow from the middle of the button instead.
    var x = event.clientX || button.left + button.width / 2;
    var y = event.clientY || button.top + button.height / 2;
    var radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    var transition = document.startViewTransition(function () { apply(next); });
    transition.ready.then(function () {
      root.animate(
        { clipPath: ["circle(0px at " + x + "px " + y + "px)", "circle(" + radius + "px at " + x + "px " + y + "px)"] },
        { duration: 550, easing: "ease-in-out", pseudoElement: "::view-transition-new(root)" }
      );
    });
  }

  function passwordRules() {
    var fields = document.querySelectorAll('input[type="password"][autocomplete="new-password"]');
    if (!fields.length) { return; }
    var first = fields[0], again = fields[1];
    var list = document.createElement("ul");
    list.className = "pw-rules";
    list.setAttribute("aria-live", "polite");
    var rules = [
      ["At least 12 characters", function (v) { return v.length >= 12; }],
      ["Not only numbers", function (v) { return v.length > 0 && !/^\d+$/.test(v); }]
    ];
    if (again) {
      rules.push(["Both passwords are the same", function (v) { return v.length > 0 && v === again.value; }]);
    }
    var items = rules.map(function (rule) {
      var li = document.createElement("li");
      li.textContent = rule[0];
      list.appendChild(li);
      return li;
    });
    var note = document.createElement("li");
    note.textContent = "Common passwords are refused when you save.";
    list.appendChild(note);
    first.insertAdjacentElement("afterend", list);
    function update() {
      var value = first.value;
      rules.forEach(function (rule, i) {
        var met = rule[1](value);
        items[i].className = met ? "is-met" : (value ? "is-unmet" : "");
        items[i].setAttribute("aria-label", rule[0] + (met ? ": done" : ": not yet"));
      });
    }
    first.addEventListener("input", update);
    if (again) { again.addEventListener("input", update); }
    update();
  }

  document.addEventListener("DOMContentLoaded", function () {
    var buttons = document.querySelectorAll("[data-theme-toggle]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].hidden = false;
      buttons[i].addEventListener("click", toggle);
    }
    apply(root.getAttribute("data-theme") || stored() || system());
    passwordRules();
  });
})();
