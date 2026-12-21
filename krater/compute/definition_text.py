"""Reading a team's Apptainer definition file: what Krater refuses outright, and what it points out to the reviewer
(docs/compute/definition-files.md).

This is no sandbox. A definition file's `%post` runs any code its author likes, so a person reads each file before it
is built, and it is built on a machine that is thrown away. The checks here refuse what would act on that machine
itself rather than inside the container, and anything that could hide it from the reviewer.

The reading follows Apptainer's own parser (1.6, `pkg/build/types/parser/deffile.go`): any line whose first word
starts with `%` opens a section, wherever it is, and `Bootstrap:` at the start of a line opens a build stage. What
this module can't read, it refuses.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from krater.registry import DOCKER_HUB, RegistryError, parse_reference
from krater.services.errors import ValidationFailed

MAX_BYTES = 64 * 1024
MAX_LINE_CHARS = 1000
#: Sections that act only inside the container or describe it. Not here: `%setup` and `%pre` (run on the build machine
#: itself), `%arguments` (its values can write a section the reviewer never sees), and the `%app...` sections
#: (`%appfiles` copies the build machine's files).
SECTIONS = frozenset({"files", "post", "environment", "runscript", "startscript", "test", "labels", "help"})
_REFUSED = {
    "setup": "%setup runs on the build machine, outside the container. Move its steps to %post.",
    "pre": "%pre runs on the build machine, outside the container. Move its steps to %post.",
    "arguments": "%arguments isn't supported: write the values into the file.",
}
HEADERS = frozenset({"bootstrap", "from", "stage"})
#: Registries a reviewer sees every day; another one is pointed out.
COMMON_REGISTRIES = frozenset({DOCKER_HUB, "ghcr.io", "quay.io", "nvcr.io"})

_STAGE_RE = re.compile(r"(?mi)^bootstrap:")
_SECTION_RE = re.compile(r"%([a-z]+)(?: (.*))?$", re.IGNORECASE)
#: Unicode's default-ignorable characters that aren't format characters (Cf), and the empty Braille cell.
_BLANK_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)
#: What `%files from <stage>` can copy: one absolute path, and where to. Apptainer expands `$NAME` and
#: patterns in them, so neither can be there.
_FILES_PATH_RE = re.compile(r"/[A-Za-z0-9_./+@%=,:-]*$")
_TEMPLATE_RE = re.compile(r"{{\s*\w+\s*}}")
#: A registry's public host name. Not an IP address or `localhost`: those are the build machine's own network.
_REGISTRY_RE = re.compile(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*(?::\d{1,5})?$")
_STAGE_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}$")

#: What a reviewer should look at: patterns that a command has one after the other, and why. Hints only: a script can do
#: any of these in other words. A list of simple patterns, never one with `.*`: a member chooses the line, and a pattern
#: that tries every way to split it can take minutes on a long one.
_FETCH = r"\b(?:curl|wget)\b"
_HINTS = tuple(
    (tuple(re.compile(pattern) for pattern in patterns), message)
    for patterns, message in (
        ((r"\bchmod\b", r"\s0{0,4}[2467][0-7]{3}\b|[+=][rwxXt]{0,5}s"), "sets a setuid or setgid bit"),
        ((r"\binstall\b", r"-m\s{0,4}0{0,4}[2467][0-7]{3}\b"), "sets a setuid or setgid bit"),
        ((r"\bsetcap\b",), "gives a program Linux capabilities"),
        ((_FETCH, r"\|", r"\b(?:sh|bash|zsh|python3?|perl)\b"), "runs a script straight from the internet"),
        ((r"\b(?:sh|bash)\s{1,4}<\(\s{0,4}(?:curl|wget)",), "runs a script straight from the internet"),
        ((r"\b(?:base64\s{1,4}(?:-d|--decode)|xxd\s{1,4}-r|eval)\b",), "decodes or evaluates text it can hide"),
        # Followed by an option or an address: not the package's name in an install command.
        ((r"""\b(?:curl|wget|aria2c)\s{1,4}(?:-|["'$]|\w{1,10}://)""",), "downloads a file"),
        ((r"\bgit\b", r"\b(?:clone|fetch|pull|submodule)\b"), "gets code from a git repository"),
        ((r"\bgit\+https?://",), "gets code from a git repository"),
    )
)


@dataclass(frozen=True)
class Hint:
    line: int
    message: str


def _refuse(message: str, line: int | None = None) -> ValidationFailed:
    return ValidationFailed({"content": f"Line {line}: {message}" if line else message})


def clean(text: str) -> str:
    """`text` as Krater stores and hashes it: LF line ends (a browser's form sends CRLF) and one at the end."""
    return text.replace("\r\n", "\n").rstrip("\n") + "\n"


def check(content: str) -> list[Hint]:
    """What a reviewer should look at in `content` (from `clean`). Raises `ValidationFailed` for what Krater refuses."""
    if not content.strip():
        raise _refuse("Paste the definition file.")
    if len(content.encode("utf-8", "surrogatepass")) > MAX_BYTES:
        raise _refuse(f"A definition file can be up to {MAX_BYTES // 1024} KB. Fetch large files in %post.")
    _check_characters(content)
    starts = [match.start() for match in _STAGE_RE.finditer(content)]
    if not starts:
        raise _refuse('Start the file with "Bootstrap: docker" and a From: line.')
    before = content[: starts[0]].split("\n")[:-1]
    for number, line in enumerate(before, start=1):
        if line.strip() and not line.strip().startswith("#"):
            raise _refuse('Only comments can come before "Bootstrap:".', number)
    hints: list[Hint] = []
    stages: set[str] = set()
    first = len(before) + 1
    for start, end in zip(starts, [*starts[1:], len(content)], strict=True):
        lines = content[start:end].split("\n")[:-1]
        _check_stage(lines, first, stages, hints)
        first += len(lines)
    return hints


def _check_characters(content: str) -> None:
    for number, line in enumerate(content.split("\n"), start=1):
        if len(line) > MAX_LINE_CHARS:
            raise _refuse(f"it is longer than {MAX_LINE_CHARS:,} characters. Break it with a backslash.", number)
        for char in line:
            # Cc: control characters. Cf: invisible ones, such as the bidirectional overrides that make a line read
            # as something else than it does. Zl, Zp: line ends a browser may show and Apptainer doesn't see. Cs: no
            # text at all.
            # Zs: other spaces than " ". `_BLANK_RE`: letters and symbols that show nothing. Cn, Co: no known look.
            if char not in "\t " and (unicodedata.category(char)[0] in "CZ" or _BLANK_RE.match(char)):
                raise _refuse(f"it has a hidden character (U+{ord(char):04X}). Remove it.", number)
    # Over the whole text: Apptainer's own pattern goes on over line ends.
    if (template := _TEMPLATE_RE.search(content)) is not None:
        number = content.count("\n", 0, template.start()) + 1
        raise _refuse("{{ ... }} variables aren't supported: write the value into the file.", number)


def _check_stage(lines: list[str], first: int, stages: set[str], hints: list[Hint]) -> None:
    header: dict[str, str] = {}
    where: dict[str, int] = {}  # the line of each header, so that a message points at the right one
    section: str | None = None
    for number, line in enumerate(lines, start=first):
        words = line.split()
        if words and words[0].startswith("%"):
            if section is None:
                _check_header(header, where, stages, hints)
            section = _section(line, number, stages)
        elif section is None:
            _read_header(line, number, header, where)
        elif line.strip().startswith("#"):
            continue
        elif section == "files":
            if words:
                _check_files_line(words, number)
                hints.append(Hint(number, "copies files from another stage: check how that stage got them"))
        elif section not in ("help", "labels"):
            command = _joined(lines, number - first)
            hint = next((message for patterns, message in _HINTS if _in_order(patterns, command)), None)
            if hint is not None:
                hints.append(Hint(number, hint))
    if section is None:
        _check_header(header, where, stages, hints)
    if "stage" in header:
        stages.add(header["stage"])


def _check_files_line(words: list[str], number: int) -> None:
    if len(words) > 2 or any(not _FILES_PATH_RE.match(path) or ".." in path.split("/") for path in words):
        raise _refuse("%files takes one or two plain absolute paths on a line, such as /opt/tool /opt/tool.", number)


def _joined(lines: list[str], at: int) -> str:
    """The command that starts on line `at`: with the next lines, while a backslash or a pipe continues it. Empty on a
    line that only goes on with the one before, so that a command gets one hint."""
    before = lines[at - 1].strip() if at > 0 else ""
    if before.endswith(("\\", "|")) and not before.startswith(("#", "%")):  # a comment doesn't go on
        return ""
    parts = [lines[at]]
    while parts[-1].rstrip().endswith(("\\", "|")) and at + 1 < len(lines):
        at += 1
        parts.append(lines[at])
    return " ".join(part.rstrip().removesuffix("\\") for part in parts)


def _in_order(patterns: tuple[re.Pattern[str], ...], line: str) -> bool:
    """Whether `line` has a match of each pattern, each after the one before. Reads the line once."""
    at = 0
    for pattern in patterns:
        found = pattern.search(line, at)
        if found is None:
            return False
        at = found.end()
    return True


def _read_header(line: str, number: int, header: dict[str, str], where: dict[str, int]) -> None:
    text = line.split("#")[0].strip()
    if not text:
        return
    key, colon, value = text.partition(":")
    key, value = key.strip().lower(), value.strip()
    if not colon or key not in HEADERS:
        raise _refuse("only Bootstrap:, From: and Stage: can be here, before the first % section.", number)
    if key in header:
        raise _refuse(f"{key.capitalize()}: is there twice.", number)
    if not value or value.endswith("\\"):
        raise _refuse(f"give {key.capitalize()}: a value, on one line.", number)
    header[key], where[key] = value, number


def _check_header(header: dict[str, str], where: dict[str, int], stages: set[str], hints: list[Hint]) -> None:
    if header["bootstrap"].lower() != "docker":
        raise _refuse(
            f'"Bootstrap: {header["bootstrap"]}" isn\'t supported. Use "Bootstrap: docker", which starts from an image '
            "in a registry.",
            where["bootstrap"],
        )
    if "from" not in header:
        raise _refuse('"Bootstrap: docker" needs a From: line with an image name.', where["bootstrap"])
    image, line = header["from"], where["from"]
    try:
        ref = parse_reference(image)
    except RegistryError:
        raise _refuse(f"{image} isn't an image name. Use one such as ubuntu:24.04.", line) from None
    if not _REGISTRY_RE.match(ref.registry):
        raise _refuse(f"{ref.registry} isn't a public registry's host name.", line)
    if ref.tag is not None and ref.digest is not None:
        # Tried with Apptainer 1.6.1, which can't: its Docker library reads no reference with both.
        raise _refuse(
            f"Apptainer can't read an image name with a tag and a digest. Write From: "
            f"{image.split('@')[0].rsplit(':', 1)[0]}@{ref.digest}, and put the tag ({ref.tag}) in a comment.",
            line,
        )
    name = header.get("stage")
    if name is not None and (not _STAGE_NAME_RE.match(name) or name in stages):
        raise _refuse(
            "give each Stage: its own name, of letters, digits, dots, dashes and underscores.", where["stage"]
        )
    if ref.digest is None:
        hints.append(Hint(line, f"starts from {image} without a digest: a later build can start from another image"))
    if ref.registry not in COMMON_REGISTRIES:
        hints.append(Hint(line, f"starts from an image in a less common registry, {ref.registry}"))


def _section(line: str, number: int, stages: set[str]) -> str:
    """The section `line` opens. Apptainer reads a name only right after the %, in any case."""
    match = _SECTION_RE.match(line.strip())
    name = match[1].lower() if match else ""
    if name in _REFUSED:
        raise _refuse(_REFUSED[name], number)
    if name not in SECTIONS:
        known = ", ".join(f"%{each}" for each in sorted(SECTIONS))
        raise _refuse(f"Apptainer reads this line as the start of a section, and Krater takes only {known}.", number)
    if name == "files":
        words = (match[2] or "").split(" ")
        if len(words) != 2 or words[0] != "from" or words[1] not in stages:
            raise _refuse(
                'only "%files from <stage>", with an earlier stage of this file, is supported. A plain %files copies '
                "from the build machine, which has none of your files: fetch them in %post.",
                number,
            )
    return name
