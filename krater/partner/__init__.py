"""`krater.partner`: partner compute, GPU machines a partner lets Patchwork use while they are idle
(docs/compute/partner.md).

Outside Patchwork's private config it is only ever "Partner compute": no partner's name, host names, addresses or
site details belong in this repository. Krater knows each site by its `PTN-` code (`krater.partner.sites`).

Registered as the provider `partner` (`krater.providers`); off until `KRATER_COMPUTE_PROVIDERS` names it, and it
offers nothing until `KRATER_PARTNER_SITES_FILE` lists a live site.
"""

from __future__ import annotations

import logging

from krater.config import Settings
from krater.partner.client import PartnerClient
from krater.partner.sites import BusyTimes, Sites, SitesError, current

logger = logging.getLogger(__name__)

#: Each site's busy times, kept between the worker's passes.
_busy = BusyTimes()


def get_partner_client(settings: Settings) -> PartnerClient | None:
    """The worker's client for this pass, or `None` with no sites file set. Without a live site (every site ended, or
    a sites file that can't be read) it's a client with no sites: it offers nothing, and every job still on a partner
    machine is gone, so the scheduler moves it and its notional spend stops."""
    if not settings.partner_sites_file:
        return None
    try:
        found = current(settings.partner_sites_file)
    except SitesError as exc:
        logger.error("krater.partner: %s", exc)
        found = Sites()
    return PartnerClient(found, busy=_busy)


__all__ = ["PartnerClient", "get_partner_client"]
