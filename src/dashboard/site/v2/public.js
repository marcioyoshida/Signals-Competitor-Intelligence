/* #418: light/dark on the public pages — the same saved choice as /exec, else the device setting. */
(function () {
  "use strict";
  var KEY = "onca.theme.v2", root = document.documentElement, t = null;
  try { t = localStorage.getItem(KEY); } catch (e) { /* private mode */ }
  if (t !== "light" && t !== "dark") t = window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  root.setAttribute("data-theme", t);
  document.addEventListener("click", function (ev) {
    if (!ev.target.closest || !ev.target.closest(".pub-theme")) return;
    var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try { localStorage.setItem(KEY, next); } catch (e) { /* private mode */ }
  });
})();
