"""CPU-only jobs (docs/compute/multi-cloud.md section 4.9): `num_gpus = 0` with `cpu_cores`, only on a provider with
`ProviderInfo.cpu_only`. The database's CHECK, submit's rules, the scheduler's search and ranking with `FakeCloud`,
and what skips a CPU job (the idle warning, live prices, CUDA)."""

from __future__ import annotations

import importlib.util
from datetime import timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from krater import providers
from krater.compute import offers, runner_api, scheduler
from krater.config import get_settings
from krater.models import AuditEvent, ComputeJob, ComputeJobState, ComputeOutbid
from krater.providers import Phase, gpus
from krater.providers.testing import FakeCloud, cloud_offer, cpu_offer, register_fake_cloud
from krater.providers.types import OfferQuery
from krater.services import compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.vast.types import query_body
from krater.web import live_quote
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, RUNNER_SHA, SETTINGS, _instance, _submit
from tests.conftest import REPO_ROOT

RUN_SETTINGS = SETTINGS.model_copy(update={"compute_mode": "off", "compute_providers": ["vast", "cloud"]})


@pytest.fixture
def cpu_cloud(monkeypatch):
    """`FakeCloud` registered as `cloud`, with CPU-only machines (`cpu_only`), next to Vast."""
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    register_fake_cloud(cpu_only=True)
    return FakeCloud(
        offers=[
            cloud_offer("g-1"),
            cpu_offer("cpu-big", cores=16, memory_gb=64, hourly="0.09", spot="0.05"),
            cpu_offer("cpu-small", cores=8, memory_gb=32, hourly="0.04", spot="0.02"),
            cpu_offer("cpu-tiny", cores=2, memory_gb=4, hourly="0.01", spot="0.005"),
        ]
    )


def _cpu(db_session, member, project, **overrides) -> ComputeJob:  # noqa: F811
    spec = {"provider": "cloud", "on_outbid": ComputeOutbid.MOVE, "gpu_names": (), "num_gpus": 0, "cpu_cores": 8}
    return _submit(db_session, member, project, **{**spec, **overrides})


def _run(db_session, client, cloud, now=NOW) -> scheduler.PassResult:
    return scheduler.run_all(
        db_session,
        RUN_SETTINGS,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        clients={"vast": client, "cloud": cloud},
    )


def _refused(db_session, member, project, **overrides) -> dict[str, str]:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _cpu(db_session, member, project, **overrides)
    return refused.value.errors


# -- The database -----------------------------------------------------------------------------------------------


def _migration():
    path = REPO_ROOT / "alembic" / "versions" / "f6a1c9d3b5e7_cpu_only_jobs.py"
    spec = importlib.util.spec_from_file_location("cpu_only_jobs", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_runs_on_a_database_with_gpu_jobs(db_session, member, project) -> None:  # noqa: F811
    gpu_job = _submit(db_session, member, project)
    migration = _migration()
    connection = db_session.connection()

    # Back to the shape before it, with a GPU job in the table, then up again (all inside the test's transaction).
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        migration.upgrade()

    checks = set(
        connection.scalars(
            sa.text("SELECT conname FROM pg_constraint WHERE conrelid = 'compute_jobs'::regclass AND contype = 'c'")
        )
    )
    assert "ck_compute_jobs_job_shape" in checks and "ck_compute_jobs_shape" not in checks
    assert connection.scalar(sa.text("SELECT num_gpus FROM compute_jobs WHERE id = :id"), {"id": gpu_job.id}) == 1


def test_the_database_takes_a_cpu_job_and_refuses_one_without_cores(db_session, member, project, cpu_cloud) -> None:  # noqa: F811
    job = _cpu(db_session, member, project)
    db_session.flush()

    with pytest.raises(sa.exc.IntegrityError, match="ck_compute_jobs_job_shape"), db_session.begin_nested():
        db_session.execute(sa.update(ComputeJob).where(ComputeJob.id == job.id).values(cpu_cores=None))
    with pytest.raises(sa.exc.IntegrityError, match="ck_compute_jobs_job_shape"), db_session.begin_nested():
        db_session.execute(sa.update(ComputeJob).where(ComputeJob.id == job.id).values(cpu_cores=0))
    with pytest.raises(sa.exc.IntegrityError, match="ck_compute_jobs_job_shape"), db_session.begin_nested():
        db_session.execute(sa.update(ComputeJob).where(ComputeJob.id == job.id).values(num_gpus=-1))


# -- Submit ---------------------------------------------------------------------------------------------------


def test_a_cpu_job_on_a_cpu_only_provider_queues(db_session, member, project, cpu_cloud) -> None:  # noqa: F811
    job = _cpu(db_session, member, project, memory_gb=32)

    assert job.state is ComputeJobState.QUEUED and job.provider == "cloud"
    assert (job.num_gpus, job.cpu_cores, job.memory_gb, job.gpu_names) == (0, 8, 32, [])
    assert job.cpu_only and job.cores_text == "8 cores"
    assert job.min_cuda_major is None


def test_on_vast_a_cpu_job_is_refused_with_vasts_name(db_session, member, project, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")

    errors = _refused(db_session, member, project, provider=None, on_outbid=ComputeOutbid.HOLD)

    assert errors == {"num_gpus": "Vast.ai has no CPU-only machines: choose a GPU."}


def test_with_compute_off_a_cpu_job_is_refused(db_session, member, project, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", [])

    errors = _refused(db_session, member, project, provider=None, on_outbid=ComputeOutbid.HOLD)

    assert errors == {"num_gpus": "Krater Compute has no CPU-only machines here: choose a GPU."}


def test_a_provider_without_cpu_only_refuses_it(db_session, member, project, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    register_fake_cloud()

    assert _refused(db_session, member, project)["num_gpus"] == "Fake Cloud has no CPU-only machines: choose a GPU."


@pytest.mark.parametrize(
    ("overrides", "field", "message"),
    [
        ({"cpu_cores": None}, "cpu_cores", "Choose how many CPU cores a CPU-only job needs (1 to 512)."),
        ({"cpu_cores": 0}, "cpu_cores", "Choose 1 to 512 CPU cores."),
        ({"cpu_cores": 513}, "cpu_cores", "Choose 1 to 512 CPU cores."),
        ({"memory_gb": 0}, "memory_gb", "Choose 1 to 4,096 GB of memory, or leave it blank."),
        ({"gpu_names": ("RTX 3060",)}, "gpu_names", "A CPU-only job has no GPU models."),
        ({"min_gpu_ram_gb": 24}, "min_gpu_ram_gb", "A CPU-only job has no GPU memory."),
    ],
)
def test_submit_checks_a_cpu_jobs_shape(db_session, member, project, cpu_cloud, overrides, field, message) -> None:  # noqa: F811
    assert _refused(db_session, member, project, **overrides)[field] == message


def test_the_core_bounds_are_inclusive(db_session, member, project, cpu_cloud) -> None:  # noqa: F811
    assert _cpu(db_session, member, project, cpu_cores=1).cpu_cores == 1
    assert _cpu(db_session, member, project, cpu_cores=512).cpu_cores == 512


def test_a_gpu_job_may_give_cores_and_memory_as_minimums(db_session, member, project, cpu_cloud) -> None:  # noqa: F811
    job = _submit(
        db_session, member, project, provider="cloud", on_outbid=ComputeOutbid.MOVE, cpu_cores=4, memory_gb=16
    )
    assert (job.num_gpus, job.cpu_cores, job.memory_gb) == (1, 4, 16) and not job.cpu_only


def test_a_cpu_job_ignores_the_images_cuda(db_session, member, project, cpu_cloud, monkeypatch) -> None:  # noqa: F811
    from krater.services import image_checks

    monkeypatch.setattr(image_checks.ImageReport, "min_cuda_major", property(lambda self: 12))
    job = compute_jobs.submit_job(
        db_session,
        member,
        project=project,
        spec=JobSpec(
            name="cpu",
            image="ghcr.io/alice/train:v3",
            command="python prep.py",
            num_gpus=0,
            cpu_cores=8,
            target_microusd=70_000,
            max_microusd=100_000,
            provider="cloud",
            on_outbid=ComputeOutbid.MOVE,
        ),
        cap_cents=500,
        now=NOW,
        weave_client=current_weave[0],
    )
    assert job.min_cuda_major is None


# -- The scheduler --------------------------------------------------------------------------------------------


def test_the_search_carries_cores_and_memory_and_the_cheapest_cpu_machine_wins(
    db_session, member, project, client, cpu_cloud
) -> None:  # noqa: F811
    job = _cpu(db_session, member, project, memory_gb=16)

    _run(db_session, client, cpu_cloud)

    (query,) = [q for q in cpu_cloud.queries if q.num_gpus == 0]
    assert (query.min_cpu_cores, query.min_memory_gb, query.gpu_names, query.min_cuda) == (8, 16, (), None)
    row = _instance(db_session, job)
    # cpu-tiny has too few cores; of the two that fit, the cheaper one.
    assert row.provider_offer_id == "cpu-small" and row.gpu_name == gpus.CPU
    assert job.state_reason.startswith("Renting 8 cores at $")


def test_several_cpu_machines_rank_by_cost_not_by_a_gpu_score(db_session, member, project, client, cpu_cloud) -> None:  # noqa: F811
    # A perf score would win under the several-models ranking; a CPU job has none to rank by and takes the cheapest.
    import dataclasses

    cpu_cloud.offers = [
        dataclasses.replace(cpu_offer("fast", cores=8, hourly="0.06", spot="0.04"), perf=500.0),
        cpu_offer("cheap", cores=8, hourly="0.03", spot="0.015"),
    ]
    job = _cpu(db_session, member, project)

    _run(db_session, client, cpu_cloud)

    assert _instance(db_session, job).provider_offer_id == "cheap"
    assert (
        offers.choose(
            cpu_cloud.offers,
            rental_type="bid",
            disk_gb=32,
            margin_percent=0,
            limit_microusd=100_000,
            max_microusd=100_000,
            several_models=scheduler._several_models(job),
        ).offer.id
        == "cheap"
    )


def _running_on_cloud(db_session, member, project, client, cloud, job):  # noqa: F811
    _run(db_session, client, cloud)
    row = _instance(db_session, job)
    launch = cloud.instances[row.provider_instance_id]["launch"]
    cloud.set_phase(row.provider_instance_id, Phase.RUNNING)
    runner_api.start(
        db_session,
        runner_api.authenticate(db_session, launch.env["KRATER_JOB_TOKEN"]),
        now=NOW + timedelta(minutes=1),
        settings=get_settings(),
    )
    _run(db_session, client, cloud, NOW + timedelta(minutes=1))
    assert job.state is ComputeJobState.RUNNING
    return row


def _idle_warnings(db_session) -> list[AuditEvent]:
    return list(db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == compute_jobs.AUDIT_JOB_IDLE)))


@pytest.mark.parametrize("beat", [{}, {"gpu_util": 0}])
def test_the_idle_warning_never_fires_for_a_cpu_job(db_session, member, project, client, cpu_cloud, beat) -> None:  # noqa: F811
    # A CPU machine's runner sends no gpu_util (runner/cpu_test.go); even a 0 from somewhere isn't "idle".
    cpu_job = _cpu(db_session, member, project)
    gpu_job = _submit(db_session, member, project, name="gpu", provider="cloud", on_outbid=ComputeOutbid.MOVE)
    cpu_row = _running_on_cloud(db_session, member, project, client, cpu_cloud, cpu_job)
    gpu_row = _instance(db_session, gpu_job)
    cpu_cloud.set_phase(gpu_row.provider_instance_id, Phase.RUNNING)
    gpu_token = cpu_cloud.instances[gpu_row.provider_instance_id]["launch"].env["KRATER_JOB_TOKEN"]
    gpu_runner = runner_api.authenticate(db_session, gpu_token)
    runner_api.start(db_session, gpu_runner, now=NOW + timedelta(minutes=1), settings=get_settings())

    for minute in range(2, 40):
        at = NOW + timedelta(minutes=minute)
        runner_api.heartbeat(db_session, cpu_row, dict(beat), now=at)
        runner_api.heartbeat(db_session, gpu_row, {"gpu_util": 0}, now=at)
        _run(db_session, client, cpu_cloud, at)

    warned = [event.payload["job_name"] for event in _idle_warnings(db_session)]
    assert warned == ["gpu"]  # the GPU job beside it does warn: the check ran


def test_a_cpu_job_gets_no_live_price_check(db_session, project, cpu_cloud) -> None:
    spec = JobSpec(name="cpu", image="x", target_microusd=1, max_microusd=1, num_gpus=0, cpu_cores=8, provider="cloud")
    assert live_quote.start(db_session, project, spec) is None


def test_vast_never_searches_for_a_cpu_only_machine() -> None:
    with pytest.raises(ValueError, match="no CPU-only machines"):
        query_body(OfferQuery(num_gpus=0))
    body = query_body(OfferQuery(min_cpu_cores=8, min_memory_gb=32))
    assert body["cpu_cores_effective"] == {"gte": 8} and body["cpu_ram"] == {"gte": 32_000}
    assert "cpu_cores_effective" not in query_body(OfferQuery())
