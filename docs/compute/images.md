# Container images

Members name a public container image for each job or box (`ghcr.io/me/train:v3`, `ubuntu:24.04`). Krater doesn't
store images: the rented machine pulls the image from its registry. What Krater does with images:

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

With `KRATER_COMPUTE_IMAGE_IMPORTS=true` (off by default), Krater builds an Apptainer SIF from the image of each job on
a provider that runs only SIF files (`ProviderInfo.runs_sif`), and the job runs that SIF (`krater.compute.image_import`,
issue #132). Docker providers (Vast, Lambda) run the member's own image, pinned to the digest its tag has at each
rental, as described above. Imports need `KRATER_COMPUTE_PIN_IMAGE_DIGEST=true`: Krater refuses to start without it.

**Nothing Krater stores is public.** An image can hold a project's private keys, and some projects stay private until
they end. So a SIF goes only to the compute bucket, and Krater makes no copy in a container registry. An import belongs
to one project: a digest that another project names never leads to this project's SIF, at the price of a second build
when two projects use the same image.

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
  4. Uploads the SIF as `images/<project id>/<digest hex>/<sha256 of the SIF>.sif`, and records its key, its size and
     the sha256 of exactly the stored file (`sif_key`, `sif_bytes`, `sif_sha256`). `images/` is outside `projects/`, so
     the cleanup of abandoned job uploads never touches it.

  Any error is a failed try, kept as the import's `error`; a try the worker never finished counts too. The next
  tries come after 2, 10, 30 and 60 minutes. After the fifth the import fails and the worker opens an admin alert (`image_import`, at the first failure).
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
a link, for 5 minutes at a time ([partner.md](partner.md#the-jobs-image)). The admin alert
goes to a Slack channel, so it names the import and the project, never the image or the tool's error; the worker's log
does the same. The error is in `image_imports.error`, and the member is told only that the build failed. Events for
Quilt and Stash carry no image names.

### Running the imports

The import worker (`python -m krater.worker.imports`, `docker build --target import-worker`) serves the `images` queue,
and the main worker the other one, so a long build never holds up the scheduler. It queues no periodic tasks itself.
With Compose, start it with `--profile imports` and set `KRATER_WORKER_QUEUES=default`; without the profile, the main
worker serves both queues. A new queue needs a worker too (`tests/worker/test_image_import_task.py`).

If no worker takes the `images` queue, the "Background jobs are stuck waiting" alert opens after 15 minutes. The shell
submitter (`krater.compute.submit`) asks no registry, so it can't queue a job on a SIF provider.

- **The image** is Krater's plus `apptainer`, the upstream Debian package at a pinned version and checksum. Patchwork's
  fork has no release to install yet.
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
  `KRATER_DATABASE_URL` and `KRATER_S3_ENDPOINT_URL`. A hosted bucket is its public name and 443. The check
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
- **Stopping.** A worker told to stop ends its build at once, deletes its files, and leaves the import waiting with no
  try used. Give it 90 seconds. A build that is killed uses a try, and the next run, or the worker's next start, deletes
  the files it left. A worker whose heartbeat ends stops too, with an error, so that Docker starts it again. A run holds
  a lock on the work folder; one that can't get it builds and deletes nothing.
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

### Before turning imports on

- Turn digest pinning on first ([Before turning pinning on](#before-turning-pinning-on)).
- Make room in the compute bucket, and build the guard that stops imports before they fill it. Nothing limits or
  deletes SIFs yet, and they share the store with checkpoints and outputs: a full store stops every job's uploads.
- Run the import worker, and `krater.compute.check_imports` in it.
- Keep `KRATER_COMPUTE_IMAGE_IMPORTS` the same for the portal and both workers.

### Not built yet (#132 follow-ups)

Docker providers running Patchwork's own private copy (a login that a rented machine holds is visible to that machine's
host, so it must cover one image for one job and expire), scanning each import (and blocking on fixable high or critical
findings), signing, uploading a SIF instead of naming an image, archiving SIFs to Stash, deleting a project's SIFs after
it ends, Patchwork's base images, an admin page for imports, and the runner's host mode for SIF providers
([runner.md](runner.md#on-a-provider-that-runs-sif-files)).

## Admin review (`/admin/images`)

Admins see every image members have named, with each digest machines got and how many. **Inspect** asks the registry
for the linux/amd64 image's config and stores what it said (`ImageInspection`): entrypoint, command, user, working
directory, environment, labels, exposed ports, size, and the build history (each Dockerfile step as the image records
it). Inspect a digest to see what a job ran; inspecting a tag shows what it points to now. A job's page shows its
machine's digest, with an Inspect button for admins. Krater replaces the entrypoint with its bootstrap either way.

Images are public only: Krater has no registry logins, so a private image can't be inspected, and couldn't be pulled
by the machine either.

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
