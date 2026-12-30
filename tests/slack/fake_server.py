"""A local HTTP server that answers as Slack's Web API would, for tests of the real `slack_sdk` client."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from slack_sdk import WebClient

from krater.config import Settings
from krater.slack import LiveSlackClient

#: Take the request, then break the connection without an answer.
DROP = "drop"


class FakeSlackServer:
    """`answer` is what every call gets: `DROP`, or a status and a body (a dict is sent as JSON). `answers` overrides it
    for one channel. `calls` holds the channel of each request that arrived, and `methods` what it asked for."""

    def __init__(self) -> None:
        self.calls: list[str | None] = []
        self.methods: list[str] = []
        self.url: str
        self.answer: str | tuple[int, dict | str] = (200, {"ok": True, "ts": "1.0"})
        self.answers: dict[str, str | tuple[int, dict | str]] = {}
        self.client: LiveSlackClient


@contextmanager
def fake_slack_server() -> Iterator[FakeSlackServer]:
    fake = FakeSlackServer()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            self.do_POST()

        def do_POST(self) -> None:
            # Slack's client sends JSON for some methods, and a form or a query string for the others.
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            is_form = "json" not in (self.headers.get("Content-Type") or "")
            sent = {key: values[0] for key, values in parse_qs(body).items()} if is_form else json.loads(body)
            channel = sent.get("channel")
            fake.calls.append(channel)
            fake.methods.append(urlsplit(self.path).path.rsplit("/", 1)[-1])
            answer = fake.answers.get(channel, fake.answer)
            if answer == DROP:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            status, body = answer
            is_json = isinstance(body, dict)
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if is_json else "text/html")
            self.end_headers()
            self.wfile.write((json.dumps(body) if is_json else body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    # Closing it takes until its next poll, which by default is half a second away.
    Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    fake.url = f"http://127.0.0.1:{server.server_port}/api/"
    web_client = WebClient(token="xoxb-test", base_url=fake.url)
    fake.client = LiveSlackClient(Settings(slack_bot_token="xoxb-test"), web_client=web_client)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
