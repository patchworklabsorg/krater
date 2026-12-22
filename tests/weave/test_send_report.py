"""`LiveWeaveClient.send_report`: what Krater asks Weave to email, and how it reads the answers."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable

import httpx
import pytest

from krater.config import Settings
from krater.weave import ReportEmail, ReportReceipt, WeaveReportRefused, WeaveUnavailableError
from krater.weave.live import LiveWeaveClient

MEMBER = ReportEmail(
    kind="member", reference="2027-01/member/PWLONE", subject="Hi", blocks=[{"type": "text", "text": "x"}], sub="PWLONE"
)
PARTNER = ReportEmail(
    kind="partner",
    reference="2027-01/partner/1",
    subject="Hi",
    blocks=[{"type": "text", "text": "x"}],
    to="lab@example.org",
    pdf_name="report.pdf",
    pdf=b"%PDF-1",
)


class Weave:
    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.scopes: list[str] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            self.scopes.append(dict(httpx.QueryParams(request.content.decode()))["scope"])
            return httpx.Response(200, json={"access_token": f"token-{len(self.scopes)}", "expires_in": 3600})
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def client() -> Callable[[Weave], LiveWeaveClient]:
    settings = Settings(weave_issuer="https://weave.test", weave_client_id="id", weave_client_secret="secret")
    return lambda weave: LiveWeaveClient(settings, http_client=httpx.Client(transport=httpx.MockTransport(weave)))


def _accepted(**changes) -> httpx.Response:
    return httpx.Response(202, json={"queued": 1, "sent": 0, "skipped": None, **changes})


def test_a_members_report_names_them_by_patchwork_id(client) -> None:
    weave = Weave(_accepted())

    assert client(weave).send_report(MEMBER) == ReportReceipt(queued=1)

    (request,) = weave.requests
    assert (request.method, str(request.url)) == ("POST", "https://weave.test/api/v1/monthly_reports")
    assert request.headers["authorization"] == "Bearer token-1"
    assert weave.scopes == ["reports"]
    assert json.loads(request.content) == {
        "kind": "member",
        "reference": "2027-01/member/PWLONE",
        "subject": "Hi",
        "blocks": [{"type": "text", "text": "x"}],
        "sub": "PWLONE",
    }


def test_a_partners_report_has_an_address_and_a_pdf(client) -> None:
    weave = Weave(_accepted(queued=0, skipped="opted_out"))

    assert client(weave).send_report(PARTNER) == ReportReceipt(skipped="opted_out")

    body = json.loads(weave.requests[0].content)
    assert body["to"] == "lab@example.org" and "sub" not in body
    assert body["pdf"] == {"name": "report.pdf", "data": base64.b64encode(b"%PDF-1").decode()}


def test_an_expired_token_is_fetched_again_once(client) -> None:
    weave = Weave(httpx.Response(401), _accepted())

    client(weave).send_report(MEMBER)

    assert [request.headers["authorization"] for request in weave.requests] == ["Bearer token-1", "Bearer token-2"]


def test_a_report_weave_wont_send_says_why(client) -> None:
    weave = Weave(httpx.Response(422, json={"error": "invalid_request", "error_description": "blocks[0] is wrong"}))

    with pytest.raises(WeaveReportRefused, match=r"blocks\[0\] is wrong"):
        client(weave).send_report(MEMBER)


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (httpx.Response(503, json={"error": "reports_off"}), "REPORTS_REPLY_TO"),
        (httpx.Response(403), "`reports` scope"),
        (httpx.Response(429), "429"),
        (httpx.Response(502, text="<html>"), "502"),
        (httpx.Response(202, text="<html>"), "JSON"),
        (httpx.ConnectError("refused"), "could not reach"),
    ],
)
def test_anything_else_is_tried_again_later(client, answer, says: str) -> None:
    with pytest.raises(WeaveUnavailableError, match=says):
        client(Weave(answer)).send_report(MEMBER)
