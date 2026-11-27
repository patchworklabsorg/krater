"""`krater submit --cpu-only --cores N --memory GB`, and the same in a job file."""

from __future__ import annotations

from test_cli import PROJECT, _job_file, _login, _prices

# A Krater that knows a job's provider, as one with CPU-only machines does.
from test_provider_cli import fake, http  # noqa: F401 (fixtures)

from krater_cli.main import run

CPU = ["submit", PROJECT, "--name", "prep", "--image", "img", "--command", "python prep.py", "--provider", "cloud"]


def test_cpu_only_sends_no_gpu_and_its_cores(http, fake) -> None:  # noqa: F811
    _login(http, [])

    assert run([*CPU, "--cpu-only", "--cores", "8", "--memory", "32", "--limit", "0.05"], http=http, say=print) == 0

    body = fake.jobs[-1]["body"]
    assert body["num_gpus"] == 0 and body["cpu_cores"] == 8 and body["memory_gb"] == 32
    assert body["gpu_names"] == [] and body["min_gpu_ram_gb"] is None


def test_a_gpu_job_may_give_cores_and_memory_as_minimums(http, fake) -> None:  # noqa: F811
    _login(http, [])

    assert run([*CPU, "--gpu", "RTX 4090", "--cores", "4", "--limit", "0.4"], http=http, say=print) == 0

    body = fake.jobs[-1]["body"]
    assert body["num_gpus"] == 1 and body["cpu_cores"] == 4 and "memory_gb" not in body


def test_without_cpu_options_nothing_new_is_sent(http, fake) -> None:  # noqa: F811
    _login(http, [])

    assert run([*CPU, "--gpu", "RTX 4090", "--limit", "0.4"], http=http, say=print) == 0

    body = fake.jobs[-1]["body"]
    assert "cpu_cores" not in body and "memory_gb" not in body and body["num_gpus"] == 1


def test_cpu_only_refuses_gpu_options(http, fake) -> None:  # noqa: F811
    _login(http, [])
    said: list[str] = []

    for extra, named in (
        (["--gpu", "RTX 4090"], "--gpu"),
        (["--min-vram", "24"], "--min-vram"),
        (["--gpus", "2"], "--gpus"),
    ):
        said.clear()
        assert run([*CPU, "--cpu-only", "--cores", "8", *extra, "--limit", "0.05"], http=http, say=said.append) == 2
        assert said == [f"--cpu-only is a machine with no GPU: leave out {named}."]
    assert fake.jobs == []


def test_cpu_only_needs_cores(http, fake) -> None:  # noqa: F811
    _login(http, [])
    said: list[str] = []

    assert run([*CPU, "--cpu-only", "--limit", "0.05"], http=http, say=said.append) == 2

    assert said == ["--cpu-only needs --cores: how many CPU cores the job needs."] and fake.jobs == []


def test_cpu_only_without_a_price_explains_without_the_gpu_table(http, fake) -> None:  # noqa: F811
    _login(http, [])
    _prices(fake)
    said: list[str] = []

    assert run([*CPU, "--cpu-only", "--cores", "8"], http=http, say=said.append) == 2

    assert len(said) == 1 and said[0].startswith("Give a price in USD per hour for the whole machine")
    assert fake.jobs == []


def test_a_job_file_gives_the_cpu_shape(http, fake, tmp_path) -> None:  # noqa: F811
    _login(http, [])
    path = _job_file(
        tmp_path,
        f"""
project = "{PROJECT}"
name = "prep"
image = "img"
command = "python prep.py"
provider = "cloud"
cpu-only = true
cores = 16
memory = 64
limit = 0.08
""",
    )

    assert run(["submit", "-f", path], http=http, say=print) == 0

    body = fake.jobs[-1]["body"]
    assert (body["num_gpus"], body["cpu_cores"], body["memory_gb"]) == (0, 16, 64)
