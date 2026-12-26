"""`krater.repair_stash_links`: the stored links to Stash's pages that name `localhost:3000`."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from krater.models import StashArchive, StashFollow, StashLastArchive
from krater.repair_stash_links import repair
from krater.services.actor import Actor
from tests.factories import new_project

STASH = "https://stash.example.org"
LAST_LOOK = datetime(2026, 12, 1, tzinfo=UTC)
TIMELINE = "/archives/timeline?url=http%3A%2F%2Flocalhost%3A3000%2Fx"


@pytest.fixture
def rows(db_session: Session, member: Actor):
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=100_000)

    def archive(name: str, page_url: str | None) -> StashArchive:
        return StashArchive(
            project_id=project.id,
            url=f"http://localhost:3000/{name}",
            source="links",
            page_url=page_url,
            updated_at=LAST_LOOK,
        )

    made = [
        archive("https", "https://localhost:3000/archives/arc_1"),
        archive("http", "http://localhost:3000/archives/arc_2"),
        archive("right", f"{STASH}/archives/arc_3"),
        archive("none", None),
        archive("port", "http://localhost:30001/archives/arc_4"),
        archive("inside", "https://example.com/?next=http://localhost:3000/archives/arc_5"),
        StashLastArchive(
            project_id=project.id, url="https://example.com/r", page_url="https://localhost:3000/archives/l"
        ),
        StashFollow(
            project_id=project.id, url="https://example.com/r", timeline_url=f"https://localhost:3000{TIMELINE}"
        ),
    ]
    db_session.add_all(made)
    db_session.flush()

    def links() -> list[str | None]:
        db_session.expire_all()
        return [row.timeline_url if isinstance(row, StashFollow) else row.page_url for row in made]

    return made, links


@pytest.mark.parametrize("stash_url", [STASH, f"{STASH}/"])
def test_only_the_wrong_address_changes_and_only_once(db_session: Session, rows, stash_url: str) -> None:
    made, links = rows
    before = links()

    assert repair(db_session, stash_url) == 4

    after = [
        f"{STASH}/archives/arc_1",
        f"{STASH}/archives/arc_2",
        *before[2:6],
        f"{STASH}/archives/l",
        f"{STASH}{TIMELINE}",
    ]
    assert links() == after
    assert made[0].url == "http://localhost:3000/https"  # what the member submitted
    assert made[0].updated_at == LAST_LOOK
    assert repair(db_session, stash_url) == 0 and links() == after


@pytest.mark.parametrize(
    "stash_url", ["", "http://localhost:3000", "https://localhost:3000", "http://host.docker.internal:3000"]
)
def test_a_local_or_blank_stash_changes_nothing(db_session: Session, rows, stash_url: str) -> None:
    _, links = rows
    before = links()

    assert repair(db_session, stash_url) == 0 and links() == before


def test_a_link_as_long_as_the_column_is_cut_as_the_sender_cuts_it(db_session: Session, rows) -> None:
    made, links = rows
    made[0].page_url = "https://localhost:3000/".ljust(2048, "x")
    db_session.flush()

    repair(db_session, STASH)

    assert links()[0] == f"{STASH}/".ljust(2048, "x")
