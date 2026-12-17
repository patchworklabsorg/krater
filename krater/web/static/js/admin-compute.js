/*
 * The project page's "Compute requested" card (krater/web/templates/projects/_admin_edits.html): shows the GPU count
 * for a GPU machine, and the cores, RAM and instances for CPU only, as the Machine choice says. Progressive
 * enhancement only: without this every field shows, and the server checks the ones the machine needs
 * (krater.services.compute_requests). CSP forbids inline handlers, hence this file.
 */
(function () {
  "use strict";

  function setUp(fieldset) {
    var machine = fieldset.querySelector('[data-role="machine"]');
    if (!machine) return;
    var teamCpu = fieldset.getAttribute("data-team-cpu") === "yes";
    var cpuValue = fieldset.getAttribute("data-cpu-value");
    function update() {
      var cpu = machine.value === cpuValue || (machine.value === "" && teamCpu);
      fieldset.querySelectorAll("[data-machine]").forEach(function (group) {
        group.hidden = group.getAttribute("data-machine") !== (cpu ? "cpu" : "gpu");
      });
    }
    machine.addEventListener("change", update);
    update();
  }

  function init() {
    document.querySelectorAll('[data-role="compute-ask"]').forEach(setUp);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
