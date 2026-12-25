/*
 * "Load it from a file": fills a text field with a text file from the member's computer, to look at before it is sent.
 * `<input type="file" data-text-file="the-field's-id">`, inside something `hidden` that this shows. Nothing is sent by
 * itself, and the file field has no name: the form posts the text.
 */
(function () {
  "use strict";

  var MAX_BYTES = 1024 * 1024;

  function setup(input) {
    var target = document.getElementById(input.getAttribute("data-text-file"));
    var note = document.createElement("p");
    note.className = "field-error";
    note.setAttribute("role", "alert");
    note.hidden = true;
    input.parentNode.appendChild(note);

    function say(text) {
      note.textContent = text;
      note.hidden = !text;
    }

    input.addEventListener("change", function () {
      var file = input.files[0];
      input.value = "";
      if (!file) return;
      say("");
      if (file.size > MAX_BYTES) {
        say(file.name + " is over 1 MB: too long for this field.");
        return;
      }
      file.arrayBuffer().then(function (bytes) {
        return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
      }).then(function (text) {
        target.value = text;
        target.dispatchEvent(new Event("input", { bubbles: true }));
        target.dispatchEvent(new Event("change", { bubbles: true }));
        target.focus();
      }).catch(function () {
        say("Krater can't read " + file.name + " as UTF-8 text.");
      });
    });
    input.closest("[hidden]").hidden = false;
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-text-file]"), setup);
})();
