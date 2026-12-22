/*
 * Small protections for every form, loaded by base.html. Nothing depends on them: without JavaScript forms post as
 * usual, and the server checks everything.
 * - A form posts once: a second click while the page is still loading does nothing.
 * - `data-confirm="question"` on a form or its button asks first.
 * - `data-keep-typing` on a form: leaving with unsaved changes asks first, and what was typed is kept in this tab
 *   until the server has saved it. A save that didn't go through (sign-in ran out, no connection) can be put back.
 * - `data-scroll-end` on a scrolling box (a log): it opens at its end, where a failed job's error is.
 * - `data-confirms="field"` on a checkbox: it's unticked when that field changes, as it was ticked for the old text.
 */
(function () {
  "use strict";

  var SKIPPED = { csrf_token: true, draft_version: true, form_action: true };
  var KEPT_PREFIX = "krater-typed:";
  var leaving = false;

  function fields(form) {
    return Array.prototype.filter.call(form.elements, function (el) {
      return el.name && !SKIPPED[el.name] && !/^(submit|button|file|password)$/.test(el.type) && el.type !== "fieldset";
    });
  }

  function read(form) {
    return fields(form).map(function (el) {
      return [el.name, /^(checkbox|radio)$/.test(el.type) ? el.checked : el.value];
    });
  }

  function storage(action) {
    try {
      return action(window.sessionStorage);
    } catch (err) {
      return null; // blocked or full: typing just isn't kept
    }
  }

  // Read as attributes: a field named "action" or "target" (the job form has both) hides the form's own property.
  function keyFor(form) {
    return KEPT_PREFIX + new URL(form.getAttribute("action") || "", location.href).pathname;
  }

  // The version of the draft the form was loaded from: a save that went through changes it.
  function versionOf(form) {
    return form.elements.draft_version ? form.elements.draft_version.value : "";
  }

  function forgetAll() {
    storage(function (store) {
      Object.keys(store).forEach(function (key) {
        if (key.indexOf(KEPT_PREFIX) === 0) store.removeItem(key);
      });
    });
  }

  function putBack(form, kept) {
    var inputs = fields(form);
    kept.forEach(function (entry, index) {
      var el = inputs[index];
      if (!el || el.name !== entry[0]) return;
      if (typeof entry[1] === "boolean") el.checked = entry[1];
      else el.value = entry[1];
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    });
  }

  function offer(form, kept) {
    var notice = document.createElement("div");
    notice.className = "notice notice--warn";
    notice.setAttribute("role", "status");
    var text = document.createElement("p");
    text.textContent = "Your last changes here weren't saved. This tab still has what you typed.";
    var restore = document.createElement("button");
    restore.type = "button";
    restore.className = "button button--small";
    restore.textContent = "Put it back";
    var drop = document.createElement("button");
    drop.type = "button";
    drop.className = "button button--small";
    drop.textContent = "Forget it";
    var row = document.createElement("div");
    row.className = "action-row";
    row.appendChild(restore);
    row.appendChild(drop);
    notice.appendChild(text);
    notice.appendChild(row);
    form.parentNode.insertBefore(notice, form);
    function close() {
      storage(function (store) { store.removeItem(keyFor(form)); });
      notice.remove();
    }
    restore.addEventListener("click", function () {
      putBack(form, kept);
      close();
    });
    drop.addEventListener("click", close);
  }

  function keepTyping(form) {
    var loaded = JSON.stringify(read(form));
    // A form that came back with errors holds unsaved text already.
    var unsaved = form.hasAttribute("data-unsaved");
    var kept = storage(function (store) { return store.getItem(keyFor(form)); });
    kept = kept ? JSON.parse(kept) : null;
    if (kept && !unsaved && kept.version === versionOf(form) && JSON.stringify(kept.typed) !== loaded) {
      offer(form, kept.typed);
    } else {
      storage(function (store) { store.removeItem(keyFor(form)); });
    }
    window.addEventListener("beforeunload", function (event) {
      if (leaving || (!unsaved && JSON.stringify(read(form)) === loaded)) return;
      event.preventDefault();
      event.returnValue = "";
    });
  }

  function init() {
    // A page that says something worked: whatever was posted from this tab is saved.
    if (document.querySelector(".flash--success")) forgetAll();
    document.querySelectorAll("form[data-keep-typing]").forEach(keepTyping);
    showFirstError();
    document.querySelectorAll("[data-scroll-end]").forEach(function (box) { box.scrollTop = box.scrollHeight; });
    document.querySelectorAll("input[data-confirms]").forEach(function (box) {
      var field = box.form.elements[box.getAttribute("data-confirms")];
      field.addEventListener("input", function () { box.checked = false; });
    });
  }

  // These forms are long: take a member whose form came back to the first answer that needs fixing.
  function showFirstError() {
    var marked = Array.prototype.filter.call(document.querySelectorAll("form .field-error"), function (el) {
      return el.textContent.trim();
    })[0];
    if (!marked) return;
    for (var fold = marked.closest("details"); fold; fold = fold.parentElement.closest("details")) fold.open = true;
    var field = marked.closest(".field") || marked.parentElement;
    field.scrollIntoView({ block: "center" });
    var control = field.querySelector("input:not([type=hidden]), select, textarea");
    if (control) control.focus({ preventScroll: true });
  }

  // A menu (<details data-menu>) closes like any other: a click elsewhere, or Escape.
  function closeMenus(except) {
    document.querySelectorAll("details[data-menu][open]").forEach(function (menu) {
      if (menu !== except) menu.open = false;
    });
  }
  document.addEventListener("click", function (event) { closeMenus(event.target.closest("details[data-menu]")); });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var menu = event.target.closest && event.target.closest("details[data-menu][open]");
    closeMenus(null);
    if (menu) menu.querySelector("summary").focus();
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var button = event.submitter;
    if (event.defaultPrevented) return; // a script sends this one itself
    if (form.hasAttribute("data-sending")) {
      event.preventDefault();
      return;
    }
    var question = (button && button.getAttribute("data-confirm")) || form.getAttribute("data-confirm");
    if (question && !window.confirm(question)) {
      event.preventDefault();
      return;
    }
    if (((button && button.getAttribute("formtarget")) || form.getAttribute("target") || "_self") !== "_self") return; // a new tab
    if ((form.getAttribute("method") || "get").toLowerCase() === "get") return;
    if (form.hasAttribute("data-keep-typing")) {
      storage(function (store) {
        store.setItem(keyFor(form), JSON.stringify({ version: versionOf(form), typed: read(form) }));
      });
    }
    // Only the page that holds the typing may leave without asking: another form on it would lose the text.
    leaving = form.hasAttribute("data-keep-typing");
    form.setAttribute("data-sending", "");
    window.setTimeout(ready, 10000); // a download leaves the page open, and a lost connection may too
  });

  function ready() {
    leaving = false;
    document.querySelectorAll("form[data-sending]").forEach(function (form) {
      form.removeAttribute("data-sending");
    });
  }
  window.addEventListener("pageshow", ready); // back from the next page

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
