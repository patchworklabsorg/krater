/*
 * The job form's folder of code: uploads it as the project input `code/<hash>/` and names it in the form's hidden
 * field, which the server wraps the command with (krater/services/code_folders.py).
 *
 * It takes the same files as `krater submit --code` (cli/src/krater_cli/code.py), in the same order, so that a folder
 * has the same hash from either: one that is stored already isn't sent again. tests/web/test_code_folder_js.py runs
 * both on one folder.
 */
(function (root) {
  "use strict";

  var SKIP_DIRS = [
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env", "node_modules", ".ipynb_checkpoints", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", "krater-local", "checkpoints", "outputs", "wandb"
  ];
  // Passwords and API keys, which the whole team could read. Not a template such as `.env.example`.
  var ENV_FILE = /^(?:\.env(?:rc)?(?:\.(?!(?:example|sample|template|dist)$).+)?|.+\.env)$/i;
  var MAX_BYTES = 100 * 1024 * 1024;
  var MAX_FILES = 5000;
  var BUILDS_CODE = /load_inline|cpp_extension|_compile_kernel|\bnvrtc\b|CUDAExtension/;
  var BUILDS_PACKAGES = ["flash-attn", "flash_attn", "deepspeed", "apex", "mamba-ssm", "causal-conv1d", "xformers"];

  // A folder's own files first, then its folders, each by name.
  function order(a, b) {
    var left = a.name.split("/");
    var right = b.name.split("/");
    var at = 0;
    while (left[at] === right[at] && at < left.length - 1 && at < right.length - 1) at += 1;
    var leftIsFile = at === left.length - 1;
    var rightIsFile = at === right.length - 1;
    if (leftIsFile !== rightIsFile) return leftIsFile ? -1 : 1;
    return left[at] < right[at] ? -1 : left[at] > right[at] ? 1 : 0;
  }

  // The files that count, by their path inside the folder, and in `envFiles` those left out as secrets. Throws what the member should read.
  function collect(files) {
    var envFiles = [];
    var found = files.map(function (file) {
      var path = file.webkitRelativePath;
      return { name: path.slice(path.indexOf("/") + 1), file: file };
    }).filter(function (each) {
      var parts = each.name.split("/");
      var name = parts.pop();
      if (/\.py[co]$/.test(name) || parts.some(function (part) { return SKIP_DIRS.indexOf(part) >= 0; })) return false;
      if (ENV_FILE.test(name)) envFiles.push(each.name);
      return !ENV_FILE.test(name);
    }).sort(order);
    var bytes = found.reduce(function (sum, each) { return sum + each.file.size; }, 0);
    if (found.length > MAX_FILES || bytes > MAX_BYTES) {
      throw new Error("This folder is more than 5,000 files or 100 MB: that's data, not code. Upload the data to the " +
        "project's inputs, and choose a folder with only the code.");
    }
    if (!found.length) throw new Error("This folder has no files to send.");
    found.envFiles = envFiles.sort();
    return found;
  }

  function digest(found) {
    var encoder = new TextEncoder();
    var zero = new Uint8Array(1);
    var pieces = [];
    found.forEach(function (each) { pieces.push(encoder.encode(each.name), zero, each.file, zero); });
    return new Blob(pieces).arrayBuffer().then(function (bytes) {
      return root.crypto.subtle.digest("SHA-256", bytes);
    }).then(function (hash) {
      return Array.from(new Uint8Array(hash)).map(function (byte) {
        return byte.toString(16).padStart(2, "0");
      }).join("").slice(0, 16);
    });
  }

  // What in the folder compiles CUDA code on the machine, which needs an image with the CUDA toolkit.
  function buildsCuda(found) {
    return found.reduce(function (before, each) {
      return before.then(function (hits) {
        if (each.name.slice(-3) === ".cu") return hits.concat(each.name);
        if (each.name !== "requirements.txt" && !/\.(py|cpp)$/.test(each.name)) return hits;
        return each.file.slice(0, 2000000).text().then(function (text) {
          if (each.name === "requirements.txt") {
            return hits.concat(BUILDS_PACKAGES.filter(function (name) {
              return new RegExp("^\\s*" + name + "\\b", "im").test(text);
            }).map(function (name) { return name + " in requirements.txt"; }));
          }
          var hit = BUILDS_CODE.exec(text);
          return hit ? hits.concat(hit[0] + " in " + each.name) : hits;
        });
      });
    }, Promise.resolve([]));
  }

  function setup(widget) {
    function part(role) { return widget.querySelector('[data-role="' + role + '"]'); }
    var form = widget.closest("form");
    var folder = part("folder");
    var code = part("code");
    var status = part("status");
    var keys = part("keys");
    var clear = part("clear");
    var busy = false;

    function say(message, isError) {
      status.textContent = message;
      status.classList.toggle("field-error", !!isError);
      status.classList.toggle("field-hint", !isError);
    }

    function changed() { code.dispatchEvent(new Event("change", { bubbles: true })); }

    function send() {
      var files = Array.from(folder.files);
      if (!files.length || busy) return;
      var kept = { found: null, hash: null };
      busy = true;
      folder.disabled = true;
      code.value = "not-uploaded"; // until the last file is stored: the server refuses it
      clear.hidden = false;
      say("Reading the folder…");
      Promise.resolve().then(function () {
        kept.found = collect(files);
        return digest(kept.found);
      }).then(function (hash) {
        kept.hash = hash;
        return root.kraterInputs.upload({
          url: widget.getAttribute("data-url"),
          token: widget.getAttribute("data-csrf-token"),
          pattern: widget.getAttribute("data-name-pattern"),
          files: kept.found.map(function (each) { return { name: "code/" + hash + "/" + each.name, file: each.file }; }),
          allowKeys: part("allow-keys").checked,
          say: say
        });
      }).then(function () {
        return buildsCuda(kept.found);
      }).then(function (builds) {
        code.value = kept.hash;
        var image = form.elements.image ? form.elements.image.value : "";
        say("Uploaded: " + root.kraterInputs.count(kept.found.length, "file") + " as code/" + kept.hash +
          "/. The job runs in this folder." + (builds.length && image.split("/").pop().indexOf("devel") < 0
            ? " Check the image: this code builds CUDA code on the machine (" + builds.slice(0, 3).join(", ") +
              "), which needs the CUDA toolkit. Use a -devel image, or a prebuilt wheel."
            : "") + (kept.found.envFiles.length
            ? " Not sent: " + kept.found.envFiles.slice(0, 3).join(", ") + (kept.found.envFiles.length > 3
              ? " and " + (kept.found.envFiles.length - 3) + " more" : "") + ". Everyone on the team could read it. " +
              "Set what the job needs as a project secret: the job gets it as an environment variable."
            : ""));
        part("allow-keys").checked = false;
        keys.hidden = true;
      }).catch(function (error) {
        say(error.message, true);
        if (/private key/.test(error.message)) keys.hidden = false;
      }).then(function () {
        busy = false;
        folder.disabled = false;
        changed();
      });
    }

    // So that the same folder can be chosen again, after a change in it.
    folder.addEventListener("click", function () { folder.value = ""; });
    folder.addEventListener("change", function (event) {
      event.stopPropagation(); // the form's own scripts have no use for it
      part("allow-keys").checked = false; // that was about the folder before
      keys.hidden = true;
      send();
    });
    part("allow-keys").addEventListener("change", function (event) {
      if (event.target.checked) send();
    });
    clear.addEventListener("click", function () {
      if (busy) return;
      folder.value = code.value = "";
      part("allow-keys").checked = false;
      keys.hidden = clear.hidden = true;
      say("");
      changed();
    });
    form.addEventListener("submit", function (event) {
      if (!busy) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      say("The folder is still uploading. Wait until it's done, then try again.", true);
      status.scrollIntoView({ block: "center" });
    }, true);
    window.addEventListener("beforeunload", function (event) {
      if (busy) event.preventDefault();
    });

    if ("webkitdirectory" in folder) folder.hidden = false;
    else say("This browser can't choose a folder: use a computer, or an image with your code in it.");
    clear.hidden = !code.value;
  }

  root.kraterCode = { collect: collect, digest: digest, buildsCuda: buildsCuda };
  if (typeof document !== "undefined") {
    Array.prototype.forEach.call(document.querySelectorAll("[data-code-folder]"), setup);
  }
})(typeof window === "undefined" ? globalThis : window);
