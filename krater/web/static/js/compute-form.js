/*
 * The new-job form: shows only the fields that the chosen provider, kind (job or box), machine and order use. Progressive
 * enhancement only: without this they all show, and the server reads the ones the choices need
 * (krater/web/routers/compute.py). CSP forbids inline handlers, hence this file.
 */
(function () {
  "use strict";

  // One place decides what shows, from four choices: where it runs, job or box, GPUs or CPU only, and the order. An
  // element shows when everything it asks for fits: `data-needs` names what the provider must have (`_provider_shape`
  // in krater/web/routers/compute.py).
  function init() {
    var form = document.querySelector("form[data-providers]");
    if (!form) return;
    var shapes = JSON.parse(form.getAttribute("data-providers"));
    var names = Object.keys(shapes);

    function chosen(name) {
      var el = form.querySelector('input[type="radio"][name="' + name + '"]:checked');
      return el && !el.disabled ? el.value : null;
    }

    // The chosen provider; the only one when the form doesn't ask. None while a member still has to choose.
    function provider() {
      var asked = form.querySelector('input[type="radio"][name="provider"]');
      return shapes[asked ? chosen("provider") : names[0]] || null;
    }

    function each(selector, action) {
      Array.prototype.forEach.call(document.querySelectorAll(selector), action);
    }

    // What the member chose, kept while a provider without it is chosen: coming back to one that has it brings it back.
    var own = {};
    function read() {
      own.kind = chosen("kind") || "job";
      var shape = provider();
      // CPU only is no choice of theirs where there is nothing else.
      own.machine = shape && shape.has.indexOf("gpu") < 0 ? "gpu" : chosen("machine") || "gpu";
    }

    // Choose the member's own, or `other` where the provider doesn't have it.
    function choose(name, other) {
      var mine = form.querySelector('input[name="' + name + '"][value="' + own[name] + '"]');
      var el = mine && !mine.disabled ? mine : form.querySelector('input[name="' + name + '"][value="' + other + '"]');
      if (el) el.checked = true;
    }

    var ticked = null; // the GPU model that the script ticked, as the provider's only one

    function update() {
      var shape = provider();
      function has(what) { return !shape || shape.has.indexOf(what) >= 0; }

      // The provider first: a choice it doesn't have is off before the others are read.
      each("[data-needs]", function (el) {
        el.hidden = !has(el.getAttribute("data-needs"));
        if (el.tagName === "OPTION") el.disabled = el.hidden;
        el.querySelectorAll('input[type="radio"]').forEach(function (radio) { radio.disabled = el.hidden; });
      });
      if (ticked) ticked.checked = false;
      ticked = null;
      each("[data-gpu]", function (el) {
        var here = !shape || !shape.gpus || shape.gpus.indexOf(el.getAttribute("data-gpu")) >= 0;
        var box = el.querySelector("input");
        el.hidden = box.disabled = !here;
        if (here && shape && shape.gpus && shape.gpus.length === 1 && !box.checked) {
          box.checked = true;
          ticked = box;
        }
      });
      var wait = form.elements.on_max_wait;
      if (wait && wait.options[wait.selectedIndex].disabled) wait.selectedIndex = 0;
      choose("kind", "job"); // a job is what every provider runs
      choose("machine", has("gpu") ? "gpu" : "cpu");

      var now = { kind: chosen("kind") || "job", machine: chosen("machine") || "gpu", order: chosen("order") || "limit" };
      ["kind", "machine", "order"].forEach(function (name) {
        each("[data-" + name + "]", function (el) {
          var needs = el.getAttribute("data-needs");
          el.hidden = el.getAttribute("data-" + name) !== now[name] || (needs !== null && !has(needs));
        });
      });
      // A hidden field isn't sent, so nothing is refused over a field nobody can see. (The machine's and the order's
      // hidden ones are: the server doesn't read them.)
      each("[data-kind], [data-needs]", function (el) {
        el.querySelectorAll("input[name], textarea[name], select[name]").forEach(function (field) {
          if (field.closest("[data-gpu]")) return;
          field.disabled = Boolean(field.closest("[data-kind][hidden], [data-needs][hidden]"));
        });
      });
      form.dispatchEvent(new Event("krater:shown")); // job-steps.js sums up what is sent
    }

    form.addEventListener("change", function (event) {
      if (event.target === ticked) ticked = null; // theirs now
      if (event.target.type !== "radio") return;
      if (event.target.name in own) own[event.target.name] = event.target.value;
      update();
    });
    // Back: the browser restores the choices after this script ran, or the whole page with this script's own.
    window.addEventListener("pageshow", function (event) {
      if (!event.persisted) read();
      update();
    });
    read();
    update();
  }

  // "Another command on some of them": a button adds a row, where without this the server adds one.
  function ownCommands() {
    var box = document.querySelector('[data-role="own-commands"]');
    if (!box) return;
    var note = box.querySelector('[data-role="own-command-note"]');
    note.textContent = "Leave it blank to run the command above on every machine.";
    var add = document.createElement("button");
    add.type = "button";
    add.className = "button button--small";
    add.textContent = "Add a command for another machine";
    add.addEventListener("click", function () {
      var rows = box.querySelectorAll('[data-role="own-command"]');
      var last = rows[rows.length - 1];
      var row = last.cloneNode(true);
      row.querySelectorAll("input, textarea").forEach(function (field) {
        var id = field.name + "-" + (rows.length + 1);
        row.querySelector('label[for="' + field.id + '"]').htmlFor = id;
        field.id = id;
        field.value = "";
      });
      last.parentNode.insertBefore(row, last.nextSibling);
      row.querySelector("input").focus();
    });
    box.appendChild(add);
  }

  // A server sentence with its time in the reader's zone (local-time.js).
  function localTimes(text, iso) {
    return window.kraterTime ? window.kraterTime.sentence(text, iso) : text;
  }

  // The estimate's live price: the worker searches Vast for this job's shape, and this asks for the answer every
  // 2 seconds for up to a minute (krater/services/live_prices.py).
  function pollQuote() {
    var el = document.querySelector('[data-role="live-quote"][data-status="checking"]');
    if (!el || !window.fetch) return;
    var tries = 0;
    function ask() {
      tries += 1;
      fetch(el.getAttribute("data-url"), { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (quote) {
          if (quote && quote.status !== "checking") {
            el.setAttribute("data-status", quote.status);
            el.querySelector("strong").textContent = localTimes(quote.text, quote.checked_at);
          } else if (tries < 30) {
            setTimeout(ask, 2000);
          } else {
            el.querySelector("strong").textContent = "Vast's live prices didn't come back in time. Try the estimate again.";
          }
        })
        .catch(function () { if (tries < 30) setTimeout(ask, 2000); });
    }
    setTimeout(ask, 1500);
  }

  // The price table's "Cheapest now" column: opening the form asked the worker to search Vast again for each row,
  // and this asks for the answers every 3 seconds for up to 2 minutes, filling in rows as they come back
  // (krater/services/live_prices.py).
  function pollTable() {
    var table = document.querySelector('[data-role="live-table"]');
    if (!table || table.getAttribute("data-done") === "1" || !window.fetch) return;
    var note = document.querySelector('[data-role="live-note"]');
    var tries = 0;
    function show(answer) {
      var rows = answer.rows || {};
      Array.prototype.forEach.call(table.querySelectorAll("[data-live]"), function (cell) {
        var row = rows[cell.getAttribute("data-live")];
        if (!row) return;
        cell.querySelector('[data-part="text"]').textContent = row.text;
        cell.querySelector('[data-part="at"]').textContent = localTimes(row.at, row.checked_at);
      });
      if (note && answer.note) {
        note.textContent = answer.note;
        note.hidden = false;
      }
    }
    function ask() {
      tries += 1;
      fetch(table.getAttribute("data-url"), { headers: { Accept: "application/json" }, credentials: "same-origin" })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (answer) {
          if (answer) show(answer);
          if ((!answer || !answer.done) && tries < 40) setTimeout(ask, 3000);
        })
        .catch(function () { if (tries < 40) setTimeout(ask, 3000); });
    }
    setTimeout(ask, 2000);
  }

  function start() {
    ownCommands();
    init();
    pollQuote();
    pollTable();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
