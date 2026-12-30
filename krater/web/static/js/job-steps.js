/*
 * The new-job form one step at a time: what to run, the machine, the price, then a summary to check before it is
 * queued. Progressive enhancement only: the server gets the same fields as from the whole form, which is what shows
 * without this, or after "Show the whole form" (remembered in this browser). A form that comes back with errors opens
 * at the first of them, and one that arrives filled in (run again, the starter job, an estimate) at the summary.
 */
(function () {
  "use strict";

  var WHOLE = "krater-whole-job-form";

  function remembered(value) {
    try {
      if (value === undefined) return window.localStorage.getItem(WHOLE) === "1";
      if (value) window.localStorage.setItem(WHOLE, "1");
      else window.localStorage.removeItem(WHOLE);
    } catch (err) {
      // Storage blocked: the choice holds for this page.
    }
    return Boolean(value);
  }

  function make(tag, className, text) {
    var el = document.createElement(tag);
    if (className) el.className = className;
    if (text) el.textContent = text;
    return el;
  }

  function button(className, text, action) {
    var el = make("button", className, text);
    el.type = "button";
    el.addEventListener("click", action);
    return el;
  }

  // Shown by the form's own choices, whichever step is open: a box's command or the other order's price isn't.
  function applies(el) {
    var hidden = el.closest("[data-kind][hidden], [data-machine][hidden], [data-order][hidden], [data-needs][hidden]");
    return !hidden && !el.disabled;
  }

  function start(form) {
    var names = [];
    form.querySelectorAll("[data-step]").forEach(function (part) {
      if (names.indexOf(part.dataset.step) < 0) names.push(part.dataset.step);
    });
    var last = names.length - 1;
    var current = 0;
    var whole = remembered();
    var bar = make("ol", "steps");
    var tabs = names.map(function (name, index) {
      var item = make("li");
      var tab = button("steps__step", name, function () { go(index); });
      item.appendChild(tab);
      bar.appendChild(item);
      return tab;
    });
    var toggle = button("link-button steps__toggle", "", function () {
      whole = remembered(!whole);
      show();
    });
    var row = make("div", "action-row");
    var back = button("button", "Back", function () { go(current - 1); });
    var next = button("button button--primary", "Next", function () { go(current + 1); });
    row.appendChild(back);
    row.appendChild(next);
    form.insertBefore(bar, form.firstChild);
    form.appendChild(row);
    form.appendChild(toggle);

    function value(name) {
      var el = form.elements[name];
      return el && el.value && !el.disabled ? el.value.trim() : "";
    }

    function checked(name) {
      return Array.prototype.filter.call(form.querySelectorAll('[name="' + name + '"]'), function (el) {
        return el.checked && applies(el);
      }).map(function (el) { return el.value; });
    }

    // The name of what a list has chosen ("" for its first, empty choice, or when the form doesn't offer the list).
    function chosen(name) {
      var el = form.elements[name];
      return el && el.value && applies(el) ? el.options[el.selectedIndex].text.trim() : "";
    }

    // Where it runs, when the form asks.
    function provider() {
      var all = form.querySelectorAll('input[type="radio"][name="provider"]');
      var el = Array.prototype.filter.call(all, function (each) { return each.checked; })[0];
      return all.length > 1 && el ? el.closest("label").textContent.trim().replace(/\s+/g, " ") : "";
    }

    // The price of a provider with one price for any machine ("" for the others).
    function fixedPrice() {
      var el = Array.prototype.filter.call(form.querySelectorAll('[data-role="fixed-price"]'), applies)[0];
      if (!el) return "";
      return el.textContent.trim() + (Number(value("machines")) > 1 ? " for each machine" : " for the machine");
    }

    function minutes(name) {
      var count = Number(value(name));
      if (!count) return value(name);
      return count % 60 ? count + " min" : count / 60 + " h";
    }

    // Under a field of minutes, what a longer time comes to: "That's 8 h." for 480.
    function longer() {
      form.querySelectorAll("[data-minutes-of]").forEach(function (hint) {
        var count = Number(form.querySelector('[name="' + hint.dataset.minutesOf + '"]').value);
        var parts = [[Math.floor(count / 1440), "d"], [Math.floor(count / 60) % 24, "h"], [count % 60, "min"]];
        hint.hidden = !(count > 60 && count % 1 === 0);
        hint.textContent = hint.hidden ? "" : "That's " + parts.filter(function (part) { return part[0]; })
          .map(function (part) { return part.join(" "); }).join(" ") + ".";
      });
    }

    // An amount as people write one: $0.50 for 0.5, but $0.125 as it is.
    function dollars(text) {
      var amount = Number(text);
      return "$" + (!text ? "?" : isNaN(amount) || /\.\d{3}/.test(text) ? text : amount.toFixed(2));
    }

    // The most that the machines of all these jobs can cost, or "" while that isn't known. Not for a box, which costs
    // its disk after it stops too, nor for a fixed price, which has a hint of its own.
    function mostCost(price, runMinutes, count) {
      var each = Number(price) * runMinutes / 60;
      if (!(each > 0)) return "";
      var cap = Number(value("max_spend"));
      if (cap > 0) each = Math.min(each, cap);
      return dollars((Math.ceil(each * count * 100 - 1e-6) / 100).toFixed(2)) + (count > 1 ? " for all of them" : "") +
        ", and data transfer on top";
    }

    // Copies and a sweep: how many jobs the form queues (krater/services/sweeps.py counts them again).
    function jobs() {
      var count = Number(value("copies")) || 1;
      value("sweep").split("\n").forEach(function (line) {
        var text = line.slice(line.indexOf("=") + 1);
        var values = null;
        try {
          values = JSON.parse(text);
        } catch (err) { /* no list */ }
        if (!Array.isArray(values)) values = text.split(",").filter(function (each) { return each.trim(); });
        if (line.trim()) count *= values.length || 1;
      });
      return count;
    }

    function summary() {
      var list = form.querySelector('[data-role="job-summary"]');
      var box = value("kind") === "box";
      var cpu = checked("machine")[0] === "cpu"; // not `value`, which also reads a choice that is hidden
      var gpus = checked("gpu").concat(value("gpu_other").split(",").map(function (name) { return name.trim(); }).filter(Boolean)).join(" or ") || (value("min_vram") && "any GPU with " + value("min_vram") + " GB or more");
      var smoke = checked("smoke").length;
      var several = Number(value("machines")) || 1;
      var range = checked("order")[0] === "range";
      var own = Array.prototype.map.call(form.querySelectorAll('[name="command_machine"]'), function (el) {
        return applies(el) ? el.value.trim() : "";
      }).filter(Boolean);
      var facts = [
        [box ? "Box" : "Job", value("name") || (box ? "Numbered, such as box-1" : "Named after the program that it runs")],
        // A definition file or a SIF runs instead of the image.
        ["Image", chosen("definition") || chosen("sif") ? "" : value("image")],
        ["Definition file", chosen("definition")],
        ["SIF", chosen("sif")],
        ["Runs", box ? "" : value("command")],
        ["In the folder", box || !value("code") ? "" : value("code") === "not-uploaded" ? "not uploaded yet" : "code/" + value("code") + "/"],
        ["Queues", box || jobs() < 2 ? "" : (smoke ? "the first of " : "") + jobs() + " jobs" +
          (value("sweep") ? ": " + value("sweep").split(/\s*\n\s*/).join("; ") : "")],
        ["Runs another command", own.length ? "machine " + own.join(", ") : ""],
        ["Where", provider()],
        [several > 1 ? several + " machines, each at least" : "Machine", (cpu ? value("cpu_cores") + " CPU cores" : (value("num_gpus") || "1") + " × " + (gpus || "?")) +
          (!cpu && value("cpu_cores") ? ", " + value("cpu_cores") + " CPU cores" : "") +
          (value("memory_gb") ? ", " + value("memory_gb") + " GB memory" : "") + ", " + value("disk_gb") + " GB disk"],
        ["Pays", fixedPrice() || (range
          ? "from " + dollars(value("target")) + ", never more than " + dollars(value("max"))
          : "at most " + dollars(value("limit"))) + " per hour, " +
          (checked("interruptible").length ? "interruptible" : "on demand")],
        ["Stops", smoke && !box ? "as a smoke test, after " + (value("smoke_minutes") || "a few") + " minutes" : "after " + minutes("max_runtime_minutes") +
          " of running" + (value("max_spend") ? ", or once it has cost $" + value("max_spend") : "")],
        ["Costs at most", box || fixedPrice() ? "" : mostCost(value(range ? "max" : "limit"),
          Number(smoke ? value("smoke_minutes") : value("max_runtime_minutes")), several * (smoke ? 1 : jobs()))],
        ["Starts from", value("checkpoints_from") && "the checkpoints of job " + value("checkpoints_from")],
        ["Inputs", value("inputs").split(/\s*\n\s*/).join(", ")]
      ];
      list.textContent = "";
      facts.forEach(function (fact) {
        if (!fact[1]) return;
        list.appendChild(make("dt", "", fact[0]));
        list.appendChild(make("dd", "", fact[1]));
      });
      list.hidden = false;
    }

    // Where a "one of these" field is filled in: in it, or in the first field it names.
    function firstOf(el) {
      var name = el.dataset.needsOne.split(" ")[0];
      return el.querySelector("input:not([type=hidden])") || form.querySelector('[name="' + name + '"]') || el;
    }

    // What a step still needs before the next one. Only the blanks: the server checks what the values mean.
    function missing(index) {
      var found = null;
      form.querySelectorAll(".field-error[data-blank]").forEach(function (el) { el.remove(); });
      form.querySelectorAll('[data-step="' + names[index] + '"] [data-needed]').forEach(function (el) {
        if (!applies(el)) return;
        var blank = el.dataset.needsOne
          ? !el.dataset.needsOne.split(" ").some(function (name) {
              var field = form.querySelector('[name="' + name + '"]');
              return field && (field.type === "checkbox" ? checked(name).length : value(name));
            })
          : !el.value.trim();
        if (!blank) return;
        var note = make("p", "field-error", el.dataset.needed);
        note.setAttribute("data-blank", "");
        note.setAttribute("role", "alert");
        (el.closest(".field") || el).appendChild(note);
        found = found || (el.dataset.needsOne ? firstOf(el) : el);
      });
      return found;
    }

    function go(index) {
      for (var step = current; step < index; step += 1) {
        var blank = missing(step);
        if (blank) {
          current = step;
          show();
          blank.focus();
          return;
        }
      }
      current = index;
      show();
      tabs[index].focus({ preventScroll: true });
      if (bar.getBoundingClientRect().top < 0) bar.scrollIntoView({ block: "center" });
    }

    function show() {
      form.querySelectorAll("[data-step]").forEach(function (part) {
        part.classList.toggle("form-step--off", !whole && part.dataset.step !== names[current]);
      });
      tabs.forEach(function (tab, index) {
        if (index === current) tab.setAttribute("aria-current", "step");
        else tab.removeAttribute("aria-current");
      });
      bar.hidden = whole;
      row.hidden = whole || current === last;
      back.hidden = current === 0;
      toggle.textContent = whole ? "Show one step at a time" : "Show the whole form";
      if (whole) form.querySelector('[data-role="job-summary"]').hidden = true;
      else if (current === last) summary();
    }

    // Enter in a field goes on to the next step; it would press "Queue it", which isn't on screen yet.
    form.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" || whole || current === last || event.target.tagName !== "INPUT") return;
      event.preventDefault();
      go(current + 1);
    });
    ["change", "krater:shown"].forEach(function (what) {
      form.addEventListener(what, function () { if (!whole && current === last) summary(); });
    });
    ["change", "input"].forEach(function (what) { form.addEventListener(what, longer); });
    longer();
    // Filled in: its "missing" note goes at once. The GPU one stands apart from the memory field that answers it too.
    form.addEventListener("input", function (event) {
      var field = event.target.name === "min_vram" ? form.querySelector("[data-needs-one]") : event.target.closest(".field");
      if (field) field.querySelectorAll(".field-error[data-blank]").forEach(function (el) { el.remove(); });
    });

    var wrong = Array.prototype.filter.call(form.querySelectorAll(".field-error"), function (el) {
      return el.textContent.trim();
    })[0];
    if (wrong) current = Math.max(0, names.indexOf(wrong.closest("[data-step]").dataset.step));
    else if (form.dataset.start === "last") current = last;
    show();
  }

  // At once, not on DOMContentLoaded: forms.js scrolls to the first error, once only its step shows.
  var form = document.querySelector("form[data-steps]");
  if (form) start(form);
})();
