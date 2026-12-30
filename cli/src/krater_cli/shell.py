"""A shell in the member's own running job: `krater ssh <job>` (docs/compute/shell.md).

The member's own `ssh` talks to a small ssh server in the job's sandbox. Between them is a WebSocket to Krater, and this
module is also the program that carries ssh's bytes over it (`proxy`, which ssh starts as its ProxyCommand). The bytes
are encrypted from end to end, and ssh checks the key of this job's server, which Krater names.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

HOST = "krater-job"
#: For the proxy: never on its command line, which other users of the computer can see.
TICKET, ADDRESS, REASON_FILE = "KRATER_SHELL_TICKET", "KRATER_SHELL_ADDRESS", "KRATER_SHELL_REASON_FILE"
MESSAGE_MOST = 32 * 1024
_HOST_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/=]{60,100}\Z")

#: Options of ssh that a job's shell doesn't have, or that would keep the connection from being its own.
_REFUSED = "ADFJKLMNOQRSWXYfgpw"
WHY = {
    "idle": "nothing was typed for too long",
    "time": "its time was over",
    "bytes": "it reached the most data that a session may move",
    "revoked": "somebody ended it, it was opened again somewhere else, or you may not use it any more",
    "no_contact": "the job's machine had no contact with Krater",
    "job_ended": "the job ended, or moves to another machine",
    "failed": "the shell in the job didn't answer",
    "lost": "the connection was lost",
    "refused": "Krater didn't take the ticket, or its gateway for shells isn't running. Try again",
    "gateway": "Krater's gateway for shells doesn't answer. Try again in a minute",
}


class ShellError(Exception):
    """The session can't be opened as asked; the message says why."""


def own_options(args: Any) -> tuple[int | None, str, list[str]]:
    """`--machine` and `--reason`, also after the job's name (`krater ssh train --machine 2`), and the rest for ssh."""
    machine, reason, rest = args.machine, args.reason or "", list(args.ssh_args)
    while rest and rest[0] != "--":
        name, joined, value = rest[0].partition("=")
        if name not in ("--machine", "--reason"):
            break
        if not joined:
            if len(rest) < 2:
                raise ShellError(f"{name} needs a value.")
            value = rest.pop(1)
        rest.pop(0)
        if name == "--reason":
            reason = value
        elif value.isascii() and value.isdigit():
            machine = int(value)
        else:
            raise ShellError("--machine needs a number, like 2.")
    return machine, reason, rest


def _quoted(word: str) -> str:
    # ssh reads % in a ProxyCommand as its own.
    word = word.replace("%", "%%")
    return f'"{word}"' if os.name == "nt" else shlex.quote(word)


def command(options: list[str], remote: list[str], known_hosts: str) -> list[str]:
    """ssh to the job. ssh takes the first value of an option, so ours come before the member's and their config."""
    for option in options:
        if option[:1] == "-" and option[1:2] in _REFUSED:
            raise ShellError(
                f"A job's shell doesn't take ssh's {option[:2]}: it is a terminal only, without port forwarding."
            )
    proxy_program = str(Path(__file__).parent / "ssh_proxy" / "run.py")
    ours = {
        "ProxyCommand": f"{_quoted(sys.executable)} {_quoted(proxy_program)}",
        "HostKeyAlias": HOST,
        "HostKeyAlgorithms": "ssh-ed25519",
        "UserKnownHostsFile": f'"{known_hosts}"',
        "GlobalKnownHostsFile": f'"{known_hosts}"',
        "StrictHostKeyChecking": "yes",
        "UpdateHostKeys": "no",
        "CheckHostIP": "no",
        "ControlMaster": "no",
        "ControlPath": "none",
        "ClearAllForwardings": "yes",
        "ForwardAgent": "no",
        "ForwardX11": "no",
        # The job's machine hears of the session with its next word to Krater, which it has once a minute.
        "ConnectTimeout": "170",
        # These would count as typing, and keep a forgotten session open.
        "ServerAliveInterval": "0",
    }
    if not remote:
        ours["RequestTTY"] = "yes"
    return ["ssh", *(f"-o{name}={value}" for name, value in ours.items()), *options, f"job@{HOST}", *remote]


def _until(ends_at: str) -> str:
    try:
        return datetime.fromisoformat(ends_at.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return "the end of its time"


def connect(
    opened: dict,
    *,
    name: str,
    url: str,
    options: list[str],
    remote: list[str],
    say: Callable[[str], None],
    call: Callable[..., int] = subprocess.call,
) -> int:
    """Run ssh for a session that Krater opened (`POST /jobs/{id}/shell`), and say why it ended."""
    host_key = str(opened.get("host_key", ""))
    if not _HOST_KEY.match(host_key):
        raise ShellError("Krater's answer has no usable key of the job.")
    where = f", machine {opened['machine']} of {opened['machines']}" if opened.get("machine") else ""
    say(f"Opening a shell in {name}{where}. This can take a minute.")
    say(
        f"It ends by {_until(str(opened['ends_at']))}, or after {opened['idle_minutes']} minutes without typing. The "
        "project's team can see who opened a shell and when, not what they type."
    )
    with tempfile.TemporaryDirectory(prefix="krater-ssh-") as folder:
        known_hosts, reason = Path(folder) / "known_hosts", Path(folder) / "reason"
        known_hosts.write_text(f"{HOST} {host_key}\n", encoding="ascii")
        scheme, _, rest = url.rstrip("/").partition("://")
        env = {
            **os.environ,
            TICKET: opened["ticket"],
            ADDRESS: f"{'ws' if scheme == 'http' else 'wss'}://{rest}/shell/v1/connect",
            REASON_FILE: str(reason),
        }
        sys.stdout.flush()  # before ssh writes there
        code = call(command(options, remote, known_hosts.as_posix()), env=env)
        try:
            why = WHY.get(reason.read_text(encoding="ascii").strip())
        except (OSError, UnicodeError):
            why = None
    if why:
        say(f"The shell ended: {why}.")
    return code


def _forward(socket: Any) -> None:
    """ssh's bytes to Krater, until ssh is gone."""
    from websockets.exceptions import ConnectionClosed

    try:
        while data := sys.stdin.buffer.raw.read(MESSAGE_MOST):  # type: ignore[attr-defined]
            socket.send(data)
    except (OSError, ConnectionClosed):
        pass
    finally:
        socket.close()


def proxy() -> int:
    """ssh's ProxyCommand: its bytes over one WebSocket. It prints nothing, since ssh has the terminal by then."""
    import httpx
    from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
    from websockets.sync.client import connect as dial

    def because(why: str) -> int:
        try:
            Path(os.environ[REASON_FILE]).write_text(why, encoding="ascii")
        except (OSError, KeyError, UnicodeError):
            pass
        return 1

    address, ticket = os.environ[ADDRESS], os.environ.pop(TICKET)
    try:
        socket = dial(
            address,
            additional_headers={"Authorization": f"Bearer {ticket}"},
            ssl=httpx.create_ssl_context() if address.startswith("wss:") else None,
            compression=None,
            max_size=MESSAGE_MOST,
            open_timeout=30,
            ping_interval=None,  # the gateway sends them
        )
    except InvalidStatus as exc:
        return because("refused" if exc.response.status_code == 403 else "gateway")
    except (OSError, WebSocketException):
        return because("gateway")
    threading.Thread(target=_forward, args=(socket,), daemon=True).start()
    try:
        while True:
            data = socket.recv()
            if isinstance(data, str):
                return because("failed")
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    except ConnectionClosed as exc:
        if exc.rcvd is None:
            because("lost")
        elif exc.rcvd_then_sent and exc.rcvd.reason != "logout":  # the other end closed it, and not `_forward`
            because(exc.rcvd.reason if exc.rcvd.reason in WHY else "lost")
        return 0
    except OSError:  # ssh is gone
        return 0
