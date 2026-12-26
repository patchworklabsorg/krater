/*
 * Finds private keys in files before they're uploaded to a project's inputs, where any job of the team can read them.
 * The files go straight to the storage, so Krater can't look at them: the check has to be here, as it is in the
 * `krater` command. The scan is the one in krater/services/private_keys.py, step for step
 * (tests/web/test_private_keys_js.py runs both on the same texts); change them together.
 */
(function (root) {
  "use strict";

  // A bigger file is data, not a key or a script with one in it.
  var MAX_BYTES = 1024 * 1024;
  var WINDOW = 8192;
  // What Python's \s matches: not quite the same as a browser's.
  var S = "\\t-\\r\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
  var CONTENTS = "(?![0-9A-Fa-f]{48})[A-Za-z0-9+/]{48}";
  var START = new RegExp(
    "(?<block>[-\\u2010-\\u2015]{2,5} ?BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)? ?[-\\u2010-\\u2015]{2,5})" +
      "|(?<putty>PuTTY-User-Key-File-[0-9]{1,3}: ?[A-Za-z0-9@.-]{1,80})" +
      "|(?<openssh>b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]{16})",
    "g"
  );
  var AT_CONTENTS = new RegExp(CONTENTS, "y");
  var AT_PUTTY_CONTENTS = /Encryption:/y;
  var STEP = new RegExp(
    "[" + S + "\"'`>\\u2018-\\u201f]+" +
      "|\\\\+[nrt]?" +
      "|(?<=[\\r\\n])[-+]" +
      "|[+,](?=[ \\t\\r\\n]{0,80}[\"'`])" +
      "|Proc-Type: ?4,ENCRYPTED|DEK-Info: ?[A-Z0-9-]{1,40},[0-9A-Fa-f]{16,64}(?![0-9A-Fa-f])",
    "y"
  );
  var HEADER_NAME = /(?<pgp>(?:Version|Comment|MessageID|Hash|Charset): ?)|[A-Za-z][A-Za-z0-9-]{0,40}: /y;
  var LINE_END = /[\r\n]|\\{1,4}[nr]/g;
  var CONTENTS_IN_VALUE = new RegExp("(?<![^" + S + "\"'`])" + CONTENTS);

  function at(pattern, text, index) {
    pattern.lastIndex = index;
    return pattern.exec(text);
  }

  function leadsTo(contents, piece) {
    var index = 0;
    while (index < piece.length) {
      if (at(contents, piece, index)) return true;
      var step = at(STEP, piece, index);
      if (step) {
        index += step[0].length;
        continue;
      }
      var header = at(HEADER_NAME, piece, index);
      if (!header) return false;
      var valueStart = index + header[0].length;
      var lineEnd = at(LINE_END, piece, valueStart);
      var end = lineEnd ? lineEnd.index : piece.length;
      if (header.groups.pgp && CONTENTS_IN_VALUE.test(piece.slice(valueStart, end).split("-----")[0])) return true;
      if (!lineEnd) return false;
      index = end;
    }
    return false;
  }

  function contains(text) {
    var starts = text.matchAll(START);
    var start = starts.next().value;
    while (start) {
      if (start.groups.openssh) return true;
      var following = starts.next().value;
      var from = start.index + start[0].length;
      var end = Math.min(from + WINDOW, following ? following.index : text.length);
      if (leadsTo(start.groups.putty ? AT_PUTTY_CONTENTS : AT_CONTENTS, text.slice(from, end))) return true;
      start = following;
    }
    return false;
  }

  // Windows PowerShell's `>` writes UTF-16, with a byte order mark.
  function decode(bytes) {
    var kind = bytes[0] === 0xff && bytes[1] === 0xfe ? "utf-16le" : bytes[0] === 0xfe && bytes[1] === 0xff ? "utf-16be" : "utf-8";
    return new TextDecoder(kind).decode(bytes);
  }

  // Whether a chosen file (a Blob) holds a private key.
  function inFile(file) {
    if (file.size > MAX_BYTES) return Promise.resolve(false);
    return file.arrayBuffer().then(function (buffer) {
      return contains(decode(new Uint8Array(buffer)));
    });
  }

  root.kraterPrivateKeys = { contains: contains, inFile: inFile };
})(typeof window === "undefined" ? globalThis : window);
