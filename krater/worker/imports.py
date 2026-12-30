"""The import worker: `python -m krater.worker.imports` (docs/compute/images.md, "Running the imports").

It is the worker of `krater.worker.app` for the `images` queue alone, with four differences:

- It queues no periodic tasks: the main worker does, and while that one is down they would only pile up.
- When it is told to stop, it stops a running build at once instead of waiting for it.
- It exits with an error when its heartbeat ends, so that Docker or systemd starts it again.
- When it starts, it logs the versions of its tools and deletes what a build that was killed left.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from procrastinate.worker import Worker

from krater.compute.image_import import NotReady, tool_versions, work_folder
from krater.config import get_settings
from krater.worker.app import app

logger = logging.getLogger(__name__)


class ImportWorker(Worker):
    """procrastinate stops a worker when one of its side tasks (the heartbeat, the listener) breaks, but it watches only
    for the first of them to end. So the one that queues periodic tasks has to stay, doing nothing: with an empty list
    of tasks it would end at once, and a worker without a heartbeat would go on taking jobs."""

    broke = False

    async def _periodic_deferrer(self) -> None:
        await asyncio.Event().wait()

    async def _monitor_side_tasks(self, side_tasks: list[asyncio.Task]) -> None:
        await super()._monitor_side_tasks(side_tasks)  # returns when one has ended; cancelled in a normal stop
        self.broke = True
        self.stop()


async def run() -> bool:
    """Until it is told to stop, or breaks. Whether it broke."""
    async with app.open_async():
        # Three at a time: builds take turns (the task's lock), as models do, and other work on the queue doesn't wait
        # for them.
        worker = ImportWorker(app, queues=["images"], concurrency=3, shutdown_graceful_timeout=0)
        await worker.run()
        return worker.broke


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    logger.info("krater.worker.imports: %s", ", ".join(tool_versions()))
    if work_dir := get_settings().compute_image_work_dir:
        try:
            with work_folder(work_dir):
                pass
        except NotReady as exc:
            logger.error("krater.worker.imports: %s", exc)
    return 1 if asyncio.run(run()) else 0


if __name__ == "__main__":
    sys.exit(main())
