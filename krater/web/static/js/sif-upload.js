/*
 * Uploads a SIF from the browser, on the job form and on the project's page for uploaded SIFs
 * (krater/web/routers/sifs.py, docs/compute/sif-uploads.md).
 *
 *   1. POST <url> with the name and size: the upload's id, and one presigned address for each part.
 *   2. PUT each part straight to the object storage, another origin (docs/dev/storage.md, "CORS"). Its ETag header
 *      says what was stored.
 *   3. POST <url>/<id>/complete with the ETags. Krater's worker then checks the file.
 *   4. GET <url>/<id> until the file is ready or refused.
 *
 * On the job form the file is chosen from the start, and stays chosen when it is refused: Krater then refuses the job
 * with the reason, and never runs it in the default image instead.
 *
 * What Krater sends back goes on the page as text only: the file's name and the errors can quote the file.
 */
(function () {
  "use strict";

  var AT_ONCE = 3;
  var TRIES = 4;
  var POLL_MS = 5000;

  function wait(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function refusal(message) {
    var error = new Error(message);
    error.final = true;
    return error;
  }

  function refused(upload) {
    return refusal("Krater refused " + upload.name + ": " + (upload.error || "it gave no reason."));
  }

  // Again after an outage, never after an answer that says no.
  function again(attempt, tries) {
    return attempt().catch(function (error) {
      if (error.final || tries <= 1) throw error;
      return wait(2000 * (TRIES - tries + 1)).then(function () {
        return again(attempt, tries - 1);
      });
    });
  }

  function json(url, options) {
    return fetch(url, options).then(function (response) {
      return response
        .json()
        .catch(function () {
          return {};
        })
        .then(function (data) {
          if (response.ok) return data;
          var message = data.error || "Krater didn't answer (" + response.status + "). Load the page again.";
          throw response.status >= 500 ? new Error(message) : refusal(message);
        });
    });
  }

  function putPart(url, blob) {
    return fetch(url, { method: "PUT", body: blob, credentials: "omit" }).then(
      function (response) {
        if (!response.ok) throw new Error("The storage refused a part of the file (" + response.status + ").");
        var etag = response.headers.get("ETag");
        if (!etag) throw refusal("The storage's answer has no ETag that the browser may read. Tell a Krater admin.");
        return etag;
      },
      function () {
        throw new Error("The connection to the storage failed, or the file changed on this computer.");
      }
    );
  }

  function setup(widget) {
    var url = widget.getAttribute("data-url");
    var token = widget.getAttribute("data-csrf-token");
    var maxBytes = parseInt(widget.getAttribute("data-max-bytes"), 10);
    var select = document.getElementById(widget.getAttribute("data-select") || "");
    var input = widget.querySelector("[data-role=file]");
    var status = widget.querySelector("[data-role=status]");
    var as = widget.querySelector("[data-role=as]");
    var sending = false;

    function say(message, isError) {
      status.textContent = message;
      status.classList.toggle("field-error", !!isError);
      status.classList.toggle("field-hint", !isError);
    }

    function post(path, fields) {
      var body = new URLSearchParams(fields);
      body.append("csrf_token", token);
      return json(url + path, { method: "POST", body: body });
    }

    function sendParts(begun, file) {
      var etags = [];
      var next = 0;
      var done = 0;
      var stopped = false;

      function progress() {
        var percent = Math.floor((100 * done) / begun.parts.length);
        say("Uploading " + file.name + ": " + percent + "%. Keep this page open.");
      }

      function worker() {
        if (stopped || next >= begun.parts.length) return Promise.resolve();
        var at = next++;
        var part = file.slice(at * begun.part_bytes, (at + 1) * begun.part_bytes);
        return again(function () {
          return putPart(begun.parts[at], part);
        }, TRIES).then(
          function (etag) {
            etags[at] = etag;
            done += 1;
            if (!stopped) progress();
            return worker();
          },
          function (error) {
            stopped = true;
            throw error;
          }
        );
      }

      progress();
      var workers = [];
      for (var i = 0; i < AT_ONCE; i++) workers.push(worker());
      return Promise.all(workers).then(function () {
        return etags;
      });
    }

    function untilChecked(id) {
      return again(function () {
        return json(url + "/" + id, { headers: { Accept: "application/json" } });
      }, TRIES).then(function (upload) {
        if (upload.state === "ready") return upload;
        if (upload.state !== "uploaded") throw refused(upload);
        return wait(POLL_MS).then(function () {
          return untilChecked(id);
        });
      });
    }

    // The file's option in the job form, with no upload's id yet: Krater refuses a job with this value.
    function choose(file) {
      var option = document.createElement("option");
      option.value = "not-uploaded";
      option.textContent = file.name + ", not uploaded yet";
      if (select) {
        select.appendChild(option);
        option.selected = true;
      }
      return option;
    }

    function use(upload, option) {
      if (!select) {
        window.location.reload();
        return;
      }
      option.textContent = upload.name + " (" + upload.sha256.slice(0, 12) + ")";
      say(upload.name + " is ready" + (option.selected ? ", and this job uses it." : "."));
    }

    // What was sent counts in the quota until the upload's time is over, so an unfinished upload is deleted. One that
    // Krater did finish, although its answer got lost, goes on. Krater itself looks which of the two it is.
    function afterFailure(id, error) {
      return again(function () {
        return post("/" + id + "/delete", { unfinished: "true" });
      }, TRIES).then(
        function (upload) {
          if (upload.state === "uploaded" || upload.state === "ready") return;
          throw upload.state === "failed" ? refused(upload) : error;
        },
        function () {
          throw new Error(
            error.message + " Krater can't say whether it has the whole file, so it keeps upload " + id +
              ". Look at the project's uploaded SIFs later."
          );
        }
      );
    }

    input.addEventListener("change", function () {
      var file = input.files[0];
      if (!file) return;
      input.value = "";
      var option = choose(file);
      if (file.size > maxBytes) {
        say("This file is over " + Math.floor(maxBytes / Math.pow(1024, 3)) + " GB.", true);
        return;
      }
      input.disabled = true;
      sending = true;
      say("Starting…");
      var id = null;
      post("", { name: (as && as.value.trim()) || file.name, size: file.size })
        .then(function (begun) {
          if (as) as.value = "";
          id = option.value = begun.id;
          option.textContent = begun.name + ", not checked yet";
          return sendParts(begun, file);
        })
        .then(function (etags) {
          var fields = etags.map(function (etag) {
            return ["etag", etag];
          });
          return again(function () {
            return post("/" + id + "/complete", fields);
          }, TRIES);
        })
        .catch(function (error) {
          if (!id) throw error;
          return afterFailure(id, error);
        })
        .then(function () {
          // From here on the page isn't needed any more.
          sending = false;
          say("Uploaded. Krater is checking the file, which can take several minutes.");
          return untilChecked(id);
        })
        .then(function (upload) {
          use(upload, option);
        })
        .catch(function (error) {
          option.textContent = file.name + ", which isn't ready";
          say(error.message, true);
        })
        .then(function () {
          sending = false;
          input.disabled = false;
        });
    });

    window.addEventListener("beforeunload", function (event) {
      if (sending) event.preventDefault();
    });

    widget.querySelector("[data-role=controls]").hidden = false;
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-sif-upload]"), setup);
})();
