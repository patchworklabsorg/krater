# Krater Compute

Krater rents machines for Ganymede members itself, on Vast.ai, Lambda and (for jobs with no GPU) Azure, and can run their
jobs on a partner's idle machines. It replaced SkyPilot on 2026-10-11. A deployment uses only the providers its settings
name:

| Provider | Where it's on |
| --- | --- |
| Vast ([vast-api.md](vast-api.md)) | production, since 2026-11-12, and staging |
| Lambda ([lambda.md](lambda.md)) | staging |
| Partner compute ([partner.md](partner.md)) | production, for the projects that an admin allows, and staging |
| Azure ([azure.md](azure.md)) | nowhere yet: it hasn't run on a live account |

Each project uses only the ones that a reviewer or admin chose for it, with the approval of its proposal or later
([providers.md](providers.md)).

Design: "Krater Compute v1: design" (a Claude Doc Adam shared). The first paid round ran on staging on 2026-10-11: see
[Paid checks](#paid-checks).

## The pieces

**Vast client** (`krater/vast/`). A typed `httpx` client for search, create, show, list, change bid, stop/start,
destroy, logs, charges and account SSH keys, built on what the 2026-10-11 spike learned the hard way (trailing slashes,
the 512-offer cap, the v1 list, never logging a create response). `FakeVast` serves the same API in tests and copies the
behaviours that cost money to get wrong. Only the worker builds a client. See [vast-api.md](vast-api.md).

**Providers** (`krater/providers/`). The seam each provider plugs into: capabilities Krater branches on, the protocol
the scheduler calls, neutral errors, and `KRATER_COMPUTE_PROVIDERS` naming those in use (the older
`KRATER_COMPUTE_MODE=vast` still works). There are four: Vast, Lambda, Azure and partner compute
([partner.md](partner.md)).
[providers.md](providers.md) says how to add one, maps AWS and GCP onto it, and summarises the OSPool; [ospool.md](ospool.md) is the full integration report. [azure.md](azure.md) covers Azure: jobs with no GPU, and the machines that build definition files. [lambda.md](lambda.md) has Lambda's API facts, what a live machine
showed, and how Krater runs jobs there.

**Images** (`krater/registry/`). The only code that talks to container registries: the digest each machine got,
optional pinning to it, and the admin images page. With image imports on, the portal is a small registry too, for
machines pulling Patchwork's private copy of their image. See [images.md](images.md). A team can bring an Apptainer
definition file instead: [definition-files.md](definition-files.md). Or upload a finished SIF: [sif-uploads.md](sif-uploads.md).

**Models** (`krater/hub.py`, `krater/compute/model_*.py`, `runner/weights.go`). A job can name a Hugging Face model, which
Krater fetches once, keeps on the machines, and shares out between a job's machines. See [models.md](models.md).

**Files of another job** (`krater/compute/job_refs.py`). A finished job's outputs or checkpoints can be a later job's
inputs, and a job on one machine can start from another one's checkpoints. See [runner.md](runner.md) and
[cli.md](cli.md).

**A shell in a running job** (`krater/compute/job_shell.py`, `runner/shell*.go`, `gateway/`). A member can open a terminal
in their own job on a partner machine, where an admin turned that on. See [shell.md](shell.md).

**Settings** (`/admin/compute`). Every policy number is a global default with per-project overrides, changed with a
reason and an audit event: reliability floor, bid margin, pause grace, move after, box idle, destroy after, data
transfer price cap, data transfer warning, reconcile alert, runner start deadline, heartbeat timeout, storage quota,
box sync deadline, box resume timeout, machines at once, idle GPU warning.

**Guards** (`krater/services/compute_halt.py`, `compute_watch.py`). An admin stop switch and organization-wide daily
and monthly spending caps (off by default) halt everything within a pass (see [scheduler.md](scheduler.md#a-pass)).
The worker reads the Vast account's credit every reconcile and counts Krater's storage every hour, by project; the
alerts channel hears about a halt, unknown Vast charges, credit under the low credit alert (off by default) and the
store 80% full (`KRATER_COMPUTE_STORE_CAPACITY_GB`), and small test writes that fail three
times, each within 15 minutes of the one before. A completed or withdrawn project's compute files, with the images
its jobs ran from, are deleted `finished_files_days` after it ends (30 by default, 0 keeps them); the date is posted in its
channel. With `KRATER_RESULT_ARCHIVE_ENABLED`, a completed project's results are first moved to an admin-only archive
([result-archive.md](result-archive.md)).
`/admin/compute/overview` shows spend by project and period, machines, queue, storage, caps and credit. What to do
about each alert: [docs/guides/compute-runbook.md](../guides/compute-runbook.md).

**Price history** (`/pricing/history`). Every hour, whenever it has a Vast key, the worker samples 18 GPU models, bid and on demand: min, p10
and median full hourly cost of 1-GPU offers with 32 GB of disk. Members pick targets from the chart. A run stops when less than
half of Vast's daily search quota is left (`vast-api.md`).

**Limit orders.** A member gives one price: the job starts at or under it, never pays more, and when outbid keeps
its machine and disk until it wins again or another machine is free under the limit (`on_outbid = hold`). The form
offers it first; target and max stay for members who want a move after an outbid. On demand is never outbid, so with
a limit the portal and the API send `on_outbid = move`. See
[scheduler.md](scheduler.md#limit-orders) and [cli.md](cli.md#prices).

**Scheduler** (`krater/compute/scheduler.py`, every minute under a lock, and at once when a job for partner compute
is queued or one ends while others wait). Waits for an offer at or under a job's target,
bids min_bid plus the margin, holds budget under the project's row lock, survives a create whose response is lost (row
and label committed first), destroys Krater-labelled machines it doesn't know, handles pauses (grace, raise the bid,
move), runtime limits and finished projects, and confirms every destroy. Searches back off while they find nothing,
to stay inside Vast's daily search quota. See [scheduler.md](scheduler.md).

**Cluster jobs** (`krater/compute/clusters.py`, `runner/cluster.go`). One job on several partner machines that start
together and reach each other over WireGuard; a lost machine is replaced. Off until an admin turns it on. See
[clusters.md](clusters.md).

**Spend**. A live estimate per instance (disk from create, GPU only while running) into `SpendSnapshot`, so the project
page, the 80%, 95% and 100% alerts and Quilt events work as before; a hard stop one minute ahead of the ceiling; an hourly
reconciliation with Vast's charges, which never lowers a live instance's estimate; a finished machine's lower final
charge lowers the total, sent to Quilt as `spend.corrected`. Charges for a create Vast didn't confirm count against
that create's job.

**Runner** (`runner/`, Go). Fetched by a bootstrap that checks its sha256; reports start, heartbeats
with nvidia-smi GPU use, restores and uploads checkpoints and outputs through presigned URLs (signed sizes, multipart
above 64 MB, a per-project quota), reports the exit code. One token per machine. See [runner.md](runner.md).

**Boxes**. SSH workspaces in Vast's SSH mode: owner's keys from `/account/ssh-keys`, idle stop after the runner saves
`/workspace`, resume on the same machine or move elsewhere (the member's choice), destroy after the destroy time.
`/workspace` is saved into a workspace that outlives the box: a new box starts one or continues one, one box at a
time (2026-11-17; [runner.md](runner.md) "Workspaces"). Refused while the Vast account has SSH keys.

**Member UI**. `/projects/{id}/compute`: jobs and boxes, the submit form beside current prices, a job page with SSH
details, stop/resume/move/end/cancel and an event log. `/projects/{id}/files`: everything the project stores, its
workspaces to browse, download and delete.

**SkyPilot removed.** Its code, compose services, policy endpoint, reconcile task and project columns are gone. The
public GPU catalog behind `/pricing` and the budget estimator stays (`krater/pricing/catalog.py`), and renamed settings
still read their old `KRATER_SKYPILOT_*` names for one release.

**Staging helpers**. `python -m krater.compute.submit` (queue, list, cancel from a shell) and
`scripts/dev/compute_watchdog.py` (the independent backstop for a paid test).

## Also built

- **Project secrets** (such as `HF_TOKEN`): stored encrypted, fetched by the runner at start (see
  [runner.md](runner.md#project-secrets)). The key is its own file, `KRATER_PROJECT_SECRETS_KEY_FILE`, mounted into the
  portal only (an agenix secret in infra), separate from the database and `KRATER_SECRET_KEY`.
- **Boxes are SSH-only in v1** (decided 2026-10-11): members run Jupyter through an SSH tunnel.
- **The `krater` command** ([cli.md](cli.md), and [where the website does the same](web-and-cli.md)): jobs, boxes, SSH and secrets from a terminal, signed in with
  Weave (a public OAuth app, PKCE, copy-paste code), against Krater's `/api/v1/`.
- **Slack notices for boxes**: when Krater stops a box (idle, or its runner went quiet), an hour before a stopped box
  is destroyed, and when it is, the project channel gets a message mentioning the box's owner. A stop the member
  asked for gets none.

## Paid checks

One round on local staging, 2026-10-11, approved by Adam (scripts: `staging/compute-round/` outside the repo):

- **Passed:** an image without an ENTRYPOINT (`alpine`, exit code 3 recorded as a failure) and one with
  (`nginx`, run twice); the runner downloaded from Vast hosts through the public tunnel, checksum checked, start,
  heartbeats, exit, machine destroyed on the next pass; charges current while running; a box on plain
  `ubuntu:24.04` (SSH through the mapped port and through Vast's proxy, only the member's key, stop with the
  `/workspace` handshake, resume on the same machine, cancel). Details in [vast-api.md](vast-api.md) and
  [runner.md](runner.md).
- **Found and fixed:** a create answered 200 with `success: false` still rented a machine (now settled by label);
  price history hit Vast's rate limit (now paced).
- **A natural pause** (a $0.0294 bid, outbid after 8 minutes): Krater saw it, raised the bid every minute after the
  5-minute grace up to the job's max without reviving it, and moved the job at 30 minutes. The move found a bug: the
  check that the old machine was gone hit Vast's rate limit, and the next pass left the job paused with no machine.
  Fixed (dad83fa) and confirmed live: the job was requeued and its runner resumed on a new machine.
- **A non-root image** (`curlimages/curl`, uid 100, its own ENTRYPOINT): its runner couldn't create `/krater/...`, a
  bug that would have failed every such job. Fixed (the runner falls back to `/tmp/krater`) and confirmed live,
  together with a project secret reaching the command.
- **Cost:** $0.019 charged by Vast for nine machines; the watchdog never had to act.
- **Not covered:** checkpoint and output uploads from a Vast host (staging's storage isn't public; checked locally
  against SeaweedFS), and idle detection (the box was stopped by hand).

Later rounds on staging (2026-10-14): uploads from a Vast host through the storage Funnel (a checkpoint and an output,
byte-exact, $0.065 with an SSH box), and the runner's self-stop on a rented machine ($0.040; [runner.md](runner.md)).

## Deploying

Production has rented on Vast since 2026-11-12. How it's set up, and how to stop it, is in
[production.md](../dev/production.md#01-on-weft-nixos).

Turning compute on in a new deployment needs: the Vast key mounted into the worker only (`KRATER_VAST_API_KEY_FILE`),
`KRATER_VAST_MODE=live`, a `KRATER_COMPUTE_LABEL_PREFIX` that no other deployment uses, `KRATER_COMPUTE_MODE=vast`, the
`krater-compute` bucket (created by the deploy's `ensure_bucket`), and for project secrets a Fernet key file mounted into
the portal only (`KRATER_PROJECT_SECRETS_KEY_FILE`).

If it sits behind Cloudflare, first check from a cloud VM (a datacenter IP, like a Vast host):

- `curl -fsSL https://<krater host>/runner/v1/krater-runner -o /tmp/r` gets the binary, not a Cloudflare challenge
  page (bot fight mode or browser checks would block every rented machine);
- one presigned PUT (and one multipart part) through the storage host succeeds, so a SigV4 URL with a signed
  `content-length` survives Cloudflare's proxy to SeaweedFS.
