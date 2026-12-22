/*
 * Shows times in the reader's own time zone. The server writes every time in UTC (the `when`, `clock` and `day`
 * filters, krater/web/textfmt.py); this rewrites them in place and keeps the UTC one as the tooltip. Without
 * JavaScript the page still reads right, in UTC. Other scripts use `window.kraterTime` for times they add.
 */
(function () {
  "use strict";

  function parts(date, options) {
    var found = {};
    options.hourCycle = "h23";
    new Intl.DateTimeFormat("en-US", options).formatToParts(date).forEach(function (part) {
      found[part.type] = part.value;
    });
    return found;
  }

  // The reader's own locale knows its zone's short name ("CET" in Germany); en-US would say "GMT+1".
  function zone(date) {
    var name = "";
    new Intl.DateTimeFormat(undefined, { timeZoneName: "short" }).formatToParts(date).forEach(function (part) {
      if (part.type === "timeZoneName") name = part.value;
    });
    return name;
  }

  // The same shapes the server writes, so nothing changes width: "2026-12-21 14:03 EST", "14:03 EST", "2026-12-21".
  function format(iso, style) {
    var date = new Date(iso);
    if (isNaN(date)) return "";
    var p = parts(date, {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
    var day = p.year + "-" + p.month + "-" + p.day;
    var clock = p.hour + ":" + p.minute;
    if (style === "day") return day;
    if (style === "tick") return clock;
    if (style === "clock") return clock + " " + zone(date);
    if (style === "seconds") return clock + ":" + p.second + " " + zone(date);
    if (style === "weekday" || style === "point") {
      var w = parts(date, { weekday: "short", day: "2-digit", month: "short" });
      return style === "weekday"
        ? w.weekday + " " + w.day
        : w.weekday + " " + w.day + " " + w.month + " " + clock + " " + zone(date);
    }
    return day + " " + clock + " " + zone(date);
  }

  function apply(root) {
    var lastDay = null;
    root.querySelectorAll("[data-local]").forEach(function (el) {
      var style = el.getAttribute("data-local");
      if (style === "zone") {
        el.textContent = zone(new Date()) || el.textContent;
        return;
      }
      var text = format(el.getAttribute("datetime") || el.getAttribute("data-at"), style);
      if (!text) return;
      if (el.localName === "time" && text !== el.textContent) el.title = el.textContent + (style === "day" ? " (UTC)" : "");
      // A chart labels each UTC day's first point: two of those can be the same day here.
      if (style === "weekday") {
        el.textContent = text === lastDay ? "" : text;
        lastDay = text;
      } else {
        el.textContent = text;
      }
    });
    root.querySelectorAll("[data-local-sentence]").forEach(function (el) {
      el.textContent = sentence(el.textContent, el.getAttribute("data-local-sentence"));
    });
  }

  // A sentence the server wrote around one time ("checked 14:03:11 UTC").
  function sentence(text, iso) {
    return iso ? text.replace(/\d\d:\d\d:\d\d UTC/, format(iso, "seconds") || "$&") : text;
  }

  window.kraterTime = { apply: apply, format: format, sentence: sentence };
  apply(document); // deferred: the document is parsed, and nothing has been painted with the UTC times yet
})();
