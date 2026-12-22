"""A machine's resource use: `POST /runner/v1/metrics` and `krater.compute.metrics` (runner/metrics.go sends it)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import metrics
from krater.models import ComputeInstanceState, ComputeMetric
from krater.services.errors import ValidationFailed
from krater.web.charts import metric_chart_svg
from tests.compute.test_runner_api import _auth, http, machine  # noqa: F401  (fixtures)


def _record(seq: int, age: float = 30.0, **figures) -> dict:
    return {
        "seq": seq,
        "age_seconds": age,
        "seconds": 60,
        "samples": 4,
        "cpu_cores": 1.5,
        "cpu_peak_cores": 6.0,
        "cpu_limit": 8,
        "cpu_throttled_seconds": 2.5,
        "mem_bytes": 2 << 30,
        "mem_peak_bytes": 3 << 30,
        "mem_limit_bytes": 16 << 30,
        "oom_kills": 0,
        "disk_used_bytes": 10 << 30,
        "disk_peak_bytes": 11 << 30,
        "disk_total_bytes": 32 << 30,
        "net_in_bytes": 1000,
        "net_out_bytes": 2000,
        "net_in_bps": 1e6,
        "net_in_peak_bps": 5e6,
        "net_out_bps": 2e5,
        "net_out_peak_bps": 1e6,
        "gpus": [
            {
                "vendor": "nvidia",
                "index": 0,
                "name": "NVIDIA H100 80GB HBM3",
                "util": 97.5,
                "util_peak": 100,
                "mem_bytes": 30 << 30,
                "mem_peak_bytes": 31 << 30,
                "mem_total_bytes": 80 << 30,
                "temp_c": 71,
                "temp_peak_c": 74,
                "power_w": 312.4,
                "power_peak_w": 398,
                "power_limit_w": 400,
            }
        ],
        **figures,
    }


def _rows(db_session) -> list[ComputeMetric]:
    return list(db_session.scalars(sa.select(ComputeMetric).order_by(ComputeMetric.boot, ComputeMetric.seq)))


def test_the_runner_reports_minutes_and_krater_dates_them_by_its_own_clock(http, machine, db_session) -> None:  # noqa: F811
    job, row, token = machine
    before = datetime.now(UTC)

    answer = http.post(
        "/runner/v1/metrics",
        headers=_auth(token),
        json={"boot": "a1b2c3d4e5f60718", "records": [_record(1, age=120), _record(2, age=60)]},
    )

    assert answer.status_code == 200
    assert answer.json() == {"stored": 2}
    first, second = _rows(db_session)
    assert first.job_id == job.id and first.instance_id == row.id
    assert before - timedelta(seconds=125) <= first.sampled_at <= datetime.now(UTC) - timedelta(seconds=115)
    assert first.sampled_at < second.sampled_at
    assert (first.cpu_cores, first.cpu_peak_cores, first.cpu_throttled_seconds) == (1.5, 6.0, 2.5)
    assert (first.mem_bytes, first.mem_peak_bytes) == (2 << 30, 3 << 30)
    assert (first.disk_used_bytes, first.disk_peak_bytes, first.disk_total_bytes) == (10 << 30, 11 << 30, 32 << 30)
    assert (first.net_in_bps, first.net_in_peak_bps, first.net_out_bps, first.net_out_peak_bps) == (1e6, 5e6, 2e5, 1e6)
    assert first.gpus == [
        {
            "vendor": "nvidia",
            "index": 0,
            "name": "NVIDIA H100 80GB HBM3",
            "util": 97.5,
            "util_peak": 100.0,
            "mem_bytes": 30 << 30,
            "mem_peak_bytes": 31 << 30,
            "mem_total_bytes": 80 << 30,
            "temp_c": 71.0,
            "temp_peak_c": 74.0,
            "power_w": 312.4,
            "power_peak_w": 398.0,
            "power_limit_w": 400.0,
        }
    ]


def test_a_batch_sent_again_is_stored_once(http, machine, db_session) -> None:  # noqa: F811
    """The runner resends a batch whose answer it lost; a restarted runner counts from 1 again under a new boot."""
    _, _, token = machine
    batch = {"boot": "first", "records": [_record(1), _record(2)]}

    first = http.post("/runner/v1/metrics", headers=_auth(token), json=batch)
    again = http.post("/runner/v1/metrics", headers=_auth(token), json=batch)
    restarted = http.post("/runner/v1/metrics", headers=_auth(token), json={"boot": "second", "records": [_record(1)]})

    assert (first.json(), again.json(), restarted.json()) == ({"stored": 2}, {"stored": 0}, {"stored": 1})
    assert [(r.boot, r.seq) for r in _rows(db_session)] == [("first", 1), ("first", 2), ("second", 1)]


def test_only_a_live_machines_token_reports(http, machine, db_session) -> None:  # noqa: F811
    _, row, token = machine
    batch = {"boot": "b", "records": [_record(1)]}

    wrong = http.post("/runner/v1/metrics", headers=_auth("not-a-token"), json=batch)
    missing = http.post("/runner/v1/metrics", json=batch)
    row.state = ComputeInstanceState.DESTROYED
    db_session.flush()
    gone = http.post("/runner/v1/metrics", headers=_auth(token), json=batch)

    assert (wrong.status_code, missing.status_code, gone.status_code) == (403, 403, 403)
    assert _rows(db_session) == []


def test_a_malformed_batch_is_refused(http, machine) -> None:  # noqa: F811
    _, _, token = machine

    for body in ({}, {"boot": "b"}, {"boot": "b", "records": {}}, {"boot": "has spaces", "records": []}):
        assert http.post("/runner/v1/metrics", headers=_auth(token), json=body).status_code == 422


def test_figures_that_cant_be_true_are_dropped_and_the_rest_kept(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    now = datetime.now(UTC)
    bad = _record(
        1,
        cpu_cores=500,  # far more than its 8 cores
        mem_bytes=-1,
        mem_peak_bytes=True,
        disk_used_bytes="lots",
        net_in_peak_bps=1e15,  # faster than any network
        gpus=[
            {"vendor": "amd", "index": 0, "util": 150, "temp_c": 900, "mem_bytes": 1},
            {"vendor": "amd", "index": 0, "util": 5},  # the same GPU twice
            {"vendor": "acme", "index": 1, "util": 5},
            "x",
            {"util": 1},
        ],
    )

    stored = metrics.record(db_session, row, {"boot": "b", "records": [bad]}, now=now)

    assert stored == 1
    (kept,) = _rows(db_session)
    assert kept.cpu_cores is None and kept.cpu_limit == 8
    assert kept.mem_bytes is None and kept.mem_peak_bytes is None and kept.disk_used_bytes is None
    assert kept.mem_limit_bytes == 16 << 30
    assert kept.net_in_peak_bps is None and kept.net_in_bps == 1e6
    assert kept.gpus == [{"vendor": "amd", "index": 0, "mem_bytes": 1}]


def test_records_without_a_seq_or_too_old_are_skipped(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    now = datetime.now(UTC)
    records = [
        _record(0),
        {**_record(2), "seq": "3"},
        _record(4, age=27 * 3600),  # older than the runner keeps them
        _record(5, age=-5),
        _record(6, age=(now - row.created_at).total_seconds() + 600),  # before the machine was rented
        "not a record",
        _record(7),
    ]

    stored = metrics.record(db_session, row, {"boot": "b", "records": records}, now=now)

    assert stored == 1
    assert [r.seq for r in _rows(db_session)] == [7]


def test_a_machine_can_store_only_so_much(machine, db_session, monkeypatch) -> None:  # noqa: F811
    _, row, _ = machine
    monkeypatch.setattr(metrics, "MAX_ROWS_PER_WINDOW", 3)
    now = datetime.now(UTC)

    first = metrics.record(db_session, row, {"boot": "a", "records": [_record(n) for n in (1, 2)]}, now=now)
    second = metrics.record(db_session, row, {"boot": "b", "records": [_record(n) for n in (1, 2, 3)]}, now=now)
    third = metrics.record(db_session, row, {"boot": "c", "records": [_record(1)]}, now=now)

    assert (first, second, third) == (2, 1, 0)


def test_a_bad_envelope_raises_for_the_route(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    with pytest.raises(ValidationFailed):
        metrics.record(db_session, row, {"boot": "", "records": []}, now=datetime.now(UTC))


def test_old_rows_are_deleted(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    now = datetime.now(UTC)
    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, age=3600), _record(2, age=60)]}, now=now)

    deleted = metrics.delete_old(db_session, now=now + timedelta(days=30) - timedelta(minutes=30), days=30)

    assert deleted == 1
    assert [r.seq for r in _rows(db_session)] == [2]


def test_the_csv_has_a_line_per_minute_and_gpu(machine, db_session) -> None:  # noqa: F811
    job, row, _ = machine
    now = datetime.now(UTC)
    two_gpus = _record(2, gpus=[{"vendor": "amd", "index": 0, "util": 10}, {"vendor": "amd", "index": 1, "util": 90}])
    no_gpus = _record(3, gpus=[], age=10)
    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, age=90), two_gpus, no_gpus]}, now=now)

    lines = metrics.csv_rows(metrics.for_job(db_session, job))

    assert len(lines) == 4
    assert all(len(line) == len(metrics.CSV_COLUMNS) for line in lines)
    gpu_index = metrics.CSV_COLUMNS.index("gpu_index")
    assert [line[gpu_index] for line in lines] == [0, 0, 1, ""]
    vendor = metrics.CSV_COLUMNS.index("gpu_vendor")
    assert [line[vendor] for line in lines] == ["nvidia", "amd", "amd", ""]
    assert "cpu_peak_cores" in metrics.CSV_COLUMNS and "gpu_util_peak" in metrics.CSV_COLUMNS


def test_a_metric_chart_breaks_where_minutes_are_missing() -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    points = [(start + timedelta(minutes=m), 50.0, 80.0) for m in (0, 1, 2, 30, 31)]

    end = start + timedelta(hours=1)
    svg = metric_chart_svg(points, title="CPU", start=start, end=end, y_max=100, unit="%")
    limited = metric_chart_svg(points, title="Mem", start=start, end=end, y_max=10, unit="", limit=8)

    assert svg.count("<polyline") == 2
    assert svg.count('class="chart__band"') == 2  # the peaks
    assert "chart__limit" in limited and "chart__limit" not in svg
    assert metric_chart_svg([], title="x", start=start, end=start, y_max=1, unit="") == ""


def test_a_maxed_out_cpu_that_reads_a_little_over_its_limit_counts_as_the_limit(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine

    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, cpu_cores=8.2)]}, now=datetime.now(UTC))

    assert _rows(db_session)[0].cpu_cores == 8


def test_a_first_runners_gpus_count_as_nvidia_and_vendors_keep_their_own_numbers(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    gpus = [{"index": 0, "util": 10}, {"vendor": "intel", "index": 0, "util": 20}, {"vendor": "amd", "index": 0}]

    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, gpus=gpus)]}, now=datetime.now(UTC))

    assert _rows(db_session)[0].gpus == [
        {"vendor": "amd", "index": 0},
        {"vendor": "intel", "index": 0, "util": 20.0},
        {"vendor": "nvidia", "index": 0, "util": 10.0},
    ]


def test_the_runners_own_restores_and_saves_are_kept_by_area(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    sync = {
        "checkpoints": {"in_bytes": 0, "out_bytes": 6_000_000, "out_bps": 100_000, "out_peak_bps": 400_000},
        "workspace": {"in_bytes": 1_200_000, "out_bytes": 0, "in_bps": 20_000, "in_peak_bps": 1e15},
        "secrets": {"in_bytes": 5},  # not an area the runner has
        "logs": {"in_bytes": 0, "out_bytes": 0},  # moved nothing
        "outputs": {"out_bytes": 10**20},  # more than any network moves in a minute
    }

    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, sync=sync)]}, now=datetime.now(UTC))

    assert _rows(db_session)[0].sync == {
        "checkpoints": {"in_bytes": 0, "out_bytes": 6_000_000, "out_bps": 100_000.0, "out_peak_bps": 400_000.0},
        "workspace": {"in_bytes": 1_200_000, "out_bytes": 0, "in_bps": 20_000.0},
    }


def test_a_runner_without_sync_figures_stores_none(machine, db_session) -> None:  # noqa: F811
    _, row, _ = machine
    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, sync="lots")]}, now=datetime.now(UTC))
    assert _rows(db_session)[0].sync == {}


def test_the_summary_adds_up_each_areas_bytes_and_their_share_of_the_network(machine, db_session) -> None:  # noqa: F811
    job, row, _ = machine
    # Each minute: 1.2 MB/s of network for 60 s = 72 MB.
    first = _record(1, age=90, sync={"checkpoints": {"in_bytes": 0, "out_bytes": 18_000_000}})
    second = _record(
        2,
        age=30,
        sync={
            "checkpoints": {"in_bytes": 0, "out_bytes": 9_000_000},
            "workspace": {"in_bytes": 36_000_000, "out_bytes": 0},
        },
    )
    metrics.record(db_session, row, {"boot": "b", "records": [first, second]}, now=datetime.now(UTC))

    now = metrics.latest(metrics.for_job(db_session, job))

    assert now.sync_bytes == [("workspace", 36_000_000), ("checkpoints", 27_000_000)]
    assert now.sync_total_bytes == 63_000_000
    assert now.sync_share == pytest.approx(63 / 144)
    lines = metrics.csv_rows(metrics.for_job(db_session, job))
    out = metrics.CSV_COLUMNS.index("sync_checkpoints_out_bytes")
    assert [line[out] for line in lines] == [18_000_000, 9_000_000]
    assert lines[0][metrics.CSV_COLUMNS.index("sync_workspace_in_bytes")] == ""


def test_a_network_chart_shades_the_runners_part() -> None:
    start = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    points = [(start + timedelta(minutes=m), 4.0, 6.0) for m in range(3)]
    end = start + timedelta(hours=1)

    shaded = metric_chart_svg(points, title="Net", start=start, end=end, y_max=8, unit="", part=[1.0, 9.0, 0.0])
    plain = metric_chart_svg(points, title="Net", start=start, end=end, y_max=8, unit="", part=[0.0, 0.0, 0.0])

    assert shaded.count('class="chart__part"') == 1
    assert "chart__part" not in plain


def test_a_gpu_name_is_kept_as_plain_text(machine, db_session) -> None:  # noqa: F811
    """The job's own code can choose it. A NUL would fail the whole batch, sent again for good."""
    job, row, _ = machine
    gpus = [{"index": 0, "name": "=RTX\x00 40\ud80090\n"}, {"index": 1, "name": 7}]
    metrics.record(db_session, row, {"boot": "b", "records": [_record(1, gpus=gpus)]}, now=datetime.now(UTC))
    db_session.expire_all()

    (stored,) = metrics.for_job(db_session, job)
    assert [gpu.get("name") for gpu in stored.gpus] == ["=RTX 4090", None]
    name = metrics.CSV_COLUMNS.index("gpu_name")
    assert metrics.csv_rows([stored])[0][name] == "'=RTX 4090"  # not a formula in a spreadsheet
