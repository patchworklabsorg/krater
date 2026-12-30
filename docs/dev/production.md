# Production runbook

How to run Krater for real members: public HTTPS, restarts, backups and the settings that differ from staging. Do the
staging run first ([staging.md](staging.md)); this page assumes everything there already worked.

## 0. Where it runs

- **On weft: the NixOS module.** Krater isn't run with Compose there: its containers are systemd units defined
  in [patchworklabsorg/infra](https://github.com/patchworklabsorg/infra), behind nginx on weft and Traefik on
  alastor, with agenix secrets: `modules/krater` and `hosts/weft/krater.nix` in that repo (section 0.1).
- **On any other Docker host: this Compose file**, with the opt-in `proxy` (Caddy, automatic TLS) and `backup`
  profiles. Sections 2 to 5 describe that path.

Section 1 (DNS, Weave, Slack, Vast) applies to both. The image builds for amd64 (weft, where staging runs) and arm64
(checked under emulation only).

### 0.1 On weft (NixOS)

CI's `image` job builds this repo's `Dockerfile` for each commit on `main` and pushes
`ghcr.io/patchworklabsorg/krater:<full sha>`. `krater-build` on weft pulls that image for the commit in `source-rev`
and tags it `krater:<sha>`. When the pull fails (an older commit, or the registry is down), it fetches the commit and
builds it on weft as before, at low CPU and disk priority, so a build no longer stalls the sites on weft. Staging deploys itself: the `Deploy` workflow
(`.github/workflows/deploy.yml`) runs after `CI` passes on `main`, joins the tailnet as `tag:ci-krater` and runs
these steps over SSH (port 2222) as the `krater-deploy` user. Its key may only run that deploy command, which
also puts the old commit back in `source-rev` if the build fails. It deploys only the tip of `main`: if the tip's CI
fails, staging stays on the last good deploy until a fix lands. Run it by hand from the Actions tab to deploy the tip
of `main` again.

```bash
echo <full sha> > /var/lib/krater/source-rev
sudo systemctl start krater-build     # the running site keeps serving meanwhile
sudo systemctl restart krater-web     # migrates, then starts; krater-worker follows
```

### 0.2 Shipping to production

Production does not follow `main`. It follows this repo's `production` branch. To ship, move the branch to a commit
of `main` that staging already runs:

```bash
git push origin <sha>:production
```

Every 5 minutes `krater-prod-follow` on weft reads the branch. A new commit deploys only when it is also on `main` and
all its CI checks passed. The deploy then does these steps:

1. It dumps the `krater` schema to `/var/lib/krater-prod/backups` on weft (`krater-prod-backup`, the last 14 dumps).
   If the dump fails, nothing deploys.
2. It pulls (or builds) the image and runs the migrations while the old portal keeps serving. The new portal starts
   beside the old one (`blueGreen.enable` in infra's `modules/krater`). Once the new one's `/healthz` answers 200, nginx
   switches to it, the old one finishes its requests and stops, and the worker restarts on the new release. A new portal
   that never gets healthy is removed, and the old one goes on.
3. It waits up to 2 minutes for `/healthz` and `/healthz/worker` to return 200. If they do not, it starts the
   previous version again. The previous version does not migrate: the database is at a newer revision than its
   code knows, so it starts on the newer schema as it is (section 0.3).

Only admins of this repo can push to `production`. Force pushes and deletion are off. `journalctl -u
krater-prod-follow` on weft shows what each run did.

**To undo a release, revert its code on `main` and ship the revert, but keep its migration files.** The database
stays at the newer migration either way. If the revert deletes a migration file, a later migration built on the
older head never runs, because weft sees a database newer than the code and skips `alembic upgrade`. For the same
reason, do not move `production` back to an older commit.

### 0.3 Migrations

A release must leave a database that the previous release can still run on. That is what makes the automatic
restart of the previous version and "revert and ship" safe. So a migration's `upgrade()` only adds:

- **Add** a table, a column or an index. A new `NOT NULL` column needs a `server_default`, or old code that inserts
  rows without it fails.
- **Rename** in three releases: add the new column and write both, then move the reads, then drop the old column.
- **Drop** a column or table only in a later release, after no deployed code reads it. Mark that migration with a line
  `# krater: contract-migration (<why it is safe now>)`.
- **Change data** (`UPDATE`, `DELETE`) only when the old code still works on the result. A backfill of a new
  column is fine.

`tests/test_migrations_additive.py` fails CI, unless the migration has the marker, when its code outside
`downgrade()` does one of these steps: `op.drop_table`, `op.drop_column`, `op.rename_table`,
`op.alter_column` with `new_column_name`, `type_` or `nullable=False`, `op.add_column` of a `NOT NULL` column
without `server_default`, or SQL with `DROP TABLE|COLUMN|CONSTRAINT|TYPE|SCHEMA|VIEW|FUNCTION`, `ALTER TABLE ...
DROP`, `RENAME TO|COLUMN|CONSTRAINT`, a type change, `SET NOT NULL`, `TRUNCATE` or `DELETE FROM`. It does not
check data changes or what code reads, so the rules above still need review.

Before a release that changes or deletes data, check that the pre-deploy dump exists, or ask for a manual one:
`sudo systemctl start krater-prod-backup` on weft. To restore, someone with skein access runs `pg_restore --clean
--schema=krater` from that dump.

Settings live in `hosts/weft/krater.nix` (hostnames, Weave client id, the fallback commit); production's one switch
is `hosts/weft/krater-production.nix`. Production's hostnames are `krater` and `krater-storage` under
`patchworklabs.org`, added by a PR to [patchworklabsorg/dns](https://github.com/patchworklabsorg/dns), next to
staging's `krater-staging` and `krater-staging-storage`. They're proxied through Cloudflare like Weave's, whose edge
certificate covers only one subdomain level. `KRATER_TRUSTED_PROXY_COUNT` is 3: Cloudflare, Traefik on alastor and
nginx on weft each add one address (see the host file). Secrets are the agenix file
`secrets/krater-env.age`, with the keys listed at the top of `modules/krater/default.nix`, plus
`secrets/central-prod-krater.age` (the database password alone, for skein); infra's `bin/new-krater-secrets` writes
both. The module splits the env file so each container gets only its own. Getting a module change
onto weft takes a merge in `patchworklabsorg/infra` and `deploy .#weft` from that repo. Krater releases don't need
that: staging takes the `Deploy` workflow, production a push to `production` (section 0.2).

The database is Krater's schema `krater` in `patchwork_central` on skein (infra's `modules/central-db`), not a
Postgres of its own: the role `krater` has `search_path = krater`, so Krater's tables, its procrastinate queue and
`alembic_version` all live in that schema, and nothing changes in Krater's code. `KRATER_DATABASE_URL` points at skein
(its tailnet name, pinned in the host file's `extraHosts` because weft has no MagicDNS; staging does the same with
its own schema on hem). Backups are skein's nightly dump of the whole database (it stays on skein) and the dump
before each production deploy (on weft, section 0.2). A restore is of the schema `krater` and goes through whoever
runs skein.

**Compute is on** in production since 2026-11-12, on Vast only, with a Vast key of its own. In infra's `modules/krater`
that is `compute.enable = true` and `compute.vastKeyFile` (an agenix secret; the module puts the key in the worker's env
alone, as `KRATER_VAST_API_KEY`), which also sets `KRATER_VAST_MODE=live`, `KRATER_COMPUTE_MODE=vast` and
`KRATER_COMPUTE_LABEL_PREFIX` (`compute.labelPrefix`, `krater-prod-` in production; production refuses Krater's own
default, and every deployment refuses a prefix shorter than 7 characters, without a trailing `-`, or plain `krater-`,
since the scheduler destroys unknown instances with its prefix). How to stop renting, and what
that does to running machines, is in [compute-runbook.md](../guides/compute-runbook.md).

**A new deployment** can start with `KRATER_COMPUTE_MODE=off`: proposals, review, budgets, Slack, the gallery and Quilt
events work, but no machines are rented, and the 80%, 95% and 100% budget alerts never fire. Before turning compute on
there, do the checks in [compute/README.md](../compute/README.md#deploying). `KRATER_PRICING_MODE=live` (or its old name,
`KRATER_SKYPILOT_MODE`) fetches the public GPU catalog the budget estimator reads; it needs no server or credentials.

**Project secrets and the CLI.** `projectSecretsKeyFile` turns project secrets on (the portal's env alone; to rotate its
key, put a new first line in the file, restart, run `python -m krater.rotate_project_secrets` in the portal container,
then drop the old line), and `weave.cliClientId` the `krater` CLI's API.

**With Compose instead**, mount the Vast key into the worker only and set `KRATER_VAST_API_KEY_FILE`. The deploy's
`ensure_bucket` creates the `krater-compute` bucket for checkpoints. Project secrets need
`KRATER_PROJECT_SECRETS_KEY_FILE`: a Fernet key file (an agenix secret) mounted into the portal only. Without it the
feature is off. Losing the key loses every stored secret, so back it up with the other agenix secrets.

**Image imports** need two more containers on weft, which infra's module doesn't have yet: the import worker and its
egress proxy (`docker-compose.yml`, and [images.md](../compute/images.md#running-the-imports)). Until then the one
worker serves every queue, and with imports on it builds nothing and alerts. CI pushes the import worker's image as
`ghcr.io/patchworklabsorg/krater:<full sha>-import`; if that fails, the run on GitHub shows an error, and the deploy goes
on without it. Start the import worker before giving the main worker `--queues=default`, so that the `images` queue
always has one. weft's work folder shares a 500 GB disk with the database dumps and both stores, which may fill 400 GB of
it: give it a file system of its own first. A deployment that already has imports on needs new settings before it upgrades:
[images.md](../compute/images.md#upgrading-with-imports-already-on).

**Image scans** (`KRATER_COMPUTE_IMAGE_SCANS`, the same for the portal and both workers) need imports, 4 GB more of work
disk and a way through the egress proxy to `ghcr.io` and `mirror.gcr.io`: [images.md](../compute/images.md#scanning).
Vulnerabilities with a fix only warn, unless `KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE` is on, also the same for all
three.

**Image signing** (`KRATER_COMPUTE_IMAGE_SIGNING_KEYS`, public keys, the same for the portal and both workers) needs
scans, and a private key that only the import worker gets: an agenix secret, mounted into that container alone and
readable by uid 999, with its path in `KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE`. infra's module has no option for either
yet. [images.md](../compute/images.md#turning-signing-on) has the steps, and how to change the key.

#### Turning image imports off, or rolling back

**With image signing on,** going back to a release without it needs one step first: take `image_keys` out of each partner
machine's configuration and restart its agent. Such a release signs nothing, so those machines would refuse its new
images, and it gives them jobs all the same. Signed SIFs run on it as they are.

An older release's worker takes jobs from `images` without the tool or the proxy, and fails members' jobs. So, in this
order, before going back to a release without the import worker:

1. Set `KRATER_COMPUTE_IMAGE_IMPORTS=false` (and `KRATER_COMPUTE_IMAGE_SCANS=false`) for the portal and both workers, and
   restart them. Jobs that still wait for an import fail, with a reason their team sees.
2. Give the main worker every queue again (Compose: unset `KRATER_WORKER_QUEUES`) and restart it.
3. Stop and remove the import worker and its proxy (Compose: `docker compose --profile imports rm -sf import-worker
   egress-proxy`). An older release's files don't name them, so they would go on running. Then delete the work folder
   (Compose: the volume `<project>_krater_import_work`): a build that was cut off can leave 30 GB there.
4. Roll back.

**With definition files on** (`KRATER_COMPUTE_DEFINITION_FILES`), do this first when you go back to a release without
them. Such a release doesn't know that a job runs a definition file. It reads the file's label as an image name.

1. Set `KRATER_COMPUTE_DEFINITION_FILES=false` for the portal and every worker, and restart them. The build tickets stop
   working. With automatic builds, the worker then deletes their machines within a few minutes. Check in Azure that no
   resource group that starts with `build-` is left: the older release doesn't know them.
2. Leave every compute provider on, and wait for one pass of the scheduler (it runs each minute). It fails each queued
   job on a definition file, and the team sees why. It doesn't reach a job that waits for a funding hold or for its
   team's verification: cancel each queued job on a definition file that is left.
3. Let the jobs on a definition file that have a machine end, or cancel them. One that loses its machine after the
   rollback couldn't start again: no image has that name.
4. Roll back. The older release leaves the built files (`definitions/` folders under `images/`) in the store, and
   deletes none of them with a finished project.

**With uploaded SIFs** (they are on when image scans or `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED` are on and an admin
allowed them for a project), do this first when you go back to a release without them. Such a release reads the label of
the SIF as an image name, too.

1. Set `KRATER_COMPUTE_IMAGE_SCANS=false` and `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=false` for the portal and every
   worker, and restart them. Nobody can upload then.
2. Leave every compute provider on, and wait for one pass of the scheduler. It fails each queued job on an uploaded SIF,
   except one that waits for a funding hold or for its team's verification: cancel each one that is left.
3. Let the jobs on an uploaded SIF that have a machine end, or cancel them.
4. Roll back. The older release leaves the uploaded files (`uploads/` folders under `images/`) in the store, and counts
   them in no quota.

weft starts the previous release by itself after a failed deploy, so turn imports on in production only when the release
before this one has the import worker too, and definition files and image scans only when that release has them too.
Allow uploaded SIFs for a project only when that release has uploaded SIFs too.

### 0.4 Open decisions

Production runs with compute on, and ships by the `production` branch (section 0.2). These are still open:

- **Large requests.** Krater has no ceiling on one grant. The default policy is one approval from any reviewer, and
  the hourly cap limits only how fast a budget is spent. Add an approval policy on `/admin` with a `min_budget_cents`
  floor (more approvals, or the admin group) for large requests.
- **Members exempt from the code of conduct.** Krater skips its Slack membership gate when Weave says
  `slack_required: false`, which a sponsored group that waives Slack gives its members. A person an admin exempts
  from the code of conduct alone still has `slack_required: true`, and Weave keeps them a Slack guest until they
  accept the code of conduct in Slack, so Krater blocks their submissions until a Slack admin makes them a full
  member.

## 1. Before the first deploy

- **DNS:** point these A/AAAA records at the host. The names are examples.

  | Name | Serves | Setting |
  | --- | --- | --- |
  | `krater.example.org` | the portal, Slack's endpoint and the runner API | `KRATER_DOMAIN` |
  | `storage.krater.example.org` | screenshot uploads and thumbnails, machines' checkpoints | `KRATER_S3_DOMAIN` |

  With image imports on, machines pull their images through the portal and a second storage, which needs a public name
  too. Its name must not be below the portal's: use `krater-images.example.org`, not `images.krater.example.org`, or
  see `KRATER_COMPUTE_IMAGE_REGISTRY_HOST`
  ([images.md](../compute/images.md#private-pulls)).

  Leave `KRATER_S3_DOMAIN` unset if storage lives with a hosted provider (R2, B2 or S3). Its `*.localhost` default keeps
  that site unserved.
- **Ports 80 and 443** open to the internet. Let's Encrypt needs port 80 to issue certificates.
- **Weave** (production Weave, not staging), following [weave-integration.md](../weave-integration.md):
  - Krater's app has redirect URI `https://<KRATER_DOMAIN>/auth/callback` and scopes
    `openid profile email groups roles slack patches directory`.
  - A Weave superadmin creates the roles `reviewer` and `admin` on it, and gives you `admin`. Members need no role.
- **Slack:** the app's interactivity URL is `https://<KRATER_DOMAIN>/slack/interactions` ([slack-setup.md](slack-setup.md)).
- **Stash's events** (optional): Stash posts them to `https://<KRATER_DOMAIN>/stash/events`, signed with the secret in
  `KRATER_STASH_EVENTS_SECRET` ([stash-integration.md](../stash-integration.md#events-from-stash)). The portal takes
  them without a sign-in, so nothing in front of it may ask for one or answer with a challenge page.
- **Vast** (compute on only): the production API key, in a file only root can read, mounted into the worker alone
  (compose: `KRATER_VAST_KEY_FILE` on the host, `KRATER_VAST_API_KEY_FILE=/run/secrets/vast_api_key`). Keep the
  account free of SSH keys: Krater refuses to start boxes while it has any.

## 2. The env file

Start from `.env.example`. Keep the file outside the repo, readable only by the deploy user, and pass it with
`--env-file <path>`, with `KRATER_ENV_FILE` set to the same path. Krater refuses to start in production with stub or
fake modes, a short or placeholder `KRATER_SECRET_KEY`, a `KRATER_STASH_EVENTS_SECRET` that is set but shorter than 32
characters, a non-https `KRATER_BASE_URL`, or missing Weave, Slack or S3 secrets (`krater/config.py`). Settings that differ from staging:

```bash
KRATER_ENV=production
KRATER_BASE_URL=https://krater.example.org
KRATER_TRUSTED_PROXY_COUNT=1                         # Caddy; rate limits key on the real client IP
KRATER_BIND_ADDRESS=127.0.0.1                        # published ports reachable only from the host itself

KRATER_DOMAIN=krater.example.org
KRATER_S3_DOMAIN=storage.krater.example.org

# Every secret new for production, never reused from staging:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
KRATER_SECRET_KEY=...
POSTGRES_PASSWORD=...                                # and the same password in KRATER_DATABASE_URL
KRATER_S3_SECRET_ACCESS_KEY=...
KRATER_STASH_EVENTS_SECRET=...                       # the same as EVENTS_KRATER_SECRET in Stash; blank: no events

KRATER_WEAVE_MODE=live
KRATER_PRICING_MODE=live
KRATER_SLACK_MODE=live
KRATER_SLACK_ALERTS_CHANNEL_ID=C0987654321          # admin alerts (slack-setup.md); blank logs them instead
KRATER_EDGE_PING_EXPECTED=true                      # once alastor's krater-edge-ping timer reaches this deploy
KRATER_S3_MODE=live
KRATER_S3_PUBLIC_ENDPOINT_URL=https://storage.krater.example.org

SEAWEEDFS_VERSION=4.47                               # the version staging ran; never `latest`
KRATER_BACKUP_DIR=/srv/krater/backups                # outside the checkout
```

Set `POSTGRES_PASSWORD` **before the first start**. Postgres only reads it when it creates an empty data volume.

## 3. Bring it up

```bash
docker compose --env-file "$KRATER_ENV_FILE" --profile proxy --profile backup up -d --build
```

Every long-running service has `restart: unless-stopped`, so the stack comes back after a reboot as long as Docker
itself starts at boot. `migrate` runs once per `up` and is safe to re-run.

### Check it

- `https://<KRATER_DOMAIN>/` loads with a valid certificate, and you can sign in with Weave in a real browser.
- With compute on: from outside, `curl -sI https://<KRATER_DOMAIN>/runner/v1/krater-runner` returns `200`. Rented
  machines download the runner from there, so never firewall it.
- Upload a screenshot to a completed project. If it fails, check `KRATER_S3_PUBLIC_ENDPOINT_URL` ([storage.md](storage.md)).
- `ls "$KRATER_BACKUP_DIR"` shows a `krater-*.dump` from the first run of `db-backup`.
- `curl -s https://<KRATER_DOMAIN>/healthz/worker` answers `{"status": "ok", ...}` within a minute of the worker
  starting.
- Refresh the price catalog once by hand (`docker compose exec worker python -m krater.pricing.refresh_once`): the
  daily refresh runs at 07:00 UTC, and until there are prices the admin alerts report them stale.

### Alerts

The worker posts to `KRATER_SLACK_ALERTS_CHANNEL_ID` when something keeps failing: Quilt delivery, Stash archiving,
Slack tasks, draft reminders, the compute scheduler, spend reconciliation, background jobs ending in errors, stuck waiting or cut off
by a worker that died, prices not refreshed for two days, or storage that doesn't take writes
(`krater/services/ops_alerts.py`). It posts again every 6 hours while a problem lasts, and once when it clears, with how
long it lasted. Each failure names its root cause (`krater/net_errors.py`) and is kept for 14 days
(`ops_alert_failures`) for the Problems card on `/admin/compute`.

It can't report its own death, so set up one check outside Krater (an uptime service, or the lab's monitoring) on
`https://<KRATER_DOMAIN>/healthz/worker`, every 5 minutes, alerting on anything but `200`. It answers `503` once the
worker's heartbeat is 5 minutes old. Point a second check at `/healthz`, which fails when the portal or its database
is down. `/healthz` also says which commit is live (`"revision"`, the image's `KRATER_REVISION` build
argument, set by CI), so `curl -s https://<KRATER_DOMAIN>/healthz` confirms a deploy.

## 4. Backups

`db-backup` runs `pg_dump --format=custom` at start and then every `KRATER_BACKUP_INTERVAL_SECONDS` (default one day).
It writes `krater-<UTC time>.dump` into `KRATER_BACKUP_DIR` and deletes dumps older than `KRATER_BACKUP_KEEP_DAYS`
(default 14). A failed dump logs `backup FAILED` and leaves no file behind.

The dumps sit on the same disk as the database, so **copy `KRATER_BACKUP_DIR` off the machine** (rclone, restic or the
host's own backup job). The database holds the budget ledger and the audit log, and nothing else has them.

Not covered by `db-backup`:

- **Screenshots** (the `krater_storage_data` volume). They're user uploads that can't be recreated. Back up the volume,
  or move to a hosted provider (open question 1 in SPEC).
- **Checkpoints and outputs** (the `krater-compute` bucket, same volume as screenshots).

### Restore

Load the env file into your shell first (`set -a; . "$KRATER_ENV_FILE"; set +a`), so `$POSTGRES_USER` and
`$POSTGRES_DB` are set.

```bash
# With image imports, also `import-worker`, here and at the end (with `--profile imports`).
docker compose --env-file "$KRATER_ENV_FILE" stop portal worker
docker compose --env-file "$KRATER_ENV_FILE" exec -T db \
  pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB" < /srv/krater/backups/krater-<time>.dump
docker compose --env-file "$KRATER_ENV_FILE" start portal worker
```

Practice it now and then: restore into a scratch database (`createdb -U "$POSTGRES_USER" krater_restore_check`
inside `db`, then `-d krater_restore_check`) and check that the projects and ledger are there.

## 5. Upgrades

```bash
git pull
docker compose --env-file "$KRATER_ENV_FILE" --profile proxy --profile backup up -d --build
```

`migrate` applies new migrations before `portal` and `worker` start. Take a backup first (with the env file loaded as
in section 4):

```bash
docker compose --env-file "$KRATER_ENV_FILE" exec -T db   pg_dump --format=custom -U "$POSTGRES_USER" "$POSTGRES_DB" > "$KRATER_BACKUP_DIR/krater-pre-upgrade.dump"
```


## 6. Not covered yet

- **Backup alerts.** The alerts above don't watch `db-backup`: check its logs (on weft, skein's nightly dump).
- **Off-machine backup copies** and a screenshot volume backup (section 4). On weft, screenshots sit in SeaweedFS on
  weft's own disk, and neither infra's `modules/krater` nor weft's host config backs it up yet.
