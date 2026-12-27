"""Admins' test runs (`krater.services.admin_tests`): what there is to test, whose project pays, and who may launch."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from krater import providers
from krater.config import get_settings
from krater.models import AuditEvent, BudgetEntry, ComputeJob, ComputeJobKind, HeldGrant, Project, QuiltOutbox
from krater.providers.testing import register_fake_cloud
from krater.services import (
    admin_tests,
    budget,
    compute_jobs,
    compute_settings,
    funder_packet,
    project_updates,
    projects,
    provider_settings,
    slack_notify,
    teams,
)
from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed, VerificationRequired
from krater.slack.fake import FakeSlackClient
from tests.factories import new_project

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _providers(monkeypatch):
    _enable(monkeypatch, "vast", "lambda")


def _enable(monkeypatch, *names: str) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", list(names))


@pytest.fixture
def make_admin(make_actor):
    return lambda: make_actor(groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))


def _launch(session, actor, weave, *keys: str, **kwargs):
    return admin_tests.launch(session, actor, weave, keys=list(keys), now=NOW, **kwargs)


def _keys() -> list[str]:
    return [target.key for target in admin_tests.targets()]


# -- What there is to test -------------------------------------------------------------------------------------


def test_targets_follow_what_each_provider_can_do(monkeypatch) -> None:
    _enable(monkeypatch, "vast", "lambda", "partner")

    assert _keys() == [
        "vast-gpu-interruptible",
        "vast-gpu-on-demand",
        "vast-box-interruptible",
        "vast-box-on-demand",
        "lambda-gpu-on-demand",
        "lambda-cpu-on-demand",
        "partner-gpu-interruptible",
    ]


def test_a_new_provider_shows_up_by_itself(monkeypatch) -> None:
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    register_fake_cloud()
    _enable(monkeypatch, "cloud")

    assert _keys()[:2] == ["cloud-gpu-interruptible", "cloud-gpu-on-demand"]


def test_a_provider_without_gpus_gets_only_cpu_jobs(db_session, make_admin, weave, monkeypatch) -> None:
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    vast = providers.registered()["vast"]  # it can do everything, boxes too
    providers.register(dataclasses.replace(vast, name="cpus", title="CPUs", gpu_names=frozenset(), cpu_only=True))
    _enable(monkeypatch, "cpus")

    assert _keys() == ["cpus-cpu-interruptible", "cpus-cpu-on-demand"]
    results = _launch(db_session, make_admin(), weave, *_keys())
    assert [each.job is not None and each.job.cpu_only for each in results] == [True, True]


def test_nothing_to_test_with_compute_off(monkeypatch) -> None:
    _enable(monkeypatch)

    assert admin_tests.targets() == []


# -- Launching -------------------------------------------------------------------------------------------------


def test_every_target_queues_a_short_capped_run(db_session, make_admin, weave) -> None:
    admin = make_admin()

    results = _launch(db_session, admin, weave, *_keys())

    assert [each.refused for each in results] == [None] * len(_keys())
    for each in results:
        job = each.job
        assert each.target.matches(job)
        assert job.project.admin_test and job.project.submitter_id == admin.user.id
        assert job.max_spend_cents == admin_tests.DEFAULT_SPEND_CAP_CENTS
        assert job.max_runtime_minutes == admin_tests.MAX_RUNTIME_MINUTES
        assert job.max_microusd == admin_tests.DEFAULT_MAX_MICROUSD
        assert bool(job.smoke_minutes) is (job.kind is ComputeJobKind.JOB)
    cpu = next(each.job for each in results if each.target.cpu_only)
    assert cpu.num_gpus == 0 and "nvidia-smi" not in cpu.command


def test_the_project_is_made_and_funded_once(db_session, make_admin, weave) -> None:
    admin = make_admin()

    _launch(db_session, admin, weave, "vast-gpu-on-demand")
    _launch(db_session, admin, weave, "vast-gpu-on-demand")

    project = db_session.scalars(sa.select(Project).where(Project.submitter_id == admin.user.id)).one()
    entry = db_session.scalars(sa.select(BudgetEntry).where(BudgetEntry.project_id == project.id)).one()
    assert entry.amount_cents == get_settings().compute_test_budget_cents == 2_000
    policy = compute_settings.effective_policy(db_session, project)
    assert (policy.max_machines, policy.box_destroy_hours) == (10, 1)
    actions = list(db_session.scalars(sa.select(AuditEvent.action).where(AuditEvent.project_id == project.id)))
    assert actions.count(admin_tests.AUDIT_PROJECT_CREATED) == 1
    assert actions.count(admin_tests.AUDIT_LAUNCHED) == 2
    assert not db_session.scalar(sa.select(sa.exists().where(QuiltOutbox.external_id == str(project.id))))


def test_each_admin_has_their_own_project(db_session, make_admin, weave) -> None:
    first, second = make_admin(), make_admin()

    _launch(db_session, first, weave, "vast-gpu-on-demand")
    _launch(db_session, second, weave, "vast-gpu-on-demand")

    mine, theirs = admin_tests.project_of(db_session, first), admin_tests.project_of(db_session, second)
    assert mine.id != theirs.id
    assert {job.project_id for job in admin_tests.recent(db_session, first)} >= {mine.id, theirs.id}


def test_one_refused_test_does_not_stop_the_others(db_session, make_admin, weave) -> None:
    admin = make_admin()

    on_vast, on_lambda = _launch(
        db_session, admin, weave, "vast-gpu-on-demand", "lambda-gpu-on-demand", gpu_name="RTX 3060"
    )

    assert on_vast.job is not None and on_vast.job.gpu_names == ["RTX 3060"]
    assert on_lambda.job is None and "RTX 3060" in on_lambda.refused
    jobs = db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == on_vast.job.project_id)).all()
    assert jobs == [on_vast.job]


def test_last_of_finds_the_latest_run_of_that_target(db_session, make_admin, weave) -> None:
    admin = make_admin()
    [_, box] = _launch(db_session, admin, weave, "vast-gpu-interruptible", "vast-box-interruptible")
    targets = {target.key: target for target in admin_tests.targets()}

    assert admin_tests.last_of(db_session, admin, targets["vast-box-interruptible"]) is box.job
    assert admin_tests.last_of(db_session, admin, targets["lambda-cpu-on-demand"]) is None


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"keys": []}, "targets"),
        ({"keys": ["nowhere-gpu-on-demand"]}, "targets"),
        ({"keys": ["vast-gpu-on-demand"], "max_spend_cents": 0}, "max_spend"),
        ({"keys": ["vast-gpu-on-demand"], "max_spend_cents": 1_001}, "max_spend"),
        ({"keys": ["vast-gpu-on-demand"], "max_microusd": 5_000_001}, "max"),
    ],
)
def test_a_wrong_form_queues_nothing(db_session, make_admin, weave, kwargs, field) -> None:
    admin = make_admin()

    with pytest.raises(ValidationFailed) as refused:
        admin_tests.launch(db_session, admin, weave, now=NOW, **kwargs)

    assert set(refused.value.errors) == {field}


def test_a_lower_hourly_cap_is_the_default_price(db_session, make_admin, weave, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_max_hourly_cost_cents", 25)

    [test] = _launch(db_session, make_admin(), weave, "vast-gpu-on-demand")

    assert test.job.max_microusd == 250_000


# -- Partner compute -------------------------------------------------------------------------------------------


@pytest.fixture
def partner(monkeypatch, make_admin, db_session):
    """Partner compute on, as if Krater could already build SIF images. Changes its settings when called."""
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    providers.register(dataclasses.replace(providers.registered()["partner"], runs_sif=False))
    _enable(monkeypatch, "partner")
    return lambda **changes: provider_settings.update(
        db_session,
        make_admin(),
        "partner",
        price_multiplier_bp=10_000,
        transfer_cap_microusd_per_gb=None,
        reason="A test.",
        **changes,
    )


@pytest.mark.parametrize("price", [150_000, 2_500_000])  # also above a test's usual max
def test_a_partner_test_pays_the_fixed_price_on_one_machine(db_session, make_admin, weave, partner, price) -> None:
    partner(machine_hour_microusd=price, max_cluster_machines=8)

    [test] = _launch(db_session, make_admin(), weave, "partner-gpu-interruptible")

    assert test.refused is None and test.target.matches(test.job)
    assert (test.job.target_microusd, test.job.max_microusd) == (price, price)
    assert test.job.cluster_id is None


def test_an_admins_own_max_still_holds_for_a_partner(db_session, make_admin, weave, partner) -> None:
    [test] = _launch(db_session, make_admin(), weave, "partner-gpu-interruptible", max_microusd=100_000)

    assert test.job is None and "costs $0.15 an hour" in test.refused


@pytest.mark.parametrize(("longest", "runtime", "smoke"), [(43_200, 30, 5), (4, 4, 3), (1, 1, None)])
def test_a_test_fits_the_partners_longest_runtime(
    db_session, make_admin, weave, partner, longest, runtime, smoke
) -> None:
    partner(max_runtime_minutes=longest)

    [test] = _launch(db_session, make_admin(), weave, "partner-gpu-interruptible")

    assert (test.job.max_runtime_minutes, test.job.smoke_minutes) == (runtime, smoke)


# -- Who may ---------------------------------------------------------------------------------------------------


def test_only_admins_launch(db_session, reviewer, weave) -> None:
    with pytest.raises(NotAllowed):
        _launch(db_session, reviewer, weave, "vast-gpu-on-demand")


def test_an_unverified_admin_gets_no_budget_and_no_machine(db_session, make_admin, weave) -> None:
    admin = make_admin()
    weave.set_verification_status(admin.user.weave_sub, "needs_submission")

    with pytest.raises(VerificationRequired), db_session.begin_nested():
        _launch(db_session, admin, weave, "vast-gpu-on-demand")

    assert admin_tests.project_of(db_session, admin) is None
    assert db_session.scalar(sa.select(HeldGrant).where(HeldGrant.actor_id == admin.user.id)) is None


def test_who_is_no_longer_an_admin_cannot_use_their_project(db_session, make_admin, weave) -> None:
    admin = make_admin()
    [test] = _launch(db_session, admin, weave, "vast-gpu-on-demand")
    former = dataclasses.replace(admin, groups=frozenset({GROUP_MEMBER}))

    with pytest.raises(NotAllowed):
        compute_jobs.submit_job(
            db_session,
            former,
            project=test.job.project,
            spec=admin_tests.spec_for(test.target, max_microusd=100_000),
            cap_cents=500,
            now=NOW,
            weave_client=weave,
        )
    with pytest.raises(NotAllowed):
        compute_jobs.cancel_job(db_session, former, job=test.job, now=NOW)
    # Another admin still may, with a reason: it isn't their project.
    compute_jobs.cancel_job(db_session, make_admin(), job=test.job, now=NOW, reason="Left behind")


def test_an_admin_cannot_add_to_their_own_test_budget_but_another_can(db_session, make_admin, weave) -> None:
    admin = make_admin()
    project = admin_tests.ensure_project(db_session, admin, weave)

    with pytest.raises(NotAllowed):
        projects.admin_adjust_budget(
            db_session, admin, project=project, amount_cents=500, reason="More.", weave_client=weave
        )
    projects.admin_adjust_budget(
        db_session, make_admin(), project=project, amount_cents=500, reason="More.", weave_client=weave
    )

    assert budget.ceiling_cents(db_session, project) == 2_500


def test_a_test_project_takes_no_team_and_cannot_be_withdrawn(db_session, make_admin, member, weave) -> None:
    admin = make_admin()
    project = admin_tests.ensure_project(db_session, admin, weave)

    with pytest.raises(InvalidState):
        teams.invite(db_session, admin, weave, project=project, query=member.user.weave_sub)
    with pytest.raises(InvalidState):
        projects.withdraw(db_session, admin, project=project)
    with pytest.raises(InvalidState):
        projects.start_amendment(db_session, admin, project=project)
    with pytest.raises(InvalidState):
        project_updates.post(db_session, admin, project=project, body="Tested it.")


def test_opt_in_providers_are_open_to_test_projects_only(db_session, make_admin, member, weave, monkeypatch) -> None:
    _enable(monkeypatch, "partner")
    mine = admin_tests.ensure_project(db_session, make_admin(), weave)
    members = new_project(db_session, member, title="Rover")

    assert [choice.refused for choice in provider_settings.choices(db_session, weave, mine)] == [None]
    assert [choice.refused for choice in provider_settings.choices(db_session, weave, members)] != [None]


# -- Where it doesn't show -------------------------------------------------------------------------------------


def test_test_projects_are_not_listed_among_members_projects(db_session, make_admin, weave) -> None:
    admin = make_admin()
    project = admin_tests.ensure_project(db_session, admin, weave)

    assert projects.list_projects_for_user(db_session, user_id=admin.user.id) == []
    assert projects.list_projects_for_user(db_session, user_id=admin.user.id, admin_tests=True) == [project]
    assert project.id not in {each.project_id for each in funder_packet.candidates(db_session, weave, admin)}
    assert funder_packet.build(db_session, weave, admin, project_ids=[project.id]).rows == []


def test_slack_skips_the_notices_of_test_projects(db_session, make_admin, weave) -> None:
    """They have no channel, so their events would be read again on every run for ever."""
    project = admin_tests.ensure_project(db_session, make_admin(), weave)
    skipped = set(db_session.scalars(slack_notify._ADMIN_TESTS))

    slack_notify.sync_box_notifications(db_session, FakeSlackClient())

    assert project.id in skipped
