"""Which machines on a provider's account are this Krater's: `owns(label, prefix)`.

Krater labels every machine it rents `<prefix><12 hex digits>-<attempt>` (`scheduler.Scheduler`) and every machine
that builds a definition file `<prefix><12 hex digits>-<8 hex digits>` (`auto_build`). The scheduler and the build
sweep destroy each machine with their prefix that they have no record of, so "starts with the prefix" isn't enough on
an account that two Kraters share: one's prefix can be the start of the other's (`krater-` and `krater-prod-`), and
then the first would destroy the second's machines. A label is this Krater's only when what follows the prefix has
exactly the shape above. That rest has no dash after its first one, so it can't hold a longer prefix: of two prefixes
on one account, at most one owns a label. Labels Krater made before this check have the same shape, so no machine that
is already running changes hands.

A provider's `list_instances(label_prefix=...)` stays a plain prefix search (the cheap filter, and how a machine is
found by its whole label); what decides whose a machine is, is this check, where the scheduler, the build sweep and
the reconciler use the list.
"""

from __future__ import annotations

import re

#: What follows the prefix in a label that Krater made: a job's or build's id, and its attempt or a random tail.
_REST = re.compile(r"[0-9a-f]{12}-[0-9a-f]+")


def owns(label: str | None, prefix: str) -> bool:
    """Whether a machine labelled `label` is one that the Krater with `prefix` made."""
    return label is not None and label.startswith(prefix) and _REST.fullmatch(label[len(prefix) :]) is not None


__all__ = ["owns"]
