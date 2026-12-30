/*
 * Ticking files to delete on a job's files page (compute/job_files.html, `[data-file-select]`): a box that ticks
 * everything in the folder, shift-click to tick every box between the last one clicked and this one, and a line that
 * says how many files and how much is ticked. The button stays off until something is ticked.
 *
 * Nothing depends on it: without JavaScript the boxes post as they are, and the server checks everything.
 */
(function () {
  "use strict";

  // As krater/sizes.py `format_size`: 812 bytes, 3.4 KB, 70.0 MB, 1.2 GB.
  function size(bytes) {
    if (bytes < 1024) return bytes === 1 ? "1 byte" : bytes + " bytes";
    var units = ["KB", "MB", "GB"];
    for (var i = 0; i < units.length; i++) {
      bytes /= 1024;
      if (bytes < 1024 || i === units.length - 1) return bytes.toFixed(1) + " " + units[i];
    }
    return "";
  }

  function setUp(form) {
    var all = form.querySelector("[data-role=all]");
    var summary = form.querySelector("[data-role=summary]");
    var button = form.querySelector("[data-role=delete]");
    var boxes = Array.prototype.slice.call(form.querySelectorAll("input[name=paths]"));
    var usable = boxes.filter(function (box) { return !box.disabled; });
    var last = null;

    function update() {
      var ticked = usable.filter(function (box) { return box.checked; });
      var files = 0;
      var bytes = 0;
      ticked.forEach(function (box) {
        files += Number(box.getAttribute("data-files")) || 0;
        bytes += Number(box.getAttribute("data-bytes")) || 0;
      });
      if (!ticked.length) {
        summary.textContent = "Tick files or folders to delete them.";
      } else {
        summary.textContent =
          files.toLocaleString() + (files === 1 ? " file" : " files") + " ticked (" + size(bytes) + ").";
      }
      button.disabled = !ticked.length;
      if (all) {
        all.checked = ticked.length > 0 && ticked.length === usable.length;
        all.indeterminate = ticked.length > 0 && ticked.length < usable.length;
      }
    }

    if (all && usable.length) {
      all.hidden = false;
      all.addEventListener("change", function () {
        usable.forEach(function (box) { box.checked = all.checked; });
        last = null;
        update();
      });
    }

    usable.forEach(function (box) {
      box.addEventListener("click", function (event) {
        if (event.shiftKey && last && last !== box) {
          var from = usable.indexOf(last);
          var to = usable.indexOf(box);
          var lo = Math.min(from, to);
          var hi = Math.max(from, to);
          for (var i = lo; i <= hi; i++) usable[i].checked = box.checked;
        }
        last = box;
        update();
      });
    });

    update();
  }

  document.querySelectorAll("[data-file-select]").forEach(setUp);
})();
