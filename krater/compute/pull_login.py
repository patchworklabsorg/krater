"""The login a rented machine uses to pull its job's image from Krater (docs/compute/images.md, "Private pulls").

A machine's host can read any login the machine is given. So each machine gets its own, which pulls one image and
nothing else, and only until the machine has it: the login stops working when the runner starts, when the machine or
its job ends, or after `LIFETIME`. Krater keeps only its sha256.
"""

from __future__ import annotations

import hmac
import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from krater.compute.runner_api import hash_token
from krater.models import ComputeInstance
from krater.models.compute_job import ACTIVE_JOB_STATES
from krater.providers.launch import LOGIN_PREFIX, ImageLogin
from krater.services.errors import NotAllowed

#: The backstop. A machine gets 30 minutes to start its container (`scheduler.PROVISION_TIMEOUT`), and then the runner's
#: start deadline; a Lambda machine pulls the image only in that second part. Each layer is asked for with the login, so
#: a login that ends mid-pull fails it.
LIFETIME = timedelta(minutes=90)


#: How every refusal of Krater's registry begins, for the scheduler to know one in a machine's status.
REFUSED = "This login can't pull"


def issue(instance: ComputeInstance, host: str, *, now: datetime) -> ImageLogin:
    """A new login for `instance`, which must have its id. The caller commits before the machine is rented."""
    password = LOGIN_PREFIX + secrets.token_urlsafe(32)
    instance.pull_token_hash, instance.pull_expires_at = hash_token(password), now + LIFETIME
    return ImageLogin(host=host, user=instance.id.hex, password=password)


def revoke(instance: ComputeInstance) -> None:
    instance.pull_token_hash = None


def authenticate(session: Session, user: str, password: str, *, now: datetime) -> ComputeInstance:
    """The machine this login is for: it may pull its job's `image_copy`, and nothing else. Raises `NotAllowed` for
    anything else, never saying what was wrong."""
    refused = NotAllowed(f"{REFUSED} images from Krater.")
    try:
        instance = session.get(ComputeInstance, uuid.UUID(hex=user))
    except ValueError:
        raise refused from None
    if instance is None or instance.pull_token_hash is None or instance.pull_expires_at is None:
        raise refused
    if not hmac.compare_digest(instance.pull_token_hash, hash_token(password)):
        raise refused
    ended = not instance.is_live or instance.destroy_requested_at is not None
    if ended or instance.runner_starts > 0 or now >= instance.pull_expires_at:
        raise refused
    job = instance.job
    if job.state not in ACTIVE_JOB_STATES or job.image_copy is None or not job.image_copy.ready:
        raise refused
    return instance
