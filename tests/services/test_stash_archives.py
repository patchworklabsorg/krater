"""`krater.services.stash_archives`: which submitted links get a `stash_archives` row, and when.

The hooks in `projects.submit`, `projects.submit_completion` and `project_updates`, the same-transaction guarantee,
one row per project and URL, the links found in the answers, the backfill, and what the project page says about each
row.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    Project,
    ReviewDecision,
    ReviewSource,
    StashArchive,
    StashArchiveState,
    StashOutputArchive,
)
from krater.services import project_updates, projects, stash_archives
from krater.services.actor import Actor
from krater.services.errors import ValidationFailed
from tests.factories import approve, new_project

REPO = "https://github.com/someone/rover"
DEMO = "https://rover.example.com/"


def _rows(session: Session, project: Project) -> list[StashArchive]:
    session.flush()
    return list(
        session.scalars(sa.select(StashArchive).where(StashArchive.project_id == project.id).order_by(StashArchive.seq))
    )


def _links(session: Session, project: Project) -> list[tuple[str, str]]:
    return [(row.source, row.url) for row in _rows(session, project)]


def _project(session: Session, member: Actor, **fields) -> Project:
    return new_project(session, member, title="Rover", write_up="A rover.", budget_requested_cents=100_000, **fields)


def test_a_draft_has_no_rows(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)

    assert stash_archives.sync_project(db_session, project) == 0
    assert _rows(db_session, project) == []


def test_submitting_a_proposal_writes_a_pending_row_for_the_repository_link(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)

    projects.submit(db_session, member, project=project)

    [row] = _rows(db_session, project)
    assert (row.source, row.url, row.state) == ("repo_url", REPO, StashArchiveState.PENDING)
    assert row.revision_id == project.current_revision_id
    assert (row.archive_id, row.page_url, row.attempts) == (None, None, 0)


def test_a_submission_without_links_writes_nothing(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member)

    projects.submit(db_session, member, project=project)

    assert _rows(db_session, project) == []


def test_the_same_link_is_written_once(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)

    assert stash_archives.sync_project(db_session, project) == 0
    assert _links(db_session, project) == [("repo_url", REPO)]


def test_a_resubmission_with_a_new_link_adds_a_row_and_keeps_the_old_one(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    projects.record_review(
        db_session,
        reviewer,
        revision=project.current_revision,
        decision=ReviewDecision.REJECT,
        source=ReviewSource.WEB,
        reason="Pick another repo.",
        weave_client=weave,
    )
    db_session.refresh(project)

    projects.update_draft(db_session, member, project=project, repo_url="https://github.com/someone/rover2")
    projects.submit(db_session, member, project=project, criteria_read=True)

    assert _links(db_session, project) == [("repo_url", REPO), ("repo_url", "https://github.com/someone/rover2")]


def test_submitting_a_completion_adds_the_demo_link(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)

    projects.start_completion(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, demo_url=DEMO)
    # The draft's demo link waits until the completion is submitted.
    assert _links(db_session, project) == [("repo_url", REPO)]

    projects.submit_completion(db_session, member, project=project)

    assert _links(db_session, project) == [("repo_url", REPO), ("demo_url", DEMO)]
    demo = _rows(db_session, project)[1]
    assert demo.revision_id == project.current_revision_id


def test_a_rolled_back_submission_leaves_no_row(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    project_id = project.id

    projects.submit(db_session, member, project=project)
    assert len(_rows(db_session, project)) == 1
    db_session.rollback()

    remaining = sa.select(sa.func.count()).select_from(StashArchive).where(StashArchive.project_id == project_id)
    assert db_session.scalar(remaining) == 0


def test_withdrawing_skips_the_rows_stash_was_not_asked_about(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)

    projects.withdraw(db_session, member, project=project)

    db_session.refresh(row)
    assert row.state is StashArchiveState.SKIPPED
    shown = stash_archives.display(row)
    assert (shown.label, shown.tone) == ("Not archived", "info")


def test_withdrawing_keeps_the_archives_stash_already_has(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_id = "arc_1"
    db_session.flush()

    assert stash_archives.cancel_pending(db_session, project) == 0
    projects.withdraw(db_session, member, project=project)

    db_session.refresh(row)
    assert row.state is StashArchiveState.ARCHIVED


def test_for_project_lists_the_rows_oldest_first(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    projects.start_completion(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, demo_url=DEMO)
    projects.submit_completion(db_session, member, project=project)

    rows = stash_archives.for_project(db_session, project)
    assert [row.url for row in rows] == [REPO, DEMO]
    assert rows[0].seq < rows[1].seq


def test_display_reads_each_state(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)

    shown = stash_archives.display(row)
    assert (shown.label, shown.tone, shown.page_url, shown.url) == ("Archive pending", "info", None, REPO)

    row.state = StashArchiveState.ARCHIVED
    row.page_url = "https://stash.test/archives/1"
    for status, label, tone in [
        (None, "Archiving", "info"),
        ("queued", "Archiving", "info"),
        ("running", "Archiving", "info"),
        ("done", "Archived", "good"),
        ("partial", "Partly archived", "info"),
        ("failed", "Archive failed", "bad"),
        ("missing", "Archive removed", "bad"),
    ]:
        row.archive_status = status
        shown = stash_archives.display(row)
        assert (shown.label, shown.tone, shown.page_url) == (label, tone, "https://stash.test/archives/1"), status

    row.state = StashArchiveState.FAILED
    assert (stash_archives.display(row).label, stash_archives.display(row).tone) == ("Not archivable", "bad")


def test_display_names_the_problem_when_stash_says_why(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_status = "partial"
    row.problem_hint = "The source is private. Ask the owner to share it, then run the archive again."

    for code, label, tone, fixable in [
        ("not_public", "Link is private", "bad", True),
        ("not_found", "Link is dead", "bad", True),
        ("blocked", "Site refused the archiver", "info", False),
        ("too_large", "Too large to archive", "info", False),
        ("timeout", "Archive timed out", "info", False),
        ("tool_failed", "Partly archived", "info", False),
    ]:
        row.problem_code = code
        shown = stash_archives.display(row)
        assert (shown.label, shown.tone, shown.detail, shown.problem_code) == (label, tone, row.problem_hint, code), (
            code
        )
        assert row.submitter_can_fix is fixable, code

    # A problem on a done archive is stale: the status wins and the hint is not shown.
    row.archive_status = "done"
    shown = stash_archives.display(row)
    assert (shown.label, shown.detail) == ("Archived", None)


def test_problems_for_team_keeps_only_what_the_member_can_fix(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_status = "failed"

    row.problem_code = "blocked"
    assert stash_archives.problems_for_team(db_session, project) == []

    row.problem_code = "not_found"
    row.problem_hint = "Nothing is at that URL."
    [shown] = stash_archives.problems_for_team(db_session, project)
    assert (shown.url, shown.label, shown.detail) == (
        REPO,
        "Link is dead",
        "Nothing is at this link. Send the right URL.",
    )


def test_a_private_github_repository_asks_the_team_to_invite_pwlbot(db_session: Session, member: Actor) -> None:
    other = "https://docs.example.com/slides"
    project = _project(db_session, member, repo_url=REPO, links=[other])
    projects.submit(db_session, member, project=project)
    rows = _rows(db_session, project)
    for row in rows:
        row.state = StashArchiveState.ARCHIVED
        row.archive_status = "partial"
        row.problem_code = "not_public"
        row.problem_hint = "This needs a sign-in. For a GitHub repository, invite pwlbot with read access."

    shown = {line.url: line.detail for line in stash_archives.problems_for_team(db_session, project)}

    assert shown[REPO] == (
        "Stash can't read this repository. If it is private, invite pwlbot (https://github.com/pwlbot) to it with "
        "read access, or make it public, then send it again."
    )
    # Another link keeps the old sentence: pwlbot can't help there.
    assert shown[other] == "This link needs a sign-in or a share. Make it public, or send a public URL."

    # A Stash without a GitHub token doesn't name pwlbot, and Krater doesn't either.
    rows[0].problem_hint = "This link needs a sign-in. Make it public."
    shown = {line.url: line.detail for line in stash_archives.problems_for_team(db_session, project)}
    assert shown[REPO] == "This link needs a sign-in or a share. Make it public, or send a public URL."


def test_problems_for_team_ignores_a_link_the_project_no_longer_submits_and_an_archive_still_running(
    db_session: Session, member: Actor
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_status = "running"  # Stash reports a problem while another capture still runs
    row.problem_code = "not_public"
    row.problem_hint = "Stash's hint"
    assert stash_archives.problems_for_team(db_session, project) == []

    row.archive_status = "failed"
    [shown] = stash_archives.problems_for_team(db_session, project)
    assert shown.detail == "This link needs a sign-in or a share. Make it public, or send a public URL."

    # The member sends another link: the old one is no longer part of the submission.
    project.repo_url = "https://github.com/someone/rover2"
    db_session.flush()
    assert stash_archives.problems_for_team(db_session, project) == []


def test_a_resubmission_with_the_same_link_asks_stash_again_after_a_problem_the_member_fixed(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    [row] = _rows(db_session, project)
    first_revision_id = row.revision_id
    row.state = StashArchiveState.ARCHIVED
    row.archive_id = "arc_1"
    row.page_url = "https://stash.test/archives/1"
    row.archive_status = "failed"
    row.problem_code = "not_public"
    row.problem_hint = "private"
    row.attempts = 3
    row.last_status = 201
    db_session.flush()

    # An amendment with the same link, after the member made the repository public.
    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)

    [row] = _rows(db_session, project)
    assert row.state is StashArchiveState.PENDING
    assert row.revision_id == project.current_revision_id != first_revision_id
    assert (row.archive_id, row.archive_status, row.problem_code, row.attempts, row.last_status) == (
        None,
        None,
        None,
        0,
        None,
    )
    assert stash_archives.problems_for_team(db_session, project) == []

    # A second submit of the same revision changes nothing more.
    assert stash_archives.sync_project(db_session, project) == 0


def test_a_resubmission_leaves_an_archive_alone_when_the_problem_is_not_the_members(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_id = "arc_1"
    row.archive_status = "partial"
    row.problem_code = "blocked"
    db_session.flush()

    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)

    [row] = _rows(db_session, project)
    assert (row.state, row.archive_id, row.problem_code) == (StashArchiveState.ARCHIVED, "arc_1", "blocked")


# --------------------------------------------------------------------------------------------------
# Other links, links in the answers, links in updates, and the backfill
# --------------------------------------------------------------------------------------------------

SLIDES = "https://docs.google.com/presentation/d/abc/edit"
PAPER = "https://arxiv.org/abs/2401.00001"


def test_urls_in_text_reads_plain_and_markdown_links() -> None:
    text = (
        f"Our [slides]({SLIDES}). See <{PAPER}>, and https://en.wikipedia.org/wiki/Rover_(robot).\n"
        f"(Also https://example.com/a), {SLIDES} again, ![chart](/projects/x/images/1.png) and ftp://old.example."
    )

    assert stash_archives.urls_in_text(text) == [
        SLIDES,
        PAPER,
        "https://en.wikipedia.org/wiki/Rover_(robot)",
        "https://example.com/a",
    ]


def test_a_submission_archives_its_fields_and_the_links_in_its_write_up(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.update_draft(
        db_session,
        member,
        project=project,
        links=[SLIDES, f"  {PAPER} ", SLIDES],
        write_up=f"A rover. Code at {REPO} and the paper at {PAPER}; data from https://data.example.org/set.",
        training_data="See https://huggingface.co/datasets/rover.",
        experience="I made https://github.com/someone/earlier-project before.",
        summary="A rover, see https://rover.example.org.",
    )
    assert project.current_revision.links == [SLIDES, PAPER]

    projects.submit(db_session, member, project=project)

    # The fields first, then the write-up; a URL already archived isn't asked for twice. The links in the other
    # answers (past experience, a dataset, the summary) are not the project's, so they get no archive.
    assert _links(db_session, project) == [
        ("repo_url", REPO),
        ("links", SLIDES),
        ("links", PAPER),
        ("write_up", "https://data.example.org/set"),
    ]


def test_links_in_the_answers_stop_at_the_cap(db_session: Session, member: Actor) -> None:
    many = " ".join(f"https://cite.example.org/{n}" for n in range(stash_archives.MAX_TEXT_LINKS + 5))
    project = _project(db_session, member)
    projects.update_draft(db_session, member, project=project, write_up=many, links=[SLIDES])

    projects.submit(db_session, member, project=project)

    rows = _rows(db_session, project)
    assert rows[0].url == SLIDES  # the team's own links always count
    assert len(rows) == 1 + stash_archives.MAX_TEXT_LINKS


def test_other_links_are_checked_like_the_repo_link(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member)

    with pytest.raises(ValidationFailed) as bad:
        projects.update_draft(db_session, member, project=project, links=[SLIDES, "javascript:alert(1)"])
    assert set(bad.value.errors) == {"links"}

    too_many = [f"https://slides.example.org/{n}" for n in range(projects.MAX_LINKS + 1)]
    with pytest.raises(ValidationFailed):
        projects.update_draft(db_session, member, project=project, links=too_many)


def test_a_completion_starts_with_the_approved_links_and_archives_new_ones(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member)
    projects.update_draft(db_session, member, project=project, links=[SLIDES])
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)

    draft = projects.start_completion(db_session, member, project=project)
    assert draft.links == [SLIDES]
    projects.update_draft(db_session, member, project=project, links=[SLIDES, PAPER])
    assert project.approved_revision.links == [SLIDES]  # the approved revision keeps its own list
    projects.submit_completion(db_session, member, project=project)

    assert _links(db_session, project) == [("links", SLIDES), ("links", PAPER)]


def test_an_update_archives_its_links(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)

    project_updates.post(db_session, member, project=project, body=f"Talk slides: {SLIDES}. Repo: {REPO}.")

    assert _links(db_session, project) == [("repo_url", REPO), ("update", SLIDES)]
    update_row = _rows(db_session, project)[1]
    assert update_row.revision_id is None
    assert stash_archives.display(update_row).source == "Update"


def test_backfill_adds_the_links_of_projects_submitted_before_and_only_once(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    old = _project(db_session, member, repo_url=REPO)
    projects.update_draft(db_session, member, project=old, write_up=f"Slides: {SLIDES}")
    projects.submit(db_session, member, project=old)
    old = approve(db_session, reviewer, old, weave)
    project_updates.post(db_session, member, project=old, body=f"Paper: {PAPER}")
    # As if both had happened before Krater archived these links.
    db_session.execute(sa.delete(StashArchive).where(StashArchive.project_id == old.id))
    # An open amendment draft: the backfill reads the approved revision, not the draft.
    projects.start_amendment(db_session, member, project=old)
    projects.update_draft(db_session, member, project=old, write_up="https://draft.example.org/")
    draft = _project(db_session, member, repo_url="https://github.com/someone/draft")
    withdrawn = _project(db_session, member, repo_url="https://github.com/someone/gone")
    projects.submit(db_session, member, project=withdrawn)
    projects.withdraw(db_session, member, project=withdrawn)
    db_session.execute(sa.delete(StashArchive).where(StashArchive.project_id == withdrawn.id))

    # The repository link is left out: the open draft may have changed it (see the next test).
    assert stash_archives.backfill(db_session) == 2

    assert _links(db_session, old) == [("write_up", SLIDES), ("update", PAPER)]
    assert _rows(db_session, draft) == []
    assert _rows(db_session, withdrawn) == []
    assert stash_archives.backfill(db_session) == 0


def test_urls_in_text_stops_at_pasted_quotes_braces_and_full_width_punctuation() -> None:
    text = (
        "“https://x.org/paper” \\url{https://x.org/tex} 见 https://example.com：8080 和 https://zh.wikipedia.org/wiki/火星。"
        " https://user:token@private.example.org/ https://a／b.example.org"
    )

    assert stash_archives.urls_in_text(text) == [
        "https://x.org/paper",
        "https://x.org/tex",
        "https://example.com",
        "https://zh.wikipedia.org/wiki/火星",
    ]


def test_odd_text_never_fails_a_submission_or_an_update(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    odd = "参见 https://example.com？ and https://a／b.example.org"
    project = _project(db_session, member)
    projects.update_draft(db_session, member, project=project, write_up=odd)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)

    project_updates.post(db_session, member, project=project, body=odd)

    assert _links(db_session, project) == [("write_up", "https://example.com")]
    other = _project(db_session, member)
    with pytest.raises(ValidationFailed):
        projects.update_draft(db_session, member, project=other, links=["https://a／b.example.org"])


def test_backfill_leaves_out_a_repo_link_an_open_draft_may_have_changed(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.update_draft(db_session, member, project=project, links=[SLIDES])
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    db_session.execute(sa.delete(StashArchive).where(StashArchive.project_id == project.id))
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, repo_url="https://github.com/someone/unsent")

    stash_archives.backfill(db_session)

    assert _links(db_session, project) == [("links", SLIDES)]


def test_a_submission_asks_again_for_an_update_link_the_team_fixed(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    project_updates.post(db_session, member, project=project, body=f"Slides: {SLIDES}")
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_id, row.archive_status, row.problem_code = "arc_1", "failed", "not_public"
    row.archive_completed_at = row.created_at
    db_session.flush()

    projects.start_completion(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, links=[SLIDES])
    projects.submit_completion(db_session, member, project=project)

    [row] = _rows(db_session, project)
    assert (row.state, row.revision_id, row.problem_code) == (
        StashArchiveState.PENDING,
        project.current_revision_id,
        None,
    )


def test_a_link_with_a_user_name_or_password_is_refused_in_every_field(db_session: Session, member: Actor) -> None:
    secret = "https://user:ghp_token@github.com/org/private"
    project = _project(db_session, member)

    for fields in ({"repo_url": secret}, {"demo_url": secret}, {"links": [secret]}):
        with pytest.raises(ValidationFailed) as refused:
            projects.update_draft(db_session, member, project=project, **fields)
        assert "user name and password" in next(iter(refused.value.errors.values()))


def test_a_pipe_in_a_query_stays_in_the_link() -> None:
    url = "https://fonts.googleapis.com/css?family=Roboto|Open+Sans"

    assert stash_archives.urls_in_text(f"Fonts: {url}.") == [url]


def test_an_update_link_asked_again_for_a_submission_takes_its_source(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member)
    projects.submit(db_session, member, project=project)
    project = approve(db_session, reviewer, project, weave)
    project_updates.post(db_session, member, project=project, body=f"Slides: {SLIDES}")
    [row] = _rows(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    row.archive_id, row.archive_status, row.problem_code = "arc_1", "failed", "not_found"
    db_session.flush()

    projects.start_completion(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, write_up=f"Slides at {SLIDES}")
    projects.submit_completion(db_session, member, project=project)

    assert _links(db_session, project) == [("write_up", SLIDES)]


DATASET = "https://huggingface.co/datasets/someone/rover-data"


def _approved(session: Session, member: Actor, reviewer: Actor, weave) -> Project:
    project = _project(session, member, repo_url=REPO)
    projects.submit(session, member, project=project)
    return approve(session, reviewer, project, weave)


def _outputs(session: Session, project: Project) -> list[StashOutputArchive]:
    session.flush()
    return stash_archives.outputs_for_project(session, project)


def test_each_update_that_lists_published_work_asks_for_a_new_archive(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)

    first = project_updates.post(db_session, member, project=project, body="Published it.", links=[DATASET, DATASET])
    project_updates.post(db_session, member, project=project, body="Again.", links=[DATASET])  # the first still waits
    [row] = _outputs(db_session, project)
    row.state = StashArchiveState.ARCHIVED
    second = project_updates.post(db_session, member, project=project, body="More rows.", links=[DATASET])
    assert stash_archives.sync_update(db_session, second) == 0  # again, it adds nothing

    rows = _outputs(db_session, project)
    assert [(row.update_id, row.url, row.state) for row in rows] == [
        (first.id, DATASET, StashArchiveState.ARCHIVED),
        (second.id, DATASET, StashArchiveState.PENDING),
    ]
    assert [row.submission for row in rows] == [f"{project.id}/update/{first.id}", f"{project.id}/update/{second.id}"]
    assert stash_archives.display(rows[0]).source == "Published work"


def test_published_work_that_the_text_names_too_is_archived_once(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)

    project_updates.post(
        db_session, member, project=project, body=f"The data: {DATASET}. The talk: {SLIDES}.", links=[DATASET]
    )

    assert _links(db_session, project) == [("repo_url", REPO), ("update", SLIDES)]
    assert [row.url for row in _outputs(db_session, project)] == [DATASET]


def test_withdrawing_skips_published_work_stash_was_not_asked_about(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    project_updates.post(db_session, member, project=project, body="Published.", links=[DATASET, SLIDES])
    asked, waiting = _outputs(db_session, project)
    asked.state = StashArchiveState.ARCHIVED
    db_session.flush()

    stash_archives.cancel_pending(db_session, project)
    db_session.expire_all()

    assert (asked.state, waiting.state) == (StashArchiveState.ARCHIVED, StashArchiveState.SKIPPED)


def test_the_team_sees_problems_of_the_newest_archive_of_each_published_work(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    assert stash_archives.output_problems_for_team(db_session, project) == []
    project_updates.post(db_session, member, project=project, body="Published.", links=[DATASET, SLIDES])
    gated, slides = _outputs(db_session, project)
    for row, code in ((gated, "not_public"), (slides, "blocked")):
        row.state, row.archive_status, row.problem_code = StashArchiveState.ARCHIVED, "failed", code

    # An update that doesn't list it says nothing about it, so the problem stays.
    project_updates.post(db_session, member, project=project, body="A demo.", links=[DEMO])
    [shown] = stash_archives.output_problems_for_team(db_session, project)
    assert shown.url == DATASET and shown.detail

    project_updates.post(db_session, member, project=project, body="It is public now.", links=[DATASET])
    assert stash_archives.output_problems_for_team(db_session, project) == []


@pytest.mark.parametrize(
    ("state", "code", "days", "words"),
    [
        (StashArchiveState.FAILED, None, 0, "full public URL"),
        (StashArchiveState.ARCHIVED, "private_address", 0, "private network"),
        (StashArchiveState.ARCHIVED, "too_large", 0, "larger than our backup"),
        (StashArchiveState.ARCHIVED, "not_found", 0, "Nothing is at this link"),
        (StashArchiveState.ARCHIVED, "not_found", 31, None),
    ],
)
def test_the_reason_published_work_was_not_copied(
    db_session: Session, member: Actor, reviewer: Actor, weave, state, code, days, words
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    project_updates.post(db_session, member, project=project, body="Published.", links=[DATASET])
    [row] = _outputs(db_session, project)
    row.state, row.archive_status, row.problem_code = state, "failed", code
    row.created_at -= timedelta(days=days)
    db_session.flush()

    shown = stash_archives.output_problems_for_team(db_session, project)

    assert len(shown) == (1 if words else 0)
    assert all(words in line.detail for line in shown)
