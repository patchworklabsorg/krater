"""`GET /search.json`: the rows Krater gives the shared ⌘K command bar, its own and other apps'.

The endpoint is read by a peer app's browser with `credentials: "include"`, so two things must hold
whatever happens: it never redirects, and a refusal still carries the CORS headers. Both are easy to
break by accident, and both fail silently: the bar reports "Krater did not answer".
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.services import teams
from krater.web import command_bar
from tests.web.conftest import actor_for


def _peer() -> str:
    return command_bar.peer_origins(get_settings())[0]


class TestResults:
    def test_a_member_finds_their_own_project(
        self, client: TestClient, login_as, create_project: Callable[..., object]
    ) -> None:
        user = login_as("PWLMEMBERONE")
        create_project(user, title="Gravitational lensing survey")

        rows = client.get("/search.json", params={"q": "lensing"}).json()

        assert [row["type"] for row in rows] == ["project"]
        assert rows[0]["label"] == "Gravitational lensing survey"
        assert rows[0]["path"].startswith("/projects/")

    def test_a_member_does_not_find_someone_else_s_project(
        self, client: TestClient, login_as, db_session: Session, create_project: Callable[..., object]
    ) -> None:
        other = login_as("PWLMEMBERTWO")
        create_project(other, title="Gravitational lensing survey")
        client.get("/logout")
        login_as("PWLMEMBERONE")

        assert client.get("/search.json", params={"q": "lensing"}).json() == []

    def test_a_reviewer_finds_any_project(
        self, client: TestClient, login_as, create_project: Callable[..., object]
    ) -> None:
        member = login_as("PWLMEMBERTWO")
        create_project(member, title="Gravitational lensing survey")
        client.get("/logout")
        login_as("PWLREVIEWERONE")

        rows = client.get("/search.json", params={"q": "lensing"}).json()

        assert [row["label"] for row in rows] == ["Gravitational lensing survey"]

    def test_an_admin_finds_any_project(
        self, client: TestClient, login_as, create_project: Callable[..., object]
    ) -> None:
        member = login_as("PWLMEMBERTWO")
        create_project(member, title="Gravitational lensing survey")
        client.get("/logout")
        login_as("PWLADMINONE")

        rows = client.get("/search.json", params={"q": "lensing"}).json()

        assert [row["label"] for row in rows] == ["Gravitational lensing survey"]

    def test_a_teammate_finds_the_project_they_were_invited_to(
        self,
        client: TestClient,
        login_as,
        db_session: Session,
        create_project: Callable[..., object],
        weave_stub,
    ) -> None:
        """`teams.conflict_clause` is the SQL form of the rule `/projects/{id}` uses, and that rule counts an
        invitation, not only an accepted seat."""
        lead = login_as("PWLMEMBERTWO")
        project = create_project(lead, title="Gravitational lensing survey")
        teams.invite(db_session, actor_for(lead), weave_stub, project=project, query="PWLMEMBERONE")
        db_session.flush()
        client.get("/logout")
        login_as("PWLMEMBERONE")

        rows = client.get("/search.json", params={"q": "lensing"}).json()

        assert [row["label"] for row in rows] == ["Gravitational lensing survey"]

    def test_a_query_under_two_characters_matches_nothing(
        self, client: TestClient, login_as, create_project: Callable[..., object]
    ) -> None:
        user = login_as("PWLMEMBERONE")
        create_project(user, title="Gravitational lensing survey")

        assert client.get("/search.json", params={"q": "g"}).json() == []
        assert client.get("/search.json").json() == []

    def test_sql_wildcards_are_plain_text(
        self, client: TestClient, login_as, create_project: Callable[..., object]
    ) -> None:
        user = login_as("PWLMEMBERONE")
        create_project(user, title="Gravitational lensing survey")
        create_project(user, title="A_B calibration")

        assert client.get("/search.json", params={"q": "%%"}).json() == []
        rows = client.get("/search.json", params={"q": "a_b"}).json()
        assert [row["label"] for row in rows] == ["A_B calibration"]

    def test_it_caps_the_rows(self, client: TestClient, login_as, create_project: Callable[..., object]) -> None:
        user = login_as("PWLMEMBERONE")
        for number in range(8):
            create_project(user, title=f"Lensing survey {number}")

        assert len(client.get("/search.json", params={"q": "lensing"}).json()) == 5


class TestRefusals:
    def test_signed_out_is_401_and_never_a_redirect(self, client: TestClient) -> None:
        """`require_user` answers 303 to /login, which is right for a page and wrong here: cross-origin a
        redirect is opaque, so the bar could not tell "sign in" from "you may not"."""
        response = client.get("/search.json", params={"q": "lensing"}, follow_redirects=False)

        assert response.status_code == 401
        assert "Location" not in response.headers

    def test_a_person_weave_no_longer_lists_gets_an_empty_list(
        self, client: TestClient, login_as, weave_stub, create_project: Callable[..., object]
    ) -> None:
        """Deliberately the same answer as "nothing matched": saying "you may not search Krater" is itself a
        fact about this person's standing, and the bar would ask on every keystroke."""
        user = login_as("PWLMEMBERONE")
        create_project(user, title="Gravitational lensing survey")
        weave_stub.set_active("PWLMEMBERONE", False)

        response = client.get("/search.json", params={"q": "lensing"}, follow_redirects=False)

        assert response.status_code == 200
        assert response.json() == []
        assert "lensing" not in response.text


class TestCrossOrigin:
    def test_a_registered_app_may_read_the_results(self, client: TestClient, login_as) -> None:
        login_as("PWLMEMBERONE")
        peer = _peer()

        response = client.get("/search.json", params={"q": "lensing"}, headers={"Origin": peer})

        assert response.headers["Access-Control-Allow-Origin"] == peer
        assert response.headers["Access-Control-Allow-Credentials"] == "true"
        assert "Origin" in response.headers["Vary"]

    def test_an_origin_outside_the_registry_may_not(self, client: TestClient, login_as) -> None:
        login_as("PWLMEMBERONE")

        response = client.get("/search.json", params={"q": "lensing"}, headers={"Origin": "https://evil.example"})

        assert "Access-Control-Allow-Origin" not in response.headers

    def test_an_origin_that_only_ends_with_ours_may_not(self, client: TestClient, login_as) -> None:
        login_as("PWLMEMBERONE")
        peer = _peer()

        response = client.get("/search.json", params={"q": "lensing"}, headers={"Origin": f"{peer}.evil.example"})

        assert "Access-Control-Allow-Origin" not in response.headers

    def test_a_refusal_keeps_the_headers(self, client: TestClient) -> None:
        """Without them the 401 arrives unreadable and reads as "Krater did not answer"."""
        peer = _peer()

        response = client.get("/search.json", params={"q": "lensing"}, headers={"Origin": peer})

        assert response.status_code == 401
        assert response.headers["Access-Control-Allow-Origin"] == peer

    def test_the_preflight_is_answered(self, client: TestClient) -> None:
        peer = _peer()

        response = client.options("/search.json", headers={"Origin": peer})

        assert response.status_code == 204
        assert response.headers["Access-Control-Allow-Origin"] == peer
        assert "GET" in response.headers["Access-Control-Allow-Methods"]
