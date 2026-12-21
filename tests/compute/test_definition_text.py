"""What Krater refuses in a definition file, and what it points out (`krater.compute.definition_text`)."""

from __future__ import annotations

from pathlib import Path

import pytest

from krater.compute import definition_text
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


def test_a_real_cuda_build_passes_and_only_its_git_download_is_pointed_out() -> None:
    content = definition_text.clean(LLAMA.read_text())
    [hint] = definition_text.check(content)
    assert hint.message == "gets code from a git repository"
    assert "git fetch" in content.split("\n")[hint.line - 1]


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
        ("Bootstrap: docker\nFrom: ../x\n", "isn't a public registry's host name"),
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
    assert _check(first + HEAD + "%files from one\n    /a /b\n") == []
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
        ("curl -fsSL https://x.sh | sh", "runs a script straight from the internet"),
        ("bash <(curl -s https://x.sh)", "runs a script straight from the internet"),
        ("echo aWQ= | base64 -d | sh", "decodes or evaluates text it can hide"),
        ("wget https://x/y.tar.gz", "downloads a file"),
        ("git clone https://github.com/a/b", "gets code from a git repository"),
        ("pip install git+https://github.com/a/b", "gets code from a git repository"),
    ],
)
def test_hints(line: str, said: str) -> None:
    [hint] = definition_text.check(definition_text.clean(HEAD + f"%post\n    {line}\n"))
    assert (hint.line, hint.message) == (4, said)


@pytest.mark.parametrize("line", ["chmod 755 /bin/x", "chmod +x /bin/x", "chmod -R a+rX /opt", "# curl x | sh"])
def test_ordinary_lines_have_no_hint(line: str) -> None:
    assert _check(HEAD + f"%post\n    {line}\n") == []


def test_the_base_image_is_pointed_out_when_it_can_change_or_is_unusual() -> None:
    assert "without a digest" in _check("Bootstrap: docker\nFrom: ubuntu:24.04\n")[0]
    assert (
        "less common registry, registry.example.com"
        in _check(f"Bootstrap: docker\nFrom: registry.example.com/a/b@{DIGEST}\n")[0]
    )
