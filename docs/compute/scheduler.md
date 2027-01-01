# Krater Compute scheduler

`krater/compute/scheduler.py` is the only code that rents or destroys Vast machines. The worker runs one pass a
minute (`compute_schedule`), under a procrastinate lock so passes never overlap, and only with
`KRATER_COMPUTE_MODE=vast` and a usable Vast client. In production `vast` requires `KRATER_VAST_MODE=live`.
With several providers in `KRATER_COMPUTE_PROVIDERS` it runs `run_all`, one watch and start step per provider after
the shared steps (`docs/compute/providers.md` "A scheduler pass per provider").

## A pass

Before anything else the pass enforces budgets and decides whether compute is **halted**
(`krater/services/compute_halt.py`): an admin's stop switch, or the organization's daily or monthly spending cap
(Krater's spend across all projects since 00:00 UTC or the 1st, from `SpendSnapshot`; a cap of 0 is off). The reason
is kept on `compute_settings` (`halted_since`, `halt_reason`) and raised as an ops alert. While halted, step 4 destroys
every batch job's machine and requeues the job ("compute stopped", attempt + 1), stops every running box after its
workspace sync, and step 5 starts and searches for nothing: queued jobs say why. When the halt ends, every queued job's
`queued_at` moves forward by the time it lasted (never past now), so the halt doesn't count against `max_wait_minutes`.

1. **List** the account's instances that carry Krater's label prefix (`KRATER_COMPUTE_LABEL_PREFIX`, default
   `krater-job-`), followed by exactly the shape of the labels Krater makes (`krater/providers/labels.py`): another
   deployment's longer prefix (`krater-` and `krater-prod-`) never makes its machines look like this one's.
2. **Settle lost creates.** Each rental's `compute_instances` row is committed, with a unique label
   (`<prefix><job id>-<attempt>`), *before* Vast is called. If the create times out, the next pass finds the
   machine by its label. Not found within 5 minutes, the row is marked `create_failed` and the job requeued.
3. **Sweep.** An instance with Krater's prefix and no live row is destroyed: a create that showed up late, a
   destroy that didn't take, or a machine a member restarted with its own container key.
4. **Watch** every live instance:
   - pulling → `running` once Vast says so (the GPU bills from then);
   - running → `paused` when it stops without Krater stopping it (outbid);
   - paused past the pause grace → the bid rises by the bid margin each pass, up to the job's max price;
   - paused past "move after" → destroyed, and the job requeued (attempt + 1, `KRATER_RESUMED=1`); a job that
     holds when outbid (`on_outbid = hold`, which limit orders use) instead keeps the paused machine, with its disk,
     and moves only once a search finds another machine free at or under its target (paced like any search);
   - running past the job's max runtime → job failed, machine destroyed;
   - spend (`spend_cents`, from the accrual) at or over the job's `max_spend_cents` → job failed ("Stopped at its
     spend cap"), machine destroyed; a box is stopped instead, like the max runtime;
   - its image refused by the registry (the provider's status message is Docker's `Error response from daemon` with
     `denied`, `unauthorized`, `manifest unknown`, `pull access denied`, `name unknown` or `invalid reference format`:
     `PULL_REFUSALS`) before its container ever ran → job failed at once, quoting the message, and the machine
     destroyed (`IMAGE_PULL_FAILED`, not counted against the host). Images are pulled anonymously, so every machine
     would get the same answer; in production (2026-11-12) an image that didn't exist cost a box three A100s and 15
     minutes before this. Rate limits, timeouts and DNS errors aren't refusals, and neither is a refusal once an
     earlier machine of the job ran the image (a registry's passing fault): they wait out the grace below;
   - rented but stopped or interrupted before its container ever ran, with no word from its runner, for 5 minutes
     (`HOST_START_GRACE`) → the host's fault (on staging a V100 host couldn't give the container its GPU, a CDI
     error): the machine is destroyed and the job requeued, never onto that machine again. After 3 such machines
     (`MAX_HOST_FAILURES`) the job fails: by then the image is the likelier cause. A bid machine outbid before its
     container started counts as one too. Where a machine id names no host (`machine_is_host` false, as on Lambda),
     each rental in a row counts, and one whose runner started begins the count anew;
   - rented with a refusal (Vast answered the create `success: false` but made the instance) and stopped → dropped
     on the pass that finds it, without waiting out the grace or counting towards `MAX_HOST_FAILURES`: the job is
     requeued in its place (seen on staging, 2026-11-12, at several bid levels; cause unknown, not the image). A
     machine dropped either way is kept from every job for 6 hours (`BAD_HOST_WINDOW`). Bids are now sent with
     `cancel_unavail`, so Vast refuses such a rental instead (410 `no_such_ask`, nothing made): the job is requeued
     in its place and the machine kept from every job for an hour (`UNAVAILABLE`, `UNAVAILABLE_WINDOW`);
   - never running within 30 minutes → job failed (check the image), machine destroyed; a machine that says it's
     still downloading the image has the provider's `fetch_limit` instead (3 hours on partner compute), and the job gets
     one more try. There, a job also fails after 4 attempts in a row that ended before its runner started
     (`MAX_UNSTARTED_ENDS`), and a machine whose download was too slow comes last for every job for 6 hours
     ([partner.md](partner.md#the-jobs-image));
   - running, but Krater's runner hasn't reported within the runner start deadline (`runner_start_minutes`, default
     10) → the machine is destroyed and the job requeued onto another (`RUNNER_NOT_STARTED`; on staging, 2026-11-12, a
     host's download of the runner was cut short and then hung). It counts towards `MAX_HOST_FAILURES` with the host
     failures above, by the same rule, so after 3 machines the job fails (check that the image has a POSIX shell and
     curl, wget or Python). Not kept from other jobs: an image without them fails this way anywhere. A box whose runner ran on
     that machine before is stopped instead, since its disk may hold newer work;
   - stopped by its own runner after `runner_self_stop_minutes` without Krater (see [runner.md](runner.md)) → a
     job's machine is started again (then the pause rules apply), a box becomes `stopped` for its member to resume;
   - not looked at for 5 minutes or more (Krater was down) → its runner deadlines count from now;
   - gone from Vast unexpectedly → job requeued;
   - job finished (cancelled, failed, succeeded) → machine destroyed;
   - a running batch job whose runner reports GPU use under 5% for `job_idle_warn_minutes` (per project, default 30;
     0 is off) → one `compute_job_idle` audit event, posted in the project's channel. Warn only: nothing stops. It
     warns again only after the GPU has been busy in between. The time counts from the command's start
     (`preparing.command_since`, "When the command started" below), again after a restart. A job on several machines
     gets one warning, which says how many of them are idle and which (`_check_clusters_idle`, after the clusters are
     settled). It waits up to 5 minutes for machines that became idle a little later. After a warning about some of
     them, one more comes if all of them are idle. Never for a CPU-only job: it has no GPU, and its
     runner sends no `gpu_util` (without `nvidia-smi` the runner reports no GPU use rather than 0%).
5. **Notify endings.** Every batch job that finished since the last pass gets one `compute_job_ended` audit event
   (state, reason, exit code, spend, and any files that weren't saved: [runner.md](runner.md#when-files-werent-saved)),
   posted in the project's channel by `sync_box_notifications`. Cancels by a team
   member aren't posted; a job that ended over an hour ago (a backlog after downtime) is marked and skipped.
   `compute_jobs.end_notified_at` keeps it to once.
6. **Start** queued jobs: the highest priority first, then the oldest ("Priorities" below). A job whose team Weave hasn't cleared (ID verification, and a verified
   guardian for a member under 18; `krater.services.clearance`, docs/SPEC.md "Verification before funding") waits
   with the reason on its page and isn't searched for. Weave is asked once per project per pass, fresh; Weave down
   holds it too. Running machines aren't stopped for it. A project already at its `max_machines` (per project, default
   4: machines creating, provisioning, running or outbid; a stopped box doesn't count, and resuming one needs a free
   place) waits too, with no search. For each other job, search offers for its shape (GPU models or minimum VRAM, GPU
   count, disk, the reliability floor), price every offer at full hourly cost (the bid, min bid plus the margin, or
   `dph_base` on demand, plus disk), and take the cheapest at or under the target (several GPU models: best
   performance per dollar; a CPU-only job, with no GPU score, always takes the cheapest). A CPU-only job's search asks
   for `num_gpus = 0` with its `cpu_cores` and `memory_gb` as minimums (a GPU job's minimums go in its search too),
   its instance row's `gpu_name` is `CPU`, and its reasons say "Renting 8 cores at ..." rather than a GPU model. After
   `max_wait_minutes` the job does what the member chose: keep waiting, accept up to
   its max price, switch to on demand up to its max price, or cancel.

   Searches are paced (`search_pacing.py`), because Vast counts their rows against a daily quota
   ([vast-api.md](vast-api.md)): 64 rows each, and a search that keeps finding nothing runs 1, 1, 2, 4, 8, then
   every 15 minutes (an escalation is a new search, so it runs at once). Under a quarter of the quota left, every
   15 minutes; with none left, none until the reset at 00:00 UTC, and the job's reason says so. Partner compute isn't
   paced: its offers are in Krater's own database, so a waiting job is looked at on every pass.

### Moving a job by hand

Someone who may cancel a job may also move it to another machine while it runs: **Move to another machine** on its page,
`krater move JOB`, or `POST /api/v1/jobs/{id}/move`. `krater.services.job_moves` takes the request, and
`krater.compute.moves` does the rest from the scheduler's passes. The job gives up its machine only for another one that
is held for it, and only after a confirmed save. The `compute_moves` row says how far it is:

| State | What happens | If it fails |
| --- | --- | --- |
| `waiting` | Krater looks for a machine: for a move that an admin asked for before the queued jobs and the clusters, for others after them (`by_admin`). The scheduler's own start code answers, in a savepoint that is undone: a machine counts only if the job would start on it now, with its budget, its team's verification, its image and its limits | Called off, and the job runs on. With **wait**, Krater looks again each pass |
| `holding` | The machine is kept for this job: no other gets it, however short, nor a cluster. All of it is kept, also when the job needs only some of its GPUs. It gets the job's image in advance, for up to 10 minutes (`IMAGE_WITHIN`) | The machine is gone: another is held, or the move is called off |
| `saving` | The runner is asked to upload its checkpoints, as before a halt (`stop_requested_at`). The command runs on | Not confirmed within 20 minutes (`SAVE_WITHIN`): called off |
| `switching` | The old machine is ended. The job is queued, first in line, and keeps its budget hold and its place among the project's machines. It starts on the held machine once the old one says that the command is down | The new machine is gone: the job waits first in line and resumes from its checkpoints |

- **Never two at once.** The new machine is rented only after `MovingProvider.stopped` says yes. On partner compute that is
  when the old agent no longer reports the job (at most a few minutes: a command gets 30 seconds, then its files are
  saved). If that machine goes silent, the job waits for 15 minutes (`partner.client.GIVEN_UP`) and then starts: Krater
  can't tell a dead machine from one that only lost its network, and in the second case the old command runs on until its
  machine is back. Krater refuses that runner everything, but a file of up to 64 MB whose upload link it got before can
  still land: a link is good for an hour, and both machines store under the same names. The same is so for any job whose
  machine goes silent.
- **A process that can't be killed** (a crashed GPU driver can leave one) is waited for no longer than 15 minutes after its
  machine was told to stop the job (`KILLED_WITHIN`, `partner_assignments.stop_told_at`). The agent kills all of the job,
  its runner too, about 4 minutes after that, so nothing is uploaded any more.
- **A held machine** costs nothing until the job starts on it.
- **A GPU that crashes** looks to Krater like a machine that the partner takes back: the agent says "not available" for
  both. During the save the job goes on to the held machine, from its last stored checkpoint. But a command that ends with
  an error because of the crash, before the agent notices it, ends the job as failed, as it does without a move.
- **What counts as saved.** A confirmation that came after the runner was told of this move (`save_told_at`). A runner
  sends no heartbeat while it uploads, so its silence for up to 25 minutes doesn't fail the job then.
- **Older runners.** A job keeps the runner that it started with, and every batch job's runner on partner compute knows the
  request to save, so nothing has to be updated. It hears of it at its next heartbeat (within a minute), tries the upload
  for a minute, and says nothing when that fails; Krater asks again at each heartbeat until the 20 minutes are over.
- **What is lost.** What the command did after the save, and all that it wrote to `$KRATER_OUTPUT_DIR`: outputs are stored
  only when a command ends. If the job never stored a checkpoint, or the last one is overdue, the request is refused
  until it is confirmed (`ConfirmationRequired`, `confirm_loss`).
- **What stays.** Its place, spend cap, inputs, model, history and tries. The max runtime counts for each machine, as
  after any other move, so it starts anew.
- **Not back.** The job doesn't start on the machine that it left for 6 hours (`STAY_AWAY`), unless an admin names it.
- **Something else happens meanwhile.** A cancel, a budget stop or the job's own end ends the move. If the old machine is
  lost or stopped for another reason (the partner takes it back, a halt), the job goes on to the held one. A worker that
  stops anywhere in between goes on from the rows.
- **Stopping it.** Until the job has left: **Stop the move**, `krater move JOB --stop`, `POST /api/v1/jobs/{id}/stay`.
- **Admins** give a reason for another team's job, which goes into the audit log, the history and the channel. Only they
  can choose the machine. No event, reason or notice names one: the audit event does.
- **What can't be moved by hand:** a job on several machines, one that still starts or gets its files, a smoke test, a
  paused job, and any job on a provider whose machines Krater can't hold (`ProviderInfo.moves_jobs`, so far only partner
  compute). A job of a sweep moves like any other.

### Limit orders

A limit order is a job with one price (target = max) that holds when outbid. Vast bills an
interruptible machine its bid (the staging charges of 2026-10-14 show the GPU billed at exactly the bid), so Krater
still bids an offer's minimum plus the margin, not the limit: the limit caps the bid and every raise. Krater keeps
the order itself until a machine fits, rather than leaving a low bid waiting on Vast: that works the same with any
provider, and Vast's behaviour for a create below `min_bid` is unknown. Holding keeps what the job wrote to its disk
while outbid; moving with nothing free to move to would throw that away and leave the job queued anyway.

Every price limit is also capped by the project's hourly cap. A rental needs budget for at least one hour, under
the project's row lock; it then holds the cost of its max runtime (or whatever is left), so two jobs can't spend
the same dollars. A stopped box holds only what it spent plus its disk until it is destroyed (`box_destroy_hours`,
and always at least an hour after the warning), so the project's other jobs can use the rest. Resuming it needs an
hour's budget free again and takes its run's hold back; when the others hold too much, the resume is refused with what
is free.

### Data transfer

Vast bills data into and out of a machine per GB at the host's price ([vast-api.md](vast-api.md)), and one member
spent half a budget on it renting directly. So:

- **A price cap.** The setting "Data transfer price cap" (default $20/TB, stored as micro-dollars per GB; it kept
  four in five offers on 2026-11-04) goes into every search and is checked again on each offer, for the scheduler
  and the price history alike. Krater rents no host above it, either way.
- **The member's estimate and the image.** A job may say how many GB it moves in and out (`data_in_gb`,
  `data_out_gb`; the form, the API and `krater submit --data-in --data-out`). The scheduler also knows the image's
  compressed size (`krater.registry.image_size`, from the manifest, cached by digest in `image_sizes`; unknown when
  the registry can't say), and the size of the project inputs it asked for (`compute_jobs.inputs_bytes`, fixed at
  submit; `Transfer.inputs_bytes`, priced and timed like the image). Ranking adds, per offer, the estimate's and one pull's cost at that host's prices, and the
  pull's time at its download speed (Vast's `inet_down`, 100 Mbps when missing) counted at the offer's full hourly
  price, all spread over the max runtime (`krater.compute.offers.Transfer`). Ties break on pull time, then transfer
  price. The instance records the prices, link speeds and image size it was rented with.
- **Budget for it.** A job starts only when the free budget covers its first hour plus the pull and its expected
  data in, and holds its max runtime plus all of its expected data and the pull.
- **Counted live.** The runner reports the container's received and sent bytes every heartbeat
  ([runner.md](runner.md#network-use)). Krater keeps each report only if it is higher, and only by what the host's
  link (1.5 times its measured speed, 10 Gbps when unknown) could carry since the last: the runner runs as root next
  to the member's code, and a made-up report mustn't trip the budget stop or the organization's caps. Each pass
  prices the new bytes at the host's prices and adds them to the estimate (`krater.compute.spend`); the pull is
  priced once when the provider has the machine. Only increases are added, so after reconciliation replaces the
  estimate with Vast's figure nothing is counted twice. Each part is kept apart too (`est_gpu_microusd`,
  `est_disk_microusd`, `est_image_microusd`, `est_transfer_in_microusd`, `est_transfer_out_microusd`), next to Vast's
  items (`charged_items`).
- **A warning before queuing.** If the estimate at the cap would cost the setting "Data transfer warning" (default
  10%) of the project's budget, or more than is left, submit refuses with `ConfirmationRequired`: the form shows the
  cost with a checkbox, the API answers 409 with `"confirm": "confirm_transfer_cost"`, and the CLI asks (or takes
  `--confirm-transfer-cost`). It is a warning, not a limit: the budget's hard stop still applies.
- **A warning while it runs.** Reconciliation splits `bwd` and `bwu` out of each machine's charges into
  `transfer_charged_microusd`. Each time a job's transfer passes another multiple of the warning share of the budget,
  it logs a `transfer_warning` event and an audit event, which posts to the project's Slack channel mentioning the
  job's owner.

Every destroy is confirmed with `show_instance(...) is None`. Until it is, the row keeps `destroy_requested_at` and
the next pass tries again.

### Limits while it runs

`compute_jobs.change_limits` (the job page's **Change limits**, `POST /api/v1/jobs/{id}/limits`, `krater limits`)
changes a queued or running job's max runtime (up to its provider's longest; not a smoke test's) and spend cap. A cap must be
above what the job has cost. A higher cap raises the job's budget hold to the smaller of the cap and what the project
has free plus what the job has spent, so a cap the budget can't cover is still taken and the hold covers what it can.
It writes a `limits_changed` event, and an audit event when an admin makes the change. `resume_box` and
`move_box` refuse a box whose spend has reached its cap (it would stop again at once): raise the cap first.

### CUDA

A job whose image says its CUDA version (`docs/compute/images.md`) only takes offers with `cuda_max_good` at least
its major version (`offers.shape_query(min_cuda_major=...)`), so a CUDA 13 image isn't put on a host whose driver
only runs 12. A CPU-only job has no driver to match: submit stores no `min_cuda_major` for it, and its search sends
no CUDA filter. Live price checks and Krater's GPU price history skip CPU-only jobs too.

### Checkpoints overdue

Every 15 minutes the worker (`compute_checkpoint_watch`, `krater.compute.checkpoint_watch`) lists the checkpoints of
each running interruptible job that isn't a smoke test. When none has been stored for two upload intervals and the
job's own usual gap between saves since the newest one or since the command started, whichever is later (plus 5
minutes before the first), it writes a `checkpoint_overdue` event once per attempt and an audit event that
`slack_notify` posts to the project's channel, mentioning the submitter. The job page and a move's warning use the same
rule (`compute_files.checkpoint_freshness`).

The usual gap (`krater.compute.save_rhythm`) comes from the runner's per-minute records of its checkpoint uploads since
the command started: a burst of upload minutes is one save, one under 1% of the largest is no save (a small state
file), and the gap is the longest of the last three gaps between saves, or, after one save, how long the command ran
before it; at most 6 hours. A program that saves every 20 minutes, uploaded every 10, stores one every 20 to 30
minutes, and was warned of between every two of them before.

### When the command started

The runner doesn't report it. `preparing.command_since` works it out from the heartbeats, to within one of them, and
gives nothing while the command can't run yet:

- A job on one machine says `restoring` until its files are there, and `running` with `gpu_util` only from the command's
  start. Runners from before `restoring` sent no heartbeat until then.
- A cluster's machines say `running` with `gpu_util` from before they join the round, also while its model and large
  inputs arrive. Their commands count as started when the round has begun, no machine reports `files_bytes` and
  `files_total` any more, and each has the checkpoint that the round goes on from. A machine that has its files stops
  reporting them, but waits for the others, so one that still gets them holds the count for all. Runners from before
  large files get everything before they join.

With each heartbeat that says a machine is still preparing, `preparing.note` keeps the time in `last_heartbeat`
(`preparing_at`), and later ones carry it on.

Files that stop arriving give no warning of their own. A download that gets nothing for 30 minutes ends the job, and its
team reads that in the channel. One that goes on very slowly shows only on the job's page.

### Notices that share a message

`slack_notify.sync_box_notifications` groups the notices about jobs (`krater.services.job_notices`), so that 13 similar
jobs don't give 13 messages of each kind. A notice joins a message by editing it, which Slack tells nobody about:

| Notice | Joins the message of |
|---|---|
| Idle GPU, no checkpoint, data transfer cost | the same person's jobs, for an hour; the same job or sweep, for a day. A matter that the message didn't have is also a reply in its thread, with a mention |
| Finished | the same, without replies |
| Failed, or cancelled by Krater or an admin | the same sweep's jobs that ended for the same reason, for an hour, and any of the same person's that did so before the message was posted. Any other is a new message |
| Machine lost, running again | the same job's lost machine, for a day |

A job that was submitted after a message was posted never joins it, so a second try that fails again is a new message.
A sweep's jobs are known by their names (`train-0`, `train-1`). Budget warnings and boxes' notices never join another.
The first notice's audit event keeps where its message is (`slack` in its payload), and the others which one they
joined. When Slack can't edit the message, they get a new one.

### Credit reserve

Off by default. With the organization limit "Credit reserve" above 0 hours, a job doesn't rent while the provider
account's credit, read in the last 2 hours, wouldn't cover that many hours of every machine Krater holds plus the new
one. With no fresh reading nothing is held back: a wrong or missing reading mustn't stop all compute.

### Priorities

`krater.services.queue_priority`. Each job has one of five priorities: 5 Highest, 4 High, 3 Normal, 2 Low, 1 Lowest.
It is the job's own (`compute_jobs.queue_priority`) if an admin gave it one, else its project's
(`project_compute_settings.queue_priority`), else Normal, worked out when a pass reads the queue, so a change to a
project counts for the jobs it already has waiting. Admins see each provider's queue in order on
`/admin/compute/queue`, where they set one job's priority; a project's is on its compute settings page. Each change
needs a reason and writes an `AuditEvent`.

A job that can't start (no budget, no machine that fits) doesn't hold up the ones behind it, whatever their priority,
and a priority never stops a running job. So a job that needs a whole machine can wait behind smaller ones that keep
taking single GPUs. A cluster job is the exception: Krater can keep machines free for it, and stop smaller jobs for it if
an admin allows that ([clusters.md](clusters.md#the-queue)). While a cluster waits for machines, a pass for clusters
alone also runs between the full ones, at 20 and 40 seconds past the minute.

### Per-provider settings

Admins set these for each provider on `/admin/compute` under **Providers**
(`krater.services.provider_settings`, the `compute_provider_settings` table; no row means the defaults). Each change
needs a reason and writes an `AuditEvent`.

- **Its own stop switch**, with the global switch's two modes. A stopped provider's pass rents nothing and stops its
  machines (saving first for a regular stop). The global stop switch still stops everything.
- **The price multiplier** (basis points, 10000 = 1.00×, from 0.01× to 10×). Every offer passes through
  `krater.providers.pricing.budget_offer` as it arrives, so a job's target and max, the project's hourly cap, the budget
  hold, spend, and the prices members see are all the multiplied price: at 0.2× a machine the provider charges
  $1.00/h costs the budget $0.20/h. The search asks the provider for its own prices, so a job's limit and the transfer
  cap are divided back (rounded up) before they're sent (`offers.shape_query`). A rental keeps the multiplier it was
  rented at (`compute_instances.price_multiplier_bp`), and the hourly correction multiplies the provider's charges by
  it (`charged_microusd` stays what was charged). A provider that takes bids (Vast) stays at 1.00×: its bids, bid
  raises and outbid checks are in its own dollars.
- **Its own transfer price cap**, in place of the global one; blank uses the global cap. It is compared with the
  multiplied price.

- **A machine's fixed price** (`machine_hour_microusd`), for a provider that has one (partner compute, $0.15 by
  default). The price multiplier applies to it. A queued job takes the new price when a pass next looks at it; a
  running one keeps its own.
- **The longest max runtime** a job may ask for (`max_runtime_minutes`): 30 days on partner compute, 7 days elsewhere
  by default, up to 365. Jobs already queued or running keep theirs.

- **Cluster jobs** (`max_cluster_machines`, null: none, and three switches), on a provider that can run them
  ([clusters.md](clusters.md#the-queue)).

The organization's daily and monthly spending caps and the credit reserve count the provider's own prices, since they
protect real money. A provider whose machines nobody bills (`providers.unbilled`: `billed` off, as partner compute, or `funding` `free`)
doesn't count in them at all.
Spend snapshots keep `list_spend_cents` where it differs from the budget estimate, and `compute_halt` reads that.
Project budgets and a job's spend cap count the multiplied price, on every provider.

### Out of credit

Always on. Vast stops every machine of an account with no credit. When a running machine stops without Krater
stopping it, the scheduler asks the provider for the credit (once a pass) before saying why: out of credit, outbid
(interruptible), or stopped by the provider (on demand, which can't be outbid). While the last reading is 0 or less it
asks again every pass, and meanwhile keeps paused machines (no bid raise, no move: a move couldn't rent and would
throw the disk away), asks for them to be started once there is credit (`start_requested_at`, restarting the pause
clock), and holds the queue without searching. A missing reading or a failed check never counts as out.

### Data collected for later

Not used for any decision yet; kept so wait-time forecasts and outbid-adjusted prices can be built on real data:

- `compute_wait_samples`: each wait for a machine (from submit or requeue, by `wait_started_at`, which a halt doesn't
  move), with the shape, the prices and the outcome (`rented`, or `cancelled` at the max wait).
- On each instance, the offer's own GPU price when rented (`market_gpu_microusd`, the minimum bid or `dph_base`)
  against what Krater paid, and how often it was outbid (`outbid_count`).
- `gpu_offer_observations`: at each hourly price sample, the 24 cheapest hosts per model and rental type with their
  machine id and price, kept 60 days. A machine's minimum bid from hour to hour shows how often bids on it rise.
- On each `paused` event, `payload.provider`: what Vast said about the stopped machine (`actual_status`,
  `intended_status`, `cur_state`, `next_state`, `status_msg`), its `min_bid` then against Krater's own bid
  (`min_bid_microusd`, `our_bid_microusd`, `min_bid_above_ours`), also logged by the worker. Vast reports an outbid
  machine and one stopped by its host or by hand the same way (staging, 2026-11-19), so every interruptible pause is
  called outbid. These are the evidence for telling them apart: a pause whose `min_bid` isn't above Krater's bid
  wasn't a higher bid. Check a few real ones before relying on it; Vast may not update an instance's `min_bid`.

## States

Jobs: `queued` → `starting` → `running` ⇄ `paused`, ending `succeeded`, `failed` or `cancelled`. Instances:
`creating` → `provisioning` → `running` ⇄ `paused` → `destroyed`, or `create_failed`. `compute_events` logs every
step for the member and admins.

## Not yet

- The runner: until it exists, the container runs the member's command in a shell that then waits forever (Vast
  restarts a container whose main process exits, and keeps billing). Jobs therefore don't report success yet.
- The spend loop (live estimate into `SpendSnapshot`, the 100% hard stop) and hourly reconciliation with
  `/api/v0/charges`.
- Boxes (SSH, Jupyter, idle stop), the member UI and the CLI.
