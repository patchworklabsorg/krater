"""Ask Stash to follow the repositories of projects approved before Krater followed them. Run where the portal runs:

    python -m krater.backfill_stash_follows

It runs `stash_follows.sync` on each project in a followed status (approved, or its completion in review), so each
gets a `stash_follows` row for its repository. A project with an open draft gets the repository of its last
submission, from its archive row; one without such a row is skipped until its next submission. The worker then
sends the rows. Safe to run again: it adds only what is missing. See docs/stash-integration.md "Following the
repository".
"""

from __future__ import annotations

from krater.db import get_sessionmaker
from krater.services import stash_follows


def main() -> None:
    session = get_sessionmaker()()
    try:
        added = stash_follows.backfill(session)
        session.commit()
    finally:
        session.close()
    print(f"Added {added} repositories for Stash to follow. The worker sends them within a few minutes.")


if __name__ == "__main__":
    main()
