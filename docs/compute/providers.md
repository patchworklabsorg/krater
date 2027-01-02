# Compute providers

Krater Compute rents from Vast.ai, Lambda, Azure ([azure.md](azure.md), jobs with no GPU only) and partner compute
([partner.md](partner.md)). This page covers three
things:

- The seam another provider plugs into (`krater/providers/`), and what is still shaped like Vast.
- How the generic clouds (AWS, GCP) map onto it.
- How the OSPool could, in brief; the full report is [ospool.md](ospool.md).

Anything not checked against a provider's own system is marked **unverified**.

## The seam (built 2026-10-14)

- **`krater.providers.Capabilities`** says what a provider can do. Krater branches on these flags, never on a
  provider's name:

  | Flag | Means | Without it |
  | --- | --- | --- |
  | `on_demand` | fixed-price machines | on-demand jobs and the `on_demand` escalation are refused |
  | `interruptible` | cheaper machines the provider can take back | interruptible jobs are refused |
  | `bids` | Krater sets the interruptible price and can raise it | limit orders and `raise_bid` are refused |
  | `outbid_pauses` | an interrupted machine pauses with its disk | limit orders refused; an interruption is a lost machine (requeue) |
  | `stop_start` + `ssh` | a machine can stop, keep its disk, resume; members can SSH in | boxes are refused |
  | `self_stop` | the runner can stop its own machine when Krater is gone | the runner's switch is off (`self_stop_after_seconds: -1`) |
  | `charges` | the provider reports what it billed per machine | the hourly reconcile doesn't run; Krater's estimate is the spend |
  | `search_quota` | searches count against a quota the provider reports | (nothing to pace on) |

- **`krater.providers.ComputeProvider`** is the protocol for the calls the scheduler, the reconciler and the price
  history make:
  - search offers;
  - create, show, list (by label prefix), stop, start, change bid and destroy an instance;
  - charges;
  - account SSH keys.

  Listing by prefix is a plain prefix search. Which of the machines listed are this Krater's is decided by
  `krater.providers.labels.owns`, where the scheduler and the build sweep use the list, so a provider needs nothing
  of its own for two Kraters on one account.

  `krater.vast.VastClient` implements it. The shapes they take and return are in `krater.providers.types`.
- **Neutral errors** (`krater.providers.errors`). The scheduler, the reconciler and the price history catch only these:
  - `ProviderUnavailableError`: retry later.
  - `ProviderRateLimitedError`.
  - `ProviderSearchQuotaError`.
  - `ProviderRequestFailedError`: refused. Its `may_have_happened` tells the scheduler to settle a create by its label instead of trying again.

  Vast's errors subclass them.
- **The registry.** `KRATER_COMPUTE_PROVIDERS` lists the providers in use, as JSON (`["vast", "lambda"]`) or with
  commas; the older `KRATER_COMPUTE_MODE=vast` still works and means `["vast"]` (setting both to different things
  refuses to start). `providers.enabled(settings)` lists them in that order, `providers.info(name)` finds one by name,
  `providers.client_for(name, settings)` builds its client, and `Settings.compute_on` is true when any is enabled.
  `providers.active(settings)` is the first enabled one, for the parts that still run one provider at a time (see
  "Several providers" below).
- **`compute_instances.provider`.** Every rental records its provider. A scheduler pass watches, settles and
  reconciles only its own provider's rows, and the provider's instance id is unique per provider.
- **Job validation** (`krater.services.compute_jobs`) refuses whatever the job's provider can't do, with a message
  naming the provider ("Vast.ai has no interruptible machines.").

Vast behaves exactly as before: the full suite passes unchanged apart from the worker tests' patch target.

### Adding a provider

The contract kit (`tests/providers/contract.py`) is the definition of done for a provider's code: one suite its fake
and client must pass, which reads its capabilities and skips what they turn off. `tests/providers/test_contract.py`
runs it against Vast (the real `VastClient` against `FakeVast`), Lambda (`LambdaClient` against `FakeLambda`),
Azure (`AzureClient` against `FakeAzure`) and `FakeCloud`.

1. **A package of its own** (`krater/<provider>/`), the only code that knows its URLs and wire shapes. Its errors
   subclass `krater.providers.errors`. Its credentials are read only by the worker, from a file setting like
   `KRATER_VAST_API_KEY_FILE`. `tests/providers/test_import_boundary.py` keeps everything else out of it.
2. **A fake** that serves the provider's API to its real client in tests, the way `FakeVast` is an
   `httpx.MockTransport`. Copy the behaviours that cost money to get wrong.
3. **A client implementing `ComputeProvider`**, and a **registration** (`providers.register(ProviderInfo(...))`) with
   honest capabilities, its `title` (members read it in reasons and events), a `create_request` that turns Krater's
   neutral `Launch` (image, disk, label, bootstrap script, box or job, bid, environment) into its own create (EC2 user
   data, a GCE startup script, an HTCondor submit file), and a `self_stop_method` (`vast_api`, `shutdown`,
   `flag_file`, or `None` with `capabilities.self_stop` off). Set `ends_on_exit` when the provider frees the machine
   as soon as the job's process ends (a batch slot): the bootstrap then doesn't wait and the runner exits when the job
   is done ([runner.md](runner.md#when-the-job-is-done)). A flag Vast lacks goes on `ProviderInfo`, not
   `Capabilities` (Vast's tests require it to have every capability). Set `cpu_only` when it rents machines with no GPU. `KRATER_COMPUTE_PROVIDERS` takes it by its registered
   name; `Settings.compute_mode` stays as it is.
4. **Pass the kit.** Add the provider to `test_contract.py`'s `harness` fixture, or give a test module of its own a
   `harness` fixture and `from tests.providers.contract import *`. The `Harness` holds the registration, a client
   against the fake, an id the account never had, and the fake's levers: lose the next create's answer, time every
   call out, set a status of the provider's own that Krater has never seen (when the fake has its own statuses), and
   bill an instance (with `charges`). The kit checks:
   - a create is listed by its label, and a create whose answer was lost is still found by label (the scheduler's
     lost-create settle and the sweep depend on it);
   - `show_instance` answers `None` after a confirmed destroy, and destroying twice is safe (the second answers
     `False`);
   - every instance has a `Phase` (`krater.providers.Phase`: provisioning, running, interrupted, stopped, gone) and a
     `stopping` flag, and a status the provider has never shown maps to a phase rather than raising. Map only what the
     provider can tell apart: Vast shows an outbid machine and a self-stopped one alike, so both are `stopped`;
   - a timeout is `ProviderUnavailableError` on every call (`list_ssh_keys` excepted for a provider without SSH, which
     may answer from nothing), and calls on a machine the account lacks (`change_bid` included) raise nothing but
     `krater.providers.errors` subclasses (the scheduler catches nothing else);
   - offers carry a canonical GPU name (`krater.providers.gpus`, and one of `ProviderInfo.gpu_names` when it lists
     them) and no negative price;
   - the runner's token is in neither the create request's repr nor any log line;
   - with `charges`: the charges name the instances Krater made;
   - with `cpu_only`: a CPU-only search (`num_gpus = 0`, minimum cores and memory) finds only CPU-only machines.
5. **Run the scheduler suite against its fake** (`krater.providers.testing.FakeCloud` shows the shape a fake needs for
   `scheduler.run_all`). Then do a paid round on staging as [README.md](README.md#paid-checks) describes before
   production.

### Done on `claude/provider-neutral` (2026-10-14)

- **Instance ids are strings:** `provider_instance_id`, `provider_offer_id`, `provider_machine_id` and
  `last_provider_status` (migration `c8f2a4d6e1b3`; its downgrade refuses while any id isn't an integer).
  `krater.vast` turns them back into integers only at its own paths (`vast_id`).
- **A neutral phase** replaces the scheduler's reads of `is_running`, `intended_status` and `cur_state`.
- **Launch is split:** `krater.compute.launch` builds the neutral `Launch`; Vast's args and SSH modes live in
  `krater.vast.launch`.
- **The runner's self-stop is a descriptor** in `/start`: `{"method": "vast_api", "url", "instance_id"}`,
  `{"method": "shutdown"}`, or none, from `ProviderInfo.self_stop_method`. The old `vast_instance_id` and
  `vast_api_url` fields are still sent for runners already on machines (docs/compute/runner.md).
- **Members' reasons and events** name the provider from `ProviderInfo.title`.

### Neutral shapes (2026-11-26)

- **`krater.providers.types`** holds the shapes every provider's calls take and return: `Offer`, `Instance`,
  `Charge` and `ChargeItem`, `OfferQuery`, `SearchQuota`, `RentalType`. Money helpers (`usd_to_microusd`,
  `microusd_to_usd`) are in `krater.providers.money`. The scheduler, offer ranking, live prices, price history and
  reconcile read only these fields:
  - `Offer`: `on_demand_price`, `interruptible_price` (the minimum bid, or the provider's own spot price),
    `disk_price_gb_month`, transfer prices in and out per GB, `perf` (a performance score in the provider's own unit),
    `location`, `fixed_hourly` (a public IP, say), and the GPU model, count and memory.
  - `Instance`: `phase`, `stopping`, `status`, the SSH endpoint, `started_at`, `current_hourly` (a price that moves
    while it runs) and `going_price` (Vast's `min_bid`, kept as evidence on a "paused" event).
    `status_detail()` is what a "paused" event records.
  - `ChargeItem.kind` is `gpu`, `disk`, `transfer_in`, `transfer_out` or `other`. Its `type` keeps the provider's own
    word, which `compute_instances.charged_items` stores.
  - `OfferQuery.cache_key()` is what pacing and a pass's shared searches key on.
- **A provider subclasses them** to keep its own fields. `krater.vast.Offer` adds `dph_base`, `min_bid`,
  ...; `Offer.perf` for Vast is `dlperf_per_dphtotal * dph_total`. `krater.vast.query_body` turns an
  `OfferQuery` into Vast's search body.
- **`ProviderRequestFailedError.unavailable`** says the offer can't be rented now. Vast sets it for 410,
  `no_such_ask` and "GPU conflict"; the scheduler reads only the flag.
- **Only a provider's own package imports it,** apart from the registration in `krater.providers`
  (`tests/providers/test_import_boundary.py`). Price history and live prices reach Vast through
  `providers.client_for("vast", settings)`. `krater.ospool.accounting`, the grants' usage import, isn't a provider.

### Several providers (2026-11-26)

- **Each job names its provider** (`compute_jobs.provider`, `vast` for every job from before). The member picks it on
  the job form, in the API (`provider` in the submit body) or with `krater submit --provider`; with only one provider
  the project may use, the form shows no choice and the field may be left out. "Run again", `krater rerun` and job
  files carry it.
- **Which providers a project may use** (`provider_settings.choices`): the enabled ones on the project's own list
  (`project_compute_settings.allowed_providers`), which the approver of its proposal chooses
  (`choose_at_approval`; `choose_later` after an approval from Slack) and an admin changes under **Providers** on the project's compute settings page. An approval without a
  choice leaves the list empty: nowhere (`start_without_choice`). An admin can empty it too, which turns the project off;
  the audit log tells the two apart (`quilt_events.providers_chosen`). No list at all (null) is a project approved before
  that choice came in, which may use every enabled provider but the `opt_in` ones. The list is narrowed by each
  provider's own `gates(session, weave_client, project)`, which
  says why a project may not use it. Submit refuses a provider the project may not use with that reason. Members see
  only the ones it may use (`provider_settings.usable`): on the form, and in `GET /api/v1/projects/{id}/providers`,
  which gives each one's fixed price and longest max runtime.
- **The form follows the provider.** Each field says what it needs (`data-needs`, for example `bids` or `boxes`), each
  provider what it has (`_provider_shape` in `krater/web/routers/compute.py`), and `compute-form.js` hides and leaves
  out the fields that don't count. Without the script the whole form still works: `_follow_provider` ignores them.
- **A fixed price** (`ProviderInfo.machine_hour_microusd`, which admins can change) is for an hour of a machine.
  `compute_jobs.prepare` sets it as the job's target and max, and the provider's offers ask the same.
- **Who bills data** (`ProviderInfo.bills_data`): no provider with `free_data` (Lambda) or a fixed price for a machine. For them the
  form asks for no data estimate, `job_costs.estimate` adds no data, and nobody is asked to confirm what the transfer costs.
- `ProviderInfo.display_title(session, project)`, when set, is what members on that project call the provider
  (`title_for`); `title` is what admins see.

### Still Vast-shaped

- **Price history and live prices.** `/pricing/history` samples only Vast's market (`gpu_price_samples.provider` is
  there for later), live quotes on the job form are Vast's only, and the public catalog behind the budget estimator is
  SkyPilot's Vast CSV. The admin compute page and the pricing pages say "Vast" for these.

### A scheduler pass per provider (2026-11-26)

- With more than one enabled provider the worker runs `scheduler.run_all`: the shared steps once (accrual, budgets,
  the global halt, orphans and endings), then for each provider with a client its own watch and start steps, each
  touching only its own machines and starting only its own jobs. A `ProviderError` in one provider's step is noted
  ("{title}: {what}") and the others go on. A queued job whose provider is off or has no client waits with "Krater
  Compute isn't running on {title} right now." With one provider the worker still runs `run_pass`, as before.
- **Per provider:** the stop switch (a provider's own stop isn't recorded in the global halt, so queued jobs get no
  time back after it), the credit reading (`latest_credit(session, provider)`; out of credit holds only that
  provider's queue, and the ops alerts name each account), the search quota (`provider_search_quota`, keyed by
  provider; `vast_search_quota` is no longer written) and the hourly reconciliation (`reconcile.run(...,
  provider=)`, for each provider whose capabilities include charges).
- **What a provider says about a machine:** `Phase.GONE` (the provider ended it, as a cloud's spot eviction) destroys
  the row with `ENDED_BY_PROVIDER` and requeues the job. A `current_hourly` that moved updates the rate (event
  `price_changed`); over the job's max it destroys with `PRICE_OVER_MAX` and requeues.
- **`ProviderInfo.machine_is_host`** (true for Vast): a cloud's machine id is a size in a region, not one host, so
  with it false the scheduler bans no machine for host failures; the short "can't rent this now" window still applies.
  Each rental in a row that never started then counts towards `MAX_HOST_FAILURES`, rather than each different host.
- **Funding (2026-11-26).** `ProviderInfo.funding` is `cash` (Vast), `credits` or `free`. Snapshots keep the cash
  part (`spend_snapshots.cash_spend_cents`, null when it is the whole), and Quilt hears only that
  (docs/quilt-integration.md); an unregistered provider's rows count as cash. A `free` provider's offers are priced
  at 0 as they arrive (`pricing.free_offer`), so its rentals accrue and hold nothing; its starts skip the budget and
  credit-reserve checks and are limited by `max_concurrent_per_project` (none set: no limit beyond the project's
  machines at once), and the budget stop leaves its jobs alone.
- `krater.providers.testing.FakeCloud` is a small in-memory provider for tests of several providers at once
  (`tests/compute/test_several_providers.py`).

### The runner's lifecycle (2026-11-26)

- `ProviderInfo.ends_on_exit` (false for Vast): the provider frees the machine when the job's process ends. Then the
  bootstrap doesn't wait (`launch.bootstrap_script(..., wait=False)`), `/start` says `lifecycle: {"on_exit": "exit"}`,
  and the runner returns the job's exit code after its final upload, with the self-stop switch off. It is on
  `ProviderInfo` rather than `Capabilities`: it says how a machine ends, not what Krater can offer members.
- A third self-stop method, `flag_file` (`{"method": "flag_file", "path": "/krater/selfstop/stop"}`): the runner writes
  the file once and a helper on the host ends the machine. `ProviderInfo` refuses a method the runner doesn't know.
- The runner reads its token from `KRATER_JOB_TOKEN_FILE` when set (for a provider that can't put it in the
  environment), and falls back to `$_CONDOR_SCRATCH_DIR/krater` before `/tmp/krater` for its directories.
- `vast_instance_id` and `vast_api_url` go only to Vast machines. Details in [runner.md](runner.md).

### CPU-only jobs (2026-11-27)

- `ProviderInfo.cpu_only` (false for Vast): the provider rents machines with no GPU, so a job with `num_gpus = 0` (and
  its `cpu_cores`) may run on it. Submit refuses a CPU-only job for any other provider, naming it. A `ProviderInfo`
  flag for the same reason as `ends_on_exit`.
- `OfferQuery.min_cpu_cores` and `min_memory_gb` carry a job's minimums; `num_gpus = 0` asks for CPU-only machines,
  which the provider returns with `num_gpus = 0`, `gpu_name` `krater.providers.gpus.CPU` and `Offer.cpu_cores` (and
  `memory_gb` when it knows). Vast's `query_body` maps the minimums to `cpu_cores_effective` and `cpu_ram` (not yet
  checked against the live API) and raises on a `num_gpus = 0` query.
- The contract kit checks a `cpu_only` provider's CPU-only search finds only CPU-only machines with enough cores.

### Providers that run SIF files (2026-12-21, #132)

- `ProviderInfo.runs_sif` (false for Vast and Lambda): the provider runs Apptainer SIF files, not Docker images (the
  OSPool, a self-hosted provider with rootless Apptainer). A `ProviderInfo` flag for the same reason as `cpu_only`.
- Submit refuses a job that names a Docker image on such a provider unless `KRATER_COMPUTE_IMAGE_IMPORTS` is on, and,
  with it on, a job whose image's digest Krater couldn't look up: there would be no SIF to run. An import builds a SIF
  only for a job on such a provider, and the scheduler starts that job only once its import has one. A job on a
  SIF built from the team's definition file ([definition-files.md](definition-files.md)) needs no import. An uploaded
  SIF ([sif-uploads.md](sif-uploads.md)) needs image scans, and scans need imports, unless
  `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=true`.
- The scheduler launches the job with `Launch.sif_key`, the SIF's key in the bucket for images
  (`krater.storage.get_job_image_store`), and its `sif_sha256` and `sif_bytes`. How the provider gets the SIF onto its
  machine (a presigned download, OSDF) and runs it (the runner on the host, `apptainer exec` with the fixed sandbox
  flags) is the provider's own launch code. Partner compute sends its agents a presigned download
  ([partner.md](partner.md#the-jobs-image)), and the runner starts it there with Apptainer
  ([runner.md](runner.md#on-a-provider-that-runs-sif-files)). CI tests it on a virtual machine without a GPU, and
  partner machines run teams' jobs this way in production. What no planned test has covered is in
  [partner.md](partner.md#the-provider). See [images.md](images.md#one-image-for-every-provider).
- A provider that pulls Docker images gets `Launch.login` with imports on: the `docker login` for `Launch.image`, which
  is Patchwork's private copy then. Its `create_request` must pass it on where no log or `repr` shows it
  ([images.md](images.md#private-pulls)).
- `Instance.fetching` and `ProviderInfo.fetch_limit`: a machine that says it's downloading the image gets this long to
  run the job (30 minutes by default, 3 hours on partner compute). At the limit the job is tried once more, then fails.
  A provider with a longer limit than the default also gets the other rules for such downloads (`Scheduler.downloads`).
  Its `Instance.status` is `NOT_TAKEN_UP` until the machine begins on the job.

### Partner compute (2026-12-21)

The provider `partner` ([partner.md](partner.md)): a partner's idle GPU machines, whose agents poll Krater for work.
It added these to the seam:

- `Instance.ends_at`: when the provider takes the machine back, if it says ahead. From the box sync deadline before
  then, the scheduler asks a running job's runner to save its checkpoints, then ends the machine (`ENDED_BY_PROVIDER`)
  and queues the job again.
- `ProviderInfo.moves_jobs`: a person may move a running job between its machines ([scheduler.md](scheduler.md#moving-a-job-by-hand)).
  Its client is a `MovingProvider`: it says when an ended machine has really stopped, and which images a machine has.
- `ProviderInfo.opt_in`: only projects whose own allowed providers name it may use it (`provider_settings.choices`). It matters only for
  projects with no list, from before somebody had to choose: a list names every provider that the project may use.
- `Launch.num_gpus`: the GPUs the job asked for, for a provider that shares a machine between jobs.
- `ProviderInfo.clusters` and the `ClusterProvider` protocol (2026-12-23): `cluster_machines` lists the machines that a
  whole job could have, with what runs on them, and `create_group` rents several at once or none
  ([clusters.md](clusters.md)).
- The bid margin applies only to a provider with `bids`. Before, an interruptible rental from a provider that sets its
  own price was counted at that price plus the margin.

### Azure (2026-12-23)

The provider `azure` ([azure.md](azure.md)): plain VMs with no GPU, on demand or Spot. It added these to the seam:

- `ProviderInfo.gpu_names` may be empty: the provider has no GPUs, and a GPU job for it is refused at submit.
- `ProviderInfo.setup_time`: how much longer a new machine's runner may take to start, on a VM that says it runs before
  it has installed Docker and pulled the image.
- `Instance.no_capacity`: the provider accepted a create and then had no machine. The job keeps its place in the queue,
  and the offer is left out for an hour, as after a refusal.
- `Offer.interruption_rate`: the share of such machines that the provider takes back in an hour. For a provider whose
  offers aren't single hosts, Krater mixes in what its own rentals of the last 30 days showed
  (`krater/compute/interruptions.py`), and the ranking adds what the interruptions would cost.
- `Offer.fixed_hourly` (a public IP's price) is now in a rental's price and bill, with the disk. It was only used to sort
  a search before.
- `krater.providers.build_machines(settings)` gives the machines that build definition files (`BuildMachines` in
  `krater/providers/builds.py`: offers, create, list, delete), apart from those for jobs. Azure's is the only one.
- Where the provider sets an interruptible machine's price, a rental is counted at exactly that price, not rounded up to
  a bid.

## Generic clouds: AWS and GCP

Their GPU VMs fit the machine-market model. The differences are in pricing, interruption and billing. These are facts
known from the providers' documentation, **unverified against their APIs here**.

| | Vast | AWS EC2 | GCP Compute Engine |
| --- | --- | --- | --- |
| Offers | a market of hosts, searched | instance types per region/zone (fixed GPU shapes); spot price history API | machine types + attached GPUs per zone |
| Interruptible price | **a bid** Krater sets and raises | spot price set by AWS (an optional max price only caps it) | spot price set by Google |
| Capabilities | everything | `bids=False`, `outbid_pauses=False`* | `bids=False`, `outbid_pauses=False`* |
| When interrupted | pauses with its disk, resumes itself | terminate (default), or stop / hibernate for persistent requests; 2-minute notice in instance metadata | stop or delete (chosen at create); about 30 s notice |
| Stop/start | yes | yes (EBS kept, billed) | yes (disk kept, billed) |
| SSH | Vast's proxy or a direct port | the instance's public IP; Krater installs the member's key | the same |
| Find by label | label | tags (`krater-label`) | labels |
| Self-stop | Vast API with the container key | `shutdown -h now` (stop, if the instance's shutdown behaviour is stop) | `shutdown -h now` |
| Charges | per instance, within the hour | Cost and Usage Report by tag, hours to a day late | billing export to BigQuery by label, hours late |
| Quotas | daily search rows | per-region GPU vCPU quotas (a create fails until raised) | per-region GPU quotas |

\* A spot VM set to *stop* on interruption keeps its disk. A provider could report `outbid_pauses=True` if its client
starts the VM again when capacity returns, but the clouds don't do that themselves, so `False` is the honest start.

Fit:
- **Pricing.** The clouds set the spot price, so a job's target/max becomes "rent if the current spot price fits"
  (`bids=False`), and limit orders are Vast's only.
- **Interruption.** An interruption is a lost machine. The job requeues and resumes from its last checkpoint in Krater's
  storage, which the scheduler already does for a machine that disappears.
- **Charges.** Reconcile stays useful but lags by hours; the 80%, 95% and 100% alerts keep running on Krater's estimate.
- **Credentials.** Each provider's credentials (an IAM role or access key, a service-account key) belong in the worker
  only, like the Vast key.

## The OSPool

The full report is [ospool.md](ospool.md). It covers the recommendation, the access-point routes, identity and minors,
the mapping onto this seam, the changes Krater needs, the plan, and the questions for OSG.

In short:
- Integrate as a gateway: Patchwork is the only identity OSG sees, and Krater submits for its members.
- Offer members an opt-in "free, may wait and be interrupted" batch job. There are no boxes.
- Its capabilities are `interruptible` and `charges` (GPU-hours from HTCondor, priced at an admin-set shadow rate).
- Three gates come first:
  1. outbound HTTPS from execution points;
  2. whether Patchwork is eligible;
  3. OSG's sign-off on automated submission.
