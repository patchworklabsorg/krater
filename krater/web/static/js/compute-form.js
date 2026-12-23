/*
 * The new-job form: shows only the fields that the chosen kind (job or box), machine and order use. Progressive
 * enhancement only: without this they all show, and the server reads the ones the choices need
 * (krater/web/routers/compute.py). CSP forbids inline handlers, hence this file.
 */
(function () {
  "use strict";

  function init() {
    var choices = document.querySelectorAll('[data-role="order-choice"]');
    if (!choices.length) return;
    function update() {
      var chosen = document.querySelector('[data-role="order-choice"]:checked');
      var order = chosen ? chosen.value : "limit";
      document.querySelectorAll("[data-order]").forEach(function (el) {
        el.hidden = el.getAttribute("data-order") !== order;
      });
    }
    choices.forEach(function (choice) {
      choice.addEventListener("change", update);
    });
    update();
  }

  // The machine choice (shown only where a provider has CPU-only machines): hides the GPU fields for CPU only, as
  // the server then doesn't read them.
  function initMachine() {
    var choices = document.querySelectorAll('[data-role="machine-choice"]');
    if (!choices.length) return;
    function update() {
      var chosen = document.querySelector('[data-role="machine-choice"]:checked');
      var machine = chosen ? chosen.value : "gpu";
      document.querySelectorAll("[data-machine]").forEach(function (el) {
        el.hidden = el.getAttribute("data-machine") !== machine;
      });
    }
    choices.forEach(function (choice) {
      choice.addEventListener("change", update);
    });
    update();
  }

  // Job or box: shows only the chosen kind's fields. The hidden ones are disabled too, so what was typed for a job
  // isn't sent with a box, which would be refused over a field nobody can see.
  function initKind() {
    var choices = document.querySelectorAll('input[name="kind"]');
    if (!choices.length) return;
    function update() {
      var chosen = document.querySelector('input[name="kind"]:checked');
      var kind = chosen ? chosen.value : "job";
      document.querySelectorAll("[data-kind]").forEach(function (el) {
        el.hidden = el.getAttribute("data-kind") !== kind;
        el.querySelectorAll("input[name], textarea[name], select[name]").forEach(function (field) { field.disabled = el.hidden; });
      });
    }
    choices.forEach(function (choice) {
      choice.addEventListener("change", update);
    });
    window.addEventListener("pageshow", update); // Back: the browser restores the choice after this script ran
    update();
  }

  // Fills in one of Patchwork's images. Without this script the buttons stay hidden, and the names can be copied.
  function initImages() {
    var field = document.getElementById("job-image");
    document.querySelectorAll("button[data-image]").forEach(function (button) {
      button.hidden = false;
      button.addEventListener("click", function () {
        field.value = button.getAttribute("data-image");
        field.focus();
      });
    });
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
    init();
    initMachine();
    initKind();
    initImages();
    pollQuote();
    pollTable();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
