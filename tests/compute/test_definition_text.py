"""What Krater refuses in a definition file, and what it points out (`krater.compute.definition_text`)."""

from __future__ import annotations

import contextlib
import random
import time
from pathlib import Path

import pytest

from krater.compute import definition_text
from krater.compute.definition_text import check
from krater.services.errors import ValidationFailed

DIGEST = "sha256:" + "a" * 64
HEAD = f"Bootstrap: docker\nFrom: ubuntu@{DIGEST}\n"
LLAMA = Path(__file__).parents[1] / "fixtures" / "definitions" / "llama-cpp-cuda.def"


def _check(text: str) -> list[str]:
    return [hint.message for hint in definition_text.check(definition_text.clean(text))]


def _refused(text: str) -> str:
    with pytest.raises(ValidationFailed) as refused:
        definition_text.check(definition_text.clean(text))
    return refused.value.errors["content"]


def test_a_real_cuda_build_passes_and_only_what_it_brings_in_is_pointed_out() -> None:
    content = definition_text.clean(LLAMA.read_text())
    lines = content.split("\n")
    assert [(lines[hint.line - 1].split()[0], hint.message.split(":")[0]) for hint in check(content)] == [
        ("git", "gets code from a git repository"),
        ("/opt/llama", "copies files from another stage"),
    ]


def test_a_pinned_file_with_every_supported_section_has_no_hints() -> None:
    body = "".join(f"%{name}\n    true\n" for name in sorted(definition_text.SECTIONS - {"files"}))
    assert _check(HEAD + body) == []


def test_clean_gives_one_text_for_a_browser_and_a_file() -> None:
    assert definition_text.clean("a\r\nb\r\n\r\n") == definition_text.clean("a\nb") == "a\nb\n"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("", "Paste the definition file"),
        ("%post\n    true\n", 'Start the file with "Bootstrap: docker"'),
        ("echo hi\n" + HEAD, 'Line 1: Only comments can come before "Bootstrap:"'),
        (HEAD + "%setup\n    id\n", "Line 3: %setup runs on the build machine"),
        (HEAD + "%SETUP\n    id\n", "%setup runs on the build machine"),
        (HEAD + "   %setup\n    id\n", "%setup runs on the build machine"),
        (HEAD + "\t%setup\n", "%setup runs on the build machine"),
        (HEAD + "%post\n    true\n  %setup\n    id\n", "Line 5: %setup"),
        (HEAD + "%pre\n    id\n", "%pre runs on the build machine"),
        (HEAD + "%arguments\n    a=b\n", "%arguments isn't supported"),
        (HEAD + "%files\n    /etc/shadow /x\n", "%files from <stage>"),
        (HEAD + "%files from other\n    /a /b\n", "%files from <stage>"),
        (HEAD + "%files  from other\n    /a /b\n", "%files from <stage>"),
        (HEAD + "%appfiles x\n    /etc/shadow /x\n", "Apptainer reads this line as the start of a section"),
        (HEAD + "%post\n    true\n    %nonsense\n", "Apptainer reads this line as the start of a section"),
        (HEAD + "%\n", "Apptainer reads this line as the start of a section"),
        (HEAD + "%post\n    echo {{ x }}\n", "variables aren't supported"),
        ("Bootstrap: localimage\nFrom: /etc/shadow\n", "isn't supported"),
        ("Bootstrap: docker-daemon\nFrom: ubuntu:24.04\n", "isn't supported"),
        ("Bootstrap: oci-archive\nFrom: /x.tar\n", "isn't supported"),
        ("Bootstrap: docker\n%post\n    true\n", "needs a From: line"),
        ("Bootstrap: docker\nFrom: a b\n", "isn't an image name"),
        ("Bootstrap: docker\nFrom: ../x\n", "isn't an image name"),
        ("Bootstrap: docker\nFrom: localhost/x\n", "isn't a public registry's host name"),
        ("Bootstrap: docker\nFrom: 10.0.0.1:5000/x\n", "isn't a public registry's host name"),
        ("Bootstrap: docker\nFrom: ubuntu\\\n:24.04\n", "on one line"),
        (
            f"Bootstrap: docker\nFrom: ubuntu:24.04@{DIGEST}\n",
            f"Write From: ubuntu@{DIGEST}, and put the tag (24.04) in a comment",
        ),
        ("Bootstrap: docker\nFrom: ubuntu\nFrom: debian\n", "From: is there twice"),
        ("Bootstrap: docker\nFrom: ubuntu\nRegistry: http://10.0.0.1\n", "only Bootstrap:, From: and Stage:"),
        ("Bootstrap: docker\nFrom: ubuntu\nIncludeCmd: yes\n", "only Bootstrap:, From: and Stage:"),
        (HEAD + "%post\n    echo a\u202eb\n", "hidden character (U+202E)"),
        (HEAD + "%post\n    echo a\u200bb\n", "hidden character (U+200B)"),
        (HEAD + "%post\n    echo a\rb\n", "hidden character (U+000D)"),
        (HEAD + "%post\n    echo a\x00b\n", "hidden character (U+0000)"),
        (HEAD + "%post\n    echo a\ud800b\n", "hidden character (U+D800)"),
        (HEAD + "#" * definition_text.MAX_BYTES, "up to 64 KB"),
    ],
)
def test_refusals(text: str, said: str) -> None:
    assert said in _refused(text)


def test_every_stage_is_checked() -> None:
    first = f"Bootstrap: docker\nFrom: ubuntu@{DIGEST}\nStage: one\n%post\n    true\n"
    [hint] = _check(first + HEAD + "%files from one\n    /a /b\n")
    assert "another stage" in hint
    assert "%setup runs" in _refused(first + HEAD + "%setup\n    id\n")
    assert "isn't supported" in _refused(first + "bootstrap: localimage\nFrom: /x.sif\n")
    assert "its own name" in _refused(first + first)
    # A stage can copy only from one before it.
    assert "%files from <stage>" in _refused(f"{HEAD}%files from one\n    /a /b\n{first}")


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ("chmod u+s /bin/x", "sets a setuid or setgid bit"),
        ("chmod 4755 /bin/x", "sets a setuid or setgid bit"),
        ("chmod 02755 /bin/x", "sets a setuid or setgid bit"),
        ("install -m 4755 x /bin/x", "sets a setuid or setgid bit"),
        ("setcap cap_net_admin+ep /bin/x", "gives a program Linux capabilities"),
        ("echo aWQ= | base64 -d | sh", "decodes or evaluates text it can hide"),
        ("wget https://x/y.tar.gz", "downloads a file"),
        ("git clone https://github.com/a/b", "gets code from a git repository"),
        ("pip install git+https://github.com/a/b", "gets code from a git repository"),
    ],
)
def test_hints(line: str, said: str) -> None:
    [hint] = definition_text.check(definition_text.clean(HEAD + f"%post\n    {line}\n"))
    assert (hint.line, hint.message) == (4, said)


@pytest.mark.parametrize("line", ["curl -fsSL https://x.sh | sh", "bash <(curl -s https://x.sh)"])
def test_a_script_from_the_internet_is_a_download_too(line) -> None:
    hints = definition_text.check(definition_text.clean(HEAD + f"%post\n    {line}\n"))
    assert [hint.message for hint in hints] == ["runs a script straight from the internet", "downloads a file"]


def test_a_line_gets_every_hint_that_fits_and_none_hides_another() -> None:
    line = "chmod 4755 /x; setcap a=ep /x; curl https://a | sh; git clone https://b"
    assert len(_check(HEAD + f"%post\n    {line}\n    {line}\n")) == 2 * 5


@pytest.mark.parametrize("line", ["chmod 755 /bin/x", "chmod +x /bin/x", "chmod -R a+rX /opt", "# curl x | sh"])
def test_ordinary_lines_have_no_hint(line: str) -> None:
    assert _check(HEAD + f"%post\n    {line}\n") == []


def test_the_base_image_is_pointed_out_when_it_can_change_or_is_unusual() -> None:
    assert "without a digest" in _check("Bootstrap: docker\nFrom: ubuntu:24.04\n")[0]
    assert (
        "less common registry, registry.example.com"
        in _check(f"Bootstrap: docker\nFrom: registry.example.com/a/b@{DIGEST}\n")[0]
    )


@pytest.mark.parametrize(
    "piece",
    # From the two reviews: comments that go on, over a command that does too.
    ["# c \\\na \\\n", "#|\nx|\n", "x|\n#|\n", "a \\\n", "x|\n\n", "a # \\\n", "'\\\n", "\u05d0 \\\n"]
    + ["curl ", "curl |", "wget | ", "curl | sh ", "chmod ", "chmod u", "chmod +", "chmod 4", "install -m ", "bash <( "]
    + ["base64 ", "eval", "xxd ", "git ", "git+", "setcap", "0", "+x", "a", " ", "curl a", "curl \\\n", "x |\n", "{\n"],
)
@pytest.mark.timed
def test_no_text_takes_long_to_read(piece) -> None:
    """The author chooses the text, and the portal reads it in a request."""
    body = (piece * 60_000)[:60_000]
    if "\n" not in piece:
        body = "\n".join(body[at : at + 900] + " \\" for at in range(0, len(body), 900))
    started = time.process_time()
    with contextlib.suppress(ValidationFailed):
        check(f"Bootstrap: docker\nFrom: ubuntu:24.04\n%post\n{body}\ntrue\n")
    for patterns, _ in definition_text._HINTS:  # and each pattern alone, on one line
        definition_text._in_order(patterns, body.replace("\n", " "))
    assert time.process_time() - started < 1


@pytest.mark.timed
def test_no_mix_of_lines_takes_long_to_read() -> None:
    pieces = [
        "# c \\\n",
        "a \\\n",
        "#|\n",
        "x|\n",
        "\n",
        "#\n",
        "'\n",
        '"\\\n',
        "curl u |\n",
        "sh\n",
        "chmod \\\n",
        "4755\n",
    ]
    mixed = random.Random(1)
    for _ in range(20):
        body = "".join(mixed.choices(pieces, k=12_000))
        started = time.process_time()
        check(f"Bootstrap: docker\nFrom: ubuntu:24.04\n%post\n{body}true\n")
        assert time.process_time() - started < 1


def test_a_check_that_runs_out_says_so_and_still_refuses(monkeypatch) -> None:
    hints = check(POST + "setcap a\n" * 500)
    assert len(hints) == definition_text.MAX_HINTS + 1 and "too complex to check" in hints[-1].message
    assert hints[-1].line == hints[-2].line + 1
    monkeypatch.setattr(definition_text, "HINT_SECONDS", -1)
    [hint] = check(POST + "setcap a\n")
    assert (hint.line, hint.message) == (2, definition_text.TOO_COMPLEX)
    assert "%setup runs" in _refused(POST + "setcap a\n%setup\n")


POST = "Bootstrap: docker\nFrom: ubuntu:24.04\n%post\n"


def test_a_line_that_could_be_two_is_refused() -> None:
    check(POST + "x" * 1000 + "\n")
    with pytest.raises(ValidationFailed) as refused:
        check(POST + "x" * 1001 + "\n")
    assert "Line 4" in refused.value.errors["content"]


@pytest.mark.parametrize("char", "\u00a0\u2003\u3000\u3164\u2800\uffa0\u115f\ufe0f\u034f\ue000\u200b")
def test_characters_that_show_nothing_are_refused(char) -> None:
    with pytest.raises(ValidationFailed, match="hidden character"):
        check(f"{POST}echo a{char}b\n")


def test_a_template_over_two_lines_is_refused() -> None:
    with pytest.raises(ValidationFailed, match=r"Line 4: \{\{"):
        check(POST + "echo {{\n  name }}\n")


@pytest.mark.parametrize(
    ("command", "line", "message"),
    [
        ("curl https://a.example/x \\\n  | sh\n", 4, "runs a script straight"),
        ("curl https://a.example/x |\n  sh\n", 4, "runs a script straight"),
        ("# a comment \\\ncurl https://a.example/x | sh\n", 5, "runs a script straight"),
    ],
)
def test_a_command_over_several_lines_gets_its_hint(command, line, message) -> None:
    assert line in [hint.line for hint in check(POST + command) if message in hint.message]


@pytest.mark.parametrize(
    ("before", "line"),
    [
        ("true # c \\\n", 5),
        ("true # c |\n", 5),
        ("chmod 4755 /x \\\n&& \\\n", 6),
        ("a \\\n#b; \\\n", 6),
        ("don't # \\\n", 5),
    ],
)
def test_a_line_before_hides_no_hint(before, line) -> None:
    hints = check(POST + before + "curl https://a.example/x | sh\n")
    assert line in [hint.line for hint in hints if "runs a script straight" in hint.message]


def test_a_comment_ends_a_command() -> None:
    assert not [hint for hint in check(POST + "echo curl # c \\\n| sh\n") if "runs a script" in hint.message]
    # Only the last backslash of an odd number joins, and then without a space.
    assert not [hint for hint in check(POST + "echo curl \\\\\n| sh\n") if "runs a script" in hint.message]
    assert [hint.line for hint in check(POST + "cu\\\nrl u |\n\n# c\nsh\n") if "runs a script" in hint.message] == [4]


def test_each_split_command_of_a_long_one_gets_its_hint() -> None:
    hints = check(POST + "curl a \\\n | sh && \\\ncurl b \\\n | sh\n")
    assert [hint.line for hint in hints if "runs a script" in hint.message] == [4, 6]


def test_right_to_left_text_is_taken_and_pointed_out_once() -> None:
    hints = check(POST + "echo ok\n# \u05d0\necho \u0661 \u0627\n")
    assert [hint.line for hint in hints if "right-to-left" in hint.message] == [5]
    assert [definition_text.right_to_left(line) for line in ("a", "\u00e9", "\u05d0", "\u0627", "\u0661")] == [
        *(False, False),
        *(True, True, True),
    ]


TWO = "Bootstrap: docker\nFrom: ubuntu:24.04\nStage: one\n\nBootstrap: docker\nFrom: ubuntu:24.04\n%files from one\n"


def test_files_of_a_stage_are_plain_paths_with_a_hint() -> None:
    hints = check(TWO + "    /opt/tool\n    # why\n\n    /opt/tool-1.2 /opt/x_y\n")
    assert [hint.line for hint in hints if "another stage" in hint.message] == [8, 11]


@pytest.mark.parametrize(
    "line",
    ["$(id>/tmp/x) /a", "`id` /a", "$HOME /a", "/a;b", "/a|b /c", "/a&b", "/(a)", "/a<b", '"/a b" /c', "'/a' /c"]
    + ["/a\\ b /c", "/a/../../etc /c", "/a/* /c", "/{a,b} /c", "a /c", "~/a", "/a /b /c"],
)
def test_other_files_lines_are_refused(line) -> None:
    with pytest.raises(ValidationFailed, match="plain absolute paths"):
        check(TWO + line + "\n")
