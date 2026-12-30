"""Repair the links to Stash's pages that Stash gave with the address `localhost:3000`. Run where the portal runs:

    python -m krater.repair_stash_links

Until its pull request #119, a deployed Stash named `localhost:3000` in the `page_url` and `timeline_url` of its API.
Krater keeps what Stash answers, and asks no more once an archive is final. This puts `KRATER_STASH_URL`, the origin
Stash serves its pages from too, in place of that address and changes nothing else. Run it after that Stash is
deployed. Safe to run again. It does nothing when `KRATER_STASH_URL` is blank, local or not `https`: there, the address
can be the true one. See docs/stash-integration.md "Links to localhost".
"""

from __future__ import annotations

from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.db import get_sessionmaker
from krater.models import StashArchive, StashFollow, StashLastArchive, StashOutputArchive

#: `https` is what a deployed Stash wrote (its `force_ssl` sets the scheme of its links).
WRONG_ORIGINS = ("https://localhost:3000/", "http://localhost:3000/")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
COLUMNS = (
    StashArchive.page_url,
    StashLastArchive.page_url,
    StashOutputArchive.page_url,
    StashFollow.timeline_url,
)


def repair(session: Session, stash_url: str) -> int:
    """Put `stash_url` in place of the wrong origin in every stored link. Returns how many links changed."""
    parts = urlsplit(stash_url)
    if parts.scheme != "https" or parts.hostname is None or parts.hostname in LOCAL_HOSTS:
        return 0
    base = f"{stash_url.rstrip('/')}/"
    changed = 0
    for column in COLUMNS:
        table = column.class_
        for wrong in WRONG_ORIGINS:
            fixed = sa.func.left(sa.literal(base) + sa.func.substr(column, len(wrong) + 1), column.type.length)
            stmt = (
                sa.update(table)
                .where(column.startswith(wrong, autoescape=True))
                # `updated_at` is when the worker last looked at the row, and orders its next looks.
                .values({column: fixed, table.updated_at: table.updated_at})
                .execution_options(synchronize_session=False)
            )
            changed += session.execute(stmt).rowcount
    return changed


def main() -> None:
    session = get_sessionmaker()()
    try:
        changed = repair(session, get_settings().stash_url)
        session.commit()
    finally:
        session.close()
    print(f"Repaired {changed} links to Stash.")


if __name__ == "__main__":
    main()
