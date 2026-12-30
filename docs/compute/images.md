# Container images

Members name a public container image for each job or box (`ghcr.io/me/train:v3`, `ubuntu:24.04`). The rented
machine pulls the image from its registry, or, with image imports on, Patchwork's private copy of it from Krater
([One image for every provider](#one-image-for-every-provider)). What Krater does with images:

## Checked when the job is queued

The form, the API's submit and its estimate (so the CLI too) check the image before anything is queued
(`krater.services.compute_jobs.image_error` and `check_image`):

- **The name.** A web address is refused, naming the image when it's a Docker Hub or GitHub package page
  (`https://hub.docker.com/r/pytorch/pytorch` → `pytorch/pytorch`); a pasted `docker pull X` gets `X`; anything else
  must parse as Docker does (`krater.registry.parse_reference`).
- **The registry's answer.** `resolve_digest` (below): a 404, or a 401 or 403 to an anonymous token, is
  `ImageUnavailable`, and the job is refused with the registry's words. In production (2026-11-12) a box named the
  guide's example `ghcr.io/you/train:v1` with a full stop after it, and the scheduler rented three machines for it.
  A registry that can't be asked (down, 429, a host Krater won't reach) lets the job through: the scheduler then
  fails it as soon as a machine's pull is refused (`docs/compute/scheduler.md`). The app keeps one registry client,
  so an expired anonymous token is replaced, not taken for a refusal. The shell submitter (`krater.compute.submit`)
  doesn't ask.

- **The platform.** An image with no `linux/amd64` variant (an arm64 build from a Mac) is refused
  (`registry.WrongPlatform`), naming the platforms it has and the `docker buildx --platform` fix.
- **The size.** An image whose compressed size is larger than the job's disk is refused (on `disk_gb`).

Then `krater.services.image_checks` reads the image's config (env, user, history) and returns warnings, which the
form, the submit and estimate answers (`warnings`) and the CLI show, and which are kept on the job as
`image_warning` events. None of them refuses the job:

- an RTX 50-series (Blackwell) GPU among the job's GPUs, with an image older than CUDA 12.8;
- an image that may not fit unpacked (`UNPACKED_FACTOR` 2.5 times its compressed size) in the disk;
- an image over 10 GB (`BIG_IMAGE_BYTES`): slow starts. The scheduler's "didn't start in time" message names the
  size too;
- `pip install` in the command with a system Python marked externally managed (PEP 668: Debian/Ubuntu's apt Python,
  no conda or venv on `PATH`) and no `PIP_BREAK_SYSTEM_PACKAGES`;
- a command that builds CUDA code (flash-attn, `nvcc`, `load_inline` ...) on an image without the toolkit
  (`-runtime`, or no `nvcc` and no `-devel`);
- `python` in the command and no sign of Python in the image;
- `apt-get` in the command on an image whose `USER` isn't root.

The CUDA version comes from the image's `CUDA_VERSION` variable, else its tag (`cuda12.8`, `cu128`). Its major
version is stored on the job (`min_cuda_major`) and the scheduler and the live quote only take offers whose
`cuda_max_good` is at least that (CUDA minor-version compatibility lets a 12.x image run on any 12.x driver).

An inspection costs a few registry calls and Docker Hub counts manifest GETs against its pull limit, so the result
is kept by digest in `image_facts`: the next job on the same digest asks only for the digest (a HEAD, which Docker
Hub doesn't count). A registry that can't say still gets the tag-based checks.

The form starts with `compute_jobs.DEFAULT_IMAGE` (`pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime`), a public image
with a shell and Python, so the example on the form works as it is.

## The digest each machine got

When the scheduler rents a machine it asks the image's registry what the tag points to now
(`krater.registry.resolve_digest`: a HEAD request for the manifest, with an anonymous token, which Docker Hub doesn't
count against its pull limit). It records the digest on the instance (`compute_instances.image_digest`), at most one
lookup per image per scheduler pass. A registry that can't answer doesn't hold the rental up: the machine gets the tag
and no digest is recorded.

- **Pinning off** (the default): the machine is launched with the tag, and pulls it a moment later. That's normally
  the digest Krater recorded, but a tag pushed in those seconds could differ, and the pages say "looked up at rental".
- **Pinning on** (`KRATER_COMPUTE_PIN_IMAGE_DIGEST=true`): the machine is launched with `name@sha256:...`, so it runs
  exactly the recorded digest (`compute_instances.image_pinned`). Every attempt looks the tag up again, so a job that
  moves to another machine after the member pushed a new image gets the new one.

### Before turning pinning on

Vast hasn't yet been shown to pull an image by digest reference. One short paid rental on staging checks it (a few
cents, with Adam's OK first):

1. Set `KRATER_COMPUTE_PIN_IMAGE_DIGEST=true` on staging, with compute on.
2. Submit a small job with a multi-platform public image, such as `ubuntu:24.04` with the command `cat /etc/os-release`.
3. Check the job runs and succeeds, the job page says "pinned", and Vast's instance shows the `@sha256:` image.
4. If Vast refuses or fails the pull, turn the setting off again: nothing else depends on it.

## One image for every provider

With `KRATER_COMPUTE_IMAGE_IMPORTS=true` (off by default), every job runs from Patchwork's private copy of its image
(issue #132), whatever happens to the member's own afterwards:

- a provider that runs only SIF files (`ProviderInfo.runs_sif`) gets an Apptainer SIF built from it
  (`krater.compute.image_import`);
- Vast and Lambda get the image itself, which their machines pull from Krater
  (`krater.compute.image_copy`, [Private pulls](#private-pulls)).

Imports need `KRATER_COMPUTE_PIN_IMAGE_DIGEST=true`: Krater refuses to start without it. With imports off, Vast and
Lambda run the member's own image as described above, and a SIF provider takes no job that names a Docker image. It still
takes one on a SIF built from the team's [definition file](definition-files.md).

**Nothing Krater stores is public.** An image can hold a project's private keys, and some projects stay private until
they end. So SIFs and copies go only to the compute bucket, never to a container registry. An import belongs
to one project: a digest that another project names never leads to this project's SIF, at the price of a second build
when two projects use the same image.

SIFs, step by step:

- **At submit.** The image checks above resolve the image to a digest. The job gets its project's `ImageImport` for
  that digest (`image_imports`, one row per project and digest), made if there is none. A failed import is tried again
  for a new job, from that job's image. A job whose digest the registry couldn't say is refused.
- **The import.** The worker's `image_import` task, every minute on the `images` queue, one at a time:
  1. Reads an empty object from the compute bucket without a login, at the internal and the public address
     (`ObjectStore.refuses_anonymous_reads`; a loopback public address, as in development, is skipped). Unless each
     refuses with 401 or 403, the import stops there. The check runs again just before the upload. It can't see a
     second public address of the bucket, such as a hosted provider's public domain: never attach one.
  2. Checks the source registry is a public host, with the same guard as the image checks: those may have answered
     from the digest cache without asking it.
  3. `apptainer build --arch amd64 <work>/image.sif docker://<image>@<digest>`, without a login and with none of the
     worker's environment but its path and proxy settings. `--arch amd64` builds for Krater's machines whatever the
     build host is.
  4. Signs it, with [signing](#signing) on, and uploads it as `images/<prefix>/<digest hex>/<sha256 of the SIF>.sif`, and records its key, its size and
     the sha256 of exactly the stored file (`sif_key`, `sif_bytes`, `sif_sha256`). `images/` is outside `projects/`, so
     the cleanup of abandoned job uploads never touches it.

  Any error is a failed try, kept as the import's `error`; a try the worker never finished counts too. The next
  tries come after 2, 10, 30 and 60 minutes. After the fifth the import fails and the worker opens an admin alert
  (`image_import`, at the first failure).
- **The scheduler.** A job whose import is pending stays queued ("Waiting: Krater is building its image for this
  provider."), before any search, and its max wait starts only once the SIF is ready. Its
  `queued_at` becomes the end of the build, so the admin pages show that time, and jobs queued during the build start
  before it. Jobs that waited for the same import start in the order they were submitted. A job whose import failed
  fails.
  With imports turned off again, a job still waiting for its SIF fails. The machine is launched with `Launch.sif_key`,
  `sif_sha256` and `sif_bytes`,
  and `image_digest` is the digest the job was queued with: a tag the member moves later changes nothing.

**Who sees an image's name.** The project's team, reviewers and Krater's admins: reviewers can open every project's
jobs, and did before imports. No one sees the image itself, or a link to it. Only the machine that runs the job gets
a link, and for a job on several machines also up to two that would replace one of them, for 5 minutes at a time
([partner.md](partner.md#the-jobs-image)). The admin alert
goes to a Slack channel, so it names the import and the project, never the image or the tool's error; the worker's log
does the same. Its link opens the page with the error, for admins only ([below](#admin-review-adminimages)), and the
member is told only that the build failed. Events for
Quilt and Stash carry no image names.

### Private pulls

A Vast or Lambda machine runs `docker pull`, so with imports on Krater keeps the image itself and serves it.

- **The copy.** A job on a Docker provider gets its project's `ImageCopy` for the image's digest (`image_copies`), at
  submit, or on the scheduler's next pass for a job queued without one. A digest the registry can't say refuses the
  submit. The `image_import` task fetches what `docker pull` on a linux/amd64 machine would: the index, the amd64
  manifest, its attestations, and their blobs. The registry client refuses internal hosts at every redirect, and each
  byte is checked against its digest. Blobs go to `images/<prefix>/blobs/<digest hex>`, where the prefix is one
  project's and is a hash, since the machine's host sees it. So one project's images share layers and two projects never
  do. Tries, waits, alerts and the privacy check are those of the SIFs. No tool is needed on the worker.
- **Its limits.** Copies are made one at a time, so none may hold up the rest: a copy gets 10 minutes and a second for
  each MB, 3 hours at most, and each manifest 20 seconds. An image over `KRATER_COMPUTE_IMAGE_MAX_GB` (30, compressed)
  fails its job at once, with the sizes, and one with more than 4 attestations is refused. A layer that would leave less
  than `KRATER_COMPUTE_IMAGE_WORK_MIN_FREE_GB` (15) on the worker's disk waits, as for room in the storage. Uploads that
  a stopped worker left half done are aborted at the next run. The layers of a copy that failed, or that no job needs
  any more before it was ready, are deleted unless a ready copy uses them.
- **The registry.** The portal answers the read-only part of the registry API that a pull by digest uses
  (`/v2/`, `krater.web.routers.image_registry`; a 404 with imports off). It sends manifests itself and answers a layer
  with a redirect to a presigned storage URL that is good for 5 minutes, so no layer passes through the portal. The
  image's name is `<registry host>/images/<copy id>@<digest>`: the machine's host learns neither the project nor the
  member's image name from it.
- **The login.** The machine's host can read any login the machine gets. So each machine has its own
  (`krater.compute.pull_login`), which pulls that one image and nothing else. It ends when the runner starts (the image
  is on the machine by then), when the machine or the job ends, and after 90 minutes at the latest. Krater stores only
  its sha256. The password is in the rental request and nowhere else: not in a log, an event, an error or a `repr`,
  and one that Vast repeats in a status or an error is cut out (`hide_logins`).
- **Vast** gets it as `image_login` in the create request. **Lambda** gets it in the launch script, which signs Docker
  in through standard input, and deletes the Docker configuration after the pull. Vast says a stopped instance keeps
  its container; whether a start ever pulls again isn't documented, and the login has ended by then.
- **A failed pull** of Krater's own copy is neither the image's fault nor the host's. The machine gets 5 minutes, then
  the job waits for another one, and the host stays open to other jobs. Krater knows it from Docker's words, where the
  provider passes them on, and from what its own registry recorded on the machine: when it last served it
  (`pull_served_at`) and when it couldn't (`pull_failed_at`). Lambda passes nothing on: a machine there that never asked
  for its image by the runner's start deadline counts as a failed pull too. One that did ask, but couldn't download the
  layers from the storage, looks like a runner that never started; the job fails after three of those.
- **One bad copy ends by itself.** After three machines in a row couldn't get it, the copy fails with its jobs, and what
  it stored is deleted. The next job makes a new copy. Other projects' jobs go on.
- **A broken registry stops the renting for everyone.** Krater takes it for broken when machines of two projects failed
  with no success since: two machines if its own registry recorded a failure for both, four if not, since a host's
  network can fail too. It then rents no machine for a copy for 30 minutes (60 for a copy that failed itself), and after
  that one at a time until one gets its image. Meanwhile the alert "Machines can't get their images from Krater" is
  open.
- **At most `KRATER_COMPUTE_IMAGE_MAX_PULLS` machines (3) pull at once.** Further jobs wait in the queue
  ([Room for images](#room-for-images)). A job's max wait stands still while Krater holds it for this or for a broken
  registry.
- **Turned off again,** a queued job runs the member's image. A machine that is pulling can finish, and anyone else gets
  a 404.

**Storage's host name must not be below the registry's.** Docker 29 follows a redirect with its login when the new host
is the same or a subdomain (Go's HTTP client does). Names side by side are fine: `krater.example.org` for the portal and
`krater-images.example.org` for the images. With storage at `images.krater.example.org`, storage would get every login.
Then point another name at the portal (only `/v2/` has to reach it) and set `KRATER_COMPUTE_IMAGE_REGISTRY_HOST` to it.
Krater refuses to start with imports on until the names are right.

Proof on 2026-12-21, with real images from Docker Hub and ghcr.io, SeaweedFS 4.47, the portal behind Caddy with TLS, and
Docker 24.0.9 (overlay2) and 29.10.2 (containerd store) as the machine:

| Login | `docker login` | `docker pull` by digest |
| --- | --- | --- |
| the machine's own, its image | works | works, and the image runs |
| none, or a wrong password | refused | refused |
| the machine's own, another project's image | | refused |
| expired after `docker login` | refused | refused |
| the job cancelled, or the runner started | refused | refused |

Storage saw 55 layer requests, none with an `Authorization` header. With storage's name below the registry's, Docker 29
did send it. With images on a second SeaweedFS that has its own keys and a name beside the portal's, Docker 29 gave the
same results for the first three rows, that store saw no login either, and the main storage held no image.

**Not proven: a pull on a real Vast or Lambda machine.** The check to run on staging, with Jasper's and Adam's OK
first. Every paid test runs on staging Krater, in a staging project with a budget of its own there, never against
production Krater or production Quilt: staging sends its budget and spend events to Quilt's staging. Before the first
job, check that staging's `KRATER_QUILT_URL` names Quilt's staging, and that the project is a staging one.

1. Give staging its storage for images ([Room for images](#room-for-images)), turn pinning and imports on, and run an
   `images` worker.
2. On Vast, submit a job with `python:3.12-slim`, the command `python -c "print('ok')"`, 1 RTX 3060, at most $0.12 an
   hour, and a maximum runtime of 10 minutes. It must succeed. The job page names the digest, and the portal's access
   log shows `/v2/images/...` answered with 200 and 307.
3. While it runs, read the instance through Vast's API (`GET /api/v0/instances/{id}/`) and its page in the console, and
   look for `kpull_`. Expected: nowhere, or only Vast's own `image_login` field. Its login must already be refused:
   `curl -u <user>:<password> https://<registry host>/v2/` says 401.
4. On Vast, start a box with the same image, stop it for a minute, and start it again. It must come back without a new
   request to `/v2/`. If Vast pulls again there, the start fails, since the login has ended: then boxes need a fresh
   login before each start.
5. On Lambda, submit the job of step 2 on `gpu_1x_rtx6000`. In `/var/log/krater-launch.log`, `Login Succeeded` must be
   there and `kpull_` not.
6. Submit one job with a CUDA image of about 10 GB on Vast, and time the pull against the 30 minutes a machine gets.

Cost: Vast about $0.12 for three rentals of up to 20 minutes at $0.12 an hour, plus up to $0.40 of transfer for the
large image at $0.02 to $0.04 a GB. Lambda about $0.15 to $0.25 for 10 to 20 minutes at $0.69 an hour. In all, less
than $1.

### Room for images

One CUDA image can be 10 GB or more, and by default images share the store with checkpoints and outputs. A full store
fails every running job's uploads, so images stop early (`krater.compute.image_room`):

- An image goes in only while the store stays under 100% less `KRATER_COMPUTE_IMAGE_RESERVE_PERCENT` (40 by default)
  of `KRATER_COMPUTE_STORE_CAPACITY_GB`. Krater counts the buckets at that moment. It checks a SIF before the build
  (from the image's compressed size) and again before the upload, and a copy before its first layer and at each layer.
  The files that build machines are uploading are in no bucket yet, so Krater counts those whole
  ([definition-files.md](definition-files.md)). One image at a time asks for room.
- With no size set, or a store that can't be counted, no image goes in.
- A job whose image has no room waits ("Krater's storage is too full for its image"), and Krater looks again every 15
  minutes, without counting a failed try. The alert "Job images wait for room in the storage" opens. An image bigger
  than images may ever use fails instead.

**Give images a store of their own.** Then they take no space from checkpoints and outputs, and a full image store
stops no job that is running. It's a second SeaweedFS on Patchwork's own hardware, on a disk of its own:

- a container like `storage` in `docker-compose.yml`, with its own keys, data folder and port. `-volume.max` is the
  disk's size in GB less a tenth (a volume is 1 GB);
- a public name beside the portal's, such as `krater-images.example.org`, that reaches its port 8333. Only requests
  with a presigned address have to pass: `GET` and `HEAD` for downloads, and `PUT` for the parts that a build machine
  uploads ([definition-files.md](definition-files.md)) or that a team uploads ([sif-uploads.md](sif-uploads.md)). Before
  a `PUT` from a page, the browser sends an `OPTIONS` to the same address
  ([storage.md](../dev/storage.md#the-store-for-job-images)).
  The proxy can refuse every other method. It must have no limit on
  the size of a body: a part has 64 MB, and nginx takes 1 MB unless it is told otherwise. It must pass the `ETag` header
  of an answer on, and the `Access-Control-` headers. No limit on size or time may cut a layer of several GB off;
- these settings, for the portal and both workers:

| Setting | Value |
| --- | --- |
| `KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL` | The container's address inside, `http://image-storage:8333` |
| `KRATER_COMPUTE_IMAGE_S3_PUBLIC_ENDPOINT_URL` | `https://krater-images.example.org` |
| `KRATER_COMPUTE_IMAGE_S3_BUCKET` | `krater-images`. Each deploy makes it if it's missing (`krater.storage.ensure_bucket`) |
| `KRATER_COMPUTE_IMAGE_S3_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY` | The container's own keys, not the main storage's |
| `KRATER_COMPUTE_IMAGE_STORE_CAPACITY_GB` | The same number as `-volume.max` |
| `KRATER_IMPORT_STORAGE_HOST` | `image-storage`, for Compose itself: the only storage the import worker then uses, and the only one its proxy passes on |

Images may then fill that store: the reserve is for the shared one. Any other S3 service works with the same settings.
`KRATER_COMPUTE_IMAGE_S3_BUCKET` alone gives images their own bucket on the main storage, which still shares its space.
Move or delete the SIFs and copies in the old store **before you change the store**: Krater never looks there again. It
takes an old file for gone when the new store doesn't have it, and forgets where it was.

**When a stored image is gone.** Before it rents a machine for a ready image, the scheduler asks the storage for the
image's file (the SIF, or the copy's first manifest), for 5 seconds at most. If the file is not there, because the store
was changed or lost, Krater makes the image again and the job waits. Storage that doesn't answer doesn't count as a lost
image. An image that goes away after each of five tries fails: then the workers have different storage settings. One lost
layer of a copy shows only when machines can't pull it, and three of those end the copy. So the images need no backup
while their source is still public. If a member deleted the image or made it private, Krater can't make it again, and
the job fails.

**Every pull uses Patchwork's own upload link**, whichever store holds the images: each machine downloads the whole
image from here, once for each rental. A 10 GB image in the 30 minutes a machine gets needs about 45 Mbit/s, so three at
once need about 135 Mbit/s. `KRATER_COMPUTE_IMAGE_MAX_PULLS` (3) is how many machines may pull at the same time: measure
the link, and set it to the upload speed in Mbit/s, divided by 45. A machine counts until its runner starts.

### Running the imports

The import worker (`python -m krater.worker.imports`, `docker build --target import-worker`) serves the `images` queue,
and the main worker the other one, so a long build never holds up the scheduler. It queues no periodic tasks itself.
With Compose, start it with `--profile imports` and set `KRATER_WORKER_QUEUES=default`; without the profile, the main
worker serves both queues. A new queue needs a worker too (`tests/worker/test_image_import_task.py`).

If no worker takes the `images` queue, the "Background jobs are stuck waiting" alert opens after 15 minutes. The shell
submitter (`krater.compute.submit`) asks no registry, so it can't queue a job on a SIF provider.

- **The image** is Krater's plus `apptainer`, the upstream Debian package at a pinned version and checksum, and Trivy
  ([Scanning](#scanning)). Patchwork's fork of `apptainer` has no release to install yet.
- **Permissions.** The build only unpacks and packs files, so it needs no root, no capabilities, no user namespaces and
  no device: the container runs as `krater` with every capability dropped, `no-new-privileges`, Docker's default
  seccomp profile and a read-only root. `/tmp` and the work folder must allow programs to run (no `noexec`).
- **The network.** `apptainer` fetches from a registry the member chose, resolves its name itself and follows its
  redirects. So the container is alone with the egress proxy (`krater/egress_proxy.py`) on a network with no route out.
  The proxy takes HTTPS on port 443 only, looks a name up once, refuses it unless every address is public, and connects
  to the address it checked. A registry on another port than 443 can't be imported from. The network needs Docker Engine
  28.0 or later (`gateway_mode_ipv4=isolated`).
- **The database and the storage** are two fixed ports the proxy passes on. For others than Compose's own, set
  `KRATER_IMPORT_DB_HOST` and `_PORT`, or `KRATER_IMPORT_STORAGE_HOST` and `_PORT`, to the hosts in
  `KRATER_DATABASE_URL` and `KRATER_S3_ENDPOINT_URL` (with a store of their own for images:
  `KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL`). A hosted bucket is its public name and 443. The check
  that the bucket is private at its public address goes through the proxy like the tool. The tool is sent to
  the proxy for plain HTTP too, which the proxy refuses, so a registry can't point it at these ports.
- **`KRATER_COMPUTE_IMAGE_EGRESS_GUARDED=true` and `KRATER_COMPUTE_IMAGE_EGRESS_PROXY`** say that the worker is behind
  that proxy, and where it is. Set both, on the import worker only. Before each build the
  worker proves that the proxy refuses inside addresses and that it has no other way out
  (`krater/compute/egress_guard.py`). If one fails, or in production a setting is missing, it builds nothing, the import
  waits, and the `image_import` alert opens.
- **Disk.** Builds use `KRATER_COMPUTE_IMAGE_WORK_DIR`, about five times the image's compressed size. One stops when
  it has used `KRATER_COMPUTE_IMAGE_WORK_MAX_GB` (30) or `_MAX_FILES` (a million), or when under
  `KRATER_COMPUTE_IMAGE_WORK_MIN_FREE_GB` (15) or `_MIN_FREE_FILES` (500,000) is left on that disk. Krater looks every 2
  seconds. The two limits on files count only on a file system that holds a fixed number of them. Tested on ext4; ZFS
  and XFS work that number out from the free space, so Krater leaves it out there. Give the folder a file
  system of its own where you can, and raise the first limit there for large images.
- **Stopping.** A worker told to stop ends its build or copy at once, deletes its files, and leaves the import waiting
  with no try used. The next copy goes on from the layers that are stored. Give it 90 seconds. A build that is killed
  uses a try, and the next run, or the worker's next start, deletes the files it left. A worker whose heartbeat ends
  stops too, with an error, so that Docker starts it again. A run holds a lock on the work folder; one that can't get
  it builds and deletes nothing.
- **Secrets.** It gets the database and the storage, and placeholders for what else Krater needs to start.

To check a deployed import worker (it stores nothing): `docker compose exec import-worker python -m
krater.compute.check_imports`. It also prints the tools' versions, which the worker logs when it starts.

To turn imports off or go back to a release without them, see
[production.md](../dev/production.md#turning-image-imports-off-or-rolling-back).

Proof on 2026-12-21:

- Against SeaweedFS 4.47 set up as in `docker-compose.yml`: reading an object or listing the compute bucket without a
  login answers 403, and a presigned URL works. After a bucket policy that lets anyone read, the check in step 1 reports
  the bucket as public, so an import stops.
- In Ubuntu 24.04 in Docker on an arm64 Mac, with apptainer 1.6.1 and `registry:2` as the source registry: a SIF built
  by digest from `alpine:3.20` ran. With `--arch amd64`, apptainer built an amd64 SIF and refused to run it on the arm64
  host.
- In the same setup, `ApptainerBuilder` itself, with its empty home folder and short environment, built an amd64 SIF
  from Docker Hub's `alpine:3.20` by digest.
- With the compose file's import worker, on the same Mac: SIFs built from Docker Hub, ghcr.io and quay.io through the
  proxy, and a waiting import of `python:3.12` stored its 386 MB SIF in 79 s while the scheduler ran every minute. A
  registry that redirected a layer to a private address, a name for one or the metadata address failed the build, and so
  did one whose DNS answer turned private between requests; the private server got no request. The same is true for a
  redirect, a token server and a foreign layer at the storage's own forwarded port. With the storage as a hosted bucket
  (public name, HTTPS, no direct route), `check_imports` passed too.
- `pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime` (4.2 GB compressed) became a 4.2 GB SIF in 17 minutes on 2 CPUs, and
  used 20.3 GB of work disk at its peak.

### Scanning

With `KRATER_COMPUTE_IMAGE_SCANS=true` (off by default, and only with imports on), Krater scans every image it stores
for a job, and no job starts on a blocked one, whatever its provider (issue #143). `krater.compute.image_scanner` runs
the scanner, and `krater.compute.image_scan` decides what a finding means.

| Finding | What it does |
| --- | --- |
| A private key, in any layer, or in the image's settings and build steps | Blocks. Nobody can allow it: the machine's host would read it |
| A private key in a folder of tests, examples, documentation or installed packages (`is_sample`) | Warns. Many base images have such keys. Only the folder counts: `/root/.ssh/deploy-test.pem` blocks |
| Another secret (a token, a password) | Warns |
| A high or critical vulnerability that an update fixes | Warns. With `KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE=true` it blocks, until an admin allows it |
| The same in a package with only the kernel's headers (`linux-libc-dev`, `KERNEL_HEADERS`) | Warns. Nothing runs them, and the machine has a kernel of its own |
| A high or critical vulnerability with no fix | Warns |

`image_scan.blocks` is the one place that decides between the two. Vulnerabilities with a fix only warn for now, because
9 of the 10 common images below have some and Patchwork has no base images of its own yet (issue #149). Once it has,
turn the setting on.

**Changing `KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE`.** Set the same value for the portal and both workers, and restart
them. It counts at once for every image that was scanned already, with no new scan: Krater decides from the stored
findings each time (`image_scan.why_blocked`), and not from `ImageScan.blocked`, which holds what the last scan came to.

- **Turned on**, no job starts on an image whose last scan has a vulnerability with a fix that no admin allowed. A job
  that has a machine goes on. One that is queued, or that loses its machine, fails. No alert says so on that day: the
  alert below opens as the rescan reaches each image that wasn't blocked before. Until then the image can be on a later
  page of `/admin/images`, since the page's order follows the last scan, but it says "Blocked" and has the form. What an
  admin allowed earlier stays allowed.
- **Turned off**, images that only their vulnerabilities blocked run again. An import that was blocked starts again with
  the next job on the image. So a job that failed stays failed, and one that still waits for such an import fails too,
  with a reason that says so: submit it again.

- **What is scanned.** The layers of a Docker image, each on its own, so a key that a later layer deletes is found. A SIF
  has only the last state, so the layers are scanned before the SIF is built, and the SIF is built from exactly the
  manifest that was scanned. A copy is scanned after its layers are stored and before it is ready. A SIF from a
  definition file, or one that a team uploaded ([sif-uploads.md](sif-uploads.md)), is scanned as it is
  (`Scanner.scan_sif`): what its build made and deleted again is not in it. Its definition text and labels are scanned
  too.
- **The result** is one `ImageScan` for each project and digest, and later jobs on the digest use it. One rule keeps
  copies and SIFs apart: a private copy starts no job, and is not made, on a result from a SIF alone, since its machine
  gets the deleted files too (`layers_at`). The result holds the kind and the path of each secret, never the secret,
  with the scanner's version and the date of its database. The job's page shows it to everyone who can see the job, and
  `/admin/images` shows all of them. Each lists what stops jobs first, then up to 500 vulnerabilities that have a fix and
  only warn, with the installed and the fixed version, and then 50 of the others. With scans off, neither shows any.
- **A blocked image** fails its import after one try, and its jobs, with a message that names the paths or packages. No
  admin is alerted.
- **A scan that doesn't finish is a failed try**, never a clean scan. The import tries again as after any error.
- **An override** is only for vulnerabilities that block, so with the setting above on. It is on
  `/admin/images`: an admin who isn't on the project's team gives a reason, and it writes an `AuditEvent`
  (`image_vulnerabilities_allowed`). It covers the vulnerabilities of that scan, and the button says how many that is. One
  that a later scan finds blocks the image again. The team then submits the job again.
- **Images stored before scans were turned on**, new SIFs from definition files and uploaded SIFs get their first scan from the same
  worker. A job on one waits ("Krater is scanning its image"), and that image goes first. The others follow, one an
  hour. When the fifth try has failed, jobs on the image fail and the alert "Scanning a stored job image failed" opens
  (the error is in `image_scans`). Until that try ends, jobs wait. Krater then tries it once a day, and jobs wait for that
  try too. A new job on the image starts the five tries again. The alert isn't sent again for the same error. If the
  scan of a private copy fails and only a job on the SIF of the same digest waits, the SIF is scanned.
- **A full disk.** A scan asks for free space first: the image's compressed size (or its SIF's), three times that again
  and 1 GB, but no more on top than an import may use. Without it, or when others fill the disk during the scan, no try is
  used. The job's page says why it waits, the alert "Job images wait for room in the storage" says that the image isn't
  scanned, and Krater tries again after 15 minutes. The others get their scans meanwhile.
- **The rescan.** Each stored image of a project that can run jobs is scanned again after 7 days, first the one whose
  last try is the oldest, at most one image an hour, and only when no import waits. If a scan blocks an image that jobs
  ran or could run, or finds a private key in a blocked one, the alert "Stored job images have new findings that block
  jobs" opens for 7 days, or until an admin allows the image. A job that has a machine goes on. One that is queued, or
  that loses its machine, fails. A new vulnerability that only warns opens no
  alert. So 168 images are the most that get a scan every week.
- **Turned off again**, Krater looks at no result, so jobs run on blocked images again. The results stay. Uploaded SIFs
  then don't run at all, unless `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED` is on
  ([sif-uploads.md](sif-uploads.md#without-scans)).

**How it runs.** Trivy 0.77.0 (Apache-2.0), at a checksum in the `Dockerfile`. Trivy's releases were compromised in March
2026. So take a new version only after a few weeks, as a file, never its action, image or install script. Check it first:
`gh release verify` and `gh release verify-asset`, in `aquasecurity/trivy`. Then change the checksums, and the version in
`TrivyScanner`. Grype finds no secrets, and its database is over twice as big.

- Everything in an image is hostile. Krater unpacks nothing of it on the disk: Trivy reads the compressed
  layers, and a SIF's file system becomes a tar stream (`sqfs2tar`). A SIF with more than one partition, or another file
  system than squashfs, is refused: a scan would miss what an overlay partition holds. The same for a file that
  `sqfs2tar` leaves out, unless it is a socket, which holds nothing, and for more than 1 MB of its warnings.
- An image's config may have 8 MB, as when Krater inspects it: parsed, it takes about 30 times that of the worker's
  memory. A bigger one ends the scan for good.
- Trivy runs with no settings, no secrets and no proxy, so it reaches nothing. It gets 45 minutes, and the disk limits of
  an import. It is the first to be killed when the container runs out of memory, and that is a failed try. A disk
  that is nearly full is not: the image waits for room. But a tool that has more on the disk than its share (1 GB and
  three times the compressed size, `scratch_bytes`) when that happens is a failed try: an image can unpack without end.
- Trivy trusts an image's config: it skips the secret scan of layers that look like a base image's. So Krater gives it a
  config of its own, and the text of the real one as a file in one more layer.
- Trivy looks for no secrets in many paths, such as `/test`, `.git` and `*.bin`. Krater turns these exceptions off, and
  gives Trivy's settings file a random name, since Trivy skips a file of the image with the same name. A private key is
  always reported, as a sample if it is in a folder of tests, examples, documentation or installed packages
  (`is_sample`). Another secret there is left out. Nothing below a `.ssh` or `.gnupg` folder is a sample, a user's name
  in `/home` doesn't count, and `/usr/share` counts only for its folders of tests, examples and documentation.
- Trivy writes only the kind, path, package and versions (`_TEMPLATE`). What it prints is never kept, since it can quote
  the image. A path from an image is shortened and written in plain ASCII.
- **The vulnerability database** comes from `ghcr.io/aquasecurity/trivy-db` (the file itself from
  `pkg-containers.githubusercontent.com`), or from `mirror.gcr.io`, through the egress proxy, once a day. It stays in the
  work folder (`krater-trivy`). One that is too small, from the future, or older than the one Krater has is not used.
  Without a new one the old one serves until it is 7 days old. Then nothing is scanned or imported, no try is used, and
  the `image_import` alert opens. The database has no signature that Krater checks: it trusts HTTPS and the registry.
- A report of any length keeps every private key and every vulnerability with a fix. Of the other findings it keeps 5,000
  of each kind.

**What it doesn't find.** Packages inside JAR files: that needs a second database of over 1 GB. Secrets inside an archive
(`.tar.gz`, `.zip`) or another binary file: any file with a control character in its first 300 bytes. A key in another
form than PEM, PGP or PuTTY text, such as DER or a Java key store. Anything a job downloads when it runs.

**Measured** on 2026-12-22, in the import worker's container on an arm64 Mac, with 2 GB of memory and 1 CPU. "Blocks"
is the number of vulnerabilities that would block the image with `KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE` on. No image
has a private key that blocks:

| Image | Compressed | Time | With a fix | In kernel headers | Blocks | No fix | Private keys (all samples) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ubuntu:24.04` | 0.03 GB | 1 s | 2 | 0 | 2 | 0 | 0 |
| `node:22-slim` | 0.08 GB | 3 s | 36 | 0 | 36 | 13 | 0 |
| `golang:1.25` | 0.32 GB | 12 s | 660 | 492 | 168 | 151 | 3 |
| `rocker/r-ver:latest` | 0.44 GB | 8 s | 7 | 0 | 7 | 510 | 0 |
| `nvidia/cuda:12.8.1-base-ubuntu24.04` | 0.10 GB | 2 s | 20 | 0 | 20 | 0 | 0 |
| `continuumio/miniconda3:latest` | 0.32 GB | 13 s | 148 | 0 | 148 | 108 | 0 |
| `python:3.12` | 0.43 GB | 14 s | 0 | 0 | 0 | 372 | 0 |
| `tensorflow/tensorflow:latest` | 0.64 GB | 31 s | 1 | 0 | 1 | 895 | 0 |
| `quay.io/jupyter/scipy-notebook:latest` | 1.36 GB | 122 s | 2 | 0 | 2 | 516 | 4 |
| `pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime` | 4.22 GB | 69 s | 1189 | 1115 | 74 | 887 | 0 |

Trivy itself took 34 to 319 MB of memory, and up to 3.5 GB of work disk besides the layers (the Jupyter image).

The container reached its 2 GB with the page cache, which the kernel gives back. The database takes about 10 s and 111 MB
of memory to fetch, and 2 GB of disk, or 4 GB while a new one replaces it. All layers of an image are on the work disk at
once during its scan, and an image for a SIF is downloaded twice: for the scan, and by `apptainer`.

**Before turning scans on.** Expect warnings on most images, and none of these 10 blocked. Before
`KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE` goes on, expect many images to be blocked: 9 of these 10 would have been on that
day, with the current tags, and one of them is the image that the job form suggests.

### Signing

With `KRATER_COMPUTE_IMAGE_SIGNING_KEYS` set (empty by default, and only with scans on), Krater signs every SIF, and no
job starts on one without a signature that counts (issue #146). A partner machine checks the signature before it starts
anything. `krater.compute.image_signing` signs, and `runner/imageverify.go` checks.

**What it adds.** A machine always compared the file with the sha256 in Krater's answer. But whoever can change Krater's
storage and its database can change both. The keys that a machine trusts are in its own configuration, and Krater never
sends one. So a machine runs only a file that Krater's import worker signed.

- **The key** is one Ed25519 key pair. The private key is a PEM file that only the import worker can read. `apptainer
  sign` gets its path, never the key, and nothing logs what `apptainer` prints while it signs. The public key is one line
  of text. The key's id is the sha256 of its DER form. A plain key needs no key server, certificate or expiry date, so a
  machine checks a SIF without the internet.
- **An import** is scanned, built, signed and only then hashed and stored. `sif_sha256` is that of the signed file, and
  an unsigned one is never in the storage.
- **A SIF that the team made** (an upload, or a build of its definition file) is signed right after a scan that lets
  jobs run on it. The worker reads the file again, compares its sha256 with the scanned one, signs it, and stores it as a
  new file. Then the row points to that file, and the hourly cleanup deletes the unsigned one when no machine is still
  downloading it. The team keeps seeing the sha256 of its own file (`team_sha256`). The job's page shows both.
  Signatures of others in the file are removed, because `apptainer verify` wants all of them to be from the one key that
  it gets. Their team can check them in its own copy.
- **A blocked SIF** gets no signature until its scan blocks it no longer.
- **When signing fails,** the try counts like a failed import or scan: five tries, then the `image_import` alert for an
  import, or `image_scan` for a SIF that the team made, and the jobs on the SIF fail. A worker without the right key
  builds and signs no SIF, and the `image_import` alert opens. Copies for Vast and Lambda go on: a copy isn't a SIF, and has no signature.

**On the machine.** After the download the agent compares the size and the sha256, and then runs `apptainer verify` with
each key of its configuration (`image_keys`, [partner.md](partner.md#the-machine-agent)) until one fits. Every part of
the file must have a signature of that key. The runner compares the same file with the same sha256 again right before the
start. If no key fits, or the file isn't the one that Krater named, nothing of it runs, and the agent says so. The job
fails with "Its image failed verification, so nothing of it ran. An admin has been told.", and the alert "A machine
refused a job's image" opens. If the check itself can't be done, for example on a bad disk, the job goes to another machine.

**What signing doesn't cover.**

- A signature says that Krater's import worker made or scanned the file, and not for which project. Somebody who can
  write to the database and the storage could give one project's job another signed SIF, or put a file of theirs through
  the normal scan.
- The import worker runs `apptainer` and Trivy on images that anybody made. Who takes over that process can sign with
  its key. The container's limits ([Running the imports](#running-the-imports)) are what protects it.
- Some fields of a SIF's header, such as its time stamps, are in no signature. The sha256 covers them.

#### Turning signing on

The settings are the same for the portal and all workers, except the key's file. Do it on staging first.

1. Update the agent on every partner machine ([partner.md](partner.md#daily-work)). An agent before 1.1.0 refuses to
   start with `image_keys` in its configuration.
2. Make the key on a computer that you trust, and not on a server:

   ```bash
   umask 077
   uv run python -m krater.compute.image_signing new image-signing-key.pem
   ```

   It prints the public key and the key's id. Put the file in the secret store (agenix) and delete the copy. Keep a
   backup there: without it you must rotate.
3. Give the file to the import worker only, as `KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE`, readable by its user (uid 999).
   With Compose, set `KRATER_IMAGE_SIGNING_KEY_PATH` to its path on the host.
4. Put the public key in `image_keys` on each partner machine: run the setup script again with the new configuration
   (`--config`), compare the key id that it shows with the one from step 2, and restart the service. From now on that
   machine takes only signed images: with signing still off it gets no jobs.
5. Set `KRATER_COMPUTE_IMAGE_SIGNING_KEYS` to the public key for the portal and every worker, and restart them. Start
   the import worker first.
6. `docker compose exec import-worker python -m krater.compute.check_imports` signs a small SIF and checks it.
   `/admin/compute/partner` shows "No image key" at each machine that gets no jobs.

Steps 4 and 5 can go in either order. In between, jobs for partner machines wait, and none fails: a job that was given
to a machine just before its keys changed goes back to the queue.

**SIFs that are stored already** get their signature when a job needs them. An import is built again from its image, not
signed as it is: only the database says that Krater built the stored file. If the image is gone from its registry, the
job fails. An upload or a definition build is scanned again and signed. When nothing waits, the worker does one of them
an hour.

**Lambda** runs containers and no SIFs, so it checks no signature. A new provider with `runs_sif` must verify before it
may run signed images (`OfferQuery.must_verify`, [providers.md](providers.md)).

**To turn signing off,** remove `KRATER_COMPUTE_IMAGE_SIGNING_KEYS`, and `image_keys` on the machines. A machine that
still has keys gets jobs only on SIFs that were signed with one of them.

#### Changing the key

The first key in `KRATER_COMPUTE_IMAGE_SIGNING_KEYS` signs. The others are older keys, whose SIFs still count. Krater and
a machine take 16 keys at most.

1. Make the new key (step 2 above).
2. Add its public key to `image_keys` on every partner machine, **beside** the old one, and restart the agents.
3. Put the new private key in the import worker's file, and set `KRATER_COMPUTE_IMAGE_SIGNING_KEYS=<new>,<old>`
   everywhere. New SIFs get the new key's signature. The stored ones keep theirs, and still run.
4. Delete the old private key. Keep the old public key in the settings and on the machines while SIFs that it signed are
   in use, and keep it published for archived SIFs.

**If somebody else may have the old private key,** do steps 1 to 3, but leave the old key out of `image_keys` and of the
setting. Jobs then wait while Krater builds the imports again, and scans the teams' SIFs again and signs them with the
new key. Say in the record of keys from which date the old key's signatures prove nothing.

#### Checking an archived SIF

`https://<Krater's address>/image-signing-keys` shows the public keys with their ids, without a login. Whoever archives
SIFs keeps those keys with them. To check one, with Apptainer 1.6 or later and no internet:

```bash
# image-key.pem holds one block of that page, from its BEGIN line to its END line
apptainer verify --key image-key.pem image.sif     # "Verified signature(s)", exit code 0
sha256sum image.sif                                # the "signed file sha256" on the job's page
```

For a SIF from before a rotation, use the block of the older key. `/admin/images` shows which key signed an import.

#### When a machine refuses an image

A signed file that doesn't verify isn't a normal fault. Look at the alert's job, and then:

1. If the machine's `image_keys` changed a moment ago, or it has other keys than Krater, compare the ids on
   `/admin/compute/partner`. Krater gives a machine only SIFs of keys that it reported.
2. Else take the file in the storage for changed. Compare its sha256 with `sif_sha256`, and keep a copy. Look at who
   could write to the bucket and to the database.
3. Krater builds a refused import again for the next job on its image. The refused file stays in the storage until then.
   A SIF that the team made stays refused: have the team upload it again, or build its definition file again.

**Proof** on 2026-12-23, with Apptainer 1.6.1 in containers without a network, on an arm64 Mac: the import worker's own
image signed SIFs with a current, an older and a foreign key. The agent's check, as an account without rights and with
both the current and the older key, passed the first two. Without the older key it refused the second. It always refused
the foreign one, an unsigned one, and one with a changed byte. The CI job `sandbox` does the same through the whole agent with its sandbox, and sees that no
command starts (`TestSandboxRunsOnlyImagesOfATrustedKey`).

### Deleting images

A project's SIFs and copies are deleted with its other compute files, on the date it got when it finished
(`compute_watch.delete_due_files`, `krater.compute.image_cleanup`), from whichever store holds the images. The finish
message tells the team, and the audit event counts them (`image_objects`, `image_bytes`).

- **The database goes first.** Each import and copy becomes `failed`, with a fixed text as its `error`, and that is
  committed before any file is deleted. So a ready image never lacks its files, and a later job makes it again. The
  scheduler doesn't: it makes only a ready image again whose file is gone. A stop in between leaves files that no ready
  image uses, and the next hourly run deletes them. `/admin/images` shows such an import as "Deleted".
- **What keeps an image.** A job on it that is starting, running, paused or stopped. The project's other files go all the
  same, and it gets its `files_deleted_at` only when the image is gone too, on a later run. A queued job is cancelled
  first: a finished project can't start it, and with its provider off nothing else would end it.
- **After a storage error** the run soon leaves that store alone, since it holds a lock at each delete, and the next run
  tries again. One file that never goes doesn't keep the others. An import keeps its `sif_key` until that file is gone,
  so the file is found wherever it is in that store.
- **A project whose other files are gone already,** deleted by a release that kept images, still loses its images.
- **Definition builds** that no new job can run go in projects that go on, too
  ([definition-files.md](definition-files.md), "Deletion").
- **Uploaded SIFs** follow the same rules, and their team can delete one ([sif-uploads.md](sif-uploads.md#deletion)).
- **Leftovers.** Every hour, with imports on or off, the worker also deletes each stored SIF that its import doesn't
  point to, unless a machine still gets it, and each layer that no ready copy of the project uses, and aborts each unfinished upload of one: a try stored
  it and then failed, or its worker was killed. It leaves an import that is still waiting alone, and all layers of a
  project with a copy that is still waiting, since a try may be storing files at that moment.

The storage count keeps job images apart from the project's other files (`storage_usage`, scope
`job-images:<project id>`), and they don't count against its quota: members can't delete them. Images on a storage
service of their own count for their projects too, but not in the total that is compared with the size of the main store.

### Before turning imports on

- Turn digest pinning on first ([Before turning pinning on](#before-turning-pinning-on)).
- Give images a store of their own, and set its size ([Room for images](#room-for-images)). An active project
  keeps all of its images.
- Measure the upload link and set `KRATER_COMPUTE_IMAGE_MAX_PULLS`.
- Check the host names, and run the staging check ([Private pulls](#private-pulls)).
- Run the import worker, and `krater.compute.check_imports` in it. It serves copies for Vast and Lambda too. The check
  also tries the scanner if scans are on, and fetches its database (4 GB of work disk for a moment).
- Keep `KRATER_COMPUTE_IMAGE_IMPORTS` and the storage settings for images the same for the portal and both workers.

### Upgrading with imports already on

Nothing should have imports on before this release. If a deployment does, set these before the upgrade, or turn imports
off first:

- `KRATER_COMPUTE_STORE_CAPACITY_GB` (or `KRATER_COMPUTE_IMAGE_STORE_CAPACITY_GB`, for a store of their own). Without a
  size no image goes in, so jobs wait until it is set, and the alert "Job images wait for room in the storage" opens.
- `KRATER_COMPUTE_IMAGE_REGISTRY_HOST`, if the storage's public name is the portal's or below it. Krater refuses to start
  until the names are right ([Private pulls](#private-pulls)).
- Vast and Lambda jobs then run from Krater's copy too, so the portal's `/v2/` must be reachable from the internet.
  Queued jobs get their copy on the scheduler's next pass. SIFs that are already built keep their place in the storage.

### Not built yet (#132 follow-ups)

Archiving SIFs to Stash, and Patchwork's base images.

## A team's own definition file

Instead of an image, a job can name an Apptainer definition file that Patchwork reviewed and built:
[definition-files.md](definition-files.md).

## A team's own SIF

When an admin allowed it for the project, a job can name a SIF that the team uploaded:
[sif-uploads.md](sif-uploads.md).

## Admin review (`/admin/images`)

Admins see every image members have named, with each digest machines got and how many. **Inspect** asks the registry
for the linux/amd64 image's config and stores what it said (`ImageInspection`): entrypoint, command, user, working
directory, environment, labels, exposed ports, size, and the build history (each Dockerfile step as the image records
it). Inspect a digest to see what a job ran; inspecting a tag shows what it points to now. A job's page shows its
machine's digest, with an Inspect button for admins. Krater replaces the entrypoint with its bootstrap either way.

The same page lists the imports (`krater.services.image_imports`), failed ones first: the project, the source image and
digest, the state, the tries, the error, the SIF's size and sha256, the times, and the queued jobs that wait for it.
**Try again** gives a failed import all its tries again, once however often it's clicked, and writes an `AuditEvent`
(`image_import_retried`). The worker then builds it with no job waiting for it (`image_imports.retried_at`, until the
import is ready or fails again). The button is there only while the project can run jobs and imports are on. The jobs
that failed with the import stay failed. The page has no download: a SIF can hold a project's private data.

The scans are there too ([Scanning](#scanning)), images that a scan blocked first, with a form to allow an image that its
vulnerabilities block.

Members' images are public only: Krater has no logins for their registries, so a private image can't be inspected,
copied, or pulled by a machine.

## Safety

An image reference can name any host, and Krater runs where it can reach internal services. So `krater.registry`,
the only code that talks to registries:

- uses HTTPS only;
- refuses a host that is, or resolves to, a loopback, private, link-local or other non-public address, and names such
  as `localhost` or `*.internal`; it checks the registry, its token server, and every redirect (blobs redirect to a
  CDN) one hop at a time, and never sends the registry's token to a redirect;
- checks the manifest and config against their digests;
- caps every answer (1 MB for a manifest, 8 MB for a config), and refuses one that is compressed for the way;
- ends each question (a digest, an image's details or its size) within 20 seconds in all, with every request, redirect
  and token it needs. The scheduler also adds up what each registry costs it: the time over three
  seconds of each question in the last five minutes. At 15 seconds it doesn't ask that registry for five minutes, so
  it doesn't wait for it on every pass; until then it counts as a registry that can't be asked. One timeout of the
  whole question does that, one slow answer of 10 seconds doesn't. A registry is a host at the usual port, however an
  image spells it; all other ports of a host count together, apart from it. One question is still asked in a pause:
  the size of the image whose digest Krater just got, if that took less than 10 seconds. The portal never pauses a
  registry. Known limit: a whole pass has no limit of its own, so many slow registries, or many answers just under
  three seconds, add up;
- counts an answer it can't read as a registry that can't be asked: a manifest or config that isn't a JSON object, or
  layer sizes that aren't whole numbers or come to more than 1 TB. If starting one job still fails in a way nothing
  expected, the scheduler undoes that job's changes, notes it for the admin alert and goes on with the next job.
