"""`krater ssh` into a running job: what it asks Krater, what ssh gets, and the program that carries ssh's bytes."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from test_cli import JOB, Fake, _login, _show_ready
from websockets.sync.server import serve

from krater_cli import shell
from krater_cli.api import KraterError
from krater_cli.main import run

KEY = "ssh-ed25519 " + "A" * 68
TICKET = "t" * 40


class ShellFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict] = []
        self.answer: tuple[int, dict] = (
            201,
            {
                "session": "s",
                "ticket": TICKET,
                "host_key": KEY,
                "machine": None,
                "machines": 1,
                "ends_at": "2026-12-27T12:00:00+00:00",
                "minutes": 60,
                "idle_minutes": 10,
            },
        )
        self.details[JOB].update(kind="job", shell={"ready": True, "why_not": None}, name="train")

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/jobs/{JOB}/shell":
            self.sent.append(json.loads(request.content))
            return httpx.Response(self.answer[0], json=self.answer[1])
        return super().handler(request)


@pytest.fixture
def fake() -> ShellFake:
    return ShellFake()


@pytest.fixture
def http(fake) -> httpx.Client:
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    _login(client, [])
    return client


class Ssh:
    """Stands in for `ssh`: what it was started with, and what its files said at that time."""

    def __init__(self, why: str | None = None) -> None:
        self.why = why
        self.command: list[str] = []

    def __call__(self, command: list[str], *, env: dict[str, str]) -> int:
        self.command, self.env = command, env
        self.options = dict(word[2:].split("=", 1) for word in command if word.startswith("-o"))
        self.known = Path(self.options["UserKnownHostsFile"].strip('"')).read_text(encoding="ascii")
        if self.why is not None:
            Path(env[shell.REASON_FILE]).write_text(self.why, encoding="ascii")
        return 7


def _ssh(http, argv: list[str], ssh=None, which=lambda name: name) -> tuple[int, list[str], Ssh]:
    said: list[str] = []
    ssh = ssh or Ssh()
    return run(["ssh", *argv], http=http, say=said.append, which=which, call_ssh=ssh), said, ssh


def test_ssh_checks_the_jobs_key_and_the_ticket_is_on_no_command_line(http, fake) -> None:
    code, said, ssh = _ssh(http, [JOB, "--", "-i", "key", "nvidia-smi", "-L"], Ssh("idle"))
    assert (code, fake.sent) == (7, [{}])
    assert ssh.command[-5:] == ["-i", "key", "job@krater-job", "nvidia-smi", "-L"]
    assert ssh.known == f"krater-job {KEY}\n"
    options = ssh.options
    assert options["StrictHostKeyChecking"] == "yes" and options["HostKeyAlias"] == "krater-job"
    assert options["ServerAliveInterval"] == "0" and options["ClearAllForwardings"] == "yes"
    assert TICKET not in " ".join(ssh.command) + "".join(said)
    assert ssh.env[shell.TICKET] == TICKET
    assert ssh.env[shell.ADDRESS] == "wss://krater.test/shell/v1/connect"
    assert "10 minutes without typing" in said[1]
    assert said[-1] == "The shell ended: nothing was typed for too long."
    assert not Path(options["UserKnownHostsFile"].strip('"')).exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["--machine", "2", "--reason", "It hangs.", JOB],
        [JOB, "--machine", "2", "--reason=It hangs."],
    ],
)
def test_a_machine_and_a_reason_go_to_krater(http, fake, argv) -> None:
    fake.answer[1].update(machine=2, machines=4)
    _, said, ssh = _ssh(http, argv)
    assert fake.sent == [{"machine": 2, "reason": "It hangs."}]
    assert "machine 2 of 4" in said[0]
    assert ssh.command[-1] == "job@krater-job" and ssh.options["RequestTTY"] == "yes"


@pytest.mark.parametrize(
    "extra", [["-L", "8888:localhost:8888"], ["-A"], ["-R80:x:80"], ["-N"], ["-o", "x", "-D", "1"]]
)
def test_what_a_jobs_shell_does_not_have_opens_no_session(http, fake, extra) -> None:
    code, said, ssh = _ssh(http, [JOB, "--", *extra])
    assert (code, fake.sent, ssh.command) == (2, [], [])
    assert "without port forwarding" in said[0]


def test_what_krater_refuses_is_said(http, fake) -> None:
    fake.details[JOB]["shell"] = {"ready": False, "why_not": "The machine's agent is too old for a shell."}
    fake.answer = (409, {"error": "The machine's agent is too old for a shell."})
    with pytest.raises(KraterError, match="agent is too old for a shell"):
        _ssh(http, [JOB])


def test_no_session_without_ssh_or_with_a_strange_key(http, fake) -> None:
    code, said, _ = _ssh(http, [JOB], which=lambda name: None)
    assert (code, fake.sent) == (1, []) and "No ssh command" in said[0]
    fake.answer[1]["host_key"] = "ssh-ed25519 AAAA\n* ssh-ed25519 BBBB"
    code, said, ssh = _ssh(http, [JOB])
    assert (code, ssh.command) == (2, []) and "no usable key" in said[0]


def test_show_names_the_command_only_when_a_shell_can_open(http, fake) -> None:
    said: list[str] = []
    _show_ready(fake, JOB)
    fake.details[JOB].update(kind="job", state="running", shell={"ready": True, "why_not": None})
    assert run(["show", JOB], http=http, say=said.append) == 0
    assert any(line.startswith("  shell: krater ssh ") for line in said)
    said.clear()
    fake.details[JOB]["shell"] = {"ready": False, "why_not": "Shells are off there."}
    assert run(["show", JOB], http=http, say=said.append) == 0
    assert not any("krater ssh" in line for line in said)


# -- The program that ssh starts -------------------------------------------------------------------------------------


@contextlib.contextmanager
def _gateway(handler, status: int | None = None):
    seen: list = []

    def check(connection, request):
        seen.append((request.path, request.headers.get("Authorization")))
        if status is not None:
            return connection.respond(status, "no\n")
        return None

    with serve(handler, "127.0.0.1", 0, process_request=check, compression=None) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}/shell/v1/connect", seen
        server.shutdown()


def _proxy(tmp_path, address: str, data: bytes) -> tuple[bytes, bytes, str | None]:
    program = Path(shell.__file__).parent / "ssh_proxy" / "run.py"
    reason = tmp_path / "reason"
    # A folder with modules of the job's names must not be read.
    (tmp_path / "httpx.py").write_text("raise SystemExit('the current folder was used')")
    env = {**os.environ, shell.ADDRESS: address, shell.TICKET: TICKET, shell.REASON_FILE: str(reason)}
    with subprocess.Popen(
        [sys.executable, str(program)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=tmp_path,
    ) as process:
        writer = threading.Thread(target=lambda: (process.stdin.write(data), process.stdin.flush()))
        writer.start()  # its input stays open, as ssh's does until ssh ends
        out = process.stdout.read()
        err = process.stderr.read()
        process.wait(60)
        writer.join()
    return out, err, reason.read_text() if reason.exists() else None


def test_the_proxy_carries_every_byte_both_ways(tmp_path) -> None:
    data = bytes(range(256)) * 1000 + b"\r\n\x1a\n"

    def echo(socket) -> None:
        got = b""
        while len(got) < len(data):
            part = socket.recv()
            assert isinstance(part, bytes) and len(part) <= shell.MESSAGE_MOST
            got += part
            socket.send(part)
        socket.close(1000, "logout")

    with _gateway(echo) as (address, seen):
        out, err, why = _proxy(tmp_path, address, data)
    assert (out == data, err, why) == (True, b"", None)
    assert seen == [("/shell/v1/connect", f"Bearer {TICKET}")]


@pytest.mark.parametrize(
    ("code", "reason", "kept"), [(1000, "time", "time"), (1000, "\x1b[31mx", "lost"), (1001, "lost", "lost")]
)
def test_the_proxy_keeps_why_it_ended(tmp_path, code, reason, kept) -> None:
    with _gateway(lambda socket: socket.close(code, reason)) as (address, _):
        assert _proxy(tmp_path, address, b"") == (b"", b"", kept)


@pytest.mark.parametrize(("status", "kept"), [(403, "refused"), (404, "gateway"), (502, "gateway")])
def test_the_proxy_keeps_why_it_never_began(tmp_path, status, kept) -> None:
    with _gateway(lambda socket: None, status) as (address, _):
        assert _proxy(tmp_path, address, b"") == (b"", b"", kept)
    assert _proxy(tmp_path, "ws://127.0.0.1:1/x", b"") == (b"", b"", "gateway")
