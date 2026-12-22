"""Submitting and reviewing a project's definition files (`krater.services.definition_files`)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from krater.config import get_settings
from krater.models import AuditEvent, ProjectStatus
from krater.services import definition_files, teams
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, GROUP_REVIEWER
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from tests.factories import draft_project, submitted_project

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
TEXT = "Bootstrap: docker\nFrom: ubuntu@sha256:" + "a" * 64 + "\n%post\n    true\n"
ALL = frozenset({GROUP_MEMBER, GROUP_REVIEWER, GROUP_ADMIN})


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)


@pytest.fixture
def project(db_session, member):
    """Submitted, not approved yet: the earliest a file can come."""
    return submitted_project(db_session, member)


def _submit(db_session, actor, project, text=TEXT, **kwargs):
    return definition_files.submit(db_session, actor, project=project, content=text, now=NOW, **kwargs)


def _decide(db_session, actor, definition, approve=True, reason="read it"):
    definition_files.decide(db_session, actor, definition=definition, approve=approve, reason=reason, now=NOW)


def test_versions_count_up_and_a_new_one_leaves_an_approved_one_alone(db_session, member, admin, project) -> None:
    first = _submit(db_session, member, project, note="  first  ")
    _decide(db_session, admin, first)
    second = _submit(db_session, member, project, TEXT + "    false\n")

    assert (first.version, first.state, first.note) == (1, "approved", "first")
    assert (second.version, second.state) == (2, "pending")
    assert first.content_sha256 != second.content_sha256
    assert definition_files.for_project(db_session, project) == [second, first]


def test_only_the_team_submits(db_session, member, admin, make_actor, project) -> None:
    for actor in (admin, make_actor(groups=frozenset({GROUP_MEMBER}))):
        with pytest.raises(NotAllowed):
            _submit(db_session, actor, project)


def test_when_a_project_can_submit(db_session, member, project) -> None:
    with pytest.raises(InvalidState, match="Submit the project's proposal first"):
        _submit(db_session, member, draft_project(db_session, member))
    for n, status in enumerate(sorted(definition_files.SUBMIT_STATUSES)):
        project.status = status
        definition = _submit(db_session, member, project, TEXT + f"    echo {n}\n")
        definition.state = "refused"
    for status in (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN):
        project.status = status
        with pytest.raises(InvalidState, match=status.value):
            _submit(db_session, member, project)


def test_what_krater_never_builds_isnt_stored(db_session, member, project) -> None:
    with pytest.raises(ValidationFailed, match="%setup"):
        _submit(db_session, member, project, TEXT + "%setup\n    id\n")
    assert definition_files.for_project(db_session, project) == []


def test_a_private_key_is_refused_wherever_a_person_writes(db_session, member, admin, project) -> None:
    key = "-----BEGIN PRIVATE KEY-----\\n" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw" * 3
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, text=f"{TEXT}    echo '{key}' > /key\n", note=key)
    assert set(refused.value.errors) == {"content", "note"} and "MIIE" not in str(refused.value.errors)
    definition = _submit(db_session, member, project)
    with pytest.raises(ValidationFailed, match="private key"):
        _decide(db_session, admin, definition, reason=key)


def test_the_same_text_needs_no_second_review_but_can_come_back_after_a_refusal(
    db_session, member, admin, project
) -> None:
    first = _submit(db_session, member, project)
    with pytest.raises(ValidationFailed, match="same text as version 1, pending"):
        _submit(db_session, member, project, TEXT.replace("\n", "\r\n"))
    _decide(db_session, admin, first, approve=False)
    assert _submit(db_session, member, project).version == 2


def test_a_project_has_a_few_versions_waiting_at_most(db_session, member, project) -> None:
    for n in range(definition_files.MAX_PENDING):
        _submit(db_session, member, project, TEXT + f"    echo {n}\n")
    with pytest.raises(InvalidState, match="already wait for review"):
        _submit(db_session, member, project)


def test_a_reviewer_and_an_admin_decide_with_a_reason_that_is_kept(
    db_session, member, admin, make_actor, project
) -> None:
    reviewer = make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))
    first = _submit(db_session, member, project)
    second = _submit(db_session, member, project, TEXT + "    echo 2\n")
    for reason in ("", "  ", "x" * 2001, "a\x00b"):
        with pytest.raises(ValidationFailed):
            _decide(db_session, reviewer, first, reason=reason)
    _decide(db_session, reviewer, first)
    _decide(db_session, admin, second, approve=False, reason="downloads a script")

    assert (first.state, first.decided_by_id, first.reason) == ("approved", reviewer.user.id, "read it")
    assert (second.state, second.decided_by_id) == ("refused", admin.user.id)
    events = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action.like("definition_%"))).all()
    assert {e.action for e in events} == {"definition_submitted", "definition_approved", "definition_refused"}
    refused = next(e for e in events if e.action == "definition_refused")
    assert (refused.reason, refused.payload["content_sha256"]) == ("downloads a script", second.content_sha256)
    with pytest.raises(InvalidState, match="already approved"):
        _decide(db_session, admin, first)


def test_nobody_decides_about_their_own_projects_file(db_session, member, admin, make_actor, weave, project) -> None:
    lead = make_actor(groups=ALL, user=member.user)
    invited, submitted_and_left = make_actor(groups=ALL), make_actor(groups=ALL)
    teams.invite(db_session, lead, weave, project=project, query=invited.user.weave_sub)
    db_session.refresh(project)
    definition = _submit(db_session, member, project)
    for actor in (lead, invited, make_actor(groups=frozenset({GROUP_MEMBER}))):
        with pytest.raises(NotAllowed):
            _decide(db_session, actor, definition)
    definition.submitted_by_id = submitted_and_left.user.id
    with pytest.raises(NotAllowed):
        _decide(db_session, submitted_and_left, definition)
    assert definition_files.pending_for(db_session, invited) == []
    assert definition_files.pending_for(db_session, admin) == [definition]


def test_a_text_that_a_newer_rule_refuses_can_only_be_refused(db_session, member, admin, project) -> None:
    definition = _submit(db_session, member, project)
    definition.content += "    " + "x" * 2000 + "\n"
    with pytest.raises(InvalidState, match="refuse this text today"):
        _decide(db_session, admin, definition)
    _decide(db_session, admin, definition, approve=False)
    assert definition.state == "refused"


def test_revoking_takes_an_approval_back(db_session, member, admin, project) -> None:
    definition = _submit(db_session, member, project)
    with pytest.raises(InvalidState, match="not approved"):
        definition_files.revoke(db_session, admin, definition=definition, reason="x", now=NOW)
    _decide(db_session, admin, definition)
    with pytest.raises(NotAllowed):
        definition_files.revoke(db_session, member, definition=definition, reason="x", now=NOW)
    definition_files.revoke(db_session, admin, definition=definition, reason="bad base", now=NOW)
    assert (definition.state, definition.reason, definition.approved) == ("revoked", "bad base", False)


def test_a_file_is_found_only_in_its_own_project(db_session, member, project) -> None:
    definition = _submit(db_session, member, project)
    other = submitted_project(db_session, member, title="Other")
    assert definition_files.get(db_session, project, definition.id) is definition
    with pytest.raises(NotFound):
        definition_files.get(db_session, other, definition.id)


def test_nothing_works_while_the_setting_is_off(db_session, member, admin, project, monkeypatch) -> None:
    definition = _submit(db_session, member, project)
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)
    with pytest.raises(InvalidState, match="are off"):
        _submit(db_session, member, project, TEXT + "    echo 2\n")
    with pytest.raises(InvalidState, match="are off"):
        _decide(db_session, admin, definition)
    assert definition_files.pending_for(db_session, admin) == []


def test_it_is_off_by_default() -> None:
    from krater.config import Settings

    assert Settings.model_fields["compute_definition_files"].default is False


def test_the_guides_sample_is_the_tested_fixture() -> None:
    root = Path(__file__).parents[2]
    sample = (root / "tests/fixtures/definitions/llama-cpp-cuda.def").read_text()
    assert f"```singularity\n{sample}```" in (root / "docs/guides/compute-jobs.md").read_text()
