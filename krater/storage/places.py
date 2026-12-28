"""Where each of Krater's three stores is: the S3 service, the bucket and the login, from the settings.

- `gallery`: proposal and gallery pictures, on the main storage (`KRATER_S3_*`).
- `compute`: checkpoints, outputs, workspaces, inputs and models. A bucket on the main storage, or on a service of its
  own (`KRATER_COMPUTE_S3_*`). While it moves from the one to the other it is on both (docs/dev/r2.md).
- `images`: the images that jobs run from. A bucket on the main storage, or on a service of its own
  (`KRATER_COMPUTE_IMAGE_S3_*`). Without either they are in the compute bucket, under `images/`. They never go along to
  the compute store's own service: then they need one of the two (`Settings._compute_service_is_complete`).

Whoever needs to know which service a store is on asks here, never the settings: which ones count depends on the others.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from krater.config import Settings

GALLERY, COMPUTE, IMAGES = "gallery", "compute", "images"
#: As `krater.compute.image_import.IMAGES_PREFIX`.
IMAGES_PREFIX = "images/"
#: `Place.space` of the main storage.
MAIN = "main"


@dataclass(frozen=True)
class Place:
    endpoint_url: str
    public_endpoint_url: str
    region: str
    bucket: str
    access_key_id: str
    secret_access_key: str = field(repr=False)
    #: Stores with the same one fill the same space, of `capacity_gb`.
    space: str
    #: 0: Krater doesn't know.
    capacity_gb: int = 0

    def settings(self, settings: Settings) -> Settings:
        """`settings` with this place as the main storage, for `S3ObjectStore`."""
        return settings.model_copy(
            update={
                "s3_endpoint_url": self.endpoint_url,
                "s3_public_endpoint_url": self.public_endpoint_url,
                "s3_region": self.region,
                "s3_bucket": self.bucket,
                "s3_access_key_id": self.access_key_id,
                "s3_secret_access_key": self.secret_access_key,
            }
        )


def home(settings: Settings, store: str) -> Place:
    """Where `store` is by its own settings. For a compute store that moves: where it moves to."""
    main = Place(
        endpoint_url=settings.s3_endpoint_url,
        public_endpoint_url=settings.s3_public_endpoint_url,
        region=settings.s3_region,
        bucket=settings.s3_bucket,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        space=MAIN,
        capacity_gb=settings.compute_store_capacity_gb,
    )
    if store == GALLERY:
        return main
    if store == COMPUTE:
        if not settings.compute_s3_endpoint_url:
            return replace(main, bucket=settings.compute_s3_bucket)
        return Place(
            endpoint_url=settings.compute_s3_endpoint_url,
            public_endpoint_url=settings.compute_s3_public_endpoint_url or settings.compute_s3_endpoint_url,
            region=settings.compute_s3_region,
            bucket=settings.compute_s3_bucket,
            access_key_id=settings.compute_s3_access_key_id,
            secret_access_key=settings.compute_s3_secret_access_key,
            space=COMPUTE,
            capacity_gb=settings.compute_s3_capacity_gb,
        )
    if store != IMAGES:
        raise ValueError(f"no store {store!r}")
    if not settings.compute_image_s3_endpoint_url:
        return replace(main, bucket=settings.compute_image_s3_bucket or settings.compute_s3_bucket)
    return Place(
        endpoint_url=settings.compute_image_s3_endpoint_url,
        public_endpoint_url=settings.compute_image_s3_public_endpoint_url or settings.compute_image_s3_endpoint_url,
        region=settings.compute_image_s3_region,
        bucket=settings.compute_image_s3_bucket,
        access_key_id=settings.compute_image_s3_access_key_id,
        secret_access_key=settings.compute_image_s3_secret_access_key,
        space=IMAGES,
        capacity_gb=settings.compute_image_store_capacity_gb,
    )


@dataclass(frozen=True)
class Move:
    """The compute store's move from the main storage to its own service (docs/dev/r2.md)."""

    old: Place
    new: Place
    #: Whether Krater writes to `new`.
    uses_new: bool


def move(settings: Settings) -> Move | None:
    """The move that goes on, if any (`KRATER_COMPUTE_S3_MOVE`)."""
    if not settings.compute_s3_move or settings.s3_mode == "fake":
        return None
    old = replace(home(settings, GALLERY), bucket=settings.compute_s3_old_bucket)
    return Move(old, home(settings, COMPUTE), uses_new=settings.compute_s3_move == "new")


def sides(settings: Settings, store: str) -> tuple[Place, ...]:
    """Every place that has files of `store`: two while it moves. The first is the one that Krater writes to."""
    moving = move(settings) if store == COMPUTE else None
    if moving is None:
        return (home(settings, store),)
    return (moving.new, moving.old) if moving.uses_new else (moving.old, moving.new)


def written(settings: Settings, store: str) -> Place:
    """Where Krater writes `store`'s files now."""
    return sides(settings, store)[0]


def public_urls(settings: Settings, *stores: str) -> list[str]:
    """The addresses that a browser or a machine gets signed links to, for `stores`, each once."""
    return list(dict.fromkeys(side.public_endpoint_url for store in stores for side in sides(settings, store)))


def apart(settings: Settings, store: str) -> bool:
    """Whether `store` takes no space from the compute store."""
    return written(settings, store).space != written(settings, COMPUTE).space


__all__ = ["COMPUTE", "GALLERY", "IMAGES", "Move", "Place", "apart", "home", "move", "public_urls", "sides", "written"]
