# Future work

Things we've decided to do later, with enough context to pick each one up cold. What Krater does today is in
[SPEC.md](SPEC.md). Krater has run in production since November 2026.

## Loose ends

- **Backups off the machine.** Screenshots, job images and the compute files from before the move to R2 sit in SeaweedFS on
  weft's own disk, with no backup.
  The database's nightly dump stays on skein beside the database, and the one before each production deploy on weft
  ([dev/production.md](dev/production.md#4-backups)). Where the copies should go isn't decided.
- **A long-term storage provider.** SeaweedFS was meant to be temporary. The options are R2, B2 or S3, or keeping SeaweedFS
  with backups. New compute files go to R2 since December 2026 ([dev/r2.md](dev/r2.md)); the end of that move is still open,
  and pictures and job images stay in SeaweedFS.
- **Large requests.** By default, one reviewer's approval is enough for a grant of any size
  ([dev/production.md](dev/production.md#04-open-decisions)).
- **Partner compute's last checks.** It runs in production. Some cases still have no planned test on a real machine
  ([compute/partner.md](compute/partner.md#the-provider)), and a second site needs a choice of sites per project first
  ([compute/partner.md](compute/partner.md#several-partners)).
- **Azure's first paid run.** The code has only met a fake Azure ([compute/azure.md](compute/azure.md)).
- **Old setting names.** Krater still reads the `KRATER_SKYPILOT_*` names of a few settings (`krater/config.py`), which was
  meant for one release only.

## Product features parked in the spec

- **In-progress project visibility:** let members see active, not-yet-completed projects, to avoid duplicate work.
- **Multi-approval and reviewer tiers by budget size.** `ApprovalPolicy` rows already support both. What's missing is the
  policy decision, a small admin page to edit the rows (today they're read-only in `/admin`), and for tiers
  (`ganymede:reviewer:<tier>`) a role key in Weave and in `krater.weave.roles`.
- **Mirroring Slack comments into Krater,** if linking to the channel turns out not to be enough.

## Ideas

- **Shared rate limiting.** The limiter is per process and in memory (`krater/web/rate_limit.py`), so limits multiply with
  the number of web processes. Move it to Postgres if abuse shows up.
- **Image allowlist,** to stop crypto mining or other abuse. It becomes more important with donated compute (below).

## Donated idle compute (idea, parked)

Let members donate idle GPU time on their own machines to Ganymede.

The first plan built this on SkyPilot and k3s, and went with SkyPilot in October 2026 (it's in this file's git history).
Partner compute ([compute/partner.md](compute/partner.md)) has since built much of what it needs, for an organization's
machines: an agent that asks Krater for work, a sandbox, windows in which jobs may run, a relay for the jobs' internet,
and jobs that go on from their checkpoints elsewhere. A pilot would start from that.

**Open problems to decide first**

1. **Trust runs both ways.** Donors run other members' code, and donors with root can see a job's data and models. Only
   viable among vetted members. It helps that completed projects are meant to be open source anyway.
2. **Windows donors are hard.** The agent and its sandbox are for Linux. A pilot should be Linux-only.
3. **Mixed hardware and home bandwidth.** Different GPUs and drivers, and slow downloads of images and datasets. Suited to
   small jobs on one machine.
4. **Budget accounting.** Either donated compute is free, or it's charged at an internal rate, as partner compute is.
5. **Abuse and donor cost.** Crypto mining, and electricity. Needs an image allowlist, and caps and hours that the donor
   sets.
6. **Credit.** Donated GPU-hours per donor would make a good line in gallery credits.

**Suggested first step:** a pilot with 2 or 3 trusted Linux GPU machines.
