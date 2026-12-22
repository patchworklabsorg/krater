"""`krater sifs`, and `krater submit --sif`."""

from __future__ import annotations

import hashlib
import json
import os

import httpx
import pytest
from test_cli import PROJECT, SUBMIT, Fake, _login

from krater_cli.api import KraterError
from krater_cli.main import run
from krater_cli.resolve import ResolveError

CONTENT = b"0123456789"  # in parts of 4 bytes
BASE = f"/api/v1/projects/{PROJECT}/sifs"


def _row(state: str, **fields) -> dict:
    return {
        "id": "s1",
        "name": "lab.sif",
        "state": state,
        "error": None,
        "sha256": None,
        "size_bytes": len(CONTENT),
        "created_at": "2026-12-22T09:00:00+00:00",
        **fields,
    }


class SifsFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.stored: dict[str, bytes] = {}
        self.completed: dict | None = None
        self.completes = 0
        self.deleted: list[str] = []
        self.states = [_row("uploaded"), _row("ready", sha256="ab" * 32)]
        self.listed: dict = {"off": None, "sifs": [_row("ready")]}
        self.outages = 0
        self.refusal = 0
        self.on_part = lambda: None
        #: What `complete` answers in turn, after it did its work. An exception is a lost answer.
        self.lost: list[int | BaseException] = []
        #: What the upload is when the command gives up on it, and how often Krater answers 502 to that first.
        self.left = _row("uploading")
        self.unreachable = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "storage.test":
            assert "authorization" not in request.headers  # Krater's sign-in is not for the storage
            self.on_part()
            if self.outages:
                self.outages -= 1
                return httpx.Response(503)
            if self.refusal:
                return httpx.Response(self.refusal)
            self.stored[path] = request.content
            return httpx.Response(200, headers={"ETag": f'"{path[1:]}"'})
        if path == BASE and request.method == "POST":
            self.begun = json.loads(request.content)
            parts = [f"https://storage.test/{n}" for n in range(3)]
            return httpx.Response(201, json={**_row("uploading"), "part_bytes": 4, "parts": parts})
        if path == BASE:
            return httpx.Response(200, json=self.listed)
        if path == f"{BASE}/s1/complete":
            self.completed = json.loads(request.content)
            self.completes += 1
            if self.lost:
                answer = self.lost.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                return httpx.Response(answer)
            return httpx.Response(200, json=_row("uploaded"))
        if path == f"{BASE}/s1" and request.url.params.get("unfinished") == "true":
            assert request.method == "DELETE"
            if self.unreachable:
                self.unreachable -= 1
                return httpx.Response(502)
            if self.left["state"] != "uploading":
                return httpx.Response(200, json=self.left)
            self.deleted.append("s1")
            return httpx.Response(200, json=_row("deleted"))
        if path.startswith(BASE) and request.method == "DELETE":
            self.deleted.append(path.rpartition("/")[2])
            return httpx.Response(200, json={"ok": True})
        if path == f"{BASE}/s1":
            return httpx.Response(200, json=self.states.pop(0))
        return super().handler(request)


@pytest.fixture
def fake() -> SifsFake:
    return SifsFake()


@pytest.fixture
def http(fake) -> httpx.Client:
    http = httpx.Client(transport=httpx.MockTransport(fake.handler))
    _login(http, [])
    return http


@pytest.fixture
def path(tmp_path) -> str:
    path = tmp_path / "lab.sif"
    path.write_bytes(CONTENT)
    return str(path)


def _run(http, *args: str) -> tuple[int, str]:
    lines: list[str] = []
    code = run(["sifs", *args], http=http, say=lines.append, sleep=lambda _: None)
    return code, "\n".join(lines)


def test_a_file_goes_up_in_parts_with_its_sha256_and_is_awaited(http, fake, path) -> None:
    code, said = _run(http, "upload", PROJECT, path)
    assert code == 0 and "lab.sif is ready" in said
    assert fake.begun == {"name": "lab.sif", "size": 10}
    assert fake.stored == {"/0": b"0123", "/1": b"4567", "/2": b"89"}
    assert fake.completed == {"etags": ['"0"', '"1"', '"2"'], "sha256": hashlib.sha256(CONTENT).hexdigest()}
    assert fake.states == [] and fake.deleted == []


def test_json_prints_only_the_result(http, fake, path) -> None:
    lines: list[str] = []
    assert (
        run(["--json", "sifs", "upload", PROJECT, path, "--as", "x"], http=http, say=lines.append, sleep=lambda _: None)
        == 0
    )
    assert json.loads("\n".join(lines))["state"] == "ready" and fake.begun["name"] == "x"


def test_a_refused_file_ends_with_kraters_reason(http, fake, path) -> None:
    fake.states = [_row("failed", error="The uploaded file isn't a SIF.")]
    with pytest.raises(KraterError, match="isn't a SIF"):
        _run(http, "upload", PROJECT, path)


def test_a_file_that_changes_meanwhile_is_not_completed(http, fake, path) -> None:
    def grow() -> None:
        with open(path, "ab") as handle:
            handle.write(b"more")

    fake.on_part = grow
    with pytest.raises(KraterError, match="changed during the upload"):
        _run(http, "upload", PROJECT, path)
    assert fake.completed is None and fake.deleted == ["s1"]


def test_a_file_rewritten_at_the_same_size_is_not_completed(http, fake, path) -> None:
    fake.on_part = lambda: os.utime(path, (1, 1))
    with pytest.raises(KraterError, match="changed during the upload"):
        _run(http, "upload", PROJECT, path)
    assert fake.completed is None and fake.deleted == ["s1"]


def test_a_short_outage_of_the_storage_is_tried_again(http, fake, path) -> None:
    fake.outages = 3
    assert _run(http, "upload", PROJECT, path)[0] == 0
    assert b"".join(fake.stored[f"/{n}"] for n in range(3)) == CONTENT


@pytest.mark.parametrize(("outages", "refusal"), [(4, 0), (0, 403)])
def test_an_upload_that_fails_is_deleted(http, fake, path, outages, refusal) -> None:
    fake.outages, fake.refusal = outages, refusal
    with pytest.raises(KraterError, match="refused the upload"):
        _run(http, "upload", PROJECT, path)
    assert fake.completed is None and fake.deleted == ["s1"]


LOST = [502, 500, httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut off")]


@pytest.mark.parametrize("lost", [*([each] for each in LOST), LOST])
def test_a_lost_answer_at_the_end_deletes_no_finished_upload(http, fake, path, lost) -> None:
    fake.lost, fake.left, fake.unreachable = list(lost), _row("uploaded"), 3
    code, said = _run(http, "upload", PROJECT, path)
    assert code == 0 and "lab.sif is ready" in said
    assert fake.lost == fake.states == fake.deleted == [] and fake.completes == min(len(lost) + 1, 4)


def test_stopping_at_the_end_deletes_no_finished_upload(http, fake, path) -> None:
    fake.lost, fake.left = [KeyboardInterrupt()], _row("uploaded")
    with pytest.raises(KeyboardInterrupt):
        _run(http, "upload", PROJECT, path)
    assert fake.deleted == []


def test_an_upload_that_krater_didnt_finish_is_deleted(http, fake, path) -> None:
    fake.lost = list(LOST)
    with pytest.raises(httpx.RemoteProtocolError):
        _run(http, "upload", PROJECT, path)
    assert fake.deleted == ["s1"]


def test_a_file_refused_before_the_last_answer_came_says_why(http, fake, path) -> None:
    fake.lost, fake.left = [502, 409], _row("failed", error="The uploaded file isn't a SIF.")
    with pytest.raises(KraterError, match="Krater refused lab.sif: The uploaded file isn't a SIF."):
        _run(http, "upload", PROJECT, path)
    assert fake.deleted == []


def test_an_upload_stays_when_krater_cant_be_asked(http, fake, path, capsys) -> None:
    fake.lost, fake.unreachable = list(LOST), 4
    with pytest.raises(httpx.RemoteProtocolError):
        run(["--json", "sifs", "upload", PROJECT, path], http=http, say=lambda _: None, sleep=lambda _: None)
    assert fake.deleted == [] and "keeps upload s1" in capsys.readouterr().err


def test_a_missing_file_asks_krater_nothing(http, fake) -> None:
    with pytest.raises(ResolveError, match="Couldn't read"):
        _run(http, "upload", PROJECT, "/no/such.sif")
    assert not hasattr(fake, "begun")


def test_the_list_says_what_can_run_and_why_not(http, fake) -> None:
    fake.listed = {
        "off": "An admin has to allow uploaded SIFs for this project first.",
        "sifs": [_row("uploaded"), _row("failed", name="arm.sif", error="The SIF isn't for amd64.", size_bytes=None)],
    }
    code, said = _run(http, "list", PROJECT)
    assert code == 0
    for text in ("An admin has to allow", "checking", "arm.sif: The SIF isn't for amd64.", "2026-12-22 09:00"):
        assert text in said
    fake.listed = {"off": None, "sifs": []}
    assert "No uploaded SIFs." in _run(http, "list", PROJECT)[1]


def test_rm_takes_a_name_or_an_id(http, fake) -> None:
    fake.listed["sifs"] = [_row("ready"), _row("ready", id="s2", name="two"), _row("failed", id="s3", name="two")]
    assert _run(http, "rm", PROJECT, "lab.sif")[0] == 0
    assert _run(http, "rm", PROJECT, "s3")[0] == 0
    for ref, message in (("two", "Give an id"), ("none", "no uploaded SIF")):
        with pytest.raises(ResolveError, match=message):
            _run(http, "rm", PROJECT, ref)
    assert fake.deleted == ["s1", "s3"]


def _without_image(argv: list[str]) -> list[str]:
    at = argv.index("--image")
    return argv[:at] + argv[at + 2 :]


def test_a_job_names_a_sif_and_no_image(http, fake, tmp_path) -> None:
    args = [*_without_image(SUBMIT), "--limit", "0.1"]
    assert run([*args, "--sif", "lab.sif"], http=http, say=lambda _: None) == 0
    job = tmp_path / "job.toml"
    job.write_text('sif = "lab.sif"\n')
    assert run([*args, "-f", str(job)], http=http, say=lambda _: None) == 0
    for queued in fake.jobs:
        assert queued["body"]["sif"] == "lab.sif" and "image" not in queued["body"]
    assert len(fake.jobs) == 2


@pytest.mark.parametrize("other", [["--image", "ubuntu:24.04"], ["--definition", "2"], ["--box"]])
def test_a_sif_goes_with_nothing_else_to_run(http, fake, other) -> None:
    args = [*_without_image(SUBMIT), "--limit", "0.1", "--sif", "lab.sif", *other]
    lines: list[str] = []
    assert run(args, http=http, say=lines.append) == 2
    assert "--sif replaces" in "\n".join(lines) and fake.jobs == []


def test_krater_run_refuses_one(http) -> None:
    lines: list[str] = []
    assert run(["run", "--sif", "lab.sif", "--command", "true"], http=http, say=lines.append) == 2
    assert "apptainer exec" in "\n".join(lines)
