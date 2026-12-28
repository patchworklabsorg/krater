# CLAUDE.md

Guidance for Claude Code (and humans) working in this repo.

## What this is

Krater is the Project Ganymede portal (Patchwork Labs): proposal review, compute budget allocation/enforcement, running
members' compute on Vast.ai (Krater Compute), and a public gallery. **Read `docs/SPEC.md` before changing behavior.** Integration contracts live in
`docs/weave-integration.md` (sign-in and roles), `docs/compute/` (renting machines and enforcing budgets),
`docs/quilt-integration.md` (submission and budget events to Quilt) and `docs/stash-integration.md` (archiving each
submitted link in Stash, and following an approved project's repository there).

## Stack

- Python 3.12, managed with **uv** (`pyproject.toml` + `uv.lock`)
- **FastAPI** web app, server-rendered **Jinja2** templates (no SPA; progressive enhancement with HTMX is fine)
- **SQLAlchemy 2.0** (typed `Mapped[...]` models, sync sessions, psycopg 3) + **Alembic** migrations
- **Postgres** (16+)
- **procrastinate** (Postgres-backed) for background jobs and periodic tasks — no Redis
- **Authlib** for OIDC against Weave; Starlette `SessionMiddleware` for the session cookie
- **pytest** against a real Postgres test database; **ruff** for lint + format

## Commands

```bash
uv sync                                   # install deps (incl. dev)
uv run alembic upgrade head               # migrate (DATABASE_URL must be set)
uv run alembic revision --autogenerate -m "..."   # new migration; always review the output
uv run uvicorn krater.web.app:create_app --factory --reload   # web
uv run procrastinate --app=krater.worker.app.app worker        # worker
uv run pytest                             # tests (TEST_DATABASE_URL, see tests/conftest.py)
uv run pytest -n 4                        # the whole suite faster: 4 processes, a database for each (`timed` tests can fail)
uv run ruff check . && uv run ruff format --check .
docker compose up --build                 # full stack: portal, worker, db, storage
```

## Layout

```
krater/
  config.py        Settings (pydantic-settings, env vars prefixed KRATER_)
  db.py            engine, session factory, Base
  models/          SQLAlchemy models, one module per aggregate
  services/        domain logic (framework-free): approval_policy, projects, budget, audit, users
  weave/           WeaveClient protocol: OIDC sign-in, directory API, role mapping, dev stub
  quilt/           Quilt patch API client and the outbox sender (the only code that knows Quilt's URLs)
  stash/           Stash archive and follow API client and their senders (the only code that knows Stash's URLs)
  providers/       the compute-provider seam: capabilities, protocol, errors, registry (docs/compute/providers.md)
  vast/            Vast.ai client and its in-memory fake (the only code that knows Vast's URLs; worker only)
  lambda_cloud/    Lambda's GPU cloud: client, fake, cloud-init launch (docs/compute/lambda.md; worker only)
  azure/           Microsoft Azure: client, fake, jobs with no GPU, machines that build definition files (docs/compute/azure.md; worker only)
  compute/         Krater Compute: scheduler, spend, reconciliation, runner API, launch (docs/compute/)
  pricing/         the public GPU price catalog behind /pricing and the budget estimator
  web/             FastAPI app factory, routers, deps (current user, authz), templates/, static/
  worker/          procrastinate app + tasks
runner/            the Go runner Krater starts on each rented machine (docs/compute/runner.md)
relay/             the way out to the internet for jobs on partner machines (docs/compute/relay.md)
gateway/           joins a member and the runner for a shell in a running job (docs/compute/shell.md)
cli/               the `krater` command members run (its own package; docs/compute/cli.md)
alembic/           migrations
tests/             mirrors krater/ layout
```

## Conventions

- **Services own the rules.** Routers parse input, call a service, render. Services take a `Session` plus an explicit
  actor and raise domain errors (`krater.services.errors`); they never import FastAPI.
- **Money is integer cents** (`*_cents` columns, `int` in Python). Never floats. Hourly **rates** from Vast need
  sub-cent precision (a bid is often $0.0587/h), so they are integer micro-dollars per hour (`*_microusd`,
  `krater.vast.usd_to_microusd`); Vast's JSON floats are parsed with `Decimal(str(x))` in `krater.vast` and never
  used as floats. Compare a rate with a `*_cents` cap only after converting one of them explicitly.
- **Primary keys are UUIDs** (`uuid.uuid4`), safe to show in URLs.
- **Every Patchwork member is a Ganymede member.** Whoever Weave lets use the Krater app (it signs them in, or its
  directory returns them) holds `ganymede:member`; there is no member role in Weave.
- **Weave owns roles.** Krater's roles in Weave are the patch role keys `krater:reviewer` and `krater:admin` in the
  patch `ganymede`, sent in the `patches` claim and in directory records. During the move from app roles, Krater also
  reads its legacy app role keys `reviewer` and `admin` from the `roles` claim (and, only when `roles` is absent, the
  group slugs `krater-reviewers` and `krater-admins`), and holds the union of both. A malformed `patches` value counts
  as no patch role. `krater.weave.roles` is the one place that maps them to Krater's internal names
  `ganymede:reviewer`, `ganymede:admin` (and adds `ganymede:member`); nothing else knows the keys, slugs or patch
  slug. See `docs/weave-integration.md` "Patch roles" for the deploy order and the follow-up.
  Every state-changing action (`fresh_actor`, the Slack click path) re-checks Weave's directory by `sub` through
  `krater.services.users.authorize`, and fails closed if Weave is down. `users.roles_cached` is for display only.
  Krater has no role tables, no admin users page and no disable switch: those are done in Weave.
- **Weave owns member data.** Krater stores a member's Patchwork ID (`users.weave_sub`), never their name, email or
  other personal details: read those from Weave when needed (`krater.services.people`) and record who acted by
  Patchwork ID (`docs/weave-integration.md` "Member data"). The one exception: `past_projects.credit_names`, the public
  names of people without a Patchwork account.
- **All Weave access goes through `krater.weave`.** Nothing else imports httpx for Weave or knows Weave's URLs.
  Krater asks for `openid profile email groups roles slack patches`, and calls the directory with a client_credentials token
  of its own app (scope `directory`). Its token for Quilt (scope `quilt`) comes from `WeaveClient.quilt_token`, and
  its token for Stash (scope `stash`) from `WeaveClient.stash_token`.
- **All Vast access goes through `krater.vast`**, and only from the worker: the organization's Vast key never
  reaches the portal or a member's machine. Every Vast path ends with a slash (without it Vast answers 308 and does
  nothing); see `docs/compute/vast-api.md`.
- **Job images stay private.** SIFs and image copies go through `krater.storage.get_job_image_store()`, under
  `image_import.project_prefix`, only after `image_import.require_private` and `image_room` allow it; a machine pulls with its
  own login (`krater.compute.pull_login`), which is never logged or stored in plain text (`docs/compute/images.md`).
  Only `krater.compute.image_scanner` runs the scanner, and what the scanner prints goes in no error, log or row: it can
  quote a secret.
- **Events for Quilt go through the outbox.** A service that changes a project's status, title, ledger or spend
  calls `krater.services.quilt_events.sync_project` in the same transaction. Never post to Quilt from a request.
- **Archives go through `stash_archives`.** A service that submits a revision calls
  `krater.services.stash_archives.sync_project` in the same transaction, and the worker asks Stash later. Never call
  Stash from a request, and never fail a submission because Stash is down (`docs/stash-integration.md`). The one
  exception is the repository access check at submit (`krater.services.repo_access`, `krater.stash.access`): one
  short call, before the project row is locked, that fails open.
- **Follows go through `stash_follows`.** A service that changes a project's status or repository link, or posts an
  update or an amendment, calls `krater.services.stash_follows.sync` in the same transaction; it writes what Stash
  should do on the `stash_follows` row, and the worker tells Stash later.
- **An event from Stash is a hint.** `POST /stash/events` checks the signature and keeps the ids; the worker then reads
  the archive or follow back with the poll's code (`krater.services.stash_events`). Never copy state from an event.
- **Funding waits for verification** (`krater.services.clearance`): a team member is cleared only with Weave's ID
  verification (`verification_status: "verified"`; for a minor Weave passes it only with the guardian's consent and the
  guardian on the call, so `guardian_verified` isn't needed) and a directory record.
  Approval doesn't wait, but the budget it grants does: grant budget only through `krater.services.grants.grant`,
  which holds it (`HeldGrant`) until Weave clears the team, and no compute starts until then
  (`require_team_cleared`). Weave owns the checks; Krater stores no copy, and no admin override bypasses it
  (`docs/SPEC.md` "Verification before funding").
- **Every admin override writes an `AuditEvent`** (who, what, reason). Budget changes write a `BudgetEntry` (append-only;
  never update or delete ledger rows).
- **Stub mode** (`KRATER_WEAVE_MODE=stub`) replaces Weave with a local fixture of fake users for dev and tests. The
  fixture carries the same `roles`, `groups` and `slack_id` fields a real Weave sends, and the stub answers the
  directory lookups too. Tests change a user mid-test with `StubWeaveClient.set_roles` and friends. The app must
  refuse to start in stub mode when `KRATER_ENV=production`.
- **Migrations only add.** A migration's `upgrade()` adds tables, columns and indexes; it never drops, renames or
  deletes. The previous release must still run on the newer database: a failed deploy starts it again without
  migrating, and a bad release is undone by reverting its code (keep the migration files), not by restoring the
  database. Remove an old column in a later release, once no deployed code reads it, in a migration with the line
  `# krater: contract-migration (<why it is safe now>)`. A new NOT NULL column needs a server default.
  `tests/test_migrations_additive.py` checks most of this. Details: `docs/dev/production.md` section 0.3.
- Timestamps are timezone-aware UTC (`DateTime(timezone=True)`). Pages show them with the `when`, `clock` and `day`
  filters, which `static/js/local-time.js` turns into the reader's own time zone; never `strftime` one in a template.
- Tests: every service rule gets a unit test; every route gets at least a happy-path and an authz test.
- Keep comments for the *why*; match the surrounding style.

## Brand

Krater uses the Patchwork palette with the same role tokens as Quilt's stylesheet: Ink `#2a2050` text on Quilt
`#f7f5fb`, Grape `#6c3ec1` as the primary accent, Deep Purple `#4b006e` for hover, Lavender `#c7b7e2`, solid hairline cards, Geist for all text, and a dark mode. The tokens live on `:root` in
`krater/web/static/css/main.css`; components use the role tokens (`--surface`, `--text`, `--accent` ...), never raw
colors. Style through the existing classes (`.page-head`, `.card`, `.stats`, `.button--primary`, `.badge--<status>`,
`.table-scroll` ...). Pages give only their own name in `{% block title %}`; `base.html` adds " · Krater". Every
page must work at 360px wide with no horizontal page scroll.
