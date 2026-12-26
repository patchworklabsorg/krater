/*
 * Uploads files and folders to a project's inputs from the browser (krater/web/routers/inputs.py): on the project's
 * Inputs page, and the job form's folder of code (code-folder.js) through `window.kraterInputs.upload`.
 *
 *   1. Every name and every small file is checked first (private-keys.js), so nothing is sent from a folder that would
 *      be refused half-way.
 *   2. GET <url>/stored: files already there at the same size are skipped, which is also how an interrupted upload goes
 *      on: choose the same folder again. Not with `replace`: a file can change and keep its size.
 *   3. POST <url>/begin with a batch of names and sizes: a presigned address for each file, or one for each 64 MB part.
 *      In batches because the addresses last an hour, and because Krater takes 120 posts a minute from one person.
 *   4. PUT straight to the object storage, another origin (docs/dev/storage.md, "CORS").
 *   5. POST <url>/complete with the ETags, for a file in parts.
 */
(function (root) {
  "use strict";

  var AT_ONCE = 4;
  var TRIES = 4;
  var BATCH_FILES = 200;
  var BATCH_BYTES = 1024 * 1024 * 1024;

  // `signal`, where there is one, ends the wait.
  function wait(ms, signal) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
      if (signal) signal.addEventListener("abort", resolve);
    });
  }

  function failure(message, kind) {
    var error = new Error(message);
    error.kind = kind; // "final": trying again won't help. "expired": the address ran out.
    return error;
  }

  // Again after an outage, never after an answer that says no.
  function again(attempt, tries, signal) {
    return attempt().catch(function (error) {
      if (error.kind || tries <= 1) throw error;
      return wait(error.wait || 2000 * (TRIES - tries + 1), signal).then(function () {
        if (signal && signal.aborted) throw failure("Stopped.", "final"); // the page shows what failed first
        return again(attempt, tries - 1, signal);
      });
    });
  }

  function json(url, options) {
    return again(function () {
      // Signed out, the answer is a redirect to Weave, which a script can't follow.
      return fetch(url, Object.assign({ redirect: "manual" }, options)).then(function (response) {
        if (response.type === "opaqueredirect" || (response.status >= 300 && response.status < 400)) {
          throw failure("You're signed out. Load the page again, sign in, and choose the same files.", "final");
        }
        return response.json().catch(function () { return {}; }).then(function (data) {
          if (response.ok) return data;
          var message = data.error || (typeof data.detail === "string" && data.detail) || "Krater didn't answer (" + response.status + "). Load the page again.";
          var error = response.status >= 500 || response.status === 429 ? new Error(message) : failure(message, "final");
          if (response.status === 429) error.wait = 1000 * (Number(response.headers.get("Retry-After")) || 5) + 1000;
          throw error;
        });
      }, function () {
        throw new Error("The connection to Krater failed.");
      });
    }, TRIES);
  }

  function put(url, blob, signal) {
    return again(function () {
      return fetch(url, { method: "PUT", body: blob, credentials: "omit", signal: signal }).then(function (response) {
        if (response.ok) return response.headers.get("ETag");
        var message = "The storage refused the file (" + response.status + ").";
        if (response.status === 403) throw failure(message, "expired");
        throw response.status >= 500 || response.status === 429 ? new Error(message) : failure(message, "final");
      }, function () {
        if (signal.aborted) throw failure("Stopped.", "final");
        throw new Error("The connection to the storage failed, or the file changed on this computer.");
      });
    }, TRIES, signal);
  }

  // `action(item, signal)` on each of `items`, a few at a time. Stops at the first that fails, and waits until those
  // under way have stopped too: what they say must not come after the error.
  function pool(items, action) {
    var next = 0;
    var failed = null;
    var stop = new AbortController();
    function worker() {
      if (failed || next >= items.length) return Promise.resolve();
      return action(items[next++], stop.signal).then(worker, function (error) {
        failed = failed || error;
        stop.abort();
      });
    }
    var workers = [];
    for (var i = 0; i < AT_ONCE; i++) workers.push(worker());
    return Promise.all(workers).then(function () { if (failed) throw failed; });
  }

  function size(bytes) {
    var units = ["B", "KB", "MB", "GB"];
    var at = 0;
    while (bytes >= 1024 && at < 3) {
      bytes /= 1024;
      at += 1;
    }
    return (at ? bytes.toFixed(1) : bytes) + " " + units[at];
  }

  function count(number, what) {
    return number.toLocaleString("en-US") + " " + what + (number === 1 ? "" : "s");
  }

  function list(names) {
    return names.slice(0, 5).join(", ") + (names.length > 5 ? " and " + (names.length - 5) + " more" : "");
  }

  function usable(name, pattern) {
    var bad = name.split("/").some(function (part) { return part === "" || part === "." || part === ".."; });
    return pattern.test(name) && !bad && name === name.trim();
  }

  function refuseKeys(files, say) {
    var found = [];
    var checked = 0;
    return files.reduce(function (before, each) {
      return before.then(function () {
        return root.kraterPrivateKeys.inFile(each.file);
      }).then(function (holds) {
        if (holds) found.push(each.name);
        checked += 1;
        if (checked % 100 === 0) say("Looking for private keys: " + checked + " of " + files.length + " files.");
      }, function () {
        throw failure("This browser can't read " + each.name + ". Choose the files again.", "final");
      });
    }, Promise.resolve()).then(function () {
      if (!found.length) return;
      throw failure(
        "Nothing was uploaded: there's a private key in " + list(found) + ". Any job of the project's team could " +
          "read it. Move it out of the folder, and use the project's secrets if the job needs a key. If it's only " +
          "a test key, tick the box to upload it anyway.",
        "final"
      );
    });
  }

  // options: url, token, pattern (of a usable name), files ([{name, file}]), allowKeys, replace, say(text), progress(percent).
  // Gives {sent, skipped, bytes}, or an error with a message for the member.
  function upload(options) {
    var say = options.say || function () {};
    var progress = options.progress || function () {};
    var pattern = new RegExp(options.pattern);
    var sent = 0;
    var doneBytes = 0;
    var totalBytes = 0;
    var todo = [];

    function post(path, fields) {
      var body = new URLSearchParams(fields);
      body.append("csrf_token", options.token);
      return json(options.url + path, { method: "POST", body: body });
    }

    function show() {
      var percent = totalBytes ? Math.floor((100 * doneBytes) / totalBytes) : 100;
      progress(percent);
      say("Uploading: " + sent + " of " + count(todo.length, "file") + ", " + percent + "% of " + size(totalBytes) +
        ". Keep this page open.");
    }

    // Every request of a batch, small files and parts of big ones alike. Gives the files whose addresses ran out.
    function sendBatch(batch) {
      return post("/begin", {
        files: JSON.stringify(batch.map(function (each) { return { name: each.name, size: each.file.size }; }))
      }).then(function (answer) {
        var expired = [];
        var pieces = [];
        answer.uploads.forEach(function (given, index) {
          var each = batch[index];
          if (given.error) throw failure(each.name + ": " + given.error, "final");
          var urls = given.parts || [given.url];
          var state = { each: each, given: given, etags: [], left: urls.length, bytes: 0 };
          urls.forEach(function (url, part) { pieces.push({ state: state, url: url, part: part }); });
        });
        show();
        return pool(pieces, function (piece, signal) {
          var state = piece.state;
          if (state.expired) return Promise.resolve();
          var file = state.each.file;
          var bytes = state.given.part_bytes || file.size;
          var blob = file.slice(piece.part * bytes, Math.min(file.size, (piece.part + 1) * bytes));
          return put(piece.url, blob, signal).then(function (etag) {
            if (state.expired) return; // sent again with the rest of its file
            state.etags[piece.part] = etag;
            state.left -= 1;
            state.bytes += blob.size;
            doneBytes += blob.size;
            show();
            if (state.left) return;
            var finish = Promise.resolve();
            if (state.given.parts) {
              if (state.etags.some(function (one) { return !one; })) {
                throw failure("The storage's answer has no ETag that the browser may read. Tell a Krater admin.", "final");
              }
              finish = post("/complete", {
                name: state.each.name, upload_id: state.given.upload_id, etags: JSON.stringify(state.etags)
              });
            }
            return finish.then(function () {
              sent += 1;
              show();
            });
          }).catch(function (error) {
            if (error.kind === "expired" && state.expired) return; // another part of it found out first
            if (error.kind !== "expired" || state.each.again) throw error;
            state.expired = true;
            state.each.again = true;
            doneBytes -= state.bytes;
            expired.push(state.each);
          });
        }).then(function () { return expired; });
      });
    }

    function batches() {
      if (!todo.queue.length) return Promise.resolve();
      var batch = [];
      var bytes = 0;
      while (todo.queue.length && batch.length < BATCH_FILES && (!batch.length || bytes + todo.queue[0].file.size <= BATCH_BYTES)) {
        bytes += todo.queue[0].file.size;
        batch.push(todo.queue.shift());
      }
      return sendBatch(batch).then(function (expired) {
        todo.queue = expired.concat(todo.queue);
        return batches();
      });
    }

    return Promise.resolve().then(function () {
      var bad = options.files.filter(function (each) { return !usable(each.name, pattern); });
      if (bad.length) {
        throw failure(
          "Nothing was uploaded. Krater can't store " + list(bad.map(function (each) { return each.name; })) +
            ". Use letters without accents, digits, spaces and . _ - = + , @ ~ in names.",
          "final"
        );
      }
      say("Looking at what is there already…");
      return json(options.url + "/stored", { headers: { Accept: "application/json" } });
    }).then(function (answer) {
      todo = options.files.filter(function (each) {
        return options.replace || answer.files[each.name] !== each.file.size;
      });
      todo.queue = todo.slice();
      totalBytes = todo.reduce(function (sum, each) { return sum + each.file.size; }, 0);
      return options.allowKeys ? null : refuseKeys(todo, say);
    }).then(batches).then(function () {
      return { sent: sent, skipped: options.files.length - todo.length, bytes: totalBytes };
    }).catch(function (error) {
      if (sent) {
        error.message += " " + count(sent, "file") + " of " + todo.length + " arrived. Choose the same ones again" +
          (options.replace ? "." : " to go on: Krater skips what is there.");
      }
      throw error;
    });
  }

  // The chosen files with the names they get. A folder keeps its own name, unless `as` gives another one.
  function named(files, folder, as) {
    var one = as.replace(/^\/+|\/+$/g, "");
    var found = files.map(function (file) { return { name: one || file.name, file: file }; });
    return found.concat(folder.map(function (file) {
      var path = file.webkitRelativePath || file.name;
      return { name: one ? one + path.slice(path.indexOf("/")) : path, file: file };
    }));
  }

  function setup(widget) {
    function part(role) { return widget.querySelector('[data-role="' + role + '"]'); }
    var files = part("files");
    var folder = part("folder");
    var send = part("send");
    var status = part("status");
    var bar = part("progress");
    var sending = false;

    function say(message, isError) {
      status.textContent = message;
      status.classList.toggle("field-error", !!isError);
      status.classList.toggle("field-hint", !isError);
    }

    // The list below as it is now, with what this page says left alone.
    function refresh() {
      return fetch(window.location.href, { headers: { Accept: "text/html" } })
        .then(function (response) { return response.text(); })
        .then(function (html) {
          var fresh = new DOMParser().parseFromString(html, "text/html").querySelector('[data-role="input-list"]');
          var old = document.querySelector('[data-role="input-list"]');
          if (fresh && old) old.replaceWith(document.importNode(fresh, true));
        })
        .catch(function () {});
    }

    send.addEventListener("click", function () {
      var chosen = Array.from(files.files);
      var inFolder = Array.from(folder.files);
      var as = part("as").value.trim();
      if (!chosen.length && !inFolder.length) {
        say(folder.value ? "That folder has no files." : "Choose files or a folder first.", true);
        return;
      }
      if (as && (chosen.length > 1 || (chosen.length && inFolder.length))) {
        say("Another name is for one file or one folder. Choose only that, or leave the name blank.", true);
        return;
      }
      sending = true;
      send.disabled = true;
      bar.hidden = false;
      bar.value = 0;
      upload({
        url: widget.getAttribute("data-url"),
        token: widget.getAttribute("data-csrf-token"),
        pattern: widget.getAttribute("data-name-pattern"),
        files: named(chosen, inFolder, as),
        allowKeys: part("allow-keys").checked,
        replace: part("replace").checked,
        say: say,
        progress: function (percent) { bar.value = percent; }
      }).then(function (done) {
        say((done.sent ? "Uploaded " + count(done.sent, "file") + " (" + size(done.bytes) + ")." : "") +
          (done.skipped ? " " + count(done.skipped, "file") + " already there at the same size, skipped." : ""));
        files.value = folder.value = part("as").value = "";
        part("allow-keys").checked = part("replace").checked = false;
      }, function (error) {
        say(error.message, true);
      }).then(function () {
        sending = false;
        send.disabled = false;
        bar.hidden = true;
        return refresh();
      });
    });

    window.addEventListener("beforeunload", function (event) {
      if (sending) event.preventDefault();
    });

    if (!("webkitdirectory" in folder)) folder.closest(".field").hidden = true; // most phones
    part("controls").hidden = false;
  }

  root.kraterInputs = { upload: upload, named: named, size: size, count: count };
  if (typeof document !== "undefined") {
    Array.prototype.forEach.call(document.querySelectorAll("[data-input-upload]"), setup);
  }
})(typeof window === "undefined" ? globalThis : window);
