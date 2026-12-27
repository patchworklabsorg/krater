# Krater
The management utility for Project Ganymede

Krater is the Project Ganymede portal: proposal review, compute budget allocation and enforcement, and the public
gallery of completed projects.

## Docs

New here? Read [CLAUDE.md](CLAUDE.md) (stack, layout, conventions) and the [spec](docs/SPEC.md), then set up as under
[Development](#development).

- [Spec](docs/SPEC.md): product spec, data model, workflow, deployment, open questions
- [Guides](docs/guides/README.md): for members, reviewers and admins; also Krater's Help pages (`/help`)
- [Krater Compute](docs/compute/README.md): running members' jobs and boxes on rented machines (Vast, Lambda, Azure) and
  on partners' machines, spend and budgets
- [The `krater` command](docs/compute/cli.md): jobs, boxes, files and secrets from a terminal
- [Weave integration](docs/weave-integration.md): sign-in and roles (Weave owns roles; Krater reads them from claims and the directory API)
- [Quilt integration](docs/quilt-integration.md): submission and budget events to Quilt, the finance app
- [Stash integration](docs/stash-integration.md): archiving each submitted link in Stash, the Patchwork archive, and following an approved project's repository there
- [Production](docs/dev/production.md): where Krater runs, shipping a release, migrations, backups. `main` deploys to
  staging, the `production` branch to production
- [Local staging](docs/dev/staging.md): the full stack on one machine, with a small real Vast run
- [Future work](docs/FUTURE.md): loose ends and parked ideas

## Development

Stack, layout and conventions are documented in [CLAUDE.md](CLAUDE.md).

First-time setup is one command, given [uv](https://docs.astral.sh/uv/) and a running Docker. It installs Python
3.12 and the dependencies, starts a Postgres container, creates `krater_dev` and `krater_test` and migrates
`krater_dev`. Add `--check` (`-Check` on Windows) to also lint and run the tests.

```bash
scripts/dev/setup.sh                                               # macOS, Linux, WSL, Git Bash
powershell -ExecutionPolicy Bypass -File scripts\dev\setup.ps1     # Windows
```

CI runs on Linux only, so keep out what breaks on Windows: `strftime("%-d")` raises `ValueError` there (use `.day`).

Or by hand, against your own Postgres:

```bash
# Once: install Python 3.12 and the project's dependencies.
uv python install 3.12
uv sync

# Once: create the local databases (adjust to your Postgres superuser).
createdb krater_dev
createdb krater_test

# Environment variables (KRATER_DATABASE_URL etc.) are listed in .env.example. For running outside Docker, don't
# save them as .env in the repo root: pydantic-settings loads that file automatically and it leaks into the test
# suite. Use another name (e.g. .env.local) and load it into your shell. (`docker compose` reads a .env too; keep it
# outside the repo with `--env-file` and `KRATER_ENV_FILE`, see docs/dev/staging.md.)

# Apply migrations, then run the web app and worker (in separate terminals).
uv run alembic upgrade head
uv run uvicorn krater.web.app:create_app --factory --reload
uv run procrastinate --app=krater.worker.app.app worker

# Lint, format and test.
uv run ruff check . && uv run ruff format --check .
uv run pytest
```

`KRATER_TEST_DATABASE_URL` (default `postgresql+psycopg://root:root@localhost:5432/krater_test`) points
tests at a separate database; see `tests/conftest.py`.

The full stack (Postgres, a one-shot migration, the portal and the worker) also runs under
`docker compose up --build`.

Every Patchwork member Weave lets use Krater is a member and can submit a proposal. Weave owns the other roles: a
Weave admin gives people or groups the Ganymede patch roles `krater:reviewer` and `krater:admin` (during the move,
Krater's old app roles `reviewer` and `admin` count too), and Krater reads them at sign-in and re-checks them with Weave's directory API before every action. In stub mode (the default for
development) the fixture users in `krater/weave/stub_users.json` carry their roles. See `docs/weave-integration.md`.

## Agent sessions

[Entire](https://entire.com) records Claude Code and Codex sessions in this repo when its CLI is installed, and uploads them on `git push`. From a clone of this repo they go to a private repo.

**If you work from a fork, they go to your fork, and a public fork makes your transcripts public.** To stop the upload, run this once in the clone before you push. It covers every worktree:

```sh
entire configure --checkpoint-push-policy manual
```
