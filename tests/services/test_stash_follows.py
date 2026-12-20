"""`krater.services.stash_follows`: when Krater starts, renews and stops the follow of a project's repository, and
what the project page says about it.

The hooks in `projects` (approval, amendment, completion, withdrawal), `project_updates.post` and
`application_edits`, one row per project and URL, and the display.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    Project,
    ProjectStatus,
    ReviewDecision,
    ReviewSource,
    StashArchive,
    StashFollow,
    StashFollowAction,
)
from krater.services import application_edits, project_updates, projects, stash_follows
from krater.services.actor import Actor
from tests.factories import new_project

REPO = "https://github.com/someone/rover"
NEW_REPO = "https://github.com/someone/rover-2"
RENEW, STOP = StashFollowAction.RENEW, StashFollowAction.STOP


def _rows(session: Session, project: Project) -> list[StashFollow]:
    session.flush()
    stmt = sa.select(StashFollow).where(StashFollow.project_id == project.id).order_by(StashFollow.seq)
    return list(session.scalars(stmt))


def _state(session: Session, project: Project) -> list[tuple[str, bool, StashFollowAction | None]]:
    return [(row.url, row.wanted, row.action) for row in _rows(session, project)]


def _project(session: Session, member: Actor, **fields) -> Project:
    return new_project(session, member, title="Rover", write_up="A rover.", budget_requested_cents=100_000, **fields)


def _decide(session: Session, reviewer: Actor, project: Project, weave, revision=None) -> Project:
    projects.record_review(
        session,
        reviewer,
        revision=revision or project.current_revision,
        decision=ReviewDecision.APPROVE,
        source=ReviewSource.WEB,
        weave_client=weave,
    )
    session.refresh(project)
    return project


def _approved(session: Session, member: Actor, reviewer: Actor, weave, **fields) -> Project:
    project = _project(session, member, repo_url=REPO, **fields)
    projects.submit(session, member, project=project)
    return _decide(session, reviewer, project, weave)


def _sent(session: Session, project: Project, *, state: str = "active") -> StashFollow:
    """What the worker leaves after Stash took the start: the follow's id and state, nothing left to send."""
    [row] = [row for row in _rows(session, project) if row.wanted]
    row.action = None
    row.follow_id = "fol_4k8xJm2pN9qW"
    row.follow_state = state
    row.timeline_url = "https://stash.test/archives/timeline?url=x"
    session.flush()
    return row


def test_a_submitted_project_has_no_follow_until_it_is_approved(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.submit(db_session, member, project=project)
    assert _rows(db_session, project) == []

    _decide(db_session, reviewer, project, weave)

    assert _state(db_session, project) == [(REPO, True, RENEW)]
    [row] = _rows(db_session, project)
    assert (row.follow_id, row.attempts, row.next_attempt_at) == (None, 0, None)


def test_a_project_without_a_repository_has_no_follow(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _project(db_session, member)
    projects.submit(db_session, member, project=project)
    _decide(db_session, reviewer, project, weave)

    assert _rows(db_session, project) == []


def test_only_the_repository_is_followed(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _project(db_session, member, repo_url=REPO)
    projects.update_draft(db_session, member, project=project, links=["https://slides.example.com/deck"])
    projects.submit(db_session, member, project=project)
    _decide(db_session, reviewer, project, weave)

    assert [row.url for row in _rows(db_session, project)] == [REPO]


def test_a_repository_link_with_a_password_is_not_followed(db_session: Session, member: Actor) -> None:
    project = _project(db_session, member, repo_url=REPO)
    project.repo_url = "https://user:token@github.com/someone/rover"
    project.status = ProjectStatus.APPROVED

    stash_follows.sync(db_session, project)

    assert _rows(db_session, project) == []


def test_a_progress_update_renews_the_follow(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)

    project_updates.post(db_session, member, project=project, body="We drove it across the lab.")

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_an_amendment_renews_the_follow(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)

    projects.start_amendment(db_session, member, project=project)
    projects.submit(db_session, member, project=project, criteria_read=True)

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_a_review_or_a_completion_submission_leaves_a_running_follow_alone(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)

    projects.start_completion(db_session, member, project=project)
    projects.submit_completion(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, True, None)]


def test_completing_the_project_stops_the_follow(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)
    completion = projects.start_completion(db_session, member, project=project)
    projects.submit_completion(db_session, member, project=project)

    project = _decide(db_session, reviewer, project, weave, revision=completion)

    assert project.status is ProjectStatus.COMPLETED
    assert _state(db_session, project) == [(REPO, False, STOP)]


def test_withdrawing_the_project_stops_the_follow(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)

    projects.withdraw(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, False, STOP)]


def test_withdrawing_before_stash_had_the_follow_sends_nothing(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)

    projects.withdraw(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, False, None)]
    [row] = _rows(db_session, project)
    assert stash_follows.display(row) is None


def test_a_new_repository_in_an_amendment_stops_the_old_follow_and_starts_one(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)

    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, repo_url=NEW_REPO)
    projects.submit(db_session, member, project=project, criteria_read=True)

    assert _state(db_session, project) == [(REPO, False, STOP), (NEW_REPO, True, RENEW)]


def test_a_reviewer_who_fixes_the_repository_link_moves_the_follow(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)
    revision = application_edits.target_revision(db_session, project)
    posted = {**application_edits.values_of(project, revision), "repo_url": NEW_REPO}

    application_edits.edit(db_session, reviewer, project, posted=posted, reason="The team sent the wrong link.")

    assert _state(db_session, project) == [(REPO, False, STOP), (NEW_REPO, True, RENEW)]


def test_going_back_to_the_old_repository_renews_its_follow(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    old = _sent(db_session, project)
    project.repo_url = NEW_REPO
    stash_follows.sync(db_session, project)
    old.action = None  # the worker stopped it
    old.follow_state = "stopped"
    project.repo_url = REPO

    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, RENEW), (NEW_REPO, False, None)]


def test_a_follow_stash_ended_starts_again_when_krater_would_start_it(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project, state="ended")

    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_a_renewal_already_waiting_keeps_its_backoff(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    waiting = datetime(2026, 12, 20, 13, 0, tzinfo=UTC)
    row.attempts, row.next_attempt_at = 3, waiting
    db_session.flush()

    project_updates.post(db_session, member, project=project, body="Still going.")

    assert (row.action, row.attempts, row.next_attempt_at) == (RENEW, 3, waiting)


def test_sync_twice_adds_nothing(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)

    stash_follows.sync(db_session, project)
    stash_follows.sync(db_session, project, renew=True)

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_a_rolled_back_approval_leaves_no_row(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    project_id = project.id
    assert len(_rows(db_session, project)) == 1
    db_session.rollback()

    remaining = sa.select(sa.func.count()).select_from(StashFollow).where(StashFollow.project_id == project_id)
    assert db_session.scalar(remaining) == 0


def test_display_reads_each_state(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)

    def shown() -> tuple[str, str] | None:
        line = stash_follows.display(row)
        return None if line is None else (line.label, line.tone)

    assert shown() == ("Follow pending", "info")
    row.action, row.follow_id, row.follow_state, row.archives_count = None, "fol_1", "active", 3
    assert shown() == ("Followed", "good")
    line = stash_follows.display(row)
    assert line is not None and (line.archives_count, line.timeline_url) == (3, None)
    row.follow_state = "ended"
    assert shown() == ("Follow ended", "info")
    row.follow_state = "stopped"
    assert shown() == ("Follow stopped", "info")
    row.follow_state = "missing"
    assert shown() == ("Follow removed", "bad")
    row.wanted = False
    assert shown() == ("Follow stopped", "info")
    row.wanted, row.follow_id, row.follow_state, row.last_status = True, None, None, 422
    assert shown() == ("Not followable", "bad")


def test_lines_lists_each_follow_once_and_leaves_out_a_dropped_follow(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    project.repo_url = NEW_REPO
    stash_follows.sync(db_session, project)  # the first follow never reached Stash: dropped

    shown = stash_follows.lines(db_session, project)

    assert [(line.url, line.label) for line in shown] == [(NEW_REPO, "Follow pending")]


# --------------------------------------------------------------------------------------------------
# An open draft, normalized URLs, the archive limit
# --------------------------------------------------------------------------------------------------


def test_a_repository_changed_in_an_open_draft_is_not_followed_until_it_is_submitted(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, repo_url=NEW_REPO)

    project_updates.post(db_session, member, project=project, body="Moved the code.")
    stash_follows.sync(db_session, project)  # as a review does

    assert _state(db_session, project) == [(REPO, True, RENEW)]

    projects.update_draft(db_session, member, project=project, repo_url="")
    stash_follows.sync(db_session, project)
    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_an_open_draft_keeps_the_follow_until_the_project_ends(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)
    projects.start_amendment(db_session, member, project=project)

    projects.withdraw(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, False, STOP)]


@pytest.mark.parametrize(
    "other",
    [
        f"{REPO}/",
        "HTTPS://GitHub.com/someone/rover",
        f"{REPO}?utm_source=slack",
        f"{REPO}#readme",
        "https://github.com:443/someone/rover",
    ],
)
def test_a_url_stash_reads_as_the_same_does_not_move_the_follow(
    db_session: Session, member: Actor, reviewer: Actor, weave, other: str
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project)
    assert stash_follows.normalized(other) == stash_follows.normalized(REPO)

    project.repo_url = other
    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, None)]


def test_normalized_keeps_the_path_case_and_sorts_the_query() -> None:
    assert stash_follows.normalized("https://GitHub.com/Someone/Rover?b=2&a=1&fbclid=x") == (
        "https://github.com/Someone/Rover?a=1&b=2"
    )
    assert stash_follows.normalized("https://example.com") == "https://example.com/"


def test_a_follow_stopped_at_the_archive_limit_is_not_renewed(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    row = _sent(db_session, project, state="stopped")
    row.stop_reason = "archive_limit"
    row.archives_count = 100
    db_session.flush()

    project_updates.post(db_session, member, project=project, body="Still going.")
    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, None)]
    line = stash_follows.display(row)
    assert line is not None and (line.label, line.archives_count) == ("Archive limit reached", 100)

    # A new repository link is a new follow.
    project.repo_url = NEW_REPO
    stash_follows.sync(db_session, project)
    assert _state(db_session, project) == [(REPO, False, STOP), (NEW_REPO, True, RENEW)]


def test_a_refused_renewal_of_a_running_follow_reads_as_not_followable(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    row = _sent(db_session, project)
    row.last_status = 422

    line = stash_follows.display(row)

    assert line is not None and line.label == "Not followable"


def test_stopping_a_follow_whose_start_got_no_answer_looks_it_up(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    row.attempts = 1  # a request went out; no answer yet, or the answer was lost

    projects.withdraw(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, False, STOP)]
    assert row.follow_id is None


def test_a_refused_url_stays_refused_until_the_link_changes(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    row.action, row.last_status = None, 422  # what the worker leaves after Stash refused the URL
    db_session.flush()

    project_updates.post(db_session, member, project=project, body="Still going.")
    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, None)]
    line = stash_follows.display(row)
    assert line is not None and line.label == "Not followable"

    project.repo_url = NEW_REPO
    stash_follows.sync(db_session, project)
    assert _state(db_session, project) == [(REPO, False, None), (NEW_REPO, True, RENEW)]


def test_a_restarted_follow_reads_as_pending_until_stash_confirms_it(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    row = _sent(db_session, project, state="ended")

    stash_follows.sync(db_session, project)

    line = stash_follows.display(row)
    assert row.action is RENEW
    assert line is not None and line.label == "Follow pending"


def test_any_reviewer_edit_restarts_a_follow_stash_ended(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    _sent(db_session, project, state="ended")
    revision = application_edits.target_revision(db_session, project)
    posted = {**application_edits.values_of(project, revision), "title": "Rover, the second"}

    application_edits.edit(db_session, reviewer, project, posted=posted, reason="A clearer title.")

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_coming_back_to_a_refused_link_asks_again(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    row.action, row.last_status, row.last_error = None, 422, "invalid"
    project.repo_url = NEW_REPO
    stash_follows.sync(db_session, project)
    assert (row.last_status, row.last_error) == (None, None)

    project.repo_url = REPO
    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, RENEW), (NEW_REPO, False, None)]


def test_a_follow_krater_gave_up_on_is_asked_again_by_any_sync(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    row.action, row.last_status = None, 200  # gave up: Stash kept answering without a follow
    db_session.flush()

    stash_follows.sync(db_session, project)

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_stopping_after_empty_answers_still_looks_the_follow_up(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    [row] = _rows(db_session, project)
    row.action, row.attempts, row.last_status = None, 0, 201
    db_session.flush()

    projects.withdraw(db_session, member, project=project)

    assert _state(db_session, project) == [(REPO, False, STOP)]


def test_backfill_follows_approved_projects_once(db_session: Session, member: Actor, reviewer: Actor, weave) -> None:
    approved = _approved(db_session, member, reviewer, weave)
    db_session.execute(sa.delete(StashFollow))  # approved before Krater followed repositories
    pending = _project(db_session, member, repo_url="https://github.com/someone/pending")
    projects.submit(db_session, member, project=pending)

    assert stash_follows.backfill(db_session) == 1
    assert stash_follows.backfill(db_session) == 0
    assert _state(db_session, approved) == [(REPO, True, RENEW)]
    assert _rows(db_session, pending) == []


def test_backfill_uses_the_submitted_repository_while_a_draft_is_open(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    db_session.execute(sa.delete(StashFollow))
    projects.start_amendment(db_session, member, project=project)
    projects.update_draft(db_session, member, project=project, repo_url=NEW_REPO)

    stash_follows.backfill(db_session)

    assert _state(db_session, project) == [(REPO, True, RENEW)]


def test_backfill_skips_an_open_draft_without_a_submitted_repository(
    db_session: Session, member: Actor, reviewer: Actor, weave
) -> None:
    project = _approved(db_session, member, reviewer, weave)
    db_session.execute(sa.delete(StashFollow))
    db_session.execute(sa.delete(StashArchive))
    projects.start_amendment(db_session, member, project=project)

    assert stash_follows.backfill(db_session) == 0
