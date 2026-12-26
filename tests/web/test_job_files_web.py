"""Job files on the job form, a job saved as one, and the starter job as a folder."""

from __future__ import annotations

import io
import tomllib
import zipfile

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.config import get_settings
from krater.models import ComputeJob
from krater.services import provider_settings
from krater.storage import FakeObjectStore
from tests.cli_modules import cli_module
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_api import _as
from tests.web.test_compute_pages import FORM, project, vast_mode  # noqa: F401

CLI, JOBFILE = cli_module("main"), cli_module("jobfile")


@pytest.fixture(autouse=True)
def member(login_as, project, monkeypatch) -> FakeObjectStore:  # noqa: F811
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")
    store = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.compute.get_compute_store", lambda: store)
    for name in (f"code/{'ab' * 8}/train.py", "data/a"):
        store.put(f"projects/{project.id}/inputs/{name}", content_type="", size_bytes=1)
    login_as(MEMBER_SUB)
    return store


def _post(client: TestClient, path: str, **fields):
    return client.post(
        path, data={**fields, "csrf_token": get_csrf_token(client.get("/").text)}, follow_redirects=False
    )


def _with_the_cli(text: str) -> list[dict]:
    """What `krater submit -f` with this file posts."""
    args = CLI._parser().parse_args(["submit", "-f", "job.toml"])
    sweep = JOBFILE.apply(tomllib.loads(text), args, args.submit_parser)
    CLI._fill_defaults(args)
    prices = (
        {"limit_usd_per_hour": args.limit}
        if args.limit is not None
        else {"target_usd_per_hour": args.target, "max_usd_per_hour": args.max}
    )
    body = CLI._job_body(args, prices)
    if (smoke := CLI._smoke_minutes(args)) is not None:
        body["smoke_minutes"] = smoke
    if args.workspace:
        body["workspace"] = args.workspace
    return [run for run, _ in JOBFILE.expand(body, JOBFILE.sweep_values(args.sweep, sweep), args.count)]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {
            "order": "limit",
            "limit": "0.0587",
            "max_spend": "12.50",
            "data_in_gb": "1",
            "checkpoint_upload_minutes": "5",
        },
        {"on_outbid": "hold", "gpu_other": "Tesla V100", "cpu_cores": "8", "memory_gb": "32", "on_max_wait": "cancel"},
        {"interruptible": "", "min_vram": "24", "num_gpus": "2", "smoke": "on", "smoke_minutes": "9"},
        {"command": "echo \"a\\b\" 'é'\n\tpython x.py # \x7f", "name": 'say "hi"', "inputs": "data/"},
        {"code": "ab" * 8},
        {"kind": "box", "command": ""},
    ],
)
def test_a_saved_job_queues_the_same_job_with_the_cli(
    client: TestClient,
    project,  # noqa: F811
    db_session,
    fields,
) -> None:
    base = f"/projects/{project.id}/compute"
    response = _post(client, base, **{**FORM, **fields})
    assert response.status_code == 303, response.text
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert f"{base}/{job.id}/job.toml" in client.get(f"{base}/{job.id}").text

    saved = client.get(f"{base}/{job.id}/job.toml")
    [body] = _with_the_cli(saved.text)
    spec = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()["spec"]
    defaults = {"num_gpus": 1, "kind": "job", "on_outbid": None}
    for key in body.keys() | spec.keys():
        theirs, ours = body.get(key, defaults.get(key)), spec.get(key, defaults.get(key))
        if key == "on_outbid" and theirs is None:
            continue  # by the order itself
        if key.endswith("per_hour"):
            theirs, ours = float(theirs), float(ours)
        assert (theirs or None) == (ours or None), key

    # And the form reads its own file.
    page = _post(client, f"{base}/new", job_file=saved.text)
    assert page.status_code == 200 and "Filled in from the job file." in page.text


def test_a_sweeps_smoke_test_saves_the_whole_sweep(client: TestClient, project, db_session) -> None:  # noqa: F811
    base = f"/projects/{project.id}/compute"
    _post(client, base, **FORM, smoke="on", copies="2", sweep='LR=1,2\nP=["a,b"]')
    job = db_session.scalars(sa.select(ComputeJob)).one()
    runs = _with_the_cli(client.get(f"{base}/{job.id}/job.toml").text)
    assert len(runs) == 4 and runs[0]["command"] == job.command and runs[0]["name"] == job.name


def test_a_file_fills_in_the_form_and_queues_nothing(client: TestClient, project, db_session) -> None:  # noqa: F811
    text = 'name = "from-file"\ncode = "."\ncommand = "python t.py"\nlimit = 0.2\ncount = 3\ngpu = "RTX 3060"\n'
    page = _post(client, f"/projects/{project.id}/compute/new", job_file=text).text
    assert 'value="from-file"' in page and 'name="copies" value="3"' in page and "choose the folder" in page
    assert 'value="RTX 3060" checked' in page and 'name="limit" placeholder="0.12" value="0.2"' in page
    assert db_session.scalars(sa.select(ComputeJob)).first() is None


def test_a_provider_that_isnt_here_is_said(client: TestClient, project) -> None:  # noqa: F811
    path = f"/projects/{project.id}/compute/new"
    assert (
        "provider “nowhere”, which Krater doesn&#39;t have" in _post(client, path, job_file='provider = "Nowhere"').text
    )
    assert "which Krater doesn" not in _post(client, path, job_file='provider = " VAST"').text


def test_two_prices_fill_in_the_one_too(client: TestClient, project) -> None:  # noqa: F811
    page = _post(client, f"/projects/{project.id}/compute/new", job_file="target = 0.1\nmax = 0.25").text
    assert page.count('value="0.25"') == 2


def test_a_wrong_file_comes_back(client: TestClient, project) -> None:  # noqa: F811
    page = _post(client, f"/projects/{project.id}/compute/new", job_file='nmae = "<x>"')
    assert page.status_code == 422 and "&#39;nmae&#39;, which isn&#39;t an option" in page.text
    assert "nmae = &#34;&lt;x&gt;&#34;</textarea>" in page.text and "Not queued yet" not in page.text


def test_the_starter_as_a_folder(client: TestClient, project) -> None:  # noqa: F811
    answer = client.get(f"/projects/{project.id}/compute/starter.zip")
    init = cli_module("init")
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        files = {name: archive.read(name).decode() for name in archive.namelist()}
    assert files.keys() == {f"krater-starter/{target}" for _, target in init.FILES}
    assert tomllib.loads(files["krater-starter/job.toml"])["project"] == str(project.id)


def test_who_may_use_them(client: TestClient, login_as, project, db_session) -> None:  # noqa: F811
    base = f"/projects/{project.id}/compute"
    _post(client, base, **FORM)
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert client.post(f"{base}/new", data={"job_file": "x"}).status_code == 403  # no CSRF token
    login_as(OTHER_MEMBER_SUB)
    assert client.get(f"{base}/{job.id}/job.toml").status_code == 404
    assert client.get(f"{base}/starter.zip").status_code == 404
    assert _post(client, f"{base}/new", job_file="name = 'x'").status_code == 404


@pytest.fixture
def anywhere(project, login_as, db_session, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda", "azure"])
    every = ["vast", "lambda", "azure"]
    provider_settings.set_allowed(db_session, actor_for(login_as(ADMIN_SUB)), project, every, reason="All.")
    db_session.flush()
    login_as(MEMBER_SUB)


@pytest.mark.parametrize(
    ("text", "said", "gone"),
    [
        (
            'machines = 2\n[command-for]\n1 = "bash one.sh"',
            "The commands for single machines are left out.",
            "bash one.sh",
        ),
        ('provider = "lambda"\nbox = true', "starts a box", 'value="box" checked'),
        ('provider = "vast"\ncpu-only = true', "asks for no GPU", 'value="cpu" checked'),
        ('provider = "azure"\ngpu = "RTX 3090"', "asks for GPUs", 'value="RTX 3090" checked'),
        ('provider = "azure"\nmin-vram = 24\ngpus = 2', "asks for GPUs", 'value="24"'),
        ('provider = "lambda"\ngpu = "Nonsense"', "has no Nonsense", 'value="Nonsense"'),
        ('provider = "lambda"\ngpu = "RTX 3090"', "has no RTX 3090", 'value="RTX 3090" checked'),
    ],
)
def test_what_the_provider_cant_do_is_said(client: TestClient, project, anywhere, text, said, gone) -> None:  # noqa: F811
    page = _post(client, f"/projects/{project.id}/compute/new", job_file=text).text
    assert said in page and gone not in page.split('id="job-file"')[1].split("</details>", 1)[1]


def test_what_the_provider_can_do_needs_no_note(client: TestClient, project, anywhere) -> None:  # noqa: F811
    path = f"/projects/{project.id}/compute/new"
    for text in (
        'provider = "lambda"\ngpu = ["B200", "A100 SXM4"]',
        'box = true\ngpu = "RTX 3090"',
        "machines = 1",
        'provider = "azure"\ncpu-only = true',
    ):
        assert "<li>The file" not in _post(client, path, job_file=text).text


def test_the_form_offers_every_gpu_that_a_provider_lists(client: TestClient, project, anywhere) -> None:  # noqa: F811
    listed = next(each for each in providers.enabled(get_settings()) if each.name == "lambda").gpu_names
    page = _post(
        client, f"/projects/{project.id}/compute/new", job_file='provider = "lambda"\ngpu = ["B200", "v100"]'
    ).text
    assert all(f'name="gpu" value="{name}"' in page for name in listed) and "choose another GPU" not in page
    assert 'value="B200" checked' in page and 'value="Tesla V100" checked' in page  # in the form's spelling
