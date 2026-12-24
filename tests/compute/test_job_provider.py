"""Several providers at once, and a provider per job (`KRATER_COMPUTE_PROVIDERS`, `ComputeJob.provider`,
`krater.services.provider_settings.resolve`). The second provider here, "cloud", is Vast's registration under another
name with fewer capabilities: nothing rents from it, it only has to be chosen and validated."""

from __future__ import annotations

import dataclasses

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from krater import providers
from krater.config import Settings, get_settings
from krater.models import AuditEvent, ComputeJobKind, ComputeJobState
from krater.services import provider_settings
from krater.services.errors import NotAllowed, ValidationFailed
from tests.compute.test_scheduler import _pass, _submit

# -- Settings ----------------------------------------------------------------------------------------------


def test_compute_mode_still_works_and_means_one_provider() -> None:
    assert Settings(compute_mode="vast").compute_provider_names == ("vast",)
    assert Settings(compute_mode="off").compute_provider_names == ()
    assert not Settings(compute_mode="off").compute_on


@pytest.mark.parametrize("raw", ['["vast", "cloud"]', "vast, cloud", "vast,cloud"])
def test_the_list_is_json_or_commas(monkeypatch, raw) -> None:
    monkeypatch.setenv("KRATER_COMPUTE_PROVIDERS", raw)
    settings = Settings()
    assert settings.compute_provider_names == ("vast", "cloud") and settings.compute_on


def test_the_list_and_the_mode_must_agree() -> None:
    assert Settings(compute_mode="vast", compute_providers=["vast"]).compute_provider_names == ("vast",)
    with pytest.raises(ValidationError, match="disagree"):
        Settings(compute_mode="vast", compute_providers=["vast", "cloud"])


@pytest.mark.parametrize("names", [["off"], ["vast", "vast"]])
def test_the_list_names_each_provider_once(names) -> None:
    with pytest.raises(ValidationError):
        Settings(compute_providers=names)


def test_an_unknown_provider_is_a_configuration_error() -> None:
    with pytest.raises(ValueError, match="'nope'"):
        providers.enabled(Settings(compute_providers=["nope"]))


def test_enabled_keeps_the_configured_order(two) -> None:
    assert [info.name for info in providers.enabled(get_settings())] == ["vast", "cloud"]
    assert providers.active(get_settings()).name == "vast"
    assert providers.info("cloud").title == "Test Cloud" and providers.info("nope") is None


# -- Fixtures ----------------------------------------------------------------------------------------------


@pytest.fixture
def two(monkeypatch):
    """Vast and a second provider, "cloud", enabled in that order. Cloud has no boxes and no bids."""
    vast = providers.registered()["vast"]
    cloud = dataclasses.replace(
        vast,
        name="cloud",
        title="Test Cloud",
        capabilities=dataclasses.replace(
            vast.capabilities, bids=False, outbid_pauses=False, ssh=False, stop_start=False
        ),
    )
    monkeypatch.setitem(providers._REGISTRY, "cloud", cloud)
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    return cloud


def _gate(monkeypatch, reason):
    cloud = providers.registered()["cloud"]
    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(cloud, gates=lambda s, w, p: reason))


# -- Submit ------------------------------------------------------------------------------------------------


def test_with_one_provider_a_job_needs_no_choice(db_session, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    assert job.provider == "vast"


def test_with_two_the_job_must_say_where(db_session, member, project, two) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project)
    assert refused.value.errors["provider"] == "Choose where the job runs: vast, cloud."

    job = _submit(db_session, member, project, provider="cloud", on_outbid=_move())
    assert job.provider == "cloud"


def _move():
    from krater.models import ComputeOutbid

    return ComputeOutbid.MOVE


def test_an_unknown_provider_is_refused(db_session, member, project, two) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="azure")
    assert refused.value.errors["provider"] == "Krater Compute doesn't run on 'azure' here. Choose vast, cloud."


def test_capability_messages_name_the_jobs_provider(db_session, member, project, two) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="cloud", kind=ComputeJobKind.BOX, command=None)
    assert refused.value.errors["kind"] == "Test Cloud machines can't be boxes: run a job instead."

    # The same box on Vast is fine.
    assert _submit(db_session, member, project, provider="vast", kind=ComputeJobKind.BOX, command=None).provider == (
        "vast"
    )


def test_a_provider_that_runs_only_sif_files_takes_no_job_yet(db_session, member, project, two, monkeypatch) -> None:  # noqa: F811
    cloud = providers.registered()["cloud"]
    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(cloud, runs_sif=True))
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="cloud", on_outbid=_move())
    assert refused.value.errors["provider"] == (
        "Test Cloud runs only Apptainer images, and Krater doesn't build them here."
    )
    # Vast runs the Docker image.
    assert not providers.registered()["vast"].runs_sif
    assert _submit(db_session, member, project, provider="vast").provider == "vast"


def test_a_project_limited_to_one_provider(db_session, admin, member, project, two) -> None:  # noqa: F811
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Vast only for now")

    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="cloud")
    assert "can't run on Test Cloud" in refused.value.errors["provider"]
    # With only one left, it needs no choice.
    assert _submit(db_session, member, project).provider == "vast"


def test_a_project_allowed_nothing_runs_nothing(db_session, admin, member, project, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    provider_settings.set_allowed(db_session, admin, project, [], reason="Paused for review")
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project)
    assert refused.value.errors["provider"] == provider_settings.NOWHERE  # names no provider


def test_a_gate_refuses_with_its_own_reason(db_session, member, project, two, monkeypatch) -> None:  # noqa: F811
    _gate(monkeypatch, "Test Cloud is for projects in the US.")
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, provider="cloud")
    assert refused.value.errors["provider"] == "Test Cloud is for projects in the US."
    # A gate that refuses leaves one choice, so none is needed.
    assert _submit(db_session, member, project).provider == "vast"


def test_a_gate_that_passes_lets_it_run(db_session, member, project, two, monkeypatch) -> None:  # noqa: F811
    _gate(monkeypatch, None)
    assert _submit(db_session, member, project, provider="cloud", on_outbid=_move()).provider == "cloud"


def test_the_scheduler_starts_only_its_providers_jobs(db_session, member, project, client, fake, two) -> None:  # noqa: F811
    theirs = _submit(db_session, member, project, provider="cloud", on_outbid=_move())
    ours = _submit(db_session, member, project, provider="vast")

    _pass(db_session, client)

    assert ours.state is ComputeJobState.STARTING
    assert theirs.state is ComputeJobState.QUEUED and theirs.instances == []
    assert all(row["label"].endswith(f"{ours.id.hex[:12]}-1") for row in fake.instances.values())


# -- The project's allowed list --------------------------------------------------------------------------------


def test_setting_the_allowed_list(db_session, admin, project) -> None:  # noqa: F811
    assert provider_settings.allowed_for(db_session, project) is None
    provider_settings.set_allowed(db_session, admin, project, ["vast", "vast"], reason="Only Vast")
    assert provider_settings.allowed_for(db_session, project) == ["vast"]
    provider_settings.set_allowed(db_session, admin, project, None, reason="Any again")
    assert provider_settings.allowed_for(db_session, project) is None

    events = db_session.scalars(
        sa.select(AuditEvent)
        .where(AuditEvent.action == provider_settings.AUDIT_ALLOWED)
        .order_by(AuditEvent.created_at, AuditEvent.id)
    ).all()
    # Both in one transaction, so one timestamp: compare without order.
    changes = [(e.payload["before"], e.payload["after"]) for e in events]
    assert len(changes) == 2 and (None, ["vast"]) in changes and (["vast"], None) in changes


def test_the_allowed_list_needs_an_admin_a_reason_and_real_names(db_session, admin, member, project) -> None:  # noqa: F811
    with pytest.raises(NotAllowed):
        provider_settings.set_allowed(db_session, member, project, ["vast"], reason="x")
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.set_allowed(db_session, admin, project, ["vast"], reason=" ")
    assert "reason" in refused.value.errors
    with pytest.raises(ValidationFailed) as refused:
        provider_settings.set_allowed(db_session, admin, project, ["nope"], reason="x")
    assert "'nope'" in refused.value.errors["allowed_providers"]


# -- The migration ------------------------------------------------------------------------------------------


def test_a_job_written_without_a_provider_is_vasts(db_session) -> None:
    # The previous release writes no provider: the column's default fills in Vast, as it does for every older job.
    default = db_session.scalar(
        sa.text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'compute_jobs' AND column_name = 'provider'"
        )
    )
    assert default.startswith("'vast'")
