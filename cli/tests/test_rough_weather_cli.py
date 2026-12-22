"""The `krater` command when the network, storage or the person typing lets it down."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request

import httpx
import pytest

from krater_cli import api, auth, main
from krater_cli.api import KraterError
from krater_cli.main import run

PROJECT = "11111111-1111-4111-8111-111111111111"
JOB = "22222222-2222-4222-8222-222222222222"
SUBMIT = ["submit", PROJECT, "--name", "train", "--image", "x", "--command", "go", "--limit", "0.10"]


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch) -> None:
    monkeypatch.setattr(api.auth, "current", lambda http: {"url": "https://krater.test", "access_token": "t"})
    monkeypatch.setattr(main, "STORAGE_PAUSES", (0.0, 0.0))


def _http(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("trouble", [httpx.ReadTimeout("slow"), httpx.ReadError("cut"), 502, 504])
def test_a_submit_with_no_answer_says_to_look_before_trying_again(trouble) -> None:
    """Trying again blindly would rent a second machine."""

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(trouble, Exception):
            raise trouble
        return httpx.Response(trouble)

    with pytest.raises(KraterError, match=r"may or may not be queued.*krater jobs 11111111"):
        run(SUBMIT, http=_http(handler), sleep=lambda _: None, say=lambda _: None)


def test_a_refused_submit_names_the_option_to_give(capsys) -> None:
    refusal = {"error": "Check the job.", "fields": {"provider": "Choose where the job runs: vast, lambda."}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json=refusal)

    with pytest.raises(KraterError) as raised:
        run(SUBMIT, http=_http(handler), say=lambda _: None)
    main.report(raised.value)
    assert "  --provider: Choose where the job runs: vast, lambda." in capsys.readouterr().err


def test_one_bad_file_does_not_end_a_download(tmp_path) -> None:
    files = [
        {"area": "outputs", "name": name, "size_bytes": 2, "url": f"https://store.test/{name}"}
        for name in ("bad", "flaky", "good")
    ]
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "krater.test":
            return httpx.Response(200, json={"files": files})
        name = request.url.path[1:]
        asked.append(name)
        if name == "bad":
            return httpx.Response(500)
        if name == "flaky" and asked.count("flaky") == 1:
            raise httpx.ReadError("cut off")
        return httpx.Response(200, content=b"ok")

    said: list[str] = []
    assert run(["download", JOB, str(tmp_path)], http=_http(handler), say=said.append) == 1

    assert (tmp_path / "outputs" / "flaky").read_bytes() == b"ok" == (tmp_path / "outputs" / "good").read_bytes()
    assert "outputs/bad  failed: store.test answered 500." in said
    assert said[-1].startswith("Saved 2 files, 1 failed")


def test_an_upload_rides_out_a_moment_of_storage_trouble(tmp_path) -> None:
    (tmp_path / "data.csv").write_text("a,b")
    puts: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(request.read())
            return httpx.Response(503 if len(puts) == 1 else 200, headers={"ETag": "e"})
        if request.method == "POST":
            return httpx.Response(200, json={"url": "https://store.test/put"})
        return httpx.Response(200, json={"inputs": []})

    assert run(["inputs", "upload", PROJECT, str(tmp_path / "data.csv")], http=_http(handler), say=lambda _: None) == 0
    assert puts == [b"a,b", b"a,b"]


@pytest.mark.parametrize(("text", "minutes"), [("90m", 90), ("8h", 480), ("2d", 2880), ("240", 240)])
def test_limits_take_a_duration_or_minutes(text, minutes) -> None:
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.read()))
        return httpx.Response(200, json={"changed": []})

    assert run(["limits", JOB, "--max-runtime", text], http=_http(handler), say=lambda _: None) == 0
    assert sent == [{"max_runtime_minutes": minutes}]


@pytest.mark.parametrize("text", ["inf", "nan", "-3", "soon"])
def test_a_senseless_duration_is_refused_without_a_crash(text) -> None:
    with pytest.raises(SystemExit) as raised:
        run(["limits", JOB, f"--max-runtime={text}"], http=_http(lambda _: httpx.Response(500)))
    assert raised.value.code == 2


def test_names_teammates_typed_cannot_drive_the_terminal() -> None:
    row = {
        "id": JOB, "kind": "job", "state": "queued", "target_usd_per_hour": "0.1", "max_usd_per_hour": "0.1",
        "spend_cents": 0, "name": "\x1b[2Jtrain",
    }  # fmt: skip
    said: list[str] = []
    run(["jobs", PROJECT], http=_http(lambda _: httpx.Response(200, json={"jobs": [row]})), say=said.append)
    assert "\x1b" not in "".join(said) and "train" in said[-1]


def test_a_missing_file_and_no_keyboard_are_said_plainly(capsys, monkeypatch) -> None:
    with pytest.raises(SystemExit) as raised:
        main.main(["update", PROJECT, "-f", "no-such-notes.md"])
    assert raised.value.code == 1
    assert "krater: no-such-notes.md: No such file" in capsys.readouterr().err
    assert main.report(EOFError()) == 1
    assert "needs an answer" in capsys.readouterr().err


def test_output_a_console_cannot_show_does_not_crash_it(monkeypatch) -> None:
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    monkeypatch.setattr(main, "run", lambda argv, http: print("\u6a21\u578b train") or 0)
    with pytest.raises(SystemExit):
        main.main(["jobs"])
    main.sys.stdout.flush()
    assert raw.getvalue().strip() == b"?? train"


def _arrive(server, path: str) -> int:
    try:
        with urllib.request.urlopen(server.redirect_uri.removesuffix("/callback") + path, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.mark.parametrize(
    ("path", "code", "refused"),
    [("/callback?code=c&state=s", "c", False), ("/callback?error=access_denied&state=s", None, True)],
)
def test_the_sign_in_waits_past_a_request_that_is_not_the_answer(path, code, refused) -> None:
    server = auth._LoopbackServer()
    got: list = []
    waiting = threading.Thread(target=lambda: got.append(server.wait(20)))
    waiting.start()
    assert _arrive(server, "/favicon.ico") == 404
    assert _arrive(server, path) == 200
    waiting.join(10)
    assert got == [(code, "s")] and server.refused is refused
