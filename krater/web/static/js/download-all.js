/*
 * "Download everything" for a job's files or a saved workspace: one ZIP file, put together in the browser from the
 * object storage. Nothing big comes through Krater itself (krater/web/routers/job_tools.py signs the addresses).
 *
 * Where the browser can write to a file that the member chooses (Chrome and Edge on a computer), the ZIP goes straight
 * there, at any size. Elsewhere it is held in memory first, so there is a limit. The ZIP doesn't compress: weights and
 * checkpoints hardly shrink. It keeps times, and a workspace's permissions and symlinks, which `unzip` puts back.
 *
 * live.js may replace the button's card meanwhile, so the button is looked up again each time.
 */
(function (root) {
  "use strict";

  var IN_MEMORY = 2 * 1024 * 1024 * 1024;
  var TRIES = 4;
  var BIG = 0xffffffff;
  // Files up to this size are fetched some at a time, ahead of their turn: with thousands of them, the time goes into
  // asking for each. They are kept in memory until then.
  var SMALL = 1024 * 1024;
  var AHEAD = 16;
  // From here on a file gets the fields for sizes over 4 GB. Below 4 GB, as it may have grown since it was listed.
  var MAYBE_BIG = 0xf0000000;

  var TABLE = new Uint32Array(256);
  for (var n = 0; n < 256; n++) {
    var c = n;
    for (var k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    TABLE[n] = c >>> 0;
  }

  function crc32(crc, bytes) {
    for (var i = 0; i < bytes.length; i++) crc = TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
    return crc;
  }

  // Little-endian fields: [bytes, value] pairs.
  function record(fields) {
    var size = fields.reduce(function (sum, field) { return sum + field[0]; }, 0);
    var view = new DataView(new ArrayBuffer(size));
    var at = 0;
    fields.forEach(function (field) {
      if (field[0] === 2) view.setUint16(at, field[1], true);
      else if (field[0] === 4) view.setUint32(at, field[1], true);
      else view.setBigUint64(at, BigInt(field[1]), true);
      at += field[0];
    });
    return new Uint8Array(view.buffer);
  }

  function joined(pieces) {
    var all = new Uint8Array(pieces.reduce(function (sum, piece) { return sum + piece.length; }, 0));
    var at = 0;
    pieces.forEach(function (piece) { all.set(piece, at); at += piece.length; });
    return all;
  }

  // The time as a ZIP has it: in the computer's own zone, to two seconds, from 1980.
  function dosTime(seconds) {
    var date = new Date(seconds * 1000);
    if (isNaN(date) || date.getFullYear() < 1980 || date.getFullYear() > 2107) return [0, 33];
    return [
      (date.getHours() << 11) | (date.getMinutes() << 5) | (date.getSeconds() >> 1),
      ((date.getFullYear() - 1980) << 9) | ((date.getMonth() + 1) << 5) | date.getDate()
    ];
  }

  // The parts of a file's header that are in both of its places.
  function common(each) {
    var time = dosTime(each.mtime);
    return [[2, each.big ? 45 : 20], [2, 0x800], [2, 0], [2, time[0]], [2, time[1]], [4, each.crc]];
  }

  // The time in seconds since 1970, which has no zone.
  function timeField(each) {
    var seconds = Math.floor(each.mtime);
    if (!(seconds > 0 && seconds < 0x7fffffff)) return new Uint8Array(0);
    return joined([record([[2, 0x5455], [2, 5]]), new Uint8Array([1]), record([[4, seconds]])]);
  }

  function localHeader(each) {
    var extra = each.big ? record([[2, 1], [2, 16], [8, each.size], [8, each.size]]) : new Uint8Array(0);
    extra = joined([extra, timeField(each)]);
    var size = each.big ? BIG : each.size;
    return joined([
      record([[4, 0x04034b50]].concat(common(each), [[4, size], [4, size], [2, each.name.length], [2, extra.length]])),
      each.name, extra
    ]);
  }

  function centralHeader(each) {
    var far = each.offset >= BIG;
    var wide = [];
    if (each.big) wide.push([8, each.size], [8, each.size]);
    if (far) wide.push([8, each.offset]);
    var extra = joined([
      wide.length ? record([[2, 1], [2, 8 * wide.length]].concat(wide)) : new Uint8Array(0), timeField(each)
    ]);
    var size = each.big ? BIG : each.size;
    return joined([
      record([[4, 0x02014b50], [2, 0x0300 | 45]].concat(common(each), [
        [4, size], [4, size], [2, each.name.length], [2, extra.length], [2, 0], [2, 0], [2, 0],
        [4, ((each.mode << 16) | (each.isFolder ? 0x10 : 0)) >>> 0], [4, far ? BIG : each.offset]
      ])),
      each.name, extra
    ]);
  }

  function ending(entries, start, size) {
    var many = entries >= 0xffff || start >= BIG || size >= BIG;
    var wide = many ? record([
      [4, 0x06064b50], [8, 44], [2, 0x0300 | 45], [2, 45], [4, 0], [4, 0], [8, entries], [8, entries], [8, size], [8, start],
      [4, 0x07064b50], [4, 0], [8, start + size], [4, 1]
    ]) : new Uint8Array(0);
    var count = many ? 0xffff : entries;
    return joined([wide, record([
      [4, 0x06054b50], [2, 0], [2, 0], [2, count], [2, count], [4, many ? BIG : size], [4, many ? BIG : start], [2, 0]
    ])]);
  }

  function wait(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  // A file that the member chose: written in place, so that a header can be put right once its file is through.
  function intoFile(stream) {
    return {
      write: function (at, bytes) { return stream.write({ type: "write", position: at, data: bytes }); },
      // What a broken download left behind the last good byte.
      finish: function (size) { return stream.truncate(size).then(function () { return stream.close(); }); },
      abort: function () { return stream.abort(); }
    };
  }

  // In memory: pieces by where they start. A piece that starts where another does replaces it and all behind it, unless
  // it is only a header put right.
  function intoMemory(save) {
    var pieces = [];
    return {
      write: function (at, bytes, isAgain) {
        var from = pieces.length;
        while (from > 0 && pieces[from - 1].at >= at) from -= 1;
        if (isAgain) pieces[from].bytes = bytes;
        else pieces.splice(from, pieces.length - from, { at: at, bytes: bytes });
        return Promise.resolve();
      },
      finish: function () {
        save(new Blob(pieces.map(function (piece) { return piece.bytes; }), { type: "application/zip" }));
        return Promise.resolve();
      },
      abort: function () { pieces = []; return Promise.resolve(); }
    };
  }

  function safe(path) {
    return path && path.indexOf("\\") < 0 && path.split("/").every(function (part) {
      return part !== "" && part !== "." && part !== "..";
    });
  }

  // Folders, then files, then symlinks, so that no symlink stands where a file goes through.
  function inOrder(files) {
    var links = new Set(files.filter(function (each) { return each.type === "link"; }).map(function (each) { return each.path; }));
    var kept = files.filter(function (each) {
      if (!safe(each.path)) return false;
      for (var at = each.path.indexOf("/"); at > 0; at = each.path.indexOf("/", at + 1)) {
        if (links.has(each.path.slice(0, at))) return false;
      }
      return true;
    });
    var rank = { dir: 0, file: 1, link: 2 };
    return kept.filter(function (each) { return each.type in rank; }).sort(function (a, b) {
      return rank[a.type] - rank[b.type] || (a.path < b.path ? -1 : a.path > b.path ? 1 : 0);
    });
  }

  // options: files (as the server lists them), top (the folder in the ZIP), out, refresh() (the list anew, once the
  // addresses ran out), progress(doneBytes, files).
  function zip(options) {
    var encoder = new TextEncoder();
    var out = options.out;
    var at = 0;
    var done = 0;
    var count = 0; // of files, without folders and symlinks
    var central = [];

    var early = new Map(); // by path: the bytes, or null for one to fetch in its turn, with all its tries

    function fetchAhead(index) {
      for (; index < files.length && early.size < AHEAD; index++) {
        var each = files[index];
        if (each.type !== "file" || !(each.size <= SMALL)) return;
        if (!early.has(each.path)) early.set(each.path, whole(each.url));
      }
    }

    function whole(url) {
      return fetch(url, { credentials: "omit" }).then(function (response) {
        return response.ok ? response.arrayBuffer().then(function (bytes) { return new Uint8Array(bytes); }) : null;
      }).catch(function () { return null; });
    }

    function fetchInto(each, entry, start) {
      return fetch(each.url, { credentials: "omit" }).then(function (response) {
        if (!response.ok) {
          var error = new Error("The storage refused " + each.path + " (" + response.status + ").");
          error.status = response.status;
          throw error;
        }
        var reader = response.body.getReader();
        var crc = 0xffffffff;
        var size = 0;
        function next() {
          return reader.read().then(function (piece) {
            if (piece.done) {
              entry.size = size;
              entry.crc = (crc ^ 0xffffffff) >>> 0;
              return;
            }
            crc = crc32(crc, piece.value);
            var place = start + size;
            size += piece.value.length;
            if (size >= BIG && !entry.big) throw new Error(each.path + " has grown. Start again.");
            options.progress(done + size, count);
            return out.write(place, piece.value).then(next);
          });
        }
        return next();
      });
    }

    function renewed(tries) {
      return options.refresh().catch(function (error) {
        if (tries <= 1 || error.kind === "final") throw error;
        return wait(2000 * (TRIES - tries + 1)).then(function () { return renewed(tries - 1); });
      });
    }

    // `isNew`: its address has just been asked for, so a refusal isn't for its age.
    function fetchFile(each, entry, start, tries, isNew) {
      return fetchInto(each, entry, start).catch(function (error) {
        if (error.status === 403 && !isNew) {
          return renewed(TRIES).then(function (fresh) {
            var urls = new Map(fresh.map(function (one) { return [one.path, one.url]; }));
            options.files.forEach(function (old) { old.url = urls.get(old.path) || old.url; });
            return fetchFile(each, entry, start, tries, true);
          });
        }
        if (tries <= 1 || (error.status && error.status < 500)) throw error;
        return wait(2000 * (TRIES - tries + 1)).then(function () {
          return fetchFile(each, entry, start, tries - 1, false);
        });
      });
    }

    function add(each, index) {
      if (each.type === "link") return write(each, encoder.encode(each.target || ""));
      if (each.type === "dir") return write(each, null);
      fetchAhead(index);
      return Promise.resolve(early.get(each.path)).then(function (bytes) {
        early.delete(each.path);
        return write(each, bytes || null);
      });
    }

    // `content`: what goes in, where it is here already.
    function write(each, content) {
      var isFolder = each.type === "dir";
      var kind = { dir: 0x4000, file: 0x8000, link: 0xa000 }[each.type];
      var entry = {
        name: encoder.encode(options.top + "/" + each.path + (isFolder ? "/" : "")),
        isFolder: isFolder,
        big: each.type === "file" && each.size >= MAYBE_BIG,
        mode: kind | ((each.mode & 0xfff) || (isFolder ? 0x1ed : each.type === "link" ? 0x1ff : 0x1a4)),
        mtime: each.mtime || Date.now() / 1000,
        size: 0,
        crc: 0,
        offset: at
      };
      if (content) {
        entry.size = content.length;
        entry.crc = (crc32(0xffffffff, content) ^ 0xffffffff) >>> 0;
      }
      var header = localHeader(entry);
      var body = at + header.length;
      return out.write(at, content ? joined([header, content]) : header).then(function () {
        if (content || isFolder) return null;
        return fetchFile(each, entry, body, TRIES, false).then(function () {
          return out.write(entry.offset, localHeader(entry), true);
        });
      }).then(function () {
        at = body + entry.size;
        done += entry.size;
        central.push(entry);
        if (each.type === "file") count += 1;
        options.progress(done, count);
      });
    }

    var files = inOrder(options.files);
    return files.reduce(function (before, each, index) {
      return before.then(function () { return add(each, index); });
    }, Promise.resolve()).then(function () {
      var headers = joined(central.map(centralHeader));
      var end = ending(central.length, at, headers.length);
      return out.write(at, joined([headers, end])).then(function () {
        return out.finish(at + headers.length + end.length);
      });
    }).then(function () {
      return { files: count, bytes: done, left: options.files.length - files.length };
    }).catch(function (error) {
      return Promise.resolve(out.abort()).catch(function () {}).then(function () { throw error; });
    });
  }

  function size(bytes) {
    var units = ["B", "KB", "MB", "GB", "TB"];
    var unit = 0;
    while (bytes >= 1024 && unit < 4) {
      bytes /= 1024;
      unit += 1;
    }
    return (unit ? bytes.toFixed(1) : bytes) + " " + units[unit];
  }

  function list(url) {
    // Signed out, the answer is a redirect to Weave, which a script can't follow.
    var options = { credentials: "same-origin", redirect: "manual", headers: { Accept: "application/json" } };
    return fetch(url, options).then(function (answer) {
      if (answer.type === "opaqueredirect") {
        var error = new Error("You're signed out. Load the page again and sign in.");
        error.kind = "final"; // asking again won't help
        throw error;
      }
      return answer.json().catch(function () { return {}; }).then(function (data) {
        if (!answer.ok || !data.files) throw new Error(data.error || "Krater didn't answer. Load the page again.");
        return data.files;
      });
    });
  }

  function save(name) {
    return function (blob) {
      var link = document.createElement("a");
      link.href = URL.createObjectURL(blob);
      link.download = name;
      link.click();
      setTimeout(function () { URL.revokeObjectURL(link.href); }, 60000);
    };
  }

  root.kraterZip = { zip: zip, intoFile: intoFile, intoMemory: intoMemory };
  if (typeof document === "undefined") return;

  var busy = false;

  function show(url, text, isError) {
    document.querySelectorAll("[data-download-all]").forEach(function (widget) {
      if (widget.getAttribute("data-download-all") !== url) return;
      var status = widget.querySelector('[data-role="status"]');
      status.textContent = text;
      status.classList.toggle("field-error", !!isError);
      status.classList.toggle("field-hint", !isError);
    });
  }

  function start(widget) {
    var url = widget.getAttribute("data-download-all");
    var top = widget.getAttribute("data-name");
    var choice = widget.querySelector("select");
    var only = choice ? choice.value : "";
    var name = top + (only ? "-" + only : "") + ".zip";
    var shown = 0;

    function wanted(files) {
      return only ? files.filter(function (each) { return each.path.indexOf(only + "/") === 0; }) : files;
    }

    // The question where to save comes first: a browser only allows it right after the click.
    var place = root.showSaveFilePicker
      ? root.showSaveFilePicker({ suggestedName: name }).catch(function (error) {
        error.closed = error.name === "AbortError"; // they closed the question
        throw error;
      }).then(function (file) { return file.createWritable(); })
      : Promise.resolve(null);
    place.then(function (stream) {
      busy = true;
      show(url, "Looking at what there is…");
      return list(url).then(wanted).then(function (files) {
        var all = files.filter(function (each) { return each.type === "file"; }).length;
        var total = files.reduce(function (sum, each) { return sum + (each.size || 0); }, 0);
        if (!files.length) throw new Error("There is nothing to download.");
        if (!stream && total > IN_MEMORY) {
          throw new Error("These files are " + size(total) + ", and this browser can put at most " + size(IN_MEMORY) +
            " in one ZIP file. Use Chrome or Edge on a computer, choose one kind, or download the files one by one.");
        }
        return zip({
          files: files,
          top: top,
          out: stream ? intoFile(stream) : intoMemory(save(name)),
          refresh: function () { return list(url).then(wanted); },
          progress: function (bytes, count) {
            if (Date.now() - shown < 250) return;
            shown = Date.now();
            show(url, "Downloading: " + count + " of " + all + " files, " + size(bytes) + " of " + size(total) +
              ". Keep this page open.");
          }
        });
      }).catch(function (error) {
        if (stream) stream.abort().catch(function () {}); // no half-written file
        throw error;
      });
    }).then(function (did) {
      show(url, "Saved " + did.files + (did.files === 1 ? " file" : " files") + " (" + size(did.bytes) + ") as " + name + "." +
        (did.left ? " Left out " + did.left + " with a path that isn't safe to unpack." : ""));
    }, function (error) {
      if (error.closed) return;
      show(url, error instanceof TypeError ? "The connection to the storage failed. Try again." : error.message, true);
    }).then(function () { busy = false; });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-download-all] button");
    if (button && !busy) start(button.closest("[data-download-all]"));
  });
  window.addEventListener("beforeunload", function (event) {
    if (busy) event.preventDefault();
  });
})(typeof window === "undefined" ? globalThis : window);
