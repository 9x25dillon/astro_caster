"""Edition O — everything free, nothing a visitor does can spend money, and the
three PDF products move pending → paid → drafted → delivered only on the
evidence each step needs."""
import asyncio
import hashlib
import hmac
import json
import os
import pathlib
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import entitlements as ENT  # noqa: E402
import main  # noqa: E402
import oracle_report as ORACLE  # noqa: E402
import orders as ORD  # noqa: E402
import ratelimit as RL  # noqa: E402
import stripe_rail as STRIPE  # noqa: E402

client = TestClient(main.app)
REPO = pathlib.Path(__file__).resolve().parents[2]

BIRTH = {"year": 1990, "month": 6, "day": 15, "hour": 14, "minute": 30,
         "lat": 40.7128, "lng": -74.006, "tz_offset": -4.0}


@pytest.fixture
def edition_o(monkeypatch, tmp_path):
    RL.reset()
    monkeypatch.setenv("AAE_OPEN_ACCESS", "1")
    monkeypatch.setenv("AAE_STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("AAE_STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("AAE_PUBLIC_URL", "https://app.example.test")
    monkeypatch.setenv("AAE_ORDERS_DB", str(tmp_path / "orders.db"))
    monkeypatch.setenv("AAE_ORDERS_DIR", str(tmp_path / "pdf"))
    sessions = []

    async def _fake_session(**kw):
        sessions.append(kw)
        return {"id": "cs_test_" + kw["order_id"][4:], "url": "https://checkout.stripe.test/x"}

    monkeypatch.setattr(STRIPE, "create_order_checkout_session", _fake_session)
    yield sessions
    RL.reset()


def _signed(body: dict) -> tuple[bytes, str]:
    raw = json.dumps(body).encode()
    ts = int(time.time())
    sig = hmac.new(b"whsec_test", f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={sig}"


def _webhook(event: dict):
    raw, sig = _signed(event)
    return client.post("/api/stripe/webhook", content=raw, headers={"stripe-signature": sig})


def _completed(order_id, *, amount=5000, ref=None, evt="evt_1", status="paid"):
    return {"id": evt, "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_test_1", "client_reference_id": ref if ref is not None else order_id,
        "metadata": {"kind": "order", "sku": "celtic_cross"},
        "payment_status": status, "amount_total": amount, "payment_intent": "pi_1",
        "customer_details": {"email": "buyer@example.test"}}}}


def _order(sku="celtic_cross", **kw):
    body = {"sku": sku, "name": "Ada", "question": "What now?", "birth": BIRTH,
            "consent": True, **kw}
    return client.post("/api/orders", json=body)


# ── open access ─────────────────────────────────────────────────────────────

def test_open_access_serves_everyone_oracle_but_makes_nobody_operator(monkeypatch):
    monkeypatch.setenv("AAE_OPEN_ACCESS", "1")
    assert ENT.entitlement_status(None)["tier"] == "oracle"
    assert ENT.is_operator(None) is False
    assert ENT.purchase_exempt(None) is True


@pytest.mark.parametrize("key", ENT._PAID_KEYS)
def test_open_access_refuses_to_boot_with_any_paid_key(monkeypatch, key):
    monkeypatch.setenv("AAE_OPEN_ACCESS", "1")
    monkeypatch.setenv(key, "sk-live-something")
    with pytest.raises(RuntimeError, match=key):
        ENT.assert_safe_boot()


def test_open_access_boots_clean_without_paid_keys(monkeypatch):
    monkeypatch.setenv("AAE_OPEN_ACCESS", "1")
    for k in ENT._PAID_KEYS:
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("AAE_ENV", "development")
    ENT.assert_safe_boot()


def test_compose_pins_paid_keys_empty_and_open_access_on():
    text = (REPO / "docker-compose.yml").read_text()
    for k in ("AAE_AI_API_KEY", "AAE_ANTHROPIC_API_KEY", "AAE_OPENAI_API_KEY",
              "ELEVENLABS_API_KEY"):
        assert f'      {k}: ""' in text, f"{k} must be pinned empty, not passed through"
        assert f"${{{k}" not in text
    assert '      AAE_OPEN_ACCESS: "1"' in text


def test_old_subscription_checkout_is_gone(edition_o):
    r = client.post("/api/checkout", json={"tier": "oracle"})
    assert r.status_code == 410
    assert client.get("/api/pricing").json()["card_available"] is False


def test_keyless_report_stays_offline_unless_local_writer_enabled(monkeypatch):
    async def _boom(*a, **k):
        raise AssertionError("local writer must not be called")
    monkeypatch.setattr(ORACLE, "_ANTHROPIC_KEY", "")
    monkeypatch.setattr(ORACLE, "_call_local", _boom)
    assert asyncio.run(ORACLE._call_fable("s", "u")) is None


def test_keyless_report_uses_local_writer_under_open_access(monkeypatch):
    async def _local(system, user, max_tokens):
        return {"text": "written locally", "model": "local:test"}
    monkeypatch.setenv("AAE_OPEN_ACCESS", "1")
    monkeypatch.setattr(ORACLE, "_ANTHROPIC_KEY", "")
    monkeypatch.setattr(ORACLE, "_call_local", _local)
    assert asyncio.run(ORACLE._call_fable("s", "u"))["model"] == "local:test"


# ── orders ──────────────────────────────────────────────────────────────────

def test_products_endpoint(edition_o):
    j = client.get("/api/products").json()
    assert j["open_access"] is True and j["card_available"] is True
    assert [p["sku"] for p in j["products"]] == ["celtic_cross", "natal_tarot", "grimoire"]


def test_order_requires_consent_known_sku_and_a_valid_spread(edition_o):
    assert _order(consent=False).status_code == 400
    assert _order(sku="nope").status_code == 400
    assert _order(sku="natal_tarot").status_code == 400            # no spread chosen
    assert _order(sku="natal_tarot", spread="relationship").status_code == 400
    assert _order(sku="natal_tarot", spread="tree_of_life").status_code == 200


def test_birth_data_never_reaches_stripe(edition_o):
    oid = _order().json()["order_id"]
    sent = json.dumps(edition_o[-1])
    assert "What now?" not in sent and "40.7128" not in sent
    assert edition_o[-1]["order_id"] == oid and edition_o[-1]["price_cents"] == 5000
    assert edition_o[-1]["ships"] is False
    _order(sku="grimoire")
    assert edition_o[-1]["ships"] is True


def test_full_lifecycle_and_refund(edition_o):
    oid = _order().json()["order_id"]
    assert ORD.get(oid)["status"] == "pending"

    # A session naming another order, or paying less, or unpaid, is ignored.
    assert _webhook(_completed(oid, ref="ord_someoneelse", evt="e1")).json()["handled"] is False
    assert _webhook(_completed(oid, amount=100, evt="e2")).json()["handled"] is False
    assert _webhook(_completed(oid, status="unpaid", evt="e3")).json()["handled"] is False
    assert ORD.get(oid)["status"] == "pending"

    assert _webhook(_completed(oid, evt="e4")).json()["handled"] is True
    o = ORD.get(oid)
    assert o["status"] == "paid" and o["email"] == "buyer@example.test"
    assert "token_hash" not in o
    # A second delivery of the same fact (new event id) changes nothing.
    assert _webhook(_completed(oid, evt="e5")).json()["handled"] is False

    # Not downloadable before the operator approves.
    with pytest.raises(ValueError):
        ORD.attach_pdf(oid, b"not a pdf")
    assert ORD.attach_pdf(oid, b"%PDF-1.7 fake") is True
    assert ORD.deliver("ord_unknown") is None
    token = ORD.deliver(oid)
    assert token and ORD.get(oid)["status"] == "delivered"

    r = client.post("/api/orders/download", json={"token": token})
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert client.post("/api/orders/download", json={"token": "x" * 43}).status_code == 404

    # Re-delivering rotates the link; the old one dies.
    token2 = ORD.deliver(oid)
    assert client.post("/api/orders/download", json={"token": token}).status_code == 404
    assert client.post("/api/orders/download", json={"token": token2}).status_code == 200

    _webhook({"id": "e6", "type": "charge.refunded",
              "data": {"object": {"id": "ch_1", "payment_intent": "pi_1"}}})
    assert ORD.get(oid)["status"] == "refunded"
    assert client.post("/api/orders/download", json={"token": token2}).status_code == 404
    assert ORD.attach_pdf(oid, b"%PDF again") is False


def test_status_reveals_nothing_personal(edition_o):
    oid = _order().json()["order_id"]
    j = client.post("/api/orders/status", json={"order_id": oid}).json()
    assert j == {"sku": "celtic_cross", "status": "pending"}


def test_expired_link_is_refused(edition_o, monkeypatch):
    oid = _order().json()["order_id"]
    _webhook(_completed(oid, evt="x1"))
    ORD.attach_pdf(oid, b"%PDF-1.7")
    monkeypatch.setenv("AAE_DOWNLOAD_DAYS", "-1")
    token = ORD.deliver(oid)
    assert ORD.pdf_for_token(token) is None


def test_abandoned_orders_and_their_birth_data_are_purged(edition_o, monkeypatch):
    oid = _order().json()["order_id"]
    monkeypatch.setenv("AAE_PENDING_PURGE_HOURS", "0")
    time.sleep(1.1)
    assert ORD.purge_abandoned() >= 1
    assert ORD.get(oid) is None
