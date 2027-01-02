# Partner compute

Partner compute is GPU machines that a partner lets Patchwork use while they are idle. The plan is
[#133](https://github.com/patchworklabsorg/krater/issues/133).

**Name.** Outside Patchwork's private config, it is only ever "Partner compute". Never put a partner's name, host
names, addresses or site details in this repository, in issues, in the public gallery or in grant copy. They go in the
private sites file or in secrets.

## Sites and their codes

A site is one partner's set of machines. Krater knows a site only by its code: `PTN-` and four random digits, for
example `PTN-1234`.

- **Random, not sequential.** A sequential code would show how many partners Patchwork has.
- **Never reused.** A site that ends stays in the sites file with `"ended": true`, so its code is never given out
  again and its agent token stops working.
- **Where it shows.** Admins see the code on jobs, usage records, admin pages, log lines and reports. Members and the
  public see only "Partner compute".
- **Names.** An admin can name a partner on `/admin/compute/partner`. The name is in Krater's database, and only that
  page shows it. Log lines, audit entries and reports have the code only.

To add a site, run:

```sh
uv run python -m krater.partner.sites new /path/to/partner-sites.json
```

It prints a new code, the entry to add to the file, and the site's agent token. The token is shown once. The file
keeps only its sha256. Give the token to the site's agents as a secret.

## The sites file

`KRATER_PARTNER_SITES_FILE` names a private JSON file. The portal reads it to check agent tokens, and the worker reads
it for the windows. Krater reads it again when it changes, so a new window or blackout needs no restart. If the
file is not JSON, Krater keeps the last good file and logs an error. A wrong entry (also one with an unknown key)
affects only its own site: that site keeps its last good entry, or is not live if it has none.

Never list a code or a token twice. If you do, the entry that already had both keeps them, wherever it is in the file,
and the other counts as a wrong entry. When Krater can't tell whose they are, for example after a restart, it uses
neither. So a copied token never gives one site's machines and jobs to another.

```json
{
  "sites": [
    {
      "code": "PTN-1234",
      "token_sha256": "<sha256 of the agent token>",
      "timezone": "America/New_York",
      "windows": [{"days": ["mon", "tue", "wed", "thu", "fri"], "start": "22:00", "end": "07:00"}],
      "blackouts": [{"start": "2027-01-10T18:00:00-05:00", "end": "2027-01-10T23:00:00-05:00"}],
      "busy_source": "private_module:busy",
      "shells": false,
      "ended": false
    }
  ]
}
```

- **`windows`**: when the site's machines are free for Krater, in the site's own time zone. A window starts on each of
  its `days` at `start`, and ends at `end` on the same day, or on the next day when `end` is at or before `start`.
  Windows that touch are one span.
- **`blackouts`**: one-off times when the machines are not free, such as the partner's own scheduled use. Each needs
  a UTC offset. For "until further notice", give an `end` in the year 9999.
- **`busy_source`** (optional): `module:function` of a private Python module on the path of both the worker and the
  portal (the portal reads it for the agent's `stop_by`), for example one that
  reads the partner's own calendar. Krater calls `function(code, start, end)` with UTC datetimes, and the
  function returns `(start, end)` pairs of busy times, with time zones. Krater subtracts them like blackouts and keeps
  each answer for 10 minutes. When the source fails or gives no answer in 15 seconds, Krater uses its last answer for
  up to an hour, and tries again every 10 minutes. After that, or when it never answered, Krater starts nothing at
  that site. Running jobs carry on by the windows, the blackouts and the last busy times known, so fix a broken source
  soon. A call that never returns stays open. After three such calls Krater stops asking, and logs an error every 10
  minutes: correct the source, then restart the portal and the worker.
  Keep the module itself out of this repository.
- **`shells`** (optional, `false`): whether the partner agreed that members open a [shell](shell.md) in their own jobs on
  its machines. It is never one with root or `sudo`.

### A busy source from a file

`krater.partner.busy_file:busy` reads the busy times that something outside Krater writes, for example a timer that reads
the partner's own calendar. Krater then needs no login for that calendar, and it still knows the busy times when it
restarts while the calendar is down. Set `KRATER_PARTNER_BUSY_DIR` to a folder that both the portal and the worker can
read. The writer puts `<code>.json` there for each site, and replaces it in one step (write a new file, then rename it):

```json
{
  "fetched_at": "2027-01-05T12:00:00+00:00",
  "until": "2027-02-03T05:00:00+00:00",
  "busy": [["2027-01-06T22:00:00+00:00", "2027-01-07T02:00:00+00:00"]]
}
```

- **`busy`**: when the site is not free, with any extra time before and after an event already added.
- **`until`**: the end of the period that the writer looked at. After it, the site counts as busy.
- **`fetched_at`**: when the writer read the calendar. 24 hours later the file is too old, and the site counts as busy.
  Krater knows that time in advance, so running jobs save first.

Each time needs a UTC offset. If the file is missing or any part of it is wrong, the source fails, as described above:
Krater uses its last answer for up to an hour, and then starts nothing new there. If it restarts, it has no last answer,
and jobs that already run carry on through busy times. So check the file before each restart, and have the writer leave the last good file in place when it
can't read the calendar.
Mount the folder in a container, not the file: a mounted file stays the old one after a rename.

## Several partners

Every site has its own token, time zone, windows, blackouts and busy source, and its own machines. One site's token
can't see, take, report on or end another site's jobs, also when both sites use the same `machine` id. Offers
follow each machine's own GPU model, count, memory, CUDA version and disk. The price is one for all of them.

**To add a partner**, no code changes:

1. Run the command above, add the entry to the sites file, and give the site's agents their token.
2. Set up each machine and start its agent. A machine appears in Krater on its first poll with a live site's token, and
   waits there: it gets no jobs yet.
3. Approve each machine on `/admin/compute/partner` ("Tokens" below). It gets jobs from then on, while its site is open.

To end a partner, set `"ended": true`. Its token and those of its machines stop working, and its jobs move. Leave the
entry in the file.

**Before a second partner goes live, build a choice of sites per project.** There is none yet. An admin turns on
partner compute for a project as a whole, so every project that already has it may run at a new site too, as soon as
the site's entry is in the file and an admin has approved its first machine. No further step asks anyone. Until that choice exists,
keep one live site: leave a second one out of the sites file, or give it no `windows`, so that it gets no jobs.

**To add a new type of partner** (machines that run Docker, a batch scheduler, a cloud account): register another
provider with its own `ProviderInfo` flags and its own client ([providers.md](providers.md)). `runs_sif`, `ends_on_exit`
and the agent protocol belong to the provider `partner`, not to a site. The new provider can reuse
`krater.partner.sites` and `krater.partner.notional`. A machine with several GPU models is not a new type: its agent
polls as one `machine` for each model.

## The provider

Partner compute is the provider `partner` (`krater.partner`), behind the same seam as Vast and Lambda
([providers.md](providers.md)). It is off until `KRATER_COMPUTE_PROVIDERS` names `partner` and the sites file lists a
live site.

| Flag            | Value | Why                                          |
| --------------- | ----- | -------------------------------------------- |
| `on_demand`     | no    | only inside windows                          |
| `interruptible` | yes   | windows close, and the partner's use comes first |
| `bids`          | no    | no market                                    |
| `stop_start`    | no    | no boxes                                     |
| `self_stop`     | no    | the agent stops its jobs at the window's end |
| `charges`       | no    | Krater's notional record is the spend        |

`ProviderInfo` also sets `funding="credits"`, `billed=False`, `ends_on_exit`, `runs_sif` and `opt_in`.

- **Which projects.** Only projects an admin turns partner compute on for: the project's compute settings must list
  `partner` among its providers (`opt_in`). A project with no list of its own may not use it.
- **Images.** Jobs run only from Apptainer (SIF) images, as one normal user, in the rootless sandbox of
  [#132](https://github.com/patchworklabsorg/krater/issues/132). A job gets internet access only through a relay
  that Krater's operator owns ([relay.md](relay.md)), so a team never sees the site's public address, and the sandbox
  blocks every private, link-local and metadata address ([runner.md](runner.md#the-network-of-a-sandboxed-job)). The
  relay refuses the site's public networks, but only those in its `blocked` list or `blocked_file`. If
  one that the runner knows of isn't there, no job starts.
  **What has run on a real machine.** CI tests the relay and the sandbox on virtual machines without a GPU. On
  staging, real partner machines run the agent, each one passed the escape test
  ([runner.md](runner.md#the-escape-test)) on its own hardware, and Patchwork's own test jobs (December 2026) ran
  from SIFs on the machines' GPUs, with their internet through the relay. Those tests covered two one-GPU jobs at the same
  time, checkpoint uploads, a cancel while a job runs, and PyTorch training on several machines at once
  ([clusters.md](clusters.md)) with its checkpoint copied to another machine.
  **Still untested on a real machine:** the shared folder with a real job, a stop and a resume, the relay away for
  some minutes, and a reboot during a job. A machine takes no job before its own escape test passes, and no team's job
  runs on partner compute before all of those pass.
- **Which images need imports.** Submit refuses a job that names a Docker image while image imports are off: Krater
  must first build a SIF from it ([images.md](images.md#one-image-for-every-provider)). A job on the team's own
  definition file ([definition-files.md](definition-files.md)) needs no imports, but it needs
  `KRATER_COMPUTE_DEFINITION_FILES=true` and the rest of step 3 of [Turning it on](#turning-it-on): the size of
  Krater's storage, the `images` worker, and a version that a reviewer approved and that is built. An uploaded SIF ([sif-uploads.md](sif-uploads.md)) needs image scans, and scans need imports, unless
  `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=true`.
- **Machines.** An offer is a machine whose agent polled in the last 2 minutes, that the partner lets Krater use, with
  enough free GPUs of the job's model, at a site whose window stays open for at least 60 more minutes. A machine runs
  several jobs when it has the GPUs: each job gets its own GPUs (`gpu_indexes`). Its machine id is
  `PTN-1234/<machine key>`. From it, a job's page and `/admin/live` show the site code, to admins only: on the job, and
  beside each event of one of its partner machines. The event's own text, which the team and the API also get, never
  has the code.
- **Moving a job.** A job moves to another machine, and resumes from its last checkpoint, when:
  - the site's window is about to close: from the box sync deadline before the end (30 minutes at most, so less than
    the hour a new job needs), the scheduler asks the runner to upload its checkpoints, then ends the machine
    (`Instance.ends_at`). A project whose box sync deadline is longer gets only these 30 minutes on partner compute;
    its checkpoints must upload in that time;
  - the partner takes the machine back (the agent says `available: false`, or reports the job `interrupted`);
  - the agent stops polling for 5 minutes, or no longer reports the job;
  - no site is live any more (every site ended, or the sites file can't be read when the worker starts);
  - its team or an admin asks for it ([scheduler.md](scheduler.md#moving-a-job-by-hand)). No agent or runner has to be
    updated for that. An agent that doesn't get images in advance has the job wait for its image on the new machine.
- **GPUs and disk.** An ended job's GPUs stay held until the agent's next poll no longer reports it, so a new job never
  shares a GPU with one still stopping. A job the agent hasn't picked up yet counts against
  the machine's free disk.
- **What members see.** Only fixed text about a job's machine, and never the window's times in words. The times of a
  job's events still show roughly when a window ended; Krater accepts that. What the agent says about
  a job (`detail`) may name the partner's hosts or paths, so Krater keeps it on the assignment and in the worker's log.

## Notional value

Partner compute costs Patchwork nothing, but each hour of a machine has a notional value, so a project can't use
unlimited free compute and grant reports can say what it was worth.

- **The rate** (`krater.partner.notional`) is one fixed price for an hour of any machine: $0.15 until an admin sets
  another under **Providers** on `/admin/compute` (decided 2026-12-23; before, it was the GPU model's median price on
  Vast). It is for the machine: a job that uses one of its GPUs pays the same as a job that uses all of them, and jobs
  that share a machine each pay it. Disk and data are free. A machine of a GPU model without price history gets jobs
  too.
- **Each rental stores its rate** on its `compute_instances` row (`gpu_microusd`), as for every provider, so a new
  price doesn't change a running job's or a past month's.
- **Budgets.** The notional spend counts against the project's budget like real spend: Krater holds budget before it
  starts a job and stops the project's jobs at its budget. Because the provider's funding is `credits`, it stays out of
  cash spend (`spend_snapshots.cash_spend_cents`), so Quilt sees no cash for it, and Krater
  takes it out of the budget that Quilt keeps committed (docs/quilt-integration.md).

## The agent

An agent on each partner machine polls `POST /partner/v1/poll` every 30 seconds, or more often when Krater says so
(`poll_seconds`), with its machine's own token in `Authorization: Bearer` ("Tokens" below). Nothing connects into the
partner's network. The site's machines connect to each other for a cluster ([clusters.md](clusters.md)) and, if an admin
turns it on, to pass models and images on ([models.md](models.md#between-the-machines-of-a-site)): then the site must
allow one TCP port between its machines. This section is the contract between Krater and an agent. "The machine agent" below describes the one that we have.

**What a machine must reach.** The agent and the runner need outbound HTTPS and DNS from the machine, and nothing
inbound from outside the site:

- Krater's own host (`KRATER_COMPUTE_RUNNER_URL`): the poll, the runner's download and the runner's API;
- Krater's storage host (`KRATER_S3_PUBLIC_ENDPOINT_URL`): the job's image, inputs, checkpoints and outputs, by
  presigned URL;
- the storage host for jobs' files (`KRATER_COMPUTE_S3_PUBLIC_ENDPOINT_URL`, or `KRATER_COMPUTE_S3_ENDPOINT_URL` without
  it), if they have a store of their own: then inputs, checkpoints and outputs go there. With Cloudflare R2, allow **only
  our account's own host name**, and only for the agent and the runner. Never `*.r2.cloudflarestorage.com` or Cloudflare's
  address ranges: other people's buckets are there too, and a job could send files to them. Jobs get no direct way there;
- the storage host for images (`KRATER_COMPUTE_IMAGE_S3_PUBLIC_ENDPOINT_URL`, or `KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL`
  without it), if images have a store of their own: then the job's image comes from there.

None of these hosts needs a public address. They may be names that only a private network such as Tailscale resolves, as long
as the machine is on it. A presigned URL works only for the host name it was signed for, so the machine must reach
storage by that same name. An agent takes all hosts from Krater's answers as they are, and must not refuse one
because its address is private. What a job itself opens on the internet does not use this path: it goes through the
relay (see "Images" above).

The request:

```json
{
  "machine": "m-7f3a",
  "gpus": [{"name": "NVIDIA GeForce RTX 3090", "memory_mb": 24576}, {"name": "NVIDIA GeForce RTX 3090", "memory_mb": 24576}],
  "cuda": "12.4",
  "disk_free_gb": 380,
  "disk": {"free_gb": 540, "shared_gb": 50, "shared_left_gb": {"<project id>": 18}, "projects_here": ["<project id>"], "images_in_use": ["<sha256>"]},
  "available": true,
  "agent_version": "0.1.0",
  "jobs": [{"id": "<assignment id>", "phase": "running", "detail": null}],
  "clusters": ["<cluster id>"],
  "images": ["<sha256>"],
  "use": {
    "age_seconds": 12.3, "seconds": 60, "cpu_percent": 41.2, "cpu_peak_percent": 88, "cpu_cores": 64,
    "mem_bytes": 1, "mem_total_bytes": 1, "disk_used_bytes": 1, "disk_total_bytes": 1,
    "net_in_bps": 1, "net_out_bps": 1, "net_speed_bps": 125000000,
    "gpus": [{"index": 0, "util": 97, "mem_bytes": 1, "mem_total_bytes": 1, "temp_c": 66, "power_w": 310, "power_limit_w": 350}]
  }
}
```

- `machine` is an opaque id the agent chooses. Never use a host name.
- Every GPU of a machine is one model. A host with two models polls as two machines, each with its own `machine` id,
  its own GPUs and its own share of the free disk: with the whole disk in both, Krater would promise it twice.
- `available` is `true` or `false`. `false` says that the partner needs the machine now. Krater moves every job on it.
- `disk` (from agent 1.4.0) is the disk as it is, in GiB, for Krater to work out what each job needs there ("Disk"
  below). It is left out while the machine takes no new job; `disk_free_gb` is 0 then. Krater drops it as a whole when a
  figure in it is missing or wrong, and goes by `disk_free_gb`, as with an older agent.
- `clusters` (optional, at most 64) are the clusters whose checkpoint copies are on the machine
  ([clusters.md](clusters.md#copies-on-another-machine)). `images` (optional, at most 64) are the sha256 sums of the
  images that are whole on its disk.
- `relays` (optional) is how many servers of the relay the machine's configuration names. Left out: one.
- `fetches_models` (optional) is `true` when the agent can download a model in advance and gives jobs shared folders.
- `shares_models` (optional) is `true` when the agent can pass models on to the site's other machines, and from 1.9.0 images. Once the answer has
  `share`, the agent listens on that TCP port and says how in `share`: `port`, `cert` (its certificate's sha256), `key` (for
  tickets), its private `addresses` as for clusters, and the ids of its `files` (an image has the sha256 of `image/<its sha256>`), of those that are `coming`, and of the `idle` ones, which no job uses and it can delete. Krater
  shows the key and the addresses nowhere.
- `loan` (optional) says where a machine is that Krater can lend to staging (["Shared with staging"](#shared-with-staging)):
  `home`, `leaving` (its own jobs still save), `lent` or `returning`. Only at `home` can it be `available`.
- `use` (optional) is what the machine itself does now (["The machine's own use"](#the-machines-own-use)). Any figure can
  be missing, and one that can't be true is dropped. It never fails a poll.
- A site registers 256 machines at most, with those that wait for an admin.
- A job's `phase` is `starting`, `running`, `exited` (its process ended) or `interrupted` (the partner took
  it back, or the agent couldn't start it).
  The last two are final: Krater ignores a later `starting` or `running` for the same job.
- Report a job until all its processes are gone, also after `stop` and after `exited`: its GPUs stay held until the
  first poll without it. An agent that stops reporting a job too soon lets another job start on the same GPUs.
- When two polls in a row leave out a job that the agent has reported, 60 seconds or more after its last report, Krater
  counts the job as lost: it ends it and queues it again. So the agent keeps its list of jobs on disk, and reads it
  before the first poll after a restart. If the agent reports a lost job after all, Krater answers `stop` and holds its
  GPUs again until a poll leaves it out. A new job for those GPUs comes in an answer only after that.
- A job that was `running` stays running for Krater, also when the agent says `starting` again. The same goes for a
  job whose runner has reported to Krater: the machine's word never holds off a job's runtime or spend cap.

The answer:

```json
{
  "poll_seconds": 30,
  "stop_by": "2027-01-05T12:00:00+00:00",
  "jobs": [{"id": "...", "label": "krater-prod-...", "project": "<project id>", "gpu_indexes": [0], "disk_gb": 32, "image": "...", "bootstrap": "...", "box": false, "cluster": null, "env": {"KRATER_JOB_TOKEN": "..."}, "runner_sha256": "<sha256>", "sif": {"sha256": "<sha256>", "bytes": 7340032000, "url": "https://...", "url_expires_at": "2027-01-05T04:05:00+00:00"}}],
  "stop": ["<assignment id>"],
  "forget_clusters": ["<cluster id>"],
  "prefetch": [{"sha256": "<sha256>", "bytes": 7340032000, "url": "https://..."}],
  "prefetch_model": {"id": "<model id>", "project": "<project id>", "manifest": "https://...", "files": {"model.safetensors": "https://..."}}
}
```

- `poll_seconds` is when to poll next: after 10 seconds with a free GPU, so that a job starts soon, 5 while one of the
  machine's jobs ends or a cluster gets its machines, and 30 otherwise.
- `jobs` is the work Krater gives the machine now. `env` holds the runner's token. It comes with every answer until
  the agent first reports the job, and then Krater drops its copy.
  The same job comes back in each answer until it ends: start a job only once, by its `id`.
- `gpu_indexes` are positions in the `gpus` list of the same machine's poll, from 0. They are not the driver's GPU
  numbers: the agent maps each position to a physical GPU by its UUID, and keeps the order of `gpus` between polls.
- `project` is the id of the job's project. The agent gives a job the shared folder of that project only.
- `cluster` is the id of the job's cluster, or `null` for a job on one machine. The agent gives the job's runner that
  cluster's folder for checkpoint copies.
- `forget_clusters` are those of the reported `clusters` that are over, or that Krater doesn't know. Their copies can
  go.
- `prefetch` are images that a job may soon need here (["The job's image"](#the-jobs-image)).
- `relays`, here and in each job, is the order of the relay's servers by number, the first being 0. `null`, or left out:
  only the first ("More than one server for the relay" below).
- `prefetch_model` is a model that a waiting job of `project` will probably need here, or `null`. The agent puts its
  large files into that project's shared folder ([models.md](models.md#while-a-job-waits)). The links last an hour.
- `share` is `{"port": 21099}` while the machine should pass models and images on to the site's others, or `null`: then it closes
  the port.
- `models` in a job are the files of its public model that may be in the machine's store. An older agent ignores it.
- `forget_files` are ids of `idle` files that other machines of the site have too ([models.md](models.md#stored-once)). The
  agent deletes them, unless a job uses one by now.
- `lend` is `true` while the machine should be lent to staging. Jobs that are on it save and move first. An answer without
  it takes the machine back. Without any answer a loan ends after an hour.
- `stop` lists jobs the agent reported that it must stop: jobs Krater ended, jobs the agent said `exited` or
  `interrupted`, and every job when it said `available: false`. Stop them before starting new `jobs`.
- `stop_by` is when the site's window closes, or now while it is closed. The agent stops its jobs by then, also when it
  can't reach Krater. While Krater can't read the site's busy source, it is at most 30 minutes ahead and moves on with
  each poll. So start to stop jobs only shortly before it.

### Tokens

Each machine has a token of its own, which works for that machine only. The site's token only lets an agent ask for one.
So nobody can act as another machine, or get its jobs and their secrets, with the site's token or with one machine's.

The agent makes the token (32 random bytes as 64 hex digits) and keeps it on its disk first. Then it asks: `POST
/partner/v1/token` with the site's token in `Authorization: Bearer`, and a poll's body with one more field,
`token_sha256`. Krater never sends a token and stores only the sha256. An answer that gets lost does no harm: the agent
asks again with the same one. The answer is `{"state": "..."}`:

| State | Meaning | What the agent does |
| --- | --- | --- |
| `assigned` | the token works from now on, and the site's no longer does for this machine | polls with it, in the same turn |
| `waiting` | an admin must approve it | polls with the site's token, and gets no jobs. It asks again before each poll |
| `cancelled` | an admin cancelled this very token | makes another one and asks again |
| `taken` | Krater knows the machine with another token | says so in the journal. An admin must cancel the other one |

A poll with a token that isn't the machine's gets a 403. The agent then asks at once and doesn't wait for its next turn
(its polls go on after 30 seconds, then 1, 2 and 4 minutes, then every 5):
after 5 minutes without a poll a machine loses its jobs. A 404 to the question is a Krater from before these tokens, and
the agent polls with the site's.

**A machine that Krater knew before** gets its token by itself: at the first question of its agent, with no admin, and
its jobs go on. Until its agent is updated (version 1.2.0) it goes on with the site's token. During that time whoever
has the site's token can still act as that machine, and could also ask for its token first. The real agent would then
say `taken` in its journal, and the machine would lose its jobs. `/admin/compute/partner` counts the machines that still
use the site's token. **The protection is complete when it counts none.**

**A new machine** waits on `/admin/compute/partner` with the fingerprint of its token: the first 16 digits of the
sha256. The agent writes the same fingerprint to the machine's journal (`journalctl -u krater-agent | grep
fingerprint`). Compare the two before you approve it. If they differ, somebody else asks in that machine's name.

**To cancel one machine's token**, use the same page. The machine gets no more jobs, and its running ones move. Its
agent asks with a new token, which waits for an admin, also on a machine that got its first one by itself. "Site's token
refused" on the page says when somebody last used the site's token for a machine that has its own. It leaves out the
first minute after an approval, when the machine's agent may not have heard of it yet. Each decision needs a reason and
writes an `AuditEvent`. No token or sha256 is in an audit event or a log line.

**Deploy Krater first, then update the agents.** Each works with the older other one. If Krater goes back to a release
without machine tokens, the agents go back to the site's by themselves, and to their own when Krater is updated again.

### The job's image

A partner machine runs a job from one SIF file, which Krater builds and keeps in its private compute bucket
([images.md](images.md#one-image-for-every-provider)). Each poll answer names it in `sif`:

- `sha256` and `bytes` describe exactly the stored file. The agent checks both before every run, also for a file it
  already has, and may keep files between jobs by their `sha256`.
- `url` is a presigned link that reads this one file. Krater makes a new one for each answer until the agent reports
  the job `running` or the job's runner reports to Krater, and then sends `null`. It works for 5 minutes
  (`url_expires_at`). A download that has started goes on after that; one that broke off continues with the link from
  the latest answer.
- Whoever has the link can read a private image until it expires. Krater never stores or logs it, and the agent must
  not either. Only the machine that has the live job gets it, and those named in advance (below). No storage key ever
  goes to a machine.
- **In advance.** Up to two machines that would replace one of a running cluster, the machine that a job moves to, and one
  machine for a queued job ([clusters.md](clusters.md#the-image-in-advance)) also get the image, before they have the job: `prefetch` names its
  `sha256`, `bytes` and a `url` that works for 5 minutes. Krater sends it only while the machine is available, its
  site's window is open and its poll reported `images` without this one, with a new link each time. On the machine only
  the agent's own account can read the file, and it goes like any other image that no job needs.
- **From another machine.** While the site's machines pass files on, the agent first asks `POST /partner/v1/source` with
  `{"image": "<sha256>", "failed": []}`. The answer names a machine that has the image, or `{"from": null}` for the link
  ([models.md](models.md#images)). `failed` are machines that it can't have it from.
- **An older agent** reports no `images` and no `clusters`, and ignores the fields that it doesn't know. So it gets no
  image in advance and keeps no checkpoint copies. Its cluster jobs still run, and can get copies from other machines.
- `sif` is `null` when Krater has no SIF for the job. The agent then reports `interrupted`.
- `runner_sha256` is the checksum of the runner that Krater serves now, which the agent gets from its own `krater_url`.
  A deploy during the download changes it. So the agent gets the runner after the image, just before the job starts,
  and checks it against the latest answer. If they differ, it polls again and gets the runner again.

**Time to download.** The agent reports `starting` while it downloads, and the member sees "Downloading the image."
A machine then has 3 hours from the assignment until the job runs (`ProviderInfo.fetch_limit`), not the usual 30
minutes. After that Krater queues the job once more, and fails it when the second download is also too slow. An attempt
that ran starts this count again. Neither the job's runtime nor its notional cost starts before it runs, but it holds
its budget. A machine that stops polling is still lost after 5 minutes, and the end of the site's window still wins.

- **A slow machine comes last.** For 6 hours after a download that was too slow, every job prefers another site, then
  another machine of that site. It still gets the slow machine when nothing else is free.
- **Other endings before the start.** Krater fails a job after 4 attempts in a row (`MAX_UNSTARTED_ENDS`) that ended
  after the agent had reported the job but before the runner started: the window closed, the partner took the machine
  back, the machine gave the job back or lost it, the download was too slow or the runner didn't start. The job's
  reason names the last one. An attempt that the agent never reported doesn't count, nor one that ended because the
  machine's disk was full, and an attempt that ran starts the count again.

## The machine agent

`krater-runner agent` is the service on a partner's machine (`runner/agent.go`). It is the same program as the runner,
and the same for every partner: only the configuration differs. For each job it gets the image, then the runner that
Krater serves now, makes a job folder and a cgroup, and starts `krater-runner sif-job` there
([runner.md](runner.md#on-a-provider-that-runs-sif-files)).

**The sandbox comes first.** The agent runs the escape test ([runner.md](runner.md#the-escape-test)) when it starts,
with the settings that a job gets. Until the test passes, the machine is not available to Krater. After a job whose
sandbox failed its check, a test that began after that must pass. No setting skips it. After a failure the next test is
an hour later, or when the service starts again.

A test that fails beside running jobs makes the machine unavailable, and Krater stops those jobs. Only these results
don't, because they say nothing about the sandbox: the relay or the echo address doesn't answer; all attempts failed, but
the internet didn't answer the job; the test's files couldn't be prepared; the test took longer than 15 minutes and had
found nothing so far. The agent then tries again, after 1 minute (relay, internet) or 10. Every other result counts as a
hole.

**For [shells](shell.md)** in its jobs a machine needs a second test, from agent 1.8.0 on: the same one, in the sandbox of
a job that can have one, with a shell open. It runs once after the first one passed, on a free GPU, and no new job comes in that
minute. Its result is `shell_proven` in each report. If it finds a hole, the machine's jobs have no shell until the
agent starts again. Before it passed, jobs come all the same, without one. The first test then runs again at once, and no new job comes before it passed: the hole may be there
without a shell too.

**The account.** The agent refuses to start, and to start a job, as root or when its process has any group besides the
account's own. The service also checks the account as root before each start ("Setting up a machine").

**When it stops jobs.** In each case a job gets 3.5 minutes to save, and then its processes are ended:

- Krater asks for it, or the time in `stop_by` comes. The agent keeps the last `stop_by`, so this also works when
  Krater can't be reached;
- someone makes the file `/var/lib/krater-agent/pause`. The machine takes no jobs until the file is gone;
- `pause_when_in_use` is on and a person is logged in at the machine's own screen. Remote sessions don't count;
- the service stops. The agent then tells Krater, so the jobs move at once.

**Each job starts once.** The agent writes down each id before it starts the job and never starts that id again. When the
agent starts again after a crash or a reboot, it ends what is left of the old jobs and reports them as `interrupted`. A
job stays in the reports until all its processes are gone.

**Without the relay.** When the relay doesn't answer, a machine without jobs is not available. A machine with jobs
reports no free disk, so it gets no new ones, and those that run go on. Only a passed escape test that began after that
ends this. The agent
tries one each minute, with a GPU that is free and that GPU's place at the relay. While every GPU has a job, it waits.

**More than one server for the relay.** The relay may run on up to four servers, so that one that stops doesn't take the
internet from the jobs, or so that jobs share more than one line. All are the same relay: the same private key, places
(`peers`) and blocked networks. An agent from 1.3.0 can use them, and only when both of these are done:

- the machine's configuration names the others in `relay.more_endpoints`. Update the agent first: an older one doesn't
  know that field, and doesn't start with it;
- an admin enters a share for each server under "Share of jobs per relay server" on `/admin/compute`, in the order of
  the configuration. `70, 30` sends 70% of the new jobs over the first server. With `0, 100` all jobs use the second and
  the first is the backup. Blank, the default: every job uses the first server and no other.

A server gets jobs from a machine only after the escape test has passed over that server alone. The machine takes no new
jobs during that test, and those that run go on. If one fails, no job there uses it, and the machine tests it again
after 10 minutes (no answer) or an hour (a hole). A job says hello to every server before it starts, and leaves out one
that doesn't answer or doesn't refuse the site's networks. If its server stops answering later, the job goes over to
the next after about half a minute. Its address on the internet changes then, so connections that were open end, and
the job's log says so.

**When the agent is too old.** Krater stores and shows `agent_version`, and compares it with nothing. If Krater's
runner can't read what this agent writes for it, the runner ends before anything starts (exit code 74). The agent
gives that job back with "the machine's agent and Krater's runner don't fit together" and says so in the journal. The
machine then gets no new jobs, in the same way as without the relay. This ends when Krater has another runner (the agent
looks every 10 minutes) or when the agent starts again, normally after an update.

**When a job can't be prepared.** If the runner ends before the start for another reason (exit code 125), for example a
disk that is full for a moment, the job goes back as `interrupted`. The machine then reports no free disk for 10 minutes,
after the next such job in a row for 20, then 40, then 60. So a job can't use up its attempts here in a few minutes.

**Disk.** An agent from 1.4.0 reports the figures as they are (`disk` in the poll), and Krater works out what a job needs
on that machine (`Room` in `krater/partner/room.py`):

- **`free_gb`** is the free disk, the images that no job needs and, from 1.5.0, the public models that none uses, less `reserve_disk_gb` and all that the jobs here may
  still need: their disk (from 1.5.2 without what they have written already), the checkpoint copies of their clusters, images on their way, and what their projects' shared
  folders may still grow by.
- **A job needs** its own disk, its image, and what its project's shared folder may still grow by. `shared_left_gb` has
  that by project, and a project that isn't there needs all of `shared_gb`. A project with a job here
  (`projects_here`) needs nothing more: its folder is off `free_gb` already.
- **The image** needs no room if a job here uses it (`images_in_use`). One that is only stored needs its room: it counts
  as free, and the job keeps it from being removed. An image of unknown size counts as 30 GB.
- **Jobs that the agent hasn't reported yet** need their part of `free_gb` too. Two of one project count its folder once,
  and two with one image count that once. What a folder holds already counts only for the job that is being placed:
  every job before it takes all of `shared_gb`, since it may delete the files and write them again.

The agent checks each job that comes by the same rule (`Agent.spare`), in the order in which Krater names them: the first
gets the room, and one that doesn't fit goes back at once. Before a job starts, the agent counts the folders again,
and removes images that no job needs until everything is free that the jobs here may still write.

The agent counts what the running jobs have written once a minute. A job may delete files and write them again, so what
gets free after the count is taken off it, and the count is dropped when a job or a download ends. Until the next one, all
of each job's disk is off `free_gb`. So it can be too low for a minute, never too high.

The agent counts a shared folder when its last job or download has ended, which can take a minute. While a job is here
or a model comes, and until it is counted, the folder needs all of `shared_gb`. So a second job of a project beside
another is still counted with too much, never with too little. If a download begins between a report and the job that
comes for it, the agent can give the job back; that uses up none of its tries.

A job's own disk includes its [model](models.md), also when it is kept outside the job's folder. From 1.5.0 a public model
is in the machine's store. There it counts once: as free while no job uses it, and as part of the disk of the job that
does. So the store never makes a job need more disk, and the shared folder has all of its room for other files. Krater
names the files of a job's model (`models` in the job), and the agent keeps those when it makes room for that job.

A project's own models are kept in its shared folder, and an older agent keeps all models there. A machine that can't
keep one puts it into the job's own folder. The runner ends a job whose folder, with the files that it uses of the store,
is over the disk that it asked for.

**An older agent** reports only `disk_free_gb`: the same free disk, less `shared_gb` and room for an image (30 GB) for each
free GPU, or half of what is left before the images where that is more. A job on several GPUs has one image. So Krater
gives it back the 30 GB that the agent took off for each of its other GPUs (`usable_disk_gb`), and never counts more than
the agent then accepts. A machine that reports 0 takes no new job, whatever its GPUs.

A waiting job's page says how many machines lack only the disk ("2 more are online but have too little free disk (64 GB
needed)."), and admins see there which ones. `/admin/compute/partner` shows for each machine the disk that a new job can
have, on all its free GPUs and on one.

When a machine gives a job back because its disk is full, it gets no job that needs as much disk for 10 minutes. That
isn't one of the job's 4 attempts before the start (`MAX_UNSTARTED_ENDS`).

Free disk that a machine with 2 GPUs needs for a job on both, in GiB, with a `reserve_disk_gb` of 20, a `shared_gb` of 50
and an image of 2 GB. "Model there" is a project whose shared folder holds 32 GB already. With 1.5.0 the same holds for a public model of 32 GB
in the machine's store, for any project:

| Disk that the job asks for | Before December 2026 | Older agent | Agent 1.4.0 | Agent 1.4.0, model there |
| --- | --- | --- | --- | --- |
| 16 | 152 | 152 | 88 | 56 |
| 32 | 184 | 182 | 104 | 72 |
| 64 | 244 | 214 | 136 | 104 |
| 100 | 280 | 250 | 172 | 140 |
| 200 | 380 | 350 | 272 | 240 |

**Configuration** (`/etc/krater-agent/config.json`). The agent refuses to start with a field that it doesn't know.

| Field | Default | Meaning |
| --- | --- | --- |
| `krater_url` | | Krater's https address (`KRATER_COMPUTE_RUNNER_URL`) |
| `site_networks` | | networks of the site that jobs must not reach, and that the machine has no route to: first the public address that the internet sees. The field must be there; `[]` says that there are none. The relay must refuse the public ones, and those that the machine has routes to, else the machine takes no job ([relay.md](relay.md)). Private networks are blocked in any case |
| `relay` | | `endpoint` (host:port) and `public_key` of the relay, and `addresses`: this machine's places there, one for each GPU. `more_endpoints`: other servers of the same relay, normally none ("More than one server for the relay" above). From the relay's operator ([relay.md](relay.md)). The agent doesn't start with one in 198.19.0.0/24: the machines of a [cluster](clusters.md#the-network) use those |
| `echo_url` | | an https address that answers with the caller's address. The escape test uses it to see that the internet doesn't see the site's address |
| `resolvers` | 1.1.1.1, 8.8.8.8 | name servers for jobs |
| `gpus` | all | UUIDs of the GPUs that Krater may use (`nvidia-smi -L`) |
| `reserve_memory_gb`, `reserve_cpus`, `reserve_disk_gb` | 8, 1, 20 | left for the machine itself. Jobs share the rest by their number of GPUs |
| `processes_per_gpu` | 4096 | the most processes of a job, for each of its GPUs |
| `image_cache_gb` | 100 | images kept between jobs. Those that were not used for the longest time go first |
| `pause_when_in_use` | false | see above |
| `shared_gb` | 0 | how much each project may keep on the machine between its jobs, see below. 0: nothing |
| `shared_keep_days` | 14 | after so many days without a job, a project's files go |

No field makes the sandbox weaker. The site's token is in a file of its own that only root can read. systemd gives it to
the service. Each machine's own token is in `tokens` in the agent's folder, which only the agent's account can read. No
token is ever in an argument, the environment or the log. If the file is lost, the agent makes a new token, and an admin
must cancel the old one and approve that. If the file is there and can't be read, the agent doesn't start.

**GPUs.** The GPUs of one model are one machine for Krater. A host with two models reports two machines, and the free
disk is split between them. The agent keeps the order of the GPUs in `machines.json`, because Krater names a GPU by its
position. If a GPU stops answering, the machine is not available until it is back. A driver that hangs counts the same,
and polls and stops go on without it.

### Before a job is queued

`krater.partner.fit` counts the machines that can run a job and says what keeps the others out, before it is queued
(`krater.services.machine_fit`). It makes the scheduler's own search (`offers.shape_query`) and asks the scheduler's own
functions which machines can take the job now, so the two can't disagree. Each other machine has one reason:

| `fit` in the API | Meaning | Can run it as it is |
| --- | --- | --- |
| `ready` | free now | yes |
| `busy` | its GPUs are taken, or the jobs there have the disk, or production may take it back from staging | later |
| `resting` | the partner uses it, its hours are over, it is lent for a fixed time, or a job failed there a short while ago | later |
| `disk` | nothing runs there, and its disk is too small | no |
| `closed` | it says that it takes no new jobs, or it gets no cluster work until an admin says so | no |
| `offline` | silent for over 2 minutes. After 7 days it isn't counted at all | no |
| `unsuited` | not the GPUs, their memory or the CUDA version | no |

- **A cluster** never runs across sites, so the counts are those of the one site that serves it best. The text doesn't say
  so to the team.
- **Too few.** When fewer machines can run it, now or later, than it needs (`can_start` is false), the web form asks for a
  tick (`TooFewMachines`). The API never asks: it queues the job and says so in `fit`.
- **A smaller disk** is suggested only when the same count, made again with it, is higher (for a cluster: high enough),
  and when it holds the job's model, inputs and checkpoints with 10 GB to spare, and its image. A machine that lately had no room for a job
  is left out: how much would fit there isn't known.
- **What it can't see:** the jobs ahead in the queue, and machines that are kept free for a cluster.
- A page shows the names of machines to admins only. The API has only the counts, for everybody.

### Checkpoint copies and images in advance

For a cluster's job the agent makes a folder for the cluster, in `/var/lib/krater-agent/clusters`, which the job's
runner writes to and no sandbox has. It outlives the job, so that the cluster finds its files when it goes on
([clusters.md](clusters.md#copies-on-another-machine)). The agent removes it when Krater says that the cluster is over
and no job of it runs here, or after 14 days without a job of it. The copies may take as much as the job's disk, but
only what is free beside all that the jobs here may still need. The cluster's next job on the machine still fits then:
it needs what this one gives back when it ends. It also downloads the images in `prefetch`
([clusters.md](clusters.md#the-image-in-advance)) and, from 1.3.0, the model in `prefetch_model`. None has a setting.

### The machine's own use

The agent measures the whole machine from outside the jobs: CPU, memory, the disk of its own folder, the physical network
cards together, and each GPU it offers. It looks every 15 s in the background, so a driver that hangs delays no poll, and
each poll has the mean of the last minute (`use`). Rates are bytes per second, and `net_speed_bps` is the speed of the
fastest card that is up.

- **Nothing of the partner's own use.** While the partner uses the machine, and outside the site's hours, the agent
  measures nothing, sends nothing and forgets what it had. Krater drops the newest figures then, and would keep none that
  came. It goes by the same signs as for jobs: use that the agent can't see is counted.
- **No names.** No network card, address, host, process or user is in it.
- **Who sees it.** Admins, on `/admin/compute/partner` and each machine's own page there, with charts of the last 24
  hours. Krater keeps one reading per 5 minutes (`partner_machine_metrics`, `krater/compute/machine_use.py`) for as long
  as [jobs' metrics](runner.md#machine-use-metrics). Nothing is billed, stopped or scheduled by it.

An agent before 1.1.0 sends no `use`.

### Shared files

With `shared_gb`, each project has a folder on the machine that outlives its jobs, at `/krater-shared` in the sandbox. A
job sees the folder of its own project only. The limit holds for all jobs of the project together. When the folder is full
or can't be counted, the runner gives the jobs back. The third time in a row ends a job as failed
([runner.md](runner.md#shared-files)). `$KRATER_SHARED_GB` tells jobs the limit. The agent measures the folder after each job. If it is over the
limit, the agent empties it when no job of the project has it. Until then, the project's next job on this machine waits
as `starting`, with its GPUs. It is not given back, because Krater would count that as an attempt that didn't start. A
folder that no job used for `shared_keep_days` days is removed too, and the log says so. That also goes for old folders
after `shared_gb` was set to 0.

**It is a cache.** Krater may empty it at any time when no job of the project uses it, and a file that is only there is
then lost. A job keeps its results in `$KRATER_OUTPUT_DIR` and its progress in `$KRATER_CHECKPOINT_DIR`.

**Krater keeps files there too**, in `.krater`: models, and inputs of 64 MB and more ([models.md](models.md)). It fills the
folder to at most 80% of the limit. When jobs fill it to 90%, the runner removes kept files that no job uses, those unused
for longest first.

The folders are in `/var/lib/krater-agent/shared`. A folder that several machines share over a network isn't supported,
because a job could read there which server it is from. All of the agent's files are in `/var/lib/krater-agent`: to use
another disk, mount it there.

## Setting up a machine

`runner/setup-machine.sh` prepares a machine. The site's admin runs it as root, once, and again for each update. It
needs Ubuntu 24.04, the NVIDIA driver, and the runner's program with its SHA-256.

```bash
sudo bash setup-machine.sh install --runner krater-runner --sha256 <sum> --config config.json --token token
```

It says what it will change and asks first. It installs Apptainer (one version, checked by its SHA-256),
`wireguard-tools`, `nftables` and `iproute2`. It makes the account `krater-agent`, an AppArmor profile that lets the
service make user namespaces, and the service. It changes no firewall and opens no port (the agent opens one on
private addresses while an admin has model sharing on), gives nobody `sudo` rights and
mounts nothing. A second run with the same files changes nothing.

**The AppArmor profile is not only for the service.** Ubuntu 24.04 lets only programs with a profile for it make user
namespaces. On a machine with Ubuntu's default settings, any local user can enter this profile (`aa-exec -p krater-agent`)
and then make user namespaces. That gives such a user more of the kernel to attack. On a machine with local users that the
site doesn't trust, decide about that first. The script says so before it asks.

The service uses the machine's own name servers, from the file behind `/etc/resolv.conf`. The script stops if there are
none. After a change from or to systemd-resolved, run the script again. On a machine without systemd-resolved, restart the
service after its name servers change (`sudo systemctl restart krater-agent`): it keeps the file that it started with. The
script's checks run with the service's own account and
view of the machine, and look up the hosts of `krater_url`, `echo_url` and the relay.

At the end it shows:

- the networks that the machine has routes to. Compare them with the site's networks, and add those that are missing to
  `site_networks`, with the public address that the internet sees. Give the public ones to the relay's operator, in
  private: they must be in the relay's `blocked_file` before the machine takes a job;
- the GPUs that the agent found;
- the machine's public keys for the relay. Send them to the relay's operator. The private keys stay on the machine.

It doesn't start the service. When the relay knows the keys:

```bash
sudo systemctl start krater-agent
journalctl -fu krater-agent -u krater-agent-account   # "the sandbox holds: this machine takes jobs"
```

### The account that jobs run as

Leave `--user` out: the script then makes the account `krater-agent`, with no password, no shell, no `sudo` rights and no
group besides its own. It owns nothing but the agent's folder, `/var/lib/krater-agent`.

`--user` can name another account, but the script refuses, before it changes anything:

- root, and a person's account (a user id from 1000 with a login shell);
- a member of `sudo`, `admin`, `wheel`, `adm`, `root`, `docker`, `lxd`, `incus`, `libvirt`, `kvm`, `disk`, `shadow` or
  `systemd-journal`, and of any other group besides its own;
- an account with any `sudo` rule, or when its rules can't be read.

No option skips this. The service `krater-agent-account` makes the same check as root before each start of the agent. If
somebody gives the account such rights later, the agent doesn't start again, and `journalctl -u krater-agent-account`
says why. An update of a machine that was set up with such an account stops too. Run `remove --purge` there, then
install without `--user`.

**What this means for the person who installs.** That person needs `sudo` for the script, and jobs get nothing of it. A
job doesn't run as that person. It doesn't see their home folder, SSH keys or `sudo` session, and copies of `sudo`, `su`
or `pkexec` in its image give it no rights.

**What stays open.** All jobs use the machine's kernel, and Apptainer starts them. With a fault in one of these, a job
could get out of the sandbox. It would then have the rights of the account `krater-agent`, which owns nothing but the
agent's folder. It could read and change that folder, with the relay keys and the files of other jobs, take the
machine's own token and the site's from the agent, use the GPUs, and read what every local user can read, also in home folders that are open to
everyone. With the tokens it could act as this
machine until an admin cancels its token, and ask for others that no admin approved. It could not get the jobs of another
machine that has its own token. It would not have the rights of the person who installed it, or root. A second fault, or a fault in the kernel
that gives root directly, would give it more. Keep the machine's kernel up to date.

### Daily work

- **To pause**: `sudo touch /var/lib/krater-agent/pause`. Remove the file to go on.
- **To update**: nothing to do where updates are on ([below](#updates-without-a-person)). Elsewhere, run the script with
  the new program, then `sudo systemctl restart krater-agent`. Jobs save and move to another machine. The runner itself needs no update here: the agent gets it from Krater for each job. When the
  agent is too old for that runner, the machine takes no jobs, and the journal says so.
- **To remove**: `sudo bash setup-machine.sh remove`, with `--purge` also the agent's folder. The packages and the
  account stay, and the script lists them. If a disk is mounted at the agent's folder, `--purge` empties it, and the
  folder stays.

`runner/test-setup.sh` proves this on a virtual machine: accounts that are refused, install, a second run,
jobs, a job that tries to become root, a pause, a crash, an update and a reboot. `runner/test-update.sh` proves the updates
without a person.

### Updates without a person

`setup-machine.sh install ... --updates on` lets a machine update its agent. It is off until a person turns it on, and a
later run of the script keeps the choice (`--updates off` ends it). About once an hour, each machine at its own minute,
`krater-agent-update` asks Krater which agent it serves (`GET /runner/v1/agent`). If the version differs from the
installed one, also after a revert, it:

1. waits until no job and no program on the GPUs is there, but at most 12 hours. After that the jobs save and move;
2. gets the program and checks its SHA-256, puts it in place and restarts the agent;
3. waits up to 20 minutes for the escape test. If the test finds a hole, it puts the old program back and doesn't try
   that program again, unless the old agent's test had failed too. If there is no result, for example because the relay is away, it puts the old one back and tries again
   after 6 hours.

It does nothing while the machine is paused, a person uses it (`pause_when_in_use`) or the agent is stopped. To see what it did: `journalctl -u krater-agent-update`.
`/admin/compute/partner` shows each machine's version.

**What it can't change.** Only the agent's program comes in this way, and that runs as `krater-agent`, like the runner that
every job already gets from Krater. A release with a changed `setup-machine.sh` is not installed: a person must run the new
script, and the journal says so.

**What decides that a program may go out is the review.** Both the runner and the agent come from the Krater
in the machine's `krater_url`, and each deploy there reaches the machines without another question: the runner with the next
job, the agent when `agentVersion` in `runner/agent.go` changes. Staging deploys each merge to `main`; production deploys
what the branch `production` has. So `.github/CODEOWNERS` names who must approve a change to that code. Raise `agentVersion` in
each change that installed agents need.

## Shared with staging

A machine works for production's Krater, and production can lend it to staging's. Two agents are on it then, and only one
of them works at a time.

**Why two agents.** The runner that a Krater serves runs outside the jobs' sandbox, with the agent's account. That
account can read the machine's tokens, its keys for the relay and the files of all projects. Staging deploys each merge to `main`
at once. With one agent for both, each merge could read production's secrets. So never change `krater_url` on a machine
that has worked for production: the other Krater's runner could read what is left there.

**What is apart.** `setup-machine.sh install --staging` adds the service `krater-agent-staging`, with an account, a folder,
a configuration, a token, relay keys, a program and updates of its own. Neither account can read the other's files. The
kernel, the GPU driver and Apptainer are the same for both, so a fault in one of these could let a job of staging's reach
production's files.

**Who starts it.** Only the service `krater-agent-share`, which runs as root. Production's agent asks it in a file, and
each ask has a new id. The answer has the same id, and `home` means that no process of staging's is left. Production's
agent takes no job before it has that answer to its last ask.

**When a loan ends**, staging's agent has 3.5 minutes to save its jobs, and after 5.5 minutes systemd ends all that is
left. That needs nothing from staging's Krater or its agent. Then the helper removes staging's images, models and shared
files, so that production has its disk back. The token, the keys and the list of jobs stay. A loan also ends when
production's agent stops or doesn't renew its ask for 2.5 minutes, and when the helper stops.

**The agent asks for a loan** when production's Krater says `lend`, and only once no job, download or escape test of its own is
left. It asks for the machine back when Krater does, when Krater didn't answer for an hour, 7 minutes before the site's
window ends, and at once when the partner pauses or uses the machine. So the partner needs to pause only production's
agent. After each start it asks for the machine back first. An agent before 1.7.0 can't lend.

**An admin releases a machine** on production's `/admin/compute/partner`, for 1 to 168 hours and with a reason, and can
take it back there at any time (`krater.partner.loans`). Only a machine whose agent says `loan` has the form.

- From then on the machine gets no job here. If jobs run on it, the admin must tick a box to stop them. They save their
  checkpoints and go back in the queue, as when a site's window closes, and the machine goes when the last one is
  gone: within 15 minutes.
- "Keep it there, even if a job waits for it here" makes it a forced loan (`lend_kind` is `forced`, not `admin`). Only
  its end, an admin, the site's window or the partner ends that one.
- Without that box, production takes the machine back when a job waits for it, as described next. The audit log has it.
- Members never read that a machine went to staging, only that it is needed elsewhere. A release never counts as a failed
  start of their job. On staging the return of a machine does: a job there fails when four machines in a row go back
  while it still downloads its image.
- Both steps are in the audit log. Hours on staging are in staging's own records, not in production's.

**Krater lends by itself** when an admin sets "Idle machines to lend to staging" on `/admin/compute` (blank: off). The
field is there once a machine's agent says `loan`. Once a pass, the scheduler (`Scheduler._balance_loans`):

- lends machines that had no job for 30 minutes, up to that number, counting those that an admin released. It lends none
  while a job waits for a machine, or with less than two hours left of the site's window.
- keeps "Free machines to keep here" (blank: 2). When fewer are free, it takes some back.
- takes a machine back when a job waits for nothing but a machine, one for as many jobs as fit on it. A job on several
  machines gets lent ones before Krater stops any smaller job for it, and only once the rest are free within 10 minutes.
- lends no machine that is held for a job that a person moves ([scheduler.md](scheduler.md) "Moving a job by hand"). Such
  a job takes no lent machine back: it still has its own.

The job waits about as long as staging takes to leave: 5.5 minutes at most, and then the removal of its files. If a
machine isn't back after 20 minutes, Krater counts on another one.

**To install it**, first run the script as usual for production's agent, then once more:

```bash
sudo bash setup-machine.sh install --staging --runner krater-runner --sha256 <sum> --config staging.json --token staging-token
```

`staging.json` needs places at the relay of its own: the script prints two more keys for the relay's operator. The relay
takes 64 places at most. Keep `image_cache_gb` and `shared_gb` small there, because this disk is not production's while
the loan lasts. An admin of staging approves the machine once, during its first loan.

**To remove it**: `sudo bash setup-machine.sh remove --staging --purge`. Production's agent runs on. To see the loans:
`journalctl -u krater-agent-share`.

`runner/test-share.sh` proves this on a virtual machine.

## Usage

`krater.services.partner_usage` reads partner compute's use from Krater's own rental records (`compute_instances` of
the provider `partner`). GPU-hours are each rental's run time times the GPUs it had: for a cluster job, all the GPUs of
each machine. The notional value is what the rental accrued at its stored rate.

- **The project page** shows "Partner compute" with the project's GPU-hours and their notional value, once the
  project has used it. Members never see a site code: the machine id is on no page they can open.
- **`/admin/compute/partner`** (admins only) shows every machine whose agent has polled, grouped by the partner it
  belongs to (its site code), with its GPUs, live jobs, token and last poll, and the use per calendar month (UTC), in
  total and by site code. A rental that ran past a month's end counts in each month for the time it ran in it, and its
  notional value is shared out in the same way. A partner's GPU totals leave out machines that aren't approved, which
  get no jobs. The price of a machine is at the top.
- **A machine that Krater leaves out** says so there, and until when: for 6 hours after a job failed to start on it
  (`BAD_HOST_WINDOW`), or for an hour after it couldn't be had. **Use this machine again**, with a reason, ends that at once,
  also for the job that failed there, and lets clusters use it again if they lost it too often
  (`krater.services.partner_usage.clear`). It goes only by what happened before: if a job fails there again, the 6 hours
  start again. It can't give a job a machine that has too little free disk by its own account, isn't approved, or is
  taken back by the partner.
- **A machine that isn't polling** shows since when, and how many jobs it had at its last poll. The alerts channel
  hears of it too: see "A machine that stops polling" below.
- **The grant report** is `/admin/compute/partner?format=csv`: GPU-hours and notional value per month, totals only,
  with no site codes. `&by=site` splits it by site code. Keep that one inside Patchwork: it shows how many partners
  there are. Each row is rounded on its own (GPU-hours to 0.1, the value up to a cent), so the rows of a month may not
  add up exactly to its total. The totals report has the right total. Once a machine can be
  lent, the last column, `use`, says `projects`, or `testing` where `KRATER_COMPUTE_PARTNER_USE=testing` is set. Set it
  on staging: a lent machine's hours are only in staging's report, and a grant's report needs both files.

## After an upgrade from a release before #229

Releases before [#229](https://github.com/patchworklabsorg/krater/pull/229) put the machine's full id in the text of
a refused rental (`partner compute: PTN-1234/m-1 has no 1 free GPUs now`, and `partner compute: no machine <id>`).
The scheduler keeps that text in the job's events, and a job's page and `/api/v1/jobs` give it to the team. The fix
changes new events only, so each host that has already run partner compute keeps the old rows.

Run this **after** the release with the fix is live on the portal and the worker, or the old code writes more of
them. The pattern needs the leading `%`: the stored message starts with the provider's title.

```sql
UPDATE compute_events
SET message = regexp_replace(
      regexp_replace(message, 'partner compute: PTN-[0-9]+/[^ ]+ has no', 'partner compute: the machine has no'),
      'partner compute: no machine [0-9a-f-]+$', 'partner compute: the machine is gone')
WHERE message LIKE '%partner compute: PTN-%'
   OR message LIKE '%partner compute: no machine %';
```

Read the rows first with the same `WHERE` and a `SELECT`, to see how many there are.

## Turning it on

Staging has been through these steps up to its own test jobs; the stop and resume of step 10 is still open. Production has
not, and parts of partner compute are still untested on a real machine ([The provider](#the-provider)). Do
these in order, on staging first.

| Step | Who |
| --- | --- |
| 1. Deploy a release that has the provider, the SIF delivery, the runner's host mode and the agent, and set up the relay ([relay.md](relay.md)) | Jasper or Adam |
| 2. Give Krater's compute store more space. It holds every project's checkpoints and outputs, and the SIFs. On weft, production's may take 250 GB for all projects together and staging's 150 GB (`storage.maxVolumes` in infra, 2026-12-23) | Jasper decides |
| 3. Turn on what the jobs run from. For a team's own definition file: `KRATER_COMPUTE_DEFINITION_FILES=true`, the size of Krater's storage (`KRATER_COMPUTE_STORE_CAPACITY_GB`), a worker for the `images` queue, and a build by hand on a VM, which needs its own approval ([definition-files.md](definition-files.md#building-by-hand)); imports can stay off. For Docker images, and for uploaded SIFs that are scanned, turn image imports on: `KRATER_COMPUTE_PIN_IMAGE_DIGEST=true`, `KRATER_COMPUTE_IMAGE_IMPORTS=true`, and the worker for the `images` queue with its tools, access, disk and egress block ([images.md](images.md)). Uploaded SIFs also need image scans (or `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=true`, and then no imports) and an admin's yes for the project ([sif-uploads.md](sif-uploads.md)) | Jasper |
| 4. Make the site's code and token, and write the sites file. It is a secret: never commit it | Jasper |
| 5. Mount the sites file in both the portal and the worker, and set `KRATER_PARTNER_SITES_FILE`. A busy source's module must be on both Python paths; without one, use `windows` and `blackouts` | Jasper |
| 6. Add `partner` to `KRATER_COMPUTE_PROVIDERS`, and keep the providers already in use | Jasper |
| 7. Agree the windows, then set up each machine as root, once ("Setting up a machine"), and give its public keys to the relay | the site's admin, or Jasper with their approval |
| 8. Start the agent on one machine, and see in its journal that the escape test passes. Test CUDA with a small job | Jasper, with the site's admin |
| 9. Start the agents, compare each machine's fingerprint, and approve it on `/admin/compute/partner` | Jasper, and a Krater admin (Jasper or Adam) |
| 10. Allow `partner` for one test project (`/admin/compute/projects/{id}`), and run one job through a stop and a resume | a Krater admin (Jasper or Adam) |
| 11. Allow `partner` for the real project. It must be approved, and its team verified | a Krater admin (Jasper or Adam) |
| 12. Set the real project's limits on `/admin/compute/projects/{id}`: "Machines at once" (4 by default) to at least the number of jobs that must run together, for example 15, and the storage quota (50 GB by default) to what their checkpoints need. The checkpoints of all its jobs share the quota, and past it uploads are refused | a Krater admin who is not on the project's team |
| 13. Grant enough budget. Until it ends, each job holds its hourly rate times its maximum runtime, and the next jobs wait for budget | a Krater admin |
| 14. Submit the jobs with a realistic maximum runtime: a long one holds budget that other jobs need | the project's team |

Jobs on several machines come after that. The machines need the ports of
[clusters.md](clusters.md#the-network) between them. An admin then sets "Most machines of one job" on `/admin/compute`.
Try it first with two machines and a test project, and pull one machine's network cable while it runs. "Machines at
once" (step 12) doesn't count a cluster's machines.

To turn it off, set the site's `"ended": true`, or take `partner` out of `KRATER_COMPUTE_PROVIDERS` once no partner job
is running.

## A machine that stops polling

`krater.services.partner_silence` tells admins, in the ops alerts (`krater.services.ops_alerts`), when a machine hasn't
polled for 15 minutes, and when it is back. An admin changes the 15 minutes on `/admin/compute` (10 to 1440).

- **One message for all that stop together.** Machines whose silence began at most 5 minutes later join it. If it is a
  whole site, it says so: that is most likely the site's network. Another machine that goes silent later gets a message
  of its own. While machines stay silent, admins hear once a day.
- **Back** means that it polled again for 15 minutes. A machine that went silent three times in 24 hours counts as back
  only after 6 hours, so one that comes and goes sends no stream of messages.
- **Not when Krater was the cause.** The worker opens no alert before agents could reach Krater for 10 minutes without a
  break: after a start of the worker, which each deploy restarts, after a gap in its own checks, and while Krater's network
  check fails (`krater.services.network_watch`). Where `KRATER_EDGE_PING_EXPECTED` is off, it doesn't notice that only
  the portal was down, and that can give one message for all machines.
- **Not for a machine that is away on purpose:** its last poll said that Krater can't use it, the site's window is closed
  (silence counts from its start), its token was cancelled, or its site has ended. A machine that is lent to staging
  still polls here, so its silence counts.
- **Not on a staging whose machines are lent** (`KRATER_COMPUTE_PARTNER_USE=testing`): they stop polling there after
  each loan.

**What a poll can't say.** `available: false` is all the agent says when the partner pauses or uses the machine, and also
when a GPU is lost, the escape test failed or the relay is away. So a machine that has such a fault first, and then goes
silent, gives no alert. An agent that a person stops says no goodbye: that looks like a fault, and gives one.
