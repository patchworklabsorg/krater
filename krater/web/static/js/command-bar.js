// The shared command bar (needle), plus the two commands that stay Krater's.
//
// needle does the searching, the grouping and the routing, the same in every Patchwork app. It never changes
// the theme or signs anybody out: a row with data-command fires `command-bar:command` and the app does the
// work. That keeps Krater's session handling in Krater.
//
// static/vendor/needle is a copy pinned by its NEEDLE-VERSION. Do not edit it here. Change it in
// patchworklabsorg/needle and vendor it again; scripts/check-vendored-needle.sh fails the build if it was
// edited in place.
//
// This file is a module, so base.html loads it with <script type="module">: a plain <script src> would refuse
// the import below.
import "/static/vendor/needle/needle.js";

// Signing out by the top bar's button, not through the bar's own row. The bar drops the recent picks for
// its own row; every other way out has to say so, or the next person at this browser opens the bar and
// reads the last one's rows (needle docs/PROTOCOL.md, "The element").
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  if (new URL(form.action, window.location.href).pathname !== "/logout") return;
  document.querySelector("pw-command-bar")?.forgetRecent?.();
});

document.addEventListener("command-bar:command", (event) => {
  switch (event.detail.command) {
    case "theme":
      document.querySelector("[data-theme-toggle]")?.click();
      break;
    case "signout":
      // A real form submit, so Krater gets the CSRF token and the POST verb.
      document.querySelector("[data-command-bar-signout]")?.requestSubmit();
      break;
  }
});
