"""Money at the API boundary (TR-DAT-02, L46) and in message text (L28).

Amounts are integer paise inside the app. A JSON amount is a decimal rupee string with two
places next to `"currency": "INR"`, for example {"amount": "28600.00", "currency": "INR"}.
`rupees()` gives the Decimal; the API's JSON encoder writes a Decimal as that string
(campus/core/renderers.py). Text written for people, such as a message, writes every amount
with ₹ through `format_rupees()`, the app's one formatter for that (L28, REQ-COM-08).

This module imports no framework, so a domain module may import it (TR-ARC-03). Import
contract 2 checks only `campus.*.domain`, so tests/unit/core/test_money.py checks this module.
"""

from decimal import Decimal

CURRENCY = "INR"

ONE_PAISA = Decimal("0.01")


def rupees(paise: int) -> Decimal:
    """Paise as rupees with two places: 2860000 -> Decimal("28600.00")."""
    return (Decimal(paise) / 100).quantize(ONE_PAISA)


def paise(rupees: Decimal) -> int:
    """Rupees as paise: Decimal("28600.00") -> 2860000. More than two places is a ValueError,
    so no amount is ever rounded."""
    if rupees != rupees.quantize(ONE_PAISA):
        raise ValueError(f"{rupees} has more than two decimal places.")
    return int(rupees * 100)


def format_rupees(paise: int) -> str:
    """An amount written for people, with the rupee sign (L28): 120000 -> "₹1,200",
    2860050 -> "₹28,600.50", -100 -> "-₹1". Paise are shown only when there are some."""
    sign = "-" if paise < 0 else ""
    whole_rupees, rest = divmod(abs(paise), 100)
    text = f"{sign}₹{whole_rupees:,}"
    return f"{text}.{rest:02d}" if rest else text
