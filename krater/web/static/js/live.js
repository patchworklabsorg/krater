/*
 * Keeps a page up to date while it is open: `data-live="seconds"` on its layout says how often. It gets the same page
 * again and replaces the cards that changed. Without this the page is as it was loaded.
 * - Whoever reads isn't disturbed: a card with an open fold, a chosen text, the cursor in a form, or something typed in
 *   one stays as it is, and a log keeps its place unless it was at its end.
 * - A hidden tab asks for nothing. It is brought up to date when it's shown again.
 * - The server leaves `data-live` out once nothing changes any more: then this stops.
 */
(function () {
  "use strict";

  var LONGEST = 300; // seconds between tries while the server doesn't answer
  var box = document.querySelector("[data-live]");
  if (!box || !window.fetch || !window.DOMParser) return;

  var every = Math.max(5, Number(box.getAttribute("data-live")) || 20);
  var wait = every;
  var timer = null;
  var asking = false;
  var over = false;
  var written = new WeakMap(); // a card on the page: what the server wrote for it
  var note = document.createElement("p");
  note.className = "muted live-note";

  function say(text) {
    note.textContent = text;
    var head = document.querySelector(".page-head > div");
    if (head && note.parentNode !== head) head.appendChild(note);
  }

  function clock() {
    var now = new Date().toISOString();
    return (window.kraterTime && window.kraterTime.format(now, "seconds")) || now.slice(11, 19) + " UTC";
  }

  // The same card in the old and the new page: by its id, else by its heading.
  function keyOf(card) {
    var heading = card.querySelector("h2");
    return card.id || (heading ? heading.textContent.trim() : card.className);
  }

  function busy(card) {
    var active = document.activeElement;
    if (active && active !== document.body && card.contains(active) && !active.hasAttribute("data-scroll-end")) return true;
    if (card.querySelector("details[open], form[data-sending]")) return true;
    var typed = Array.from(card.querySelectorAll("input, textarea")).some(function (field) {
      return field.type !== "hidden" && (field.value !== field.defaultValue || Boolean(field.checked) !== Boolean(field.defaultChecked));
    });
    if (typed) return true;
    var chosen = window.getSelection && window.getSelection();
    return Boolean(chosen && !chosen.isCollapsed && chosen.rangeCount && chosen.getRangeAt(0).intersectsNode(card));
  }

  function logIn(card) {
    return card.matches("[data-scroll-end]") ? card : card.querySelector("[data-scroll-end]");
  }

  function put(fresh, text, old, place) {
    var before = old && logIn(old);
    var top = before ? before.scrollTop : 0;
    var atEnd = !before || before.scrollHeight - before.scrollTop - before.clientHeight < 24;
    var focused = before && before === document.activeElement;
    var sideways = old ? Array.from(old.querySelectorAll(".table-scroll"), function (el) { return el.scrollLeft; }) : [];
    if (old) old.replaceWith(fresh);
    else place(fresh);
    written.set(fresh, text);
    if (window.kraterTime) window.kraterTime.apply(fresh);
    fresh.querySelectorAll(".table-scroll").forEach(function (el, index) { el.scrollLeft = sideways[index] || 0; });
    var log = logIn(fresh);
    if (!log) return;
    log.scrollTop = atEnd ? log.scrollHeight : top;
    if (focused) log.focus({ preventScroll: true });
  }

  function update(column, next) {
    var here = {};
    Array.from(column.children).forEach(function (card) { here[keyOf(card)] = card; });
    var last = null;
    Array.from(next.children).forEach(function (fresh) {
      var key = keyOf(fresh);
      var old = here[key];
      var text = fresh.outerHTML;
      delete here[key];
      if (old && (written.get(old) === text || busy(old))) {
        last = old;
        return;
      }
      var after = last;
      var card = document.importNode(fresh, true);
      put(card, text, old, function (el) { column.insertBefore(el, after ? after.nextSibling : column.firstChild); });
      last = card;
    });
    Object.keys(here).forEach(function (key) { if (!busy(here[key])) here[key].remove(); });
  }

  function show(html) {
    var page = new DOMParser().parseFromString(html, "text/html");
    var next = page.querySelector("[data-live], [data-live-over]");
    if (!next) return false;
    var head = document.querySelector(".page-head");
    var nextHead = page.querySelector(".page-head");
    if (head && nextHead && written.get(head) !== nextHead.outerHTML && !busy(head)) {
      put(document.importNode(nextHead, true), nextHead.outerHTML, head);
    }
    document.title = page.title;
    var columns = box.children;
    Array.from(next.children).forEach(function (column, index) { if (columns[index]) update(columns[index], column); });
    over = !next.hasAttribute("data-live");
    return true;
  }

  function later() {
    window.clearTimeout(timer);
    if (!over && !document.hidden) timer = window.setTimeout(ask, wait * 1000);
  }

  function ask() {
    if (asking || over || document.hidden) return;
    asking = true;
    window.fetch(location.pathname + location.search, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (answer) {
        // Signed out, off the team, or gone: only loading the page anew can say what to do.
        if (answer.redirected || (answer.status >= 400 && answer.status < 500 && answer.status !== 429)) {
          over = true;
          say("This page no longer updates by itself. Load it again to see how things are.");
          return null;
        }
        if (!answer.ok) throw new Error(String(answer.status));
        return answer.text();
      })
      .then(function (html) {
        if (html === null) return;
        if (!show(html)) throw new Error("another page");
        wait = every;
        if (over) note.remove();
        else say("Updates by itself. Last at " + clock() + ".");
      })
      .catch(function () {
        wait = Math.min(wait * 2, LONGEST);
        say("Krater didn't answer just now. This page tries again by itself.");
      })
      .then(function () {
        asking = false;
        later();
      });
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) window.clearTimeout(timer);
    else ask();
  });
  say("Updates by itself.");
  later();
})();
