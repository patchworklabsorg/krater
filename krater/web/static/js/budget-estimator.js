/*
 * The compute estimators on the application form (krater/web/templates/projects/_application.html): one fieldset
 * per estimator, `data-estimator="<prefix>"` (`poc`, `full`), with fields named `<prefix>_gpu`, `<prefix>_hours` and
 * so on, and the amount the team requests in `<prefix>_budget`.
 * Vanilla JS, no build step, served from /static (CSP forbids inline scripts; see krater/web/security_headers.py).
 *
 * Without this file each estimator's "Estimate" button is a plain submit (form_action=estimate_<prefix>) and the
 * server fills the amount in (krater.web.application_form). With it, the estimate updates as the fields change: the
 * fields go to /pricing/estimate (krater.web.routers.pricing) as `estimator_*`, and the server computes the total,
 * never this file. The amount follows the estimate until the team types their own; then "Use the estimate" puts
 * the estimate back. Whatever is in the amount when the form is saved is what's requested: reviewers see both.
 *
 * With the live estimate the "Estimate" button has nothing left to do, so this file hides it and makes it a plain
 * button. That matters for Enter too: the form's first submit button is its default, and the estimators come before
 * "Save draft", so pressing Enter in a field used to press "Estimate" (which never saves). If Krater's prices can't
 * be reached, the button comes back as the no-JS submit.
 */
(function () {
  "use strict";

  var FIELDS = [
    "where",
    "machines",
    "gpu",
    "gpu_other",
    "gpu_count",
    "cpu_cores",
    "cpu_memory_gb",
    "cpu_instances",
    "hours",
    "basis",
    "margin_percent",
    "rate",
  ];

  function setUp(widget) {
    var prefix = widget.getAttribute("data-estimator");
    var estimateUrl = widget.getAttribute("data-estimate-url");
    var csrfToken = widget.getAttribute("data-csrf-token");
    var estimateButton = widget.querySelector('[data-role="estimate-button"]');
    var useButton = widget.querySelector('[data-role="use-estimate-button"]');
    var resultEl = widget.querySelector('[data-role="estimate-result"]');
    var amount = widget.querySelector('[data-role="amount"]');
    var otherFields = widget.querySelector('[data-role="other-gpu"]');
    var cpuFields = widget.querySelector('[data-role="cpu-only"]');
    var more = widget.querySelector('[data-role="more"]');
    var rateLabel = widget.querySelector('[data-role="rate-label"]');
    if (!prefix || !estimateButton || !amount) return;

    // An amendment's amount is the project's new total: what's approved so far plus the estimated extra compute.
    var baseCents = parseInt(widget.getAttribute("data-base-cents") || "0", 10) || 0;
    var lastEstimate = null; // the amount the last estimate fills in, as dollars
    var amountFollows = !amount.value; // the amount tracks the estimate until the team types their own
    var timer = null;
    var requestNumber = 0;
    var fallback = false; // the live estimate failed: "Estimate" is the no-JS submit again

    function input(field) {
      return widget.querySelector('[name="' + prefix + "_" + field + '"]');
    }

    function errorFor(field) {
      var el = input(field);
      if (!el) return null;
      var error = el.parentElement.querySelector(".field-error");
      if (!error) {
        error = document.createElement("p");
        error.className = "field-error";
        el.parentElement.appendChild(error);
      }
      return error;
    }

    function clearErrors() {
      FIELDS.forEach(function (field) {
        var el = input(field);
        var error = el && el.parentElement.querySelector(".field-error");
        if (error) error.textContent = "";
        if (el) el.removeAttribute("aria-invalid");
      });
    }

    function setStatus(message) {
      if (!resultEl) return;
      resultEl.textContent = message || "";
      resultEl.hidden = !message;
    }

    function showUseButton() {
      if (useButton) useButton.hidden = !(lastEstimate && amount.value.replace(/[$,\s]/g, "") !== lastEstimate);
      // The buttons' row takes no room (and no grid gap) while both are hidden.
      var row = estimateButton.parentElement;
      if (row) row.hidden = estimateButton.hidden && (!useButton || useButton.hidden);
    }

    // Nothing to ask Krater yet, and nothing to complain about: a half-finished estimate is fine in a draft.
    function isUnfinished() {
      return !input("gpu").value || !input("hours").value;
    }

    function estimate() {
      if (isUnfinished()) {
        requestNumber += 1; // an answer still on its way is for what was there before
        lastEstimate = null;
        showUseButton();
        setStatus("");
        return;
      }
      var params = new URLSearchParams();
      params.append("csrf_token", csrfToken);
      FIELDS.forEach(function (field) {
        var el = input(field);
        params.append("estimator_" + field, el ? el.value : "");
      });
      var mine = ++requestNumber;
      fetch(estimateUrl, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: params,
      })
        .then(function (response) {
          return response.json().then(function (data) {
            return { ok: response.ok, data: data };
          });
        })
        .then(function (result) {
          if (mine !== requestNumber) return; // a newer estimate is on its way
          clearErrors();
          if (!result.ok) {
            var errors = (result.data && result.data.errors) || {};
            Object.keys(errors).forEach(function (key) {
              var field = key.replace(/^estimator_/, "");
              // Only complain about fields the team has filled in; a half-finished estimator is fine.
              var el = input(field);
              if (el && (el.value || field === "rate" || field === "gpu_other")) {
                var error = errorFor(field);
                if (error) error.textContent = errors[key];
              }
            });
            setStatus("");
            lastEstimate = null;
            showUseButton();
            return;
          }
          var totalCents = Math.round(parseFloat(result.data.total_dollars) * 100) + baseCents;
          lastEstimate = (totalCents / 100).toFixed(2);
          setStatus("Estimate: " + result.data.summary);
          if (amountFollows) amount.value = lastEstimate;
          showUseButton();
        })
        .catch(function () {
          if (mine !== requestNumber) return;
          setStatus("Couldn't reach Krater's prices. Use the Estimate button instead.");
          estimateButton.type = "submit";
          estimateButton.hidden = false;
          fallback = true;
          showUseButton();
        });
    }

    function soon() {
      window.clearTimeout(timer);
      timer = window.setTimeout(estimate, 350);
    }

    FIELDS.forEach(function (field) {
      var el = input(field);
      if (!el) return;
      el.addEventListener(el.tagName === "SELECT" ? "change" : "input", soon);
    });

    // Partner compute has one price for a machine: nothing to choose about the rental, and no price of the team's own.
    var where = input("where");
    if (where) {
      where.addEventListener("change", function () {
        var partner = where.value === "partner";
        widget.querySelectorAll('[data-role="partner-only"]').forEach(function (el) { el.hidden = !partner; });
        widget.querySelectorAll('[data-role="rented-only"]').forEach(function (el) { el.hidden = partner; });
        var label = widget.querySelector('[data-role="gpu-label"]');
        if (label) label.textContent = label.getAttribute(partner ? "data-partner-text" : "data-rented-text");
      });
    }

    input("gpu").addEventListener("change", function () {
      var choice = input("gpu").value;
      if (otherFields) otherFields.hidden = choice !== "other";
      if (cpuFields) cpuFields.hidden = choice !== "cpu";
      // Without Krater's CPU price, the team's own (inside "Rental, your own price, margin") is needed.
      if (more && choice === "cpu" && !widget.hasAttribute("data-cpu-priced")) more.open = true;
      if (rateLabel) rateLabel.textContent = rateLabel.getAttribute(choice === "cpu" ? "data-cpu-text" : "data-gpu-text");
    });

    amount.addEventListener("input", function () {
      amountFollows = !amount.value;
      showUseButton();
    });

    estimateButton.type = "button";
    estimateButton.hidden = true;
    showUseButton();
    estimateButton.addEventListener("click", function (event) {
      if (fallback) return; // let it submit the form, as without JS
      event.preventDefault();
      window.clearTimeout(timer);
      estimate();
    });

    if (useButton) {
      useButton.addEventListener("click", function () {
        if (!lastEstimate) return;
        amount.value = lastEstimate;
        amountFollows = true;
        showUseButton();
      });
    }

    // Know the current estimate from the start, so "Use the estimate" can show for an amount saved earlier.
    if (!isUnfinished()) estimate();

  }

  function init() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-estimator]"), setUp);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
