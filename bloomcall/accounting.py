"""Money arithmetic: integer microdollars, Decimal, one ceiling per request."""
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Any, Mapping, Sequence, Tuple

from .contracts import Price

_MICRO = Decimal(1000000)


def price_usage(price: Price, input_tokens: int, output_tokens: int) -> int:
    """Charge in microdollars, rounded up once for the whole request."""
    with localcontext() as ctx:
        ctx.prec = 80
        usd = (Decimal(input_tokens) * price.input_usd_per_token
               + Decimal(output_tokens) * price.output_usd_per_token)
        return int((usd * _MICRO).to_integral_value(rounding=ROUND_CEILING))


def summarize_ledger(calls: Sequence[Mapping[str, Any]]) -> Tuple[int, int]:
    """Return (known charges, unresolved reservations) in microdollars."""
    known = 0
    unknown = 0
    for call in calls:
        known += int(call.get("known_microusd") or 0)
        unknown += int(call.get("unknown_microusd") or 0)
    return known, unknown
