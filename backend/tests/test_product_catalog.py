"""Edition O's price list: three one-time PDF products, nothing recurring."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import product_catalog as PC  # noqa: E402
from tarot import SPREAD_POSITIONS  # noqa: E402


def test_the_three_products_at_the_decided_prices():
    assert [(p.sku, p.price_cents) for p in PC.CATALOG] == [
        ("celtic_cross", 5000), ("natal_tarot", 8800), ("grimoire", 30000)]


def test_only_the_grimoire_ships():
    assert [p.sku for p in PC.CATALOG if p.ships] == ["grimoire"]


def test_choosable_spreads_all_exist_in_the_engine():
    assert set(PC.CHOOSABLE_SPREADS) <= set(SPREAD_POSITIONS)


def test_spread_for_fixed_and_choosable():
    assert PC.spread_for("celtic_cross", "three_card") == "celtic_cross"   # fixed wins
    assert PC.spread_for("natal_tarot", "tree_of_life") == "tree_of_life"
    with pytest.raises(ValueError):
        PC.spread_for("natal_tarot", None)
    with pytest.raises(ValueError):
        PC.spread_for("natal_tarot", "relationship")   # needs a second chart
    with pytest.raises(ValueError):
        PC.spread_for("nope", "celtic_cross")


def test_env_override_and_set_but_empty(monkeypatch):
    monkeypatch.setenv("AAE_PRODUCT_CELTIC_USD", "")
    assert PC.get("celtic_cross").price_cents == 5000
    monkeypatch.setenv("AAE_PRODUCT_CELTIC_USD", "55")
    assert PC.get("celtic_cross").price_cents == 5500


def test_public_view_prices_in_cents_and_lists_spreads():
    pub = {p["sku"]: p for p in PC.public_catalog()}
    assert pub["natal_tarot"]["spreads"] == list(PC.CHOOSABLE_SPREADS)
    assert pub["celtic_cross"]["spreads"] == []
    assert all(isinstance(p["price_cents"], int) for p in pub.values())
