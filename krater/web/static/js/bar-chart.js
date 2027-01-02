/*
 * The bar charts' hover layer (krater/web/charts.py draws the charts themselves, server-side): a tooltip with the day
 * or month and its value. Progressive enhancement: the page has the same numbers in a table without this.
 */
(function () {
  "use strict";

  function init(wrap) {
    var svg = wrap.querySelector("svg.chart");
    var tip = wrap.querySelector(".chart-tooltip");
    if (!svg || !tip) return;

    function show(event) {
      var slot = event.target.closest(".chart__slot");
      if (!slot) return hide();
      tip.textContent = "";
      [slot.dataset.label, slot.dataset.value].forEach(function (text, i) {
        var row = document.createElement("div");
        if (i === 0) row.className = "chart-tooltip__title";
        row.textContent = text;
        tip.appendChild(row);
      });
      tip.hidden = false;
      var width = svg.getBoundingClientRect().width;
      var x = (parseFloat(slot.dataset.x) / svg.viewBox.baseVal.width) * width;
      tip.style.left = Math.max(Math.min(x - tip.offsetWidth / 2, width - tip.offsetWidth), 0) + "px";
    }

    function hide() {
      tip.hidden = true;
    }

    svg.addEventListener("pointermove", show);
    svg.addEventListener("pointerdown", show);
    svg.addEventListener("pointerleave", hide);
  }

  function start() {
    document.querySelectorAll('[data-role="bar-chart"]').forEach(init);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
