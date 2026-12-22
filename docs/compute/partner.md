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

## Several partners

Every site has its own token, time zone, windows, blackouts and busy source, and its own machines. One site's token
can't see, take, report on or end another site's jobs, also when both sites use the same `machine` id. Offers and
notional rates follow each machine's own GPU model, count, memory, CUDA version and disk.

**To add a partner**, no code changes:

1. Run the command above, add the entry to the sites file, and give the site's agents their token.
2. Set up each machine and start its agent. A machine appears in Krater on its first poll with a live site's token: no
   admin adds it, and a poll without such a token is refused. It gets jobs from then on, while its site is open.
3. See that `/admin/compute/partner` lists the machines, and that none says "No price".

To end a partner, set `"ended": true`. Its token stops working and its jobs move. Leave the entry in the file.

**Before a second partner goes live, build a choice of sites per project.** There is none yet. An admin turns on
partner compute for a project as a whole, so every project that already has it may run at a new site too, as soon as
the site's entry is in the file and its first machine polls. No further step asks anyone. Until that choice exists,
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

`ProviderInfo` also sets `funding="credits"`, `ends_on_exit`, `runs_sif` and `opt_in`.

- **Which projects.** Only projects an admin turns partner compute on for: the project's compute settings must list
  `partner` among its providers (`opt_in`). A project with no list of its own may not use it.
- **Images.** Jobs run only from Apptainer (SIF) images, as one normal user, in the rootless sandbox of
  [#132](https://github.com/patchworklabsorg/krater/issues/132). The plan for the network: a job gets internet access
  only through a relay that Krater's operator owns, so a team never sees the site's public address, and the machine
  blocks the partner's network and every private, link-local and metadata address. Not built or proven yet: no team's
  job may run on a partner machine before the relay and that block are tested there. While image imports are
  off, submit refuses every partner compute job (`runs_sif`,
  [images.md](images.md#one-image-for-every-provider)).
- **Machines.** An offer is a machine whose agent polled in the last 2 minutes, that the partner lets Krater use, with
  enough free GPUs of the job's model, at a site whose window stays open for at least 60 more minutes. A machine runs
  several jobs when it has the GPUs: each job gets its own GPUs (`gpu_indexes`). Its machine id is
  `PTN-1234/<machine key>`, so admins see the site code on every instance row and event.
- **Moving a job.** A job moves to another machine, and resumes from its last checkpoint, when:
  - the site's window is about to close: from the box sync deadline before the end (30 minutes at most, so less than
    the hour a new job needs), the scheduler asks the runner to upload its checkpoints, then ends the machine
    (`Instance.ends_at`). A project whose box sync deadline is longer gets only these 30 minutes on partner compute;
    its checkpoints must upload in that time;
  - the partner takes the machine back (the agent says `available: false`, or reports the job `interrupted`);
  - the agent stops polling for 5 minutes, or no longer reports the job;
  - no site is live any more (every site ended, or the sites file can't be read when the worker starts).
- **GPUs and disk.** An ended job's GPUs stay held until the agent's next poll no longer reports it, so a new job never
  shares a GPU with one still stopping. A job the agent hasn't picked up yet counts against
  the machine's free disk.
- **What members see.** Only fixed text about a job's machine, and never the window's times in words. The times of a
  job's events still show roughly when a window ended; Krater accepts that. What the agent says about
  a job (`detail`) may name the partner's hosts or paths, so Krater keeps it on the assignment and in the worker's log.

## Notional value

Partner compute costs Patchwork nothing, but each GPU-hour has a notional value, so a project can't use unlimited free
compute and grant reports can say what it was worth.

- **The rate** (`krater.partner.notional`) is the median interruptible price of the same GPU model in Krater's price
  history (`/pricing/history`) over the day before the rental, or the latest price in the 30 days before. The price
  history's figures include its basis disk (32 GB). Krater offers no machine of a model with no price.
- **Each rental stores its rate** on its `compute_instances` row (`gpu_microusd`), as for every provider. A job asking
  for 2 GPUs pays twice the rate. Disk and data are free.
- **Budgets.** The notional spend counts against the project's budget like real spend: Krater holds budget before it
  starts a job and stops the project's jobs at its budget. Because the provider's funding is `credits`, it stays out of
  cash spend (`spend_snapshots.cash_spend_cents`), so Quilt sees no cash for it.

## The agent

An agent on each partner machine polls `POST /partner/v1/poll` every 30 seconds with its site's token in
`Authorization: Bearer`. Nothing connects into the partner's network. The machine agent itself waits for the
host-side runner of #132: it stages the job, runs the runner on the host and the job under `apptainer exec` with the
fixed sandbox flags.

**What a machine must reach.** The agent and the runner need outbound HTTPS and DNS from the machine, and nothing
inbound:

- Krater's own host (`KRATER_COMPUTE_RUNNER_URL`): the poll, the runner's download and the runner's API;
- Krater's storage host (`KRATER_S3_PUBLIC_ENDPOINT_URL`): the job's image, inputs, checkpoints and outputs, by
  presigned URL;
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
  "available": true,
  "agent_version": "0.1.0",
  "jobs": [{"id": "<assignment id>", "phase": "running", "detail": null}]
}
```

- `machine` is an opaque id the agent chooses. Never use a host name.
- Every GPU of a machine is one model. A host with two models polls as two machines, each with its own `machine` id,
  its own GPUs and its own share of the free disk: with the whole disk in both, Krater would promise it twice.
- `available` is `true` or `false`. `false` says that the partner needs the machine now. Krater moves every job on it.
- A site registers 256 machines at most. All its machines share its token, so one agent can speak for another
  machine of its site: that stays inside the partner's own trust.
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
  "jobs": [{"id": "...", "label": "krater-prod-...", "project": "<project id>", "gpu_indexes": [0], "disk_gb": 32, "image": "...", "bootstrap": "...", "box": false, "env": {"KRATER_JOB_TOKEN": "..."}, "runner_sha256": "<sha256>", "sif": {"sha256": "<sha256>", "bytes": 7340032000, "url": "https://...", "url_expires_at": "2027-01-05T04:05:00+00:00"}}],
  "stop": ["<assignment id>"]
}
```

- `jobs` is the work Krater gives the machine now. `env` holds the runner's token. It comes with every answer until
  the agent first reports the job, and then Krater drops its copy.
  The same job comes back in each answer until it ends: start a job only once, by its `id`.
- `gpu_indexes` are positions in the `gpus` list of the same machine's poll, from 0. They are not the driver's GPU
  numbers: the agent maps each position to a physical GPU by its UUID, and keeps the order of `gpus` between polls.
- `project` is the id of the job's project. The agent gives a job the shared folder of that project only.
- `stop` lists jobs the agent reported that it must stop: jobs Krater ended, jobs the agent said `exited` or
  `interrupted`, and every job when it said `available: false`. Stop them before starting new `jobs`.
- `stop_by` is when the site's window closes, or now while it is closed. The agent stops its jobs by then, also when it
  can't reach Krater. While Krater can't read the site's busy source, it is at most 30 minutes ahead and moves on with
  each poll. So start to stop jobs only shortly before it.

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
  not either. Only the machine that has the live job gets it. No storage key ever goes to a machine.
- `sif` is `null` when Krater has no SIF for the job. The agent then reports `interrupted`.
- `runner_sha256` is the checksum of the runner that Krater serves now, which the agent gets from `KRATER_RUNNER_URL`.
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
  reason names the last one. An attempt that the agent never reported doesn't count, and an attempt that ran starts the
  count again.

## Usage

`krater.services.partner_usage` reads partner compute's use from Krater's own rental records (`compute_instances` of
the provider `partner`). GPU-hours are each rental's run time times the GPUs its job had. The notional value is what
the rental accrued at its stored rate.

- **The project page** shows "Partner compute" with the project's GPU-hours and their notional value, once the
  project has used it. Members never see a site code: the machine id is on no page they can open.
- **`/admin/compute/partner`** (admins only) shows every machine whose agent has polled, with its site code, GPUs, live
  jobs and last poll, and the use per calendar month (UTC), in total and by site code. A rental counts in the month it
  started, all of it. A machine marked "No price" has a GPU model that Krater's price history doesn't know, so it gets
  no jobs.
- **The grant report** is `/admin/compute/partner?format=csv`: GPU-hours and notional value per month, totals only,
  with no site codes. `&by=site` splits it by site code. Keep that one inside Patchwork: it shows how many partners
  there are. Each row is rounded on its own (GPU-hours to 0.1, the value up to a cent), so the rows of a month may not
  add up exactly to its total. The totals report has the right total.

## Turning it on

Not ready yet: the machine agent and the host-side runner don't exist. Do these in order, on staging first.

| Step | Who |
| --- | --- |
| 1. Merge and deploy the provider, the SIF delivery, the runner's host mode and the agent | Jasper or Adam |
| 2. Give Krater's compute store more space. It holds every project's checkpoints and outputs, and the SIFs. Production's is capped at 50 GB for all projects together, on a disk with 36 GB free (2026-12-21) | Jasper decides |
| 3. Turn image imports on: `KRATER_COMPUTE_PIN_IMAGE_DIGEST=true`, `KRATER_COMPUTE_IMAGE_IMPORTS=true`, and the worker for the `images` queue with its tools, access, disk and egress block ([images.md](images.md)) | Jasper |
| 4. Make the site's code and token, and write the sites file. It is a secret: never commit it | Jasper |
| 5. Mount the sites file in both the portal and the worker, and set `KRATER_PARTNER_SITES_FILE`. A busy source's module must be on both Python paths; without one, use `windows` and `blackouts` | Jasper |
| 6. Add `partner` to `KRATER_COMPUTE_PROVIDERS`, and keep the providers already in use | Jasper |
| 7. Agree the windows, then set up each machine as root, once | the site's admin, or Jasper with their approval |
| 8. Test on one machine, from inside a job: the internet works; the partner's network, private, link-local and metadata addresses don't | Jasper, with the site's admin |
| 9. Start the agents, and check `/admin/compute/partner` | Jasper |
| 10. Allow `partner` for one test project (`/admin/compute/projects/{id}`), and run one job through a stop and a resume | a Krater admin (Jasper or Adam) |
| 11. Allow `partner` for the real project. It must be approved, and its team verified | a Krater admin (Jasper or Adam) |
| 12. Set the real project's limits on `/admin/compute/projects/{id}`: "Machines at once" (4 by default) to at least the number of jobs that must run together, for example 15, and the storage quota (50 GB by default) to what their checkpoints need. The checkpoints of all its jobs share the quota, and past it uploads are refused | a Krater admin who is not on the project's team |
| 13. Grant enough budget. Until it ends, each job holds its hourly rate times its maximum runtime, and the next jobs wait for budget | a Krater admin |
| 14. Submit the jobs with a realistic maximum runtime: a long one holds budget that other jobs need | the project's team |

To turn it off, set the site's `"ended": true`, or take `partner` out of `KRATER_COMPUTE_PROVIDERS` once no partner job
is running.
