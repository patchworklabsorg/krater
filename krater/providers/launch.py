"""What Krater starts on a rented machine, before any provider's launch modes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

#: Every pull login's password starts with it, so that `hide_logins` finds one in a provider's words.
LOGIN_PREFIX = "kpull_"
_LOGIN = re.compile(re.escape(LOGIN_PREFIX) + r"[A-Za-z0-9_-]+")


def hide_logins(text: str) -> str:
    """`text` without any pull login: a provider may repeat the `docker login` it ran, and Krater keeps its words."""
    return _LOGIN.sub(LOGIN_PREFIX + "[hidden]", text)


@dataclass(frozen=True)
class ImageLogin:
    """What a machine needs for `docker login`, to pull its job's image (`krater.compute.pull_login`)."""

    host: str
    user: str
    #: Random, and what a registry login calls its password.
    token: str = field(repr=False)


@dataclass(frozen=True)
class Launch:
    """A machine to start: the member's image, Krater's bootstrap (`krater.compute.launch`) and the runner's
    environment. Each provider turns it into its own create request (`ProviderInfo.create_request`): how the
    bootstrap gets to run is the provider's business, what it runs is Krater's.

    A job's bootstrap is the container's main process and never returns. A box's runs as a startup script after the
    provider has set up SSH, and returns once the runner is in the background.
    """

    image: str
    disk_gb: int
    label: str
    bootstrap: str
    box: bool = False
    #: An interruptible rental at this bid (dollars per hour); `None` on demand.
    bid_price: Decimal | None = None
    env: dict[str, str] = field(default_factory=dict)
    #: The job's SIF in the compute bucket (`krater.compute.image_import`), for a provider that runs SIF files
    #: (`ProviderInfo.runs_sif`). `None` everywhere else.
    sif_key: str | None = None
    #: The sha256 and size of exactly that file, for the machine to check its download.
    sif_sha256: str | None = None
    sif_bytes: int | None = None
    #: The id of the key that signed it (`krater.signing_keys`). `None`: it isn't signed.
    sif_signed_by: str | None = None
    #: The sha256 of the runner the bootstrap fetches, for a machine that runs it on the host without the bootstrap.
    runner_sha256: str | None = None
    #: The GPUs the job asked for. A provider that rents whole machines of the offer's size ignores it; one that
    #: shares a machine between jobs (partner compute) gives the job this many.
    num_gpus: int = 1
    #: The job is a cluster's: it gets the whole machine, and nothing else runs there.
    whole_machine: bool = False
    #: The cluster, by id, for a provider whose machines keep its checkpoint copies.
    cluster_id: str | None = None
    #: The job's project, by id, for a provider whose machines keep a folder per project (partner compute).
    project_id: str | None = None
    #: How the machine signs in to pull `image`, when it is Patchwork's private copy. `None`: without a login.
    login: ImageLogin | None = None

    def __repr__(self) -> str:
        # `env` carries the runner's token; never put values in a repr or a log line.
        return f"Launch(image={self.image!r}, label={self.label!r}, box={self.box}, env_keys={sorted(self.env)})"
