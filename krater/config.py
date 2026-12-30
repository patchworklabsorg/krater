"""Application settings, loaded from environment variables prefixed ``KRATER_``."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from krater import signing_keys

#: Sentinel used as the default `secret_key`. Production must override it (and, either way, production
#: requires at least `MIN_SECRET_KEY_LENGTH` characters -- see `_validate_production_safety`).
DEFAULT_SECRET_KEY = "insecure-dev-secret-change-me"
MIN_SECRET_KEY_LENGTH = 32
#: The shortest secret for Stash's events in production, and the shortest one Stash sends events with.
MIN_STASH_EVENTS_SECRET_LENGTH = 32
DEFAULT_COMPUTE_LABEL_PREFIX = "krater-job-"


class Settings(BaseSettings):
    """Krater's configuration. All fields read from `KRATER_<FIELD_NAME>` env vars (or a `.env` file)."""

    # `populate_by_name`: fields renamed with an alias for their old env name still take their new name in code.
    # `hide_input_in_errors`: pydantic otherwise prints the settings it refused, secrets included, to the startup log.
    model_config = SettingsConfigDict(
        env_prefix="KRATER_", env_file=".env", extra="ignore", populate_by_name=True, hide_input_in_errors=True
    )

    env: Literal["development", "test", "production"] = "development"
    # Marks a staging deployment on every page (a hazard-stripe frame and a STAGING tab, the same as Weave and
    # Quilt). Staging runs with `env=production` to get the production checks, so it needs its own switch.
    staging: bool = False
    database_url: str = "postgresql+psycopg://root:root@localhost:5432/krater_dev"
    secret_key: str = DEFAULT_SECRET_KEY
    base_url: str = "http://localhost:8000"
    session_cookie_max_age_seconds: int = 60 * 60 * 24 * 14  # 14 days
    # The Ganymede Submission Criteria, which applicants confirm they've read when they submit.
    submission_criteria_url: str = (
        "https://docs.google.com/document/d/16mQKrPm1LQabLe05OXBT9vmwiACDw0YGMTt6QOVG-Pk/edit?usp=sharing"
    )

    # Trusted reverse proxies in front of this app (e.g. an nginx/ALB terminating TLS). Each hop is
    # expected to append the client's address to `X-Forwarded-For` -- this is how many trailing hops of
    # that header the app trusts as having been added by infrastructure it controls, so it can pick out
    # the real client IP for rate limiting instead of blindly trusting a header any client can forge.
    # 0 (the default) means: don't trust `X-Forwarded-For` at all, use the socket peer address.
    trusted_proxy_count: int = 0

    # Weave (Patchwork Labs identity provider): sign-in, roles and the directory API. See
    # docs/weave-integration.md.
    weave_mode: Literal["stub", "live"] = "stub"
    weave_issuer: str = ""
    weave_client_id: str = ""
    weave_client_secret: str = ""
    # Base URL of Weave's directory API (`/api/v1/directory/...`). Blank means `weave_issuer`.
    weave_api_base_url: str = ""
    weave_stub_users_file: str = ""
    # The Krater CLI's own Weave app: a public (non-confidential) OAuth app the `krater` command signs in with
    # (docs/compute/cli.md). Blank turns the CLI's API (`/api/v1/`) off.
    weave_cli_client_id: str = ""
    # Whether that app accepts a loopback redirect (`http://127.0.0.1/callback`, any port). Production Weave refuses
    # plain-http redirect URIs, so the CLI's default is copy-and-paste (`urn:ietf:wg:oauth:2.0:oob`).
    weave_cli_loopback: bool = False

    # How Weave's answers map onto Krater's roles `ganymede:reviewer` and `ganymede:admin`. Everyone Weave lets use
    # Krater is `ganymede:member`, with no role in Weave. Krater holds the union of two sources (see
    # `krater.weave.roles`): the patch role keys it holds in the patch `weave_patch` (the `patches` claim), and the
    # legacy app role keys (the `roles` claim). Only when Weave sends no `roles` at all does Krater fall back to the
    # group slugs.
    weave_patch: str = "ganymede"
    weave_patch_role_reviewer: str = "krater:reviewer"
    weave_patch_role_admin: str = "krater:admin"
    weave_role_reviewer: str = "reviewer"
    weave_role_admin: str = "admin"
    weave_group_reviewer: str = "krater-reviewers"
    weave_group_admin: str = "krater-admins"

    # Which provider Krater Compute rents members' machines from (`krater.providers`; a new provider adds its name
    # here). `vast`: the worker rents Vast machines itself (`krater.compute`, docs/compute/). `off` launches nothing:
    # Krater still runs proposals, review, budgets, Slack, the gallery and Quilt events. Off by default, so a developer
    # with a live provider key can't rent by accident.
    compute_mode: Literal["off", "vast"] = "off"
    # The providers Krater Compute rents from, by name (`krater.providers`), for running several at once:
    # `["vast", "lambda"]` (JSON) or `vast,lambda`. Each job names one (`ComputeJob.provider`). Empty means
    # `KRATER_COMPUTE_MODE` decides: `vast` is `["vast"]`, `off` none. Setting both differently refuses to start.
    compute_providers: Annotated[list[str], NoDecode] = []
    # Every instance Krater rents is labelled `<prefix><job>-<attempt>`. The scheduler destroys any instance on the
    # account with this prefix that it has no record of, so give each Krater (staging, production) sharing a Vast
    # account its own prefix, and never start another tool's labels with it.
    compute_label_prefix: str = DEFAULT_COMPUTE_LABEL_PREFIX
    # What partner machines are used for here, as the grant report says: `projects`, or `testing` on a staging that
    # production lends machines to (docs/compute/partner.md "Shared with staging").
    compute_partner_use: Literal["projects", "testing"] = "projects"
    # Where a rented machine reaches Krater: the runner downloads itself from here and reports to it. Blank means
    # `base_url`; local staging sets its public tunnel URL.
    compute_runner_url: str = ""
    # Launch each machine with the exact image digest Krater looked up when renting it (`name@sha256:...`), so what an
    # admin inspects is what ran. Off until a real rental shows the provider pulls a digest reference
    # (docs/compute/images.md); Krater records the digest either way.
    compute_pin_image_digest: bool = False
    # Run every job from Patchwork's private copy of its image (docs/compute/images.md "One image for every provider"):
    # an Apptainer SIF for a provider that runs only SIF files (krater.compute.image_import), and the image itself for
    # Vast and Lambda (krater.compute.image_copy), which pull it from Krater with a login per machine. Off: Vast and
    # Lambda pull the member's image, and SIF providers take only jobs on a definition file. The worker
    # that runs the `images` queue needs apptainer, and `compute_store_capacity_gb` must be set.
    compute_image_imports: bool = False
    # Scan every image Krater stores for a job, and start no job on one with a private key (krater.compute.image_scan).
    # Needs image imports: without them Krater never holds the image. The worker that runs the `images` queue needs
    # trivy and sqfs2tar. Off: nothing is scanned, and no result is looked at.
    compute_image_scans: bool = False
    # Sign every SIF once its scan passed, and start no job on one that isn't signed (krater.compute.image_signing,
    # docs/compute/images.md "Signing"). The public keys, each on one line, first the one that signs now and then older
    # ones whose SIFs still count. The same for the portal and every worker. Needs image scans. Empty: no signing.
    compute_image_signing_keys: Annotated[list[str], NoDecode] = []
    # The file with the private key of the first of them. Only the import worker has it.
    compute_image_signing_key_file: str = ""
    # With scans on, start no job on an image with a high or critical vulnerability that an update fixes either, until
    # an admin allows it. Off: these only warn. A change counts at once for every image that was scanned already.
    compute_image_scans_block_fixable: bool = False
    # Let the projects that an admin allows it run SIFs their team uploaded (krater.compute.sif_upload) while image
    # scans are off. Nobody looks in those files then. With scans on it changes nothing: every upload is scanned.
    compute_sif_uploads_unscanned: bool = False
    # Let a team run a job from its own Apptainer definition file, once a reviewer approved it and it was built on a
    # throwaway machine (docs/compute/definition-files.md). Needs a provider that runs SIF files,
    # and `compute_store_capacity_gb`.
    compute_definition_files: bool = False
    # Who makes the machine that builds an approved definition file: an admin, by hand, or Krater, on Azure
    # (krater.compute.auto_build, docs/compute/azure.md "Definition builds"). The portal and the worker both read it.
    compute_definition_builder: Literal["by_hand", "azure"] = "by_hand"
    # What Krater may spend on build machines in a calendar month (UTC), by its own estimate, and how many it may have
    # at once.
    compute_build_monthly_limit_cents: int = Field(default=2000, ge=0)
    compute_build_max_open: int = Field(default=2, ge=1)
    # Where the import pulls and builds; a CUDA image needs about five times its compressed size free. Blank: the
    # system's temporary folder.
    compute_image_work_dir: str = ""
    # An import stops when it has used this much of that disk, or when less than this much is left free, so a huge image
    # can't fill a disk that something else needs too. The defaults suit a small disk that a database shares; raise the
    # first on a disk of its own. The same for files: a file system has a fixed number of them, unless it says 0.
    compute_image_work_max_gb: int = Field(default=30, ge=1)
    compute_image_work_min_free_gb: int = Field(default=15, ge=0)
    compute_image_work_max_files: int = Field(default=1_000_000, ge=1)
    compute_image_work_min_free_files: int = Field(default=500_000, ge=0)
    # Set both, and only on the import worker: in production, imports run nowhere else. The address of Krater's egress
    # proxy (krater.egress_proxy), which only image imports use, and that this worker has no other way out. Krater
    # proves both before each build (krater.compute.egress_guard).
    compute_image_egress_guarded: bool = False
    compute_image_egress_proxy: str = ""
    # The share of the store that images never fill, so that running jobs can always save checkpoints and outputs
    # (krater.compute.image_room).
    compute_image_reserve_percent: int = Field(default=40, ge=0, le=99)
    # The biggest image Krater imports, in compressed GB.
    compute_image_max_gb: int = Field(default=30, ge=1)
    # The most machines that pull their image from Krater at once: every layer goes out over the storage's own upload
    # link, and a machine has 30 minutes for its image. Further jobs wait in the queue.
    compute_image_max_pulls: int = Field(default=3, ge=1)
    # The host name (and port) that machines pull images from, when it isn't the one of `compute_runner_url`. The
    # storage's public host must not be the same or below it: Docker sends its login along to such a host when it
    # follows the registry's redirect (`_storage_gets_no_pull_login`). Only `/v2/` has to reach the portal there.
    compute_image_registry_host: str = ""
    # A bucket of its own for images, on the main storage. Blank: `images/` in the compute bucket. With an endpoint
    # it is on another S3 service, so images take no space from checkpoints: then it needs its own keys and size. A
    # blank public endpoint is the same as the endpoint. `krater.storage.ensure_bucket` makes a missing bucket.
    compute_image_s3_bucket: str = ""
    compute_image_s3_endpoint_url: str = ""
    compute_image_s3_public_endpoint_url: str = ""
    compute_image_s3_region: str = "us-east-1"
    compute_image_s3_access_key_id: str = ""
    compute_image_s3_secret_access_key: str = ""
    compute_image_store_capacity_gb: int = 0
    # The runner binary the portal serves and the worker checksums (built by the Dockerfile's runner stage).
    compute_runner_binary_path: str = "/app/runner/dist/krater-runner-linux-amd64"
    # How long Krater keeps the minute-by-minute resource use runners report (krater.compute.metrics), in days.
    compute_metrics_retention_days: int = Field(default=30, ge=1)
    # How big Krater's object store is, in GB (infra sets it from SeaweedFS's volume limit), for the admin overview
    # and the "storage nearly full" alert. 0 = unknown: no alert.
    compute_store_capacity_gb: int = 0
    # How much of that store the models that jobs name may fill (docs/compute/models.md), in percent. The one that no
    # job used for longest goes first. 0: jobs can't name a model on Hugging Face. Needs the store's size above.
    compute_model_store_percent: int = Field(default=40, ge=0, le=90)
    # The most that Krater downloads from Hugging Face, in MB per second: its host's line serves the site too.
    compute_model_fetch_mbytes_per_second: int = Field(default=40, ge=1)
    # The bucket for job checkpoints and outputs. Machines only ever get presigned URLs for their own job's keys in it.
    # Without an endpoint it is on the same S3 storage as screenshots.
    compute_s3_bucket: str = "krater-compute"
    # With an endpoint the bucket is on another S3 service, such as Cloudflare R2 (docs/dev/r2.md). It is there already,
    # with its CORS rules: Krater sets up neither. A blank public endpoint is the same as the endpoint. Images don't go
    # along, so they need a bucket or a service of their own.
    compute_s3_endpoint_url: str = ""
    compute_s3_public_endpoint_url: str = ""
    compute_s3_region: str = "auto"
    compute_s3_access_key_id: str = ""
    compute_s3_secret_access_key: str = ""
    # How much of that service Krater may fill, in GB, as `compute_store_capacity_gb`. A hosted service has no end, so
    # it is what you want to pay for.
    compute_s3_capacity_gb: int = Field(default=0, ge=0)
    # While the files move there from the main storage: `compute_s3_old_bucket` is where they were, and Krater reads
    # both and writes to the one that this names. `krater.storage.move` copies them. Blank: only the settings above.
    compute_s3_move: Literal["", "old", "new"] = ""
    compute_s3_old_bucket: str = ""
    # Keep a completed project's results for admins when its files are deleted (docs/compute/result-archive.md). Turn on
    # only once members can read about it. Projects completed while it was on are archived even if it is off later.
    result_archive_enabled: bool = False
    # A project with more results than this waits, with nothing deleted, until an admin decides. In GB.
    result_archive_max_gb: int = Field(default=20, ge=1)

    # Budgets and caps, whatever compute layer runs. The old SKYPILOT_ env names still work for one release, so a
    # deploy doesn't have to change its env file and Krater in the same step.
    budget_warn_percent: int = Field(
        80, validation_alias=AliasChoices("KRATER_BUDGET_WARN_PERCENT", "KRATER_SKYPILOT_BUDGET_WARN_PERCENT")
    )
    # A second, last warning before the hard stop near 100%, so members have time to save their work
    # (patchworklabsorg/krater#2).
    budget_final_warn_percent: int = 95
    # The default hourly price cap per machine; a project can have its own.
    compute_max_hourly_cost_cents: int = Field(
        500,
        validation_alias=AliasChoices("KRATER_COMPUTE_MAX_HOURLY_COST_CENTS", "KRATER_SKYPILOT_MAX_HOURLY_COST_CENTS"),
    )

    # What an admin's test project starts with (`krater.services.admin_tests`), granted once, in cents. Only another
    # admin can add to it.
    compute_test_budget_cents: int = Field(default=2_000, ge=0)

    # The public GPU price catalog behind /pricing and the budget estimator (krater.pricing.catalog,
    # docs/dev/pricing.md): SkyPilot's Vast catalog CSV, fetched from GitHub with no server or credentials. `fake`
    # serves a canned catalog; production refuses it. KRATER_SKYPILOT_MODE used to choose this, and still does.
    pricing_mode: Literal["fake", "live"] = Field(
        "fake", validation_alias=AliasChoices("KRATER_PRICING_MODE", "KRATER_SKYPILOT_MODE")
    )
    pricing_catalog_url: str = Field(
        "https://raw.githubusercontent.com/skypilot-org/skypilot-catalog/master/catalogs/v8/vast/vms.csv",
        validation_alias=AliasChoices("KRATER_PRICING_CATALOG_URL", "KRATER_SKYPILOT_CATALOG_URL"),
    )
    pricing_catalog_fetch_timeout_seconds: float = Field(
        15.0,
        validation_alias=AliasChoices(
            "KRATER_PRICING_CATALOG_FETCH_TIMEOUT_SECONDS", "KRATER_SKYPILOT_CATALOG_FETCH_TIMEOUT_SECONDS"
        ),
    )
    pricing_refresh_cron: str = "0 7 * * *"  # daily, off-peak UTC -- see docs/dev/pricing.md
    budget_estimate_default_margin_percent: int = 20
    # How far a requested budget can differ from its stored estimate (as a percent of the estimate)
    # before the project page flags the mismatch to reviewers.
    budget_estimate_flag_threshold_percent: int = 20

    # Krater Compute's Vast.ai account (docs/compute/). Only the worker builds a Vast client; the org key never
    # reaches the portal or a member's machine. `fake` serves an in-memory Vast (`krater.vast.fake.FakeVast`) for
    # dev and tests, and nothing at all in production. `live` needs the key, preferably as a file
    # (`vast_api_key_file`, mounted into the worker alone); `vast_api_key` is for local runs.
    vast_mode: Literal["fake", "live"] = "fake"
    vast_api_url: str = "https://console.vast.ai"
    vast_api_key_file: str = ""
    vast_api_key: str = ""
    vast_timeout_seconds: float = 30.0
    # Lambda's GPU cloud, for Krater Compute (docs/compute/lambda.md). Like Vast's key, only the worker reads the API
    # key: from `lambda_api_key_file`, or else `lambda_api_key` (how a deploy that writes the worker's env passes it).
    # Lambda launches need exactly one of the account's SSH keys, by name (`lambda_ssh_key_name`); nothing logs in
    # with it. `lambda_regions` limits the regions Krater rents in (empty: any). `fake` serves an in-memory Lambda
    # (`krater.lambda_cloud.fake.FakeLambda`) and nothing at all in production. Used only when KRATER_COMPUTE_PROVIDERS
    # names `lambda`.
    lambda_mode: Literal["fake", "live"] = "fake"
    lambda_api_url: str = "https://cloud.lambda.com"
    lambda_api_key_file: str = ""
    lambda_api_key: str = ""
    lambda_ssh_key_name: str = ""
    lambda_regions: Annotated[list[str], NoDecode] = []
    lambda_timeout_seconds: float = 30.0
    # Azure, for Krater Compute's jobs with no GPU (docs/compute/azure.md). Like Vast's key, only the worker reads the
    # service principal: `azure_credentials_file` is JSON with `tenant_id`, `client_id`, `client_secret` and
    # `subscription_id`. `azure_regions` are the regions Krater rents in. `fake` serves an in-memory Azure
    # (`krater.azure.fake.FakeAzure`) and nothing at all in production. Used only when KRATER_COMPUTE_PROVIDERS names
    # `azure`.
    azure_mode: Literal["fake", "live"] = "fake"
    azure_credentials_file: str = ""
    azure_regions: Annotated[list[str], NoDecode] = Field(default=["eastus2"], min_length=1)
    azure_timeout_seconds: float = 30.0
    # The same for the machines that build definition files. `azure_build_regions` is `azure_regions` when blank.
    # Builds are in a subscription of their own unless `azure_builds_share_jobs_subscription` is on: then Krater lets
    # them run in the jobs' one, and with `azure_build_credentials_file` blank it uses the jobs' credentials file
    # (docs/compute/azure.md "One subscription"). Off by default, so a build file that names the jobs' subscription by
    # mistake is still refused.
    azure_build_credentials_file: str = ""
    azure_build_regions: Annotated[list[str], NoDecode] = []
    azure_builds_share_jobs_subscription: bool = False
    # Partner compute (docs/compute/partner.md): the private file of partner sites, their agent tokens' hashes and the
    # windows when their machines are free (`krater.partner.sites`). Both the portal (agents authenticate) and the
    # worker (windows) read it. It never goes in this repository. Blank: no sites.
    partner_sites_file: str = ""
    # Project secrets (an HF_TOKEN a job needs) are stored encrypted with these Fernet keys
    # (`krater.services.project_secrets`): a file of one key per line, newest first, so a key can be rotated. Keep it
    # apart from the database and KRATER_SECRET_KEY. Without a key, project secrets are switched off.
    # `project_secrets_key` (comma-separated) is for local runs.
    project_secrets_key_file: str = ""
    project_secrets_key: str = ""
    # Krater's own Vast price history (Vast's history API is for host accounts only, and its public feed needs a
    # data license for bulk use). Every `price_history_interval_minutes`, one search per GPU model and rental type;
    # rows hold the min, p10 and median of GPU price plus `price_history_disk_gb` of disk, for 1-GPU offers. A run
    # costs about 500 of Vast's 20,000 daily search rows, so hourly (a divisor of 60, or whole hours); see
    # docs/compute/vast-api.md.
    price_history_interval_minutes: int = 60
    price_history_disk_gb: int = 32
    # Vast's own model names (checked against a live search on 2026-10-11).
    price_history_gpus: list[str] = [
        "RTX 3060",
        "RTX 3090",
        "RTX 4090",
        "RTX 5060 Ti",
        "RTX 5070 Ti",
        "RTX 5080",
        "RTX 5090",
        "RTX A4000",
        "RTX A6000",
        "RTX 6000Ada",
        "RTX PRO 6000 WS",
        "L4",
        "L40S",
        "A100 PCIE",
        "A100 SXM4",
        "H100 PCIE",
        "H100 SXM",
        "H200",
    ]

    # Slack integration (review happens in Slack; see docs/SPEC.md "Slack integration" and
    # docs/dev/slack-setup.md). `fake` is an in-memory Slack for dev and tests, mirroring `vast_mode`.
    slack_mode: Literal["fake", "live"] = "fake"
    slack_bot_token: str = ""
    slack_signing_secret: str = ""
    slack_feed_channel_id: str = ""
    # Where the worker tells admins that something keeps failing (`krater.services.ops_alerts`). Blank logs the
    # alerts instead.
    slack_alerts_channel_id: str = ""
    slack_reconcile_interval_minutes: int = 10
    # Slack accounts that belong in every project channel, the team's and the reviewers', without being reviewers or on
    # a team: another app's bot, a shared account. User ids (`U0123ABCD`; for an app, its bot's *user* id), separated by
    # commas. Someone here who is on a project's team still stays out of its reviewer channel.
    slack_extra_member_ids: Annotated[list[str], NoDecode] = []
    # Whether alastor's once-a-minute request to `/healthz/edge` is set up for this deploy
    # (`krater.services.network_watch`). Only then does a missing or stale ping hold actions on silent runners and
    # raise `edge_ping_stale`. Off, pings are recorded but ignored, so a request from anyone else turns on nothing.
    # Turn on only once alastor's `krater-edge-ping` timer reaches this deploy.
    edge_ping_expected: bool = False

    # S3-compatible object storage (gallery screenshots). docker-compose runs a temporary SeaweedFS as `storage`.
    # `fake` uses an in-memory store for dev and tests; `live` talks to a real S3-compatible bucket. See
    # docs/dev/storage.md.
    s3_mode: Literal["fake", "live"] = "fake"
    s3_endpoint_url: str = ""
    s3_public_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_bucket: str = "krater-screenshots"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""

    # Quilt (Patchwork Labs finance): Krater sends submission and budget events to Quilt's patch API. See
    # docs/quilt-integration.md. Blank means "don't send": the services still write every event to the
    # `quilt_outbox` table, so nothing is lost, and the sender sends the backlog once this is set.
    quilt_url: str = ""
    quilt_timeout_seconds: float = 10.0
    # The most outbox rows one sender run sends. The periodic task runs every minute.
    quilt_batch_size: int = 200

    # Stash (the Patchwork Labs archive): Krater asks Stash to archive each URL of a submission, so a reviewer can
    # see what was submitted after the member changes it. See docs/stash-integration.md. Blank means "don't
    # archive": the services still write a `stash_archives` row for each URL, and the worker sends the backlog once
    # this is set.
    stash_url: str = ""
    stash_timeout_seconds: float = 10.0
    # The read timeout of the repository access check at submit (krater.stash.access); connecting gets 3 seconds. It
    # runs in a member's request; Stash answers in about 10 seconds at most (it may first accept pwlbot's pending
    # invitation), so this leaves room. When it runs out, Krater takes the link unchecked.
    stash_access_timeout_seconds: float = 15.0
    # The most requests that change something (archives and follows), and the most reads, one worker run makes: at
    # most 60 requests a run, under Stash's limit of 120 a minute per token, with room for a kicked run in the same
    # minute as the periodic one.
    stash_batch_size: int = 30
    # The secret Stash signs its events with (`POST /stash/events`, krater.web.routers.stash_events). Blank turns the
    # endpoint off (404), and Krater learns of changes from its polls alone.
    stash_events_secret: str = ""

    # OSG's public accounting (GRACC), where Krater reads the usage of OSPool grants run outside Krater
    # (krater.ospool.accounting, docs/SPEC.md "OSPool grants"). A public, read-only Elasticsearch endpoint: no
    # credentials. `fake` answers from memory, for tests.
    ospool_accounting_mode: Literal["fake", "live"] = "live"
    ospool_accounting_url: str = "https://gracc.opensciencegrid.org/q/gracc.osg.summary/_search"
    # GRACC is slow: 5 to 25 seconds for one project's fortnight, measured 2026-11-08.
    ospool_accounting_timeout_seconds: float = 120.0
    ospool_usage_import_cron: str = "41 8 * * *"  # daily; OSG's accounting is about a day behind

    @property
    def compute_provider_names(self) -> tuple[str, ...]:
        """The providers Krater Compute rents from, in the order configured (`krater.providers.enabled`)."""
        if self.compute_providers:
            return tuple(self.compute_providers)
        return () if self.compute_mode == "off" else (self.compute_mode,)

    @property
    def compute_on(self) -> bool:
        """Whether Krater Compute runs, with any provider."""
        return bool(self.compute_provider_names)

    @field_validator(
        "compute_providers",
        "compute_image_signing_keys",
        "lambda_regions",
        "azure_regions",
        "azure_build_regions",
        "slack_extra_member_ids",
        mode="before",
    )
    @classmethod
    def _split_list(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                return json.loads(text)
            return [part.strip() for part in text.split(",") if part.strip()]
        return value

    @field_validator("compute_providers")
    @classmethod
    def _providers_are_names(cls, value: list[str]) -> list[str]:
        names = [name.strip().lower() for name in value]
        if "off" in names:
            raise ValueError("KRATER_COMPUTE_PROVIDERS lists providers; leave it empty for none")
        if len(set(names)) != len(names):
            raise ValueError("KRATER_COMPUTE_PROVIDERS names a provider twice")
        return names

    @field_validator("compute_image_signing_keys")
    @classmethod
    def _signing_keys_are_public_keys(cls, value: list[str]) -> list[str]:
        for number, text in enumerate(value, 1):
            try:
                signing_keys.parse(text)
            except ValueError as exc:
                raise ValueError(f"KRATER_COMPUTE_IMAGE_SIGNING_KEYS: key {number}: {exc}") from None
        if len(value) > signing_keys.MAX_KEYS or len(set(value)) != len(value):
            raise ValueError(f"KRATER_COMPUTE_IMAGE_SIGNING_KEYS has at most {signing_keys.MAX_KEYS} keys, none twice")
        return value

    @field_validator("azure_regions", "azure_build_regions")
    @classmethod
    def _regions_are_names(cls, value: list[str]) -> list[str]:
        for region in value:
            # They go into Azure's query texts.
            if not re.fullmatch(r"[a-z0-9]+", region):
                raise ValueError(f"an Azure region: {region!r} is not a region's name like 'eastus2'")
        return value

    @field_validator("slack_extra_member_ids")
    @classmethod
    def _extra_members_are_user_ids(cls, value: list[str]) -> list[str]:
        for slack_id in value:
            if not re.fullmatch(r"[UW][A-Z0-9]{5,}", slack_id):
                raise ValueError(
                    f"KRATER_SLACK_EXTRA_MEMBER_IDS: {slack_id!r} is not a Slack user id like 'U0123ABCD' (for an app, "
                    "use its bot's user id, not its app id 'A...' or bot id 'B...')"
                )
        return value

    @model_validator(mode="after")
    def _mode_agrees_with_providers(self) -> Settings:
        # The old single-provider switch still works; set alongside the list, they must say the same thing.
        if self.compute_providers and self.compute_mode != "off" and self.compute_providers != [self.compute_mode]:
            raise ValueError(
                f"KRATER_COMPUTE_MODE={self.compute_mode!r} and KRATER_COMPUTE_PROVIDERS={self.compute_providers!r} "
                "disagree: set only KRATER_COMPUTE_PROVIDERS"
            )
        return self

    @model_validator(mode="after")
    def _imports_need_pinning(self) -> Settings:
        # A SIF is one exact digest. The same image on a Docker provider must be a digest too, not whatever a tag points
        # to, so turn pinning on first (docs/compute/images.md, "Before turning pinning on").
        if self.compute_image_imports and not self.compute_pin_image_digest:
            raise ValueError("KRATER_COMPUTE_IMAGE_IMPORTS needs KRATER_COMPUTE_PIN_IMAGE_DIGEST=true")
        if self.compute_image_scans and not self.compute_image_imports:
            raise ValueError("KRATER_COMPUTE_IMAGE_SCANS needs KRATER_COMPUTE_IMAGE_IMPORTS=true")
        if self.compute_image_signing_keys and not self.compute_image_scans:
            raise ValueError("KRATER_COMPUTE_IMAGE_SIGNING_KEYS needs KRATER_COMPUTE_IMAGE_SCANS=true")
        return self

    @model_validator(mode="after")
    def _storage_gets_no_pull_login(self) -> Settings:
        # Go's HTTP client, which Docker 29 uses, drops the Authorization header on a redirect to another host, but
        # keeps it when that is the same host or a subdomain. Storage would get a machine's login, and an S3 service
        # that sees both a login and a presigned URL refuses the request.
        if not self.compute_image_imports or self.s3_mode != "live":
            return self
        if self.compute_image_registry_host and not re.fullmatch(
            r"[A-Za-z0-9.-]+(:\d+)?", self.compute_image_registry_host
        ):
            raise ValueError("KRATER_COMPUTE_IMAGE_REGISTRY_HOST is a host name, with no https:// and no path")
        from krater.storage import places  # it needs this module

        runner = self.compute_image_registry_host or urlsplit(self.compute_runner_url or self.base_url).netloc
        registry = urlsplit(f"//{runner}").hostname or ""
        for public in places.public_urls(self, places.IMAGES):
            storage = urlsplit(public).hostname or ""
            if registry not in ("localhost", "127.0.0.1") and f".{storage}".endswith(f".{registry}"):
                raise ValueError(
                    f"KRATER_COMPUTE_IMAGE_IMPORTS: machines would pull images from {registry} and be sent on to "
                    f"{storage} with their login. Set KRATER_COMPUTE_IMAGE_REGISTRY_HOST to a host name that storage "
                    "isn't below."
                )
        return self

    @model_validator(mode="after")
    def _compute_service_is_complete(self) -> Settings:
        # Without this, a missing key would only show at the first upload.
        if not self.compute_s3_endpoint_url:
            for name in ("public_endpoint_url", "move"):
                if getattr(self, f"compute_s3_{name}"):
                    raise ValueError(f"KRATER_COMPUTE_S3_{name.upper()} needs KRATER_COMPUTE_S3_ENDPOINT_URL")
            return self
        needed = {
            "BUCKET": self.compute_s3_bucket,
            "ACCESS_KEY_ID": self.compute_s3_access_key_id,
            "SECRET_ACCESS_KEY": self.compute_s3_secret_access_key,
            "CAPACITY_GB": self.compute_s3_capacity_gb,
            "OLD_BUCKET": self.compute_s3_old_bucket or not self.compute_s3_move,
        }
        if missing := [f"KRATER_COMPUTE_S3_{name}" for name, value in needed.items() if not value]:
            raise ValueError(f"KRATER_COMPUTE_S3_ENDPOINT_URL needs {', '.join(missing)}")
        if not (self.compute_image_s3_bucket or self.compute_image_s3_endpoint_url):
            raise ValueError(
                "KRATER_COMPUTE_S3_ENDPOINT_URL: the images that jobs run from would go there too. Set "
                "KRATER_COMPUTE_IMAGE_S3_BUCKET to their bucket on the main storage. If they are in the old compute "
                "bucket, that one's name leaves them where they are (docs/dev/r2.md)"
            )
        new = (self.compute_s3_endpoint_url.rstrip("/"), self.compute_s3_bucket)
        if self.compute_s3_move and new == (self.s3_endpoint_url.rstrip("/"), self.compute_s3_old_bucket):
            raise ValueError("KRATER_COMPUTE_S3_MOVE: the old bucket and the new one are the same")
        return self

    @model_validator(mode="after")
    def _image_service_is_complete(self) -> Settings:
        # Without this, a missing key would send the main storage's own login to another service.
        needed = (
            self.compute_image_s3_bucket,
            self.compute_image_s3_access_key_id,
            self.compute_image_s3_secret_access_key,
        )
        if self.compute_image_s3_public_endpoint_url and not self.compute_image_s3_endpoint_url:
            raise ValueError("KRATER_COMPUTE_IMAGE_S3_PUBLIC_ENDPOINT_URL needs KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL")
        if self.compute_image_s3_endpoint_url and not all(needed):
            raise ValueError(
                "KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL needs KRATER_COMPUTE_IMAGE_S3_BUCKET, _ACCESS_KEY_ID and "
                "_SECRET_ACCESS_KEY"
            )
        return self

    @property
    def budget_warn_percents(self) -> tuple[int, ...]:
        """The budget warning thresholds, first then final. A final threshold at or below the first one turns the
        final warning off, so a deploy that already set a high KRATER_BUDGET_WARN_PERCENT keeps working."""
        if self.budget_final_warn_percent <= self.budget_warn_percent:
            return (self.budget_warn_percent,)
        return (self.budget_warn_percent, self.budget_final_warn_percent)

    @field_validator("stash_events_secret")
    @classmethod
    def _strip_stash_events_secret(cls, value: str) -> str:
        # Stash strips its copy, so a stray space or newline in Krater's would refuse every event.
        return value.strip()

    @field_validator("compute_label_prefix")
    @classmethod
    def _label_prefix_is_specific(cls, value: str) -> str:
        # The scheduler destroys every instance with this prefix that it has no record of. An empty or bare
        # "krater" prefix would match other tools' machines on a shared Vast account.
        if len(value) < 7 or not value.endswith("-") or value.rstrip("-") == "krater":
            raise ValueError(
                "KRATER_COMPUTE_LABEL_PREFIX must be specific to this deployment and end with '-' (e.g. 'krater-prod-')"
            )
        if value.startswith("build-"):
            # Build machines are labelled `build-<prefix>...`: such a prefix could be another Krater's builds'.
            raise ValueError("KRATER_COMPUTE_LABEL_PREFIX can't start with 'build-', which build machines' labels do")
        return value

    @model_validator(mode="after")
    def _validate_production_safety(self) -> Settings:
        if self.env == "production":
            if self.weave_mode == "stub":
                raise ValueError("KRATER_WEAVE_MODE cannot be 'stub' when KRATER_ENV=production")
            if self.pricing_mode == "fake":
                # Even with compute off: the budget estimator's GPU prices come from the public catalog.
                raise ValueError("KRATER_PRICING_MODE cannot be 'fake' when KRATER_ENV=production")
            if "vast" in self.compute_provider_names and self.vast_mode != "live":
                raise ValueError("KRATER_VAST_MODE must be 'live' when Krater Compute rents from Vast in production")
            if "lambda" in self.compute_provider_names and self.lambda_mode != "live":
                raise ValueError(
                    "KRATER_LAMBDA_MODE must be 'live' when Krater Compute rents from Lambda in production"
                )
            if "azure" in self.compute_provider_names and self.azure_mode != "live":
                raise ValueError("KRATER_AZURE_MODE must be 'live' when Krater Compute rents from Azure in production")
            if self.compute_definition_builder == "azure" and self.azure_mode != "live":
                raise ValueError("KRATER_AZURE_MODE must be 'live' when Krater builds on Azure in production")
            rents = self.compute_on or self.compute_definition_builder == "azure"
            if rents and self.compute_label_prefix == DEFAULT_COMPUTE_LABEL_PREFIX:
                # The scheduler destroys unknown instances with its prefix, and `auto_build` build machines: two Kraters
                # on one account with the same prefix would destroy each other's machines.
                raise ValueError("Set KRATER_COMPUTE_LABEL_PREFIX to this deployment's own prefix in production")
            if self.slack_mode == "fake":
                raise ValueError("KRATER_SLACK_MODE cannot be 'fake' when KRATER_ENV=production")
            if self.s3_mode == "fake":
                raise ValueError("KRATER_S3_MODE cannot be 'fake' when KRATER_ENV=production")
            # Also refuse anything that still looks like a placeholder (e.g. a lengthened copy of .env.example's).
            if (
                len(self.secret_key) < MIN_SECRET_KEY_LENGTH
                or self.secret_key == DEFAULT_SECRET_KEY
                or "change-me" in self.secret_key.lower()
            ):
                raise ValueError(
                    f"KRATER_SECRET_KEY must be set to a non-default value of at least "
                    f"{MIN_SECRET_KEY_LENGTH} characters when KRATER_ENV=production"
                )
            if self.quilt_url and not self.quilt_url.startswith("https://"):
                raise ValueError("KRATER_QUILT_URL must be an https:// URL when KRATER_ENV=production")
            if self.stash_url and not self.stash_url.startswith("https://"):
                raise ValueError("KRATER_STASH_URL must be an https:// URL when KRATER_ENV=production")
            if self.stash_events_secret and len(self.stash_events_secret) < MIN_STASH_EVENTS_SECRET_LENGTH:
                raise ValueError(
                    f"KRATER_STASH_EVENTS_SECRET must be blank or at least {MIN_STASH_EVENTS_SECRET_LENGTH} characters "
                    "when KRATER_ENV=production"
                )
            if not self.base_url.startswith("https://"):
                raise ValueError("KRATER_BASE_URL must be an https:// URL when KRATER_ENV=production")
            # The live modes above are mandatory in production, so their secrets must actually be set --
            # an empty value would otherwise pass every mode check above and fail confusingly later
            # (an unauthenticated Weave/Slack/S3 client, or one Weave rejects) instead of at startup.
            if not self.weave_client_secret:
                raise ValueError("KRATER_WEAVE_CLIENT_SECRET must be set when KRATER_ENV=production")
            if not self.slack_signing_secret:
                raise ValueError("KRATER_SLACK_SIGNING_SECRET must be set when KRATER_ENV=production")
            if not self.s3_access_key_id:
                raise ValueError("KRATER_S3_ACCESS_KEY_ID must be set when KRATER_ENV=production")
            if not self.s3_secret_access_key:
                raise ValueError("KRATER_S3_SECRET_ACCESS_KEY must be set when KRATER_ENV=production")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide `Settings` instance, built once and cached."""
    return Settings()
