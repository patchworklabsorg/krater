# syntax=docker/dockerfile:1
#
# Builds for both amd64 and arm64 (e.g. `docker buildx build --platform linux/amd64,linux/arm64 .`):
# both `python:3.12-slim` and the `uv` image below publish multi-arch manifests, and nothing here
# pins an architecture.
# Krater Compute's runner: a static linux/amd64 binary the portal serves to rented machines (krater/compute/launch.py).
# Always amd64, whatever this image is built for: it runs on Vast's x86-64 hosts, not here.
FROM --platform=$BUILDPLATFORM golang:1.25 AS runner
WORKDIR /src
COPY runner/ ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "-s -w" -o /out/krater-runner-linux-amd64 .
# What the partner machines' updates ask for (GET /runner/v1/agent): the agent's version, and the setup script it goes with.
RUN version=$(sed -n 's/^const agentVersion = "\([0-9.]*\)"$/\1/p' agent.go) && test -n "$version" \
    && printf '{"version": "%s", "setup_sha256": "%s"}\n' "$version" "$(sha256sum <setup-machine.sh | cut -d' ' -f1)" \
        >/out/agent.json

# The gateway for shells in running jobs (docs/compute/shell.md). It is in the app's image, so a deploy has one image, and
# runs as a service of its own: `/app/gateway/dist/krater-gateway`.
FROM --platform=$BUILDPLATFORM golang:1.26 AS gateway
ARG TARGETARCH
WORKDIR /src
COPY gateway/ ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -trimpath -ldflags "-s -w" -o /out/krater-gateway .

# Apptainer, for the `import-worker` target only: the upstream package for Debian, at a version and checksum.
FROM scratch AS apptainer-amd64
ADD --checksum=sha256:d860e47bad0fc271415d68fe8529ad9ab47cb01dc2c23c204aa646174f4a69de \
    https://github.com/apptainer/apptainer/releases/download/v1.6.1/apptainer_1.6.1-trixie+_amd64.deb /apptainer.deb
FROM scratch AS apptainer-arm64
ADD --checksum=sha256:7269d5c3648ba28e3712530bea9b7ce64eee6c026fbe939804d8c579ae5ae26d \
    https://github.com/apptainer/apptainer/releases/download/v1.6.1/apptainer_1.6.1-trixie+_arm64.deb /apptainer.deb
FROM apptainer-${TARGETARCH} AS apptainer

# Trivy, for the same target (krater/compute/image_scanner.py). Its releases were compromised in March 2026, so only ever
# a file by its checksum, a few weeks old, whose release passes `gh release verify` (docs/compute/images.md, "Scanning").
FROM scratch AS trivy-amd64
ADD --checksum=sha256:c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6 \
    https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz /trivy.tar.gz
FROM scratch AS trivy-arm64
ADD --checksum=sha256:fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595 \
    https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-ARM64.tar.gz /trivy.tar.gz
FROM trivy-${TARGETARCH} AS trivy

FROM python:3.12-slim AS app

# Copy the `uv` and `uvx` binaries from Astral's official image rather than installing via pip.
COPY --from=ghcr.io/astral-sh/uv:0.8.17 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/home/krater/.cache/uv \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# The app runs as krater (uid and gid 999, as before). Every file under /app is written as krater, by
# COPY --chown and by `uv sync` running as krater, so no `chown -R` layer copies the whole venv again.
# That step took minutes on a slow disk.
RUN groupadd --system --gid 999 krater \
    && useradd --system --uid 999 --gid krater --create-home --home-dir /home/krater krater \
    && install -d -o krater -g krater /app
WORKDIR /app
USER krater

# Install dependencies before copying the rest of the source, so `docker build` caches this layer as
# long as pyproject.toml / uv.lock haven't changed.
COPY --chown=krater:krater pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/home/krater/.cache/uv,uid=999,gid=999 \
    uv sync --frozen --no-install-project --no-dev

COPY --chown=krater:krater . .
RUN --mount=type=cache,target=/home/krater/.cache/uv,uid=999,gid=999 \
    uv sync --frozen --no-dev
# Root's, so the app can't change what it serves.
COPY --from=runner /out/krater-runner-linux-amd64 /out/agent.json /app/runner/dist/
COPY --from=gateway /out/krater-gateway /app/gateway/dist/

# The commit this image was built from, for /healthz (CI passes it; a local build leaves it empty).
ARG KRATER_REVISION=""
ENV KRATER_REVISION=$KRATER_REVISION

EXPOSE 8000

# The portal is the default; docker-compose.yml overrides `command` for `migrate` and `worker`.
CMD ["uvicorn", "krater.web.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

# `docker build --target import-worker`: the app plus Apptainer, Trivy and `sqfs2tar` (squashfs-tools-ng), for the
# `images` queue (krater/compute/image_import.py, docs/compute/images.md). mksquashfs is held to the import worker's CPUs
# and memory; by default it takes every CPU and a quarter of the host's memory. /work is where docker-compose.yml mounts
# the volume.
FROM app AS import-worker
USER root
COPY --from=apptainer /apptainer.deb /tmp/apptainer.deb
COPY --from=trivy /trivy.tar.gz /tmp/trivy.tar.gz
RUN apt-get update \
    && apt-get install -y --no-install-recommends /tmp/apptainer.deb squashfs-tools-ng \
    && tar -xzf /tmp/trivy.tar.gz -C /usr/local/bin --no-same-owner trivy \
    && rm -rf /tmp/apptainer.deb /tmp/trivy.tar.gz /var/lib/apt/lists/* \
    && sed -i -e 's/^mksquashfs procs = .*/mksquashfs procs = 2/' -e 's/^# mksquashfs mem = .*/mksquashfs mem = 1G/' \
        /etc/apptainer/apptainer.conf \
    && grep -qx 'mksquashfs procs = 2' /etc/apptainer/apptainer.conf \
    && grep -qx 'mksquashfs mem = 1G' /etc/apptainer/apptainer.conf \
    && install -d -o krater -g krater /work
USER krater
CMD ["python", "-m", "krater.worker.imports"]

# Last, so a build with no target is the app.
FROM app
