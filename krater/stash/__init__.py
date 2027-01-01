"""`krater.stash`: the only code that talks to Stash (the Patchwork Labs archive) or knows its URLs.

`StashClient` asks Stash to archive one URL, reads one archive back, asks whether Stash can read a GitHub
repository, and starts, reads and stops a follow. `sender.run` works through the `stash_archives` rows that
`krater.services.stash_archives` writes, and the `stash_follows` rows that `krater.services.stash_follows` writes
(`krater.stash.follows`). It also sends the staff-only records of completed projects' results
(`krater.stash.results`). `access.AccessChecker` is the fail-open check a submission runs on its GitHub links. The
token comes from `krater.weave` (`WeaveClient.stash_token`). See `docs/stash-integration.md`.
"""

from __future__ import annotations

from krater.stash.access import Access, AccessChecker
from krater.stash.client import AccessResponse, StashClient, StashResponse

__all__ = ["Access", "AccessChecker", "AccessResponse", "StashClient", "StashResponse"]
