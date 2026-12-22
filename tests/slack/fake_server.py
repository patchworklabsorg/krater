"""A local HTTP server that answers as Slack's Web API would, for tests of the real `slack_sdk` client."""

from __future__ import annotations

import json
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from slack_sdk import WebClient

from krater.config import Settings
from krater.slack import LiveSlackClient

#: Take the request, then break the connection without an answer.
DROP = "drop"


class FakeSlackServer:
    """`answer` is what every call gets: `DROP`, or a status and a body (a dict is sent as JSON). `answers` overrides it
    for one channel. `calls` holds the channel of each request that arrived."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.answer: str | tuple[int, dict | str] = (200, {"ok": True, "ts": "1.0"})
        self.answers: dict[str, str | tuple[int, dict | str]] = {}
        self.client: LiveSlackClient


@contextmanager
def fake_slack_server() -> Iterator[FakeSlackServer]:
    fake = FakeSlackServer()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            channel = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["channel"]
            fake.calls.append(channel)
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
    Thread(target=server.serve_forever, daemon=True).start()
    web_client = WebClient(token="xoxb-test", base_url=f"http://127.0.0.1:{server.server_port}/api/")
    fake.client = LiveSlackClient(Settings(slack_bot_token="xoxb-test"), web_client=web_client)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
