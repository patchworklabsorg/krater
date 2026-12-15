"""Ask Stash to archive the links of projects submitted before Krater archived them. Run where the portal runs:

    python -m krater.backfill_stash_archives

It adds a pending `stash_archives` row for every link of each submitted project's latest submitted revision (the
repository, the demo, the other links and the links in its answers) and of its progress updates, for each project
and URL that has no row yet. The worker then sends them, oldest first. Safe to run again: it adds only what is
missing. See docs/stash-integration.md "Backfill".
"""

from __future__ import annotations

from krater.db import get_sessionmaker
from krater.services import stash_archives


def main() -> None:
    session = get_sessionmaker()()
    try:
        added = stash_archives.backfill(session)
        session.commit()
    finally:
        session.close()
    print(f"Added {added} links for Stash to archive. The worker sends them within a few minutes.")


if __name__ == "__main__":
    main()
