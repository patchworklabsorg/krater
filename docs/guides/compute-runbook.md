# Compute runbook

What to do when something goes wrong with Krater Compute. It's for admins: the alerts channel names the problem, and
each section here says what it means, what Krater already did on its own, and what's left for you. Settings and pages
are on **Admin → Compute settings** (`/admin/compute`) and **Spend and storage** (`/admin/compute/overview`).

## The stop switch

`/admin/compute` has two buttons, each with a reason:

- **Stop and save** (a regular stop): each running job first uploads its checkpoints, and each box its /workspace;
  a machine stops once its runner confirms, or after the box sync deadline (10 minutes by default). Use it when
  spend just needs to stop soon, or for planned work. The spending caps stop compute this way too.
- **Emergency stop**: every machine stops within a minute, without waiting. A job loses what it wrote since its last
  checkpoint upload (every 10 minutes); a box's disk still has /workspace. Use it when Vast misbehaves or something
  must stop now. While a regular stop is still saving, the page offers an emergency stop to cut it short.

Either way:

- nothing new is rented, and Krater stops searching Vast (saving the daily search quota);
- every batch job's machine is destroyed, and the job goes back in the queue saying why. It carries on from its last
  checkpoint in storage once compute is back on;
- every running box stops. No stopped box is destroyed while compute is stopped. One whose destroy time (24 hours by
  default) passes meanwhile is warned about when compute is back, and destroyed an hour later. Its saved workspace stays
  in storage;
- members can still queue jobs. They wait, and the job page says compute is stopped.

**Turn compute back on**, with a reason, undoes it. Queued jobs start on the next pass, and the time compute was
stopped doesn't count against their max wait, so none is cancelled or moved to on-demand for it. Both actions are in
the audit log, and the alerts channel says compute is stopped while it is.

Use it first, then investigate, whenever spend looks wrong, Vast behaves oddly, or you're unsure what Krater is
doing. Stopping costs members some time; running wrong can cost the budget.

To check it worked: **Live compute** (`/admin/live`) should show no machine within a couple of minutes, and the
Vast console should show no `krater-prod-` instance.

## "Krater Compute is stopped"

Posted while compute is stopped, by the switch or by a spending cap.

- **By an admin:** the alert gives the reason. Turn it back on once that's settled.
- **By the daily or monthly spending cap:** Krater's spend across all projects reached the cap. It lifts by itself at
  midnight UTC (daily) or on the 1st (monthly). To lift it sooner, raise or clear the cap under **Organization
  limits**: compute starts on the next pass. First check **Spend and storage** for which project spent it, and
  whether that spend is real (see the next section).

## Spend looks wrong

Symptoms: a project's spend jumps, a "spend checks that didn't match" row on `/admin/compute`, or a spending cap
reached sooner than expected.

1. **Emergency stop** if it's still growing.
2. On **Spend and storage**, find the project and compare its last check: Krater's estimate against what Vast
   charged. Every hour Krater replaces its estimate with Vast's figure, so a large Vast figure is real money.
3. Open the project's jobs from **Live compute** or the project page. Each job's **What happened** list shows every
   machine it rented, at what price, and for how long.
4. In the Vast console, under Billing, find the charges by instance id (the job's events name it).
5. If a member's job did it legitimately (a long run, an expensive GPU), there's nothing to undo: the budget stop
   ends it at the project's ceiling. Lower the project's **Machines at once** or hourly cap if needed.

## "Vast charged for machines Krater never rented"

Vast billed instances labelled `krater-prod-` (or `krater-staging-` on staging) that Krater has no record of. Krater
destroys any such instance it still sees within a minute, so this is about what already happened. Possible causes:

- **The organization's Vast API key leaked**, or someone used it by hand. Rotate the key on Vast at once, then put the
  new one in the infra secrets (`docs/dev/production.md`). Check the Vast account's audit log for logins and keys.
- **A member restarted their own machine** with the container's key after Krater destroyed it. The scheduler sweeps
  it again; nothing else to do.
- **Staging and production share a Vast account with the same label prefix.** They mustn't: each deployment needs
  its own prefix (infra sets `krater-staging-` and `krater-prod-`).

The alert stays up for 24 hours after the last such charge.

## "The Vast account's credit is low"

The Vast account's prepaid credit is under the **Low credit alert** set on `/admin/compute`. Add credit on Vast before
it runs out (next section). Keep the balance limited and turn off auto top-up: the balance is the last limit on spend if
everything else fails. With a **Credit reserve** set, jobs that would eat into it wait (saying the credit is low)
until credit is added.

## "The Vast account is out of credit"

Always on, with or without a low credit alert. Vast stops every machine on an account with no credit (on demand too)
and rents nothing. Krater notices when a machine stops (it checks the credit then, and every hour) and:

- keeps every stopped machine, with its disk, instead of moving it after the pause time, and asks Vast to start it
  again once there is credit. Its job says "the account ran out of credit";
- holds the queue without searching ("the Vast account is out of credit");
- checks the credit again on every pass, so all of it carries on within a minute or so of a top-up.

Add credit on Vast. A machine whose GPU was taken meanwhile moves elsewhere after the usual pause time, counted from
the top-up.

## "Krater's storage is nearly full"

Stored files are at 80% of the store's size. When the store is full, uploads fail for every project: checkpoints stop
saving, and jobs that end lose their last outputs.

1. On **Spend and storage**, find which projects use the most, against their quota.
2. Ask a project that's done with old checkpoints to delete them, or lower its **Storage quota** override so its next
   uploads are refused instead of everyone's.
3. Check that finished projects' files are being deleted: each completed or withdrawn project shows the date its files
   go. **Delete finished projects' files after** must be above 0 for that.
4. If the store is simply too small: where the compute files are on a service of their own, such as R2 ([r2.md](../dev/r2.md)),
   decide how much more to pay for, and raise `KRATER_COMPUTE_S3_CAPACITY_GB`. Where they are on the main storage, grow that in the
   infra repo (`storage.maxVolumes` for the deployment, and the host's disk), then update `KRATER_COMPUTE_STORE_CAPACITY_GB` to match.

This alert can stay closed while the store is full: see the next one. The page counts stored bytes. On the main storage, disk use on the host is somewhat higher: it frees a deleted file's space only when
it compacts a volume.

## "Krater's storage doesn't take writes"

Every five minutes the worker writes a small file to each bucket and deletes it. This alert opens after three
failures, each within 15 minutes of the one before, and says which bucket failed last and why. Uploads to that bucket
likely fail too: checkpoints stop saving, and jobs that end lose their last outputs. It clears 15 to 20 minutes after the
writes work again.

1. **"InternalError"** from the main storage: it is probably out of volumes or disk, even if **Spend and storage** shows room.
   SeaweedFS gives each bucket its own volumes out of one limit, and the page counts only stored bytes. Inside the
   storage's container, `curl -s http://localhost:9333/dir/status` (its master port, which isn't published) shows `Free`
   volumes and each bucket's `writables`. With Compose: `docker compose exec storage curl ...`. With `Free` at 0 and no `writables` for the bucket, raise the limit in the
   infra repo, as in step 4 above. Deleting files helps only once the store has compacted its volumes.
2. **A connection error or a timeout**: the storage is down, or the worker can't reach it.
3. **"AccessDenied", "SignatureDoesNotMatch" or "InvalidAccessKeyId"**: its login changed.
4. **"could not delete"**: uploads work, but Krater can't delete files, so the storage fills up. Check what its login
   may do.

## "Job images wait for room in the storage"

Images stop before the store is full, so running jobs still save their work, but jobs whose image isn't stored yet
wait. The sizes are in `image_imports.error` and `image_copies.error`. With image scans on, it can also be a stored image
that the import worker's disk has no room to scan: "Last error" under **Scans** on `/admin/images`. Then free space on
that disk (`KRATER_COMPUTE_IMAGE_WORK_DIR`).

1. If they say Krater doesn't know the store's size, set `KRATER_COMPUTE_STORE_CAPACITY_GB` (or
   `KRATER_COMPUTE_IMAGE_STORE_CAPACITY_GB`, with an S3 service for images).
2. Otherwise free or add space as above, or give images a store of their own
   ([images.md](../compute/images.md#room-for-images)). Krater looks again every 15 minutes, and the alert clears.

## "Stored job images have new findings that block jobs"

A scan found a private key in an image that jobs ran, or could run, before. With
`KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE` on, it can also be a vulnerability with a fix. Running jobs go on, and new ones
on that image fail.

1. Open **Scans** on `/admin/images`. The images that a scan blocked come first.
2. For vulnerabilities, ask the team to update the packages and push the image again. If jobs must run on it
   meanwhile, an admin who isn't on the team can allow the image there, with a reason.
3. For a private key, there is no override: tell the team to replace that key at once
   ([images.md](../compute/images.md#scanning)).

## "Machines can't get their images from Krater"

If it says machines can't pull job images: machines of two projects failed, and none got its image since. Jobs that need
a new machine wait, and running jobs go on. Krater tries one machine every 30 minutes and clears the alert when one gets
its image.

If it says some job images couldn't be pulled: only those are affected. Three machines in a row couldn't get each, so
Krater ended it with its jobs and deleted what it stored. Submitting the job again makes a new copy. If that one fails
too, go through the steps below.

1. `curl -i https://<portal>/v2/` must answer 401. Anything else: the proxy, or the portal, is at fault.
2. `curl -i` on the public address of the storage for images must answer 403. Anything else: that container, its disk or
   its proxy is at fault.
3. The machine's own words are on the job's events (`image_registry_failed`).

## A project's jobs never start

The job page says why under its name. The common reasons:

| Reason | What to do |
| --- | --- |
| Waiting for an offer at or under its price | Normal: the market is above the member's price. They can raise it, or wait |
| Waiting for budget | The project's budget can't cover an hour of the cheapest offer. An amendment, or a smaller job |
| Waiting until every team member is verified | Someone on the team isn't verified in Weave yet |
| The project has N machines at once, its limit | Raise **Machines at once** for the project if that's intended |
| Krater Compute is stopped | See above |
| Vast's daily search quota is used up | Wait for the reset shown on `/admin/compute` |

## Vast is down or erroring

The scheduler keeps retrying, and after 5 failures in 15 minutes the alerts channel says "the compute scheduler keeps
failing". Machines already running keep running and keep billing. If Vast is down for long, or you can't tell whether
machines are being watched, use the stop switch. Vast's machines stop themselves after 3 hours without Krater. **Lambda's and Azure's don't, and keep
billing:** if Krater stays down, end them in the provider's console.

Each alert says what failed and why: the error's root cause and what it usually means. The Problems card on
`/admin/compute` lists every failure of the last 24 hours. Read them before blaming Vast:

| The failure says | What it means |
| --- | --- |
| "The DNS lookup failed" (`gaierror`, "Temporary failure in name resolution") | The server's DNS servers didn't answer, or its own internet connection is down. Krater asks three times in about half a minute before a request to Vast or Lambda fails for this |
| "Nothing answered while connecting" (`ConnectTimeout`), "no route" | The network between the server and Vast is down, often the server's own |
| "The host refused the connection" | Vast's address answered but refused: likely Vast |
| "took too long to answer" (`ReadTimeout`), "Vast answered 5xx" | Vast is slow or erroring |

When two or more alerts are open at once and each says the DNS lookup failed or the network is unreachable, Krater
opens one alert for them, `network_outage` ("this server's network or DNS looks down"), listing them, and keeps
theirs quiet. It's reminded like any other while they stay open, and posts one "cleared" when the last of them
clears, instead of one per alert.

When Weave's syncs or Quilt and Stash deliveries fail at the same minutes as the scheduler, the server's own network is
down, not Vast. A blip of a few minutes is harmless: the scheduler doesn't fail a machine for heartbeats it missed
while it couldn't reach out (`WATCH_GAP`).

## "alastor's ping stopped reaching Krater"

alastor, the public edge, requests `/healthz/edge` every minute over the path runners report on: Cloudflare, Traefik
on alastor, the tailnet to weft (infra `hosts/alastor/edge.nix`, timer `krater-edge-ping`). When it stops arriving,
runners likely can't reach Krater either, so every machine looks silent.

While it's stale, or the worker's own connection test (TCP to 1.1.1.1 and 8.8.8.8, and a DNS lookup) fails, Krater
does nothing about a machine whose runner has gone silent: no "stopped reporting", no "didn't start". The job's log
says "The runner is silent, but so is Krater's network". Once the network is back, each held runner gets its full
deadlines again, and Krater looks at Vast's listing before acting. A runner silent for over 6 hours is acted on
anyway, after one more heartbeat timeout. On Vast, live runners stop their own machines after 3 hours without Krater.

All of this is only where `KRATER_EDGE_PING_EXPECTED` is on: turn it on once alastor's timer reaches the deploy.
Off, pings are recorded but ignored. The endpoint is open, so a setting, not the first ping that arrives, turns
the check on; a request from anyone else can't start holds or this alert. On and no ping yet counts as stale.

alastor posts to Slack itself after 3 minutes without an answer from a Krater URL, hourly while it lasts, and
once when it's back (infra#112, on once `secrets/krater-edge-alert.age` holds a webhook URL): that's the alert
that still arrives when Krater, and so its own alerts, are down.

To check: `systemctl status krater-edge-ping` and its journal on alastor; `curl -fsS
https://krater.patchworklabs.org/healthz/edge` from anywhere answers `{"status":"ok"}` (harmless: it can only make
the check pass).

## "A partner machine stopped polling"

Krater has moved the machine's jobs and gives it no new ones. `/admin/compute/partner` shows every machine's last poll.

- **All machines of a site at once:** ask the partner about the site's network or power.
- **One machine:** ask the partner to look at it. If it is up, `journalctl -u krater-agent` there says why the agent
  can't reach Krater, or who stopped it.
- **It stays away for good, or for long on purpose:** cancel its token on that page, which ends the alert. If it comes
  back, it asks for a new one there.

## Stuck background jobs

Two alerts are about the worker's own jobs (not members' compute jobs):

- **"A worker stopped in the middle of a background job"**: the worker died while running a job (killed for memory,
  or a restart that couldn't wait for it). Within about 3 minutes Krater ends that job as failed, which frees its lock,
  and doesn't run it again; the alert names it. Periodic tasks such as the compute scheduler simply run on their next
  tick. A Slack approve or reject click that was cut off didn't happen: the reviewer clicks again. Look at the
  worker's log around that time for why it died.
- **"Background jobs are stuck waiting"**: a job has been due for 15 minutes and hasn't started. Usually a job that
  holds the same lock is hung in a live worker (the alert names the waiting task; `compute_schedule` or
  `compute_reconcile` waiting means **Krater Compute isn't scheduling**: nothing is rented, watched or destroyed).
  Look at the worker's log for the task that started and never finished. Restarting the worker ends it: the sweep
  above then fails it and the queue moves again. `model_fetch` waiting means no job gets a new model: the one that runs
  got nothing for 15 minutes (its log lines, `krater.model_fetch: <id>`, say when it began, how far it is each minute, and why a
  connection or a try ended; the id is the row in `stored_models`). If the worker isn't taking any jobs, `/healthz/worker` says so too.
  If machines are running and the scheduler is stuck for long, use the stop switch.

## After an incident

- Turn compute back on with a reason saying what was fixed.
- Post in the affected projects' channels: their jobs went back in the queue and resume from their last checkpoint.
- If spend was wrong because of Krater, correct the project's budget with an admin override (`/admin`), with the
  reason.
