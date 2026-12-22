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
