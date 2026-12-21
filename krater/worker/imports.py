"""The import worker: `python -m krater.worker.imports` (docs/compute/images.md, "Running the imports").

It is the worker of `krater.worker.app` for the `images` queue alone, with three differences. It queues no periodic
tasks (`import_app`). When it is told to stop, it stops a running build at once instead of waiting for it. It logs the
versions of the tools it builds with.
"""

from __future__ import annotations

import logging

from krater.compute.image_import import tool_versions
from krater.worker.app import import_app

logger = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("krater.worker.imports: %s", ", ".join(tool_versions()))
    # Two at a time: builds take turns (the task's lock), and other work on the queue doesn't wait for one.
    import_app.run_worker(queues=["images"], concurrency=2, shutdown_graceful_timeout=0)


if __name__ == "__main__":
    main()
