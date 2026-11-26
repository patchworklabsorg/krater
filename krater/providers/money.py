"""Money helpers every provider shares.

Providers quote hourly prices with sub-cent precision (a Vast bid is often $0.0587/h, and a 10% margin on it is half
a cent), so Krater keeps rates as integer micro-dollars per hour (`*_microusd` columns). Budgets and spend totals stay
in integer cents. A provider parses its JSON numbers with `Decimal(str(x))`, never as floats.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

MICROUSD_PER_USD = Decimal(1_000_000)


def usd_to_microusd(dollars: Decimal) -> int:
    """Dollars (a `Decimal`) to integer micro-dollars, rounding half up."""
    return int((dollars * MICROUSD_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def microusd_to_usd(microusd: int) -> Decimal:
    return Decimal(microusd) / MICROUSD_PER_USD
