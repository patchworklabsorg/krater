"""Private keys are refused in everything members write, before it is stored (`krater.services.private_keys`)."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from krater.config import get_settings
from krater.models import ComputeJobKind
from krater.services import (
    application_edits,
    compute_jobs,
    private_keys,
    project_secrets,
    project_updates,
    projects,
    team_edits,
)
from krater.services.errors import ValidationFailed
from tests.factories import new_project
from tests.keys import body_line, private_key


@pytest.fixture
def key() -> str:
    return private_key()


def _refused(field: str, key: str, call) -> str:
    """Run `call`; assert it's refused on `field` without repeating the key. Returns the message."""
    with pytest.raises(ValidationFailed) as caught:
        call()
    assert field in caught.value.errors
    assert body_line(key) not in str(caught.value)
    assert "private key" in caught.value.errors[field]
    return caught.value.errors[field]


# -- The application ----------------------------------------------------------------------------------------------

ANSWERS = (
    "title",
    "experience",
    "write_up",
    "affiliation_detail",
    "compute_use",
    "training_data",
    "open_source_obstacles",
)


@pytest.mark.parametrize("field", ANSWERS)
def test_an_application_answer_is_refused(db_session, member, key, field) -> None:
    _refused(field, key, lambda: new_project(db_session, member, **{field: f"Hi.\n{key}"}))

    project = new_project(db_session, member, title="Rover", write_up="Plan.")
    _refused(field, key, lambda: projects.update_draft(db_session, member, project=project, **{field: key}))
    assert project.title == "Rover" and project.current_revision.write_up == "Plan."


def test_links_and_tags_split_into_lines_are_refused(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    lines = key.splitlines()
    for given in ({"links": lines}, {"links": lines[1:]}, {"tags": lines}):
        field = next(iter(given))
        _refused(field, key, lambda given=given: projects.update_draft(db_session, member, project=project, **given))


def test_edits_in_review_are_refused(db_session, member, reviewer, key) -> None:
    project = new_project(db_session, member, title="Rover", write_up="Plan.", budget_requested_cents=1_000)
    projects.submit(db_session, member, project=project, criteria_read=True)
    revision = project.current_revision

    _refused(
        "note",
        key,
        lambda: team_edits.edit(db_session, member, project, changes={"compute_use": "More training."}, note=key),
    )
    posted = application_edits.values_of(project, revision)
    _refused(
        "experience",
        key,
        lambda: application_edits.edit(
            db_session, reviewer, project, posted=posted | {"experience": key}, reason="Typo."
        ),
    )
    _refused(
        "reason",
        key,
        lambda: application_edits.edit(db_session, reviewer, project, posted=posted | {"title": "New"}, reason=key),
    )


def test_a_withdrawal_reason_is_refused(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    _refused("reason", key, lambda: projects.withdraw(db_session, member, project=project, reason=key))


# -- Updates, jobs, secrets -----------------------------------------------------------------------------------------


def test_updates_and_topup_reasons_are_refused(key) -> None:
    assert "body" in project_updates._body_errors(key, required=True)
    assert "body" in project_updates._body_errors(key, required=False)


@pytest.mark.parametrize("field", ["name", "command", "workspace_name"])
def test_a_job_is_refused_and_points_to_the_projects_secrets(field) -> None:
    key = private_key(form="pkcs8")  # short enough for a name's 200 characters
    given = {"name": "train", "command": "python train.py"} | {field: f"echo '{key}' > id"}
    spec = compute_jobs.JobSpec(
        image="ubuntu:24.04", target_microusd=1, max_microusd=1, gpu_names=("RTX 4090",), **given
    )
    message = _refused(field, key, lambda: compute_jobs.validate_spec(spec, cap_cents=100))
    assert "project's secrets" in message


def test_text_over_its_fields_limit_is_refused_without_a_scan(db_session, member, monkeypatch, key) -> None:
    read: list[int] = []
    monkeypatch.setattr(private_keys, "contains", lambda text: read.append(len(text or "")) or False)
    long = key + "x" * 20_000

    spec = compute_jobs.JobSpec(
        name=long,
        command=long,
        workspace_name=long,
        kind=ComputeJobKind.BOX,
        image="ubuntu:24.04",
        target_microusd=1,
        max_microusd=1,
        gpu_names=("RTX 4090",),
    )
    with pytest.raises(ValidationFailed) as caught:
        compute_jobs.validate_spec(spec, cap_cents=100)
    assert {"name", "command", "workspace_name"} <= set(caught.value.errors)
    assert "body" in project_updates._body_errors(long, required=True)
    project = new_project(db_session, member, title="Rover")
    read.clear()
    with pytest.raises(ValidationFailed):
        projects.update_draft(db_session, member, project=project, summary=long)
    assert max(read, default=0) < 20_000


def test_a_projects_secret_may_hold_a_private_key(db_session, member, key) -> None:
    project = new_project(db_session, member, title="Rover")
    settings = get_settings().model_copy(update={"project_secrets_key": Fernet.generate_key().decode()})
    secret = project_secrets.set_secret(
        db_session, member, project=project, name="DEPLOY_KEY", value=key, settings=settings
    )
    assert secret.name == "DEPLOY_KEY"
