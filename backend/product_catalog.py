"""
product_catalog.py
==================
Edition O's whole price list: three one-time products, each a finished PDF.

The observatory itself is free and fully unlocked (`entitlements.open_access`).
What is sold is not access but an OBJECT — a written reading made for one
person, reviewed by the operator before it is sent:

    celtic_cross   $50   a Celtic Cross reading, drawn from the buyer's own
                         natal signature, written as a keepsake PDF
    natal_tarot    $88   a full natal chart reading plus one tarot spread of
                         the buyer's choosing, as one PDF
    grimoire      $300   comprehensive tarot readings, an in-depth natal
                         biography, and a physical tarot deck designed from
                         the buyer's chart and printed for them

Who writes what is a FULFILMENT decision (ops/fulfil.py, run by the operator on
their own machine) and is recorded here only as data, so the offer surface can
describe it truthfully. The public server never writes a paid product and never
holds a paid model key — see `entitlements.assert_no_paid_keys`.

Env override convention is `stripe_rail`'s, deliberately: the DEFAULT is the
intended price, so a deploy that forgets a variable charges what was decided,
never an old placeholder. `_f` tolerates SET-BUT-EMPTY because compose passes
optional vars as `${VAR:-}` — see `[[compose-env-passthrough-trap]]`.

NOTHING HERE CHARGES ANYONE. The catalog is data plus predicates; checkout and
fulfilment live elsewhere and are deliberately not imported.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

# Spreads a natal_tarot buyer may choose. A subset of tarot.SPREAD_POSITIONS
# (asserted in tests): the single-card and relationship spreads are left out —
# one card is not an $88 reading, and a relationship spread needs a second
# chart the order form does not collect.
CHOOSABLE_SPREADS: Tuple[str, ...] = (
    "celtic_cross", "tree_of_life", "horseshoe", "twelve_house",
    "planetary_seven", "elemental_balance", "shadow_integration",
    "transit_pressure", "creative_expression", "three_card",
)

FULFIL_DIGITAL = "digital"
FULFIL_PHYSICAL = "physical"


def _f(env: str, default: float) -> float:
    """Read a numeric env var, tolerating SET-BUT-EMPTY (see module doc)."""
    raw = os.environ.get(env, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Product:
    sku: str
    name: str
    blurb: str
    includes: Tuple[str, ...]
    fulfilment: str
    # The spread the buyer gets. None = the buyer chooses from CHOOSABLE_SPREADS.
    fixed_spread: Optional[str]
    _price_env: str
    _price_default: float

    @property
    def price_cents(self) -> int:
        return int(round(_f(self._price_env, self._price_default) * 100))

    @property
    def ships(self) -> bool:
        return self.fulfilment == FULFIL_PHYSICAL

    @property
    def spread_choosable(self) -> bool:
        return self.fixed_spread is None

    def public(self) -> dict:
        """The offer surface's view. Prices as CENTS — a float that has been
        through JSON is not a thing to bill from."""
        return {
            "sku": self.sku,
            "name": self.name,
            "blurb": self.blurb,
            "includes": list(self.includes),
            "price_cents": self.price_cents,
            "ships": self.ships,
            "spread": self.fixed_spread,
            "spreads": list(CHOOSABLE_SPREADS) if self.spread_choosable else [],
        }


# Cheapest first; the offer surface renders in this order.
CATALOG: Tuple[Product, ...] = (
    Product(
        sku="celtic_cross",
        name="The Celtic Cross",
        blurb="Ten cards drawn from your own natal signature and read as one "
              "story, written for you and delivered as a keepsake PDF.",
        includes=(
            "A ten-card Celtic Cross drawn from your birth chart",
            "A written reading of every position and the spread as a whole",
            "Delivered by email as a designed PDF",
        ),
        fulfilment=FULFIL_DIGITAL,
        fixed_spread="celtic_cross",
        _price_env="AAE_PRODUCT_CELTIC_USD",
        _price_default=50.0,
    ),
    Product(
        sku="natal_tarot",
        name="Natal Chart & Tarot",
        blurb="A full reading of your birth chart, and a tarot spread of your "
              "choosing laid against it — one bound PDF.",
        includes=(
            "A full natal chart reading: planets, houses, aspects",
            "One tarot spread of your choice, drawn from your chart",
            "Delivered by email as a designed PDF",
        ),
        fulfilment=FULFIL_DIGITAL,
        fixed_spread=None,
        _price_env="AAE_PRODUCT_NATAL_USD",
        _price_default=88.0,
    ),
    Product(
        sku="grimoire",
        name="The Grimoire & Deck",
        blurb="Comprehensive tarot readings, an in-depth biography of your "
              "natal chart, and a physical 78-card deck designed by Astra "
              "from your readings and printed for you.",
        includes=(
            "Comprehensive tarot readings across several spreads",
            "An in-depth natal chart biography",
            "A physical 78-card tarot deck designed from your chart, shipped to you",
            "Delivered by email as a designed PDF; the deck ships separately",
        ),
        fulfilment=FULFIL_PHYSICAL,
        fixed_spread="celtic_cross",
        _price_env="AAE_PRODUCT_GRIMOIRE_USD",
        _price_default=300.0,
    ),
)

_BY_SKU: Dict[str, Product] = {p.sku: p for p in CATALOG}


def get(sku: str) -> Optional[Product]:
    """The product, or None. An unknown sku is user input, not an error."""
    return _BY_SKU.get(sku)


def require(sku: str) -> Product:
    """The product, or ValueError — for a boundary where an unknown sku is a
    programming error (fulfilment reading an order it stored itself)."""
    p = _BY_SKU.get(sku)
    if p is None:
        raise ValueError(f"no product with sku {sku!r}")
    return p


def spread_for(sku: str, requested: Optional[str]) -> str:
    """The spread an order will be drawn with. A fixed-spread product ignores
    the request; a choosable one must name an allowed spread. ValueError on an
    unknown sku or a spread the product does not offer — fail closed."""
    p = require(sku)
    if p.fixed_spread is not None:
        return p.fixed_spread
    if requested not in CHOOSABLE_SPREADS:
        raise ValueError(f"spread must be one of {', '.join(CHOOSABLE_SPREADS)}")
    return requested


def public_catalog() -> list:
    """The whole list, cheapest first, for the offer surface."""
    return [p.public() for p in CATALOG]
