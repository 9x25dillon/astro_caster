"""
stripe_rail.py — Phase 4.2 Stripe payment rail.

Cards and subscriptions, the only payment rail (crypto was removed 2026-11-05). Built
with raw httpx (the repo's precedent — see plate_art.py / ai.py) rather than
the stripe SDK, so there is no new dependency and the webhook verifier is
unit-testable end to end (a valid signature is computed in the test).

Flow:
  1. POST /api/checkout  -> create a Stripe Checkout Session, return its URL.
  2. Stripe hosts payment; on success it redirects to success_url and (server
     to server) fires a webhook.
  3. POST /api/stripe/webhook  -> verify signature, then:
        checkout.session.completed        -> mint entitlement (relink_ref)
        charge.refunded / sub.deleted      -> revoke the entitlement
  4. GET /api/checkout/{id}  -> the browser, back on success_url, retrieves its
     token. Resilient to webhook lag: if the session is paid but not yet
     minted, it mints on read (idempotent — relink supersedes + re-issues).

Env:
  AAE_STRIPE_SECRET_KEY      sk_test_.../sk_live_...  (unset => rail 503s)
  AAE_STRIPE_WEBHOOK_SECRET  whsec_...                (unset => webhook 503s)
  AAE_STRIPE_MODE            payment | subscription   (default payment)
  AAE_STRIPE_SUPPORTER_USD   default 3.25 (founding rate)
  AAE_STRIPE_ORACLE_USD      default 9.99 (founding rate)
  AAE_STRIPE_REPORT_USD      default 5.50 (founding rate, one-time)

Prices are read from env on EVERY call and the checkout session carries an
inline price_data, so raising them later is an env edit plus a restart — no
Stripe dashboard work, no migration. It also means existing subscribers keep
the price their subscription was created with: a founding rate is grandfathered
unless somebody deliberately migrates it.

Interlock note: any AAE_STRIPE_* key marks the deployment public-facing, so
the fail-closed personal-mode interlock refuses to boot Edition P with these
set (by design — Stripe means Edition Q).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from typing import Optional

import httpx

_API = "https://api.stripe.com/v1"


def _f(env: str, default: float) -> float:
    """Read a numeric env var, tolerating SET-BUT-EMPTY.

    os.environ.get(k, default) only falls back when the key is ABSENT. A key
    present with an empty value returns "", and float("") raises — at import
    time, so the whole app fails to boot. That is not hypothetical: compose
    passes every optional var as `${VAR:-}`, which sets it to empty rather
    than leaving it unset, and AAE_STRIPE_TIMEOUT crash-looped the backend
    exactly this way. Same idiom as budget._f, for the same reason.
    """
    try:
        return float(os.environ.get(env, default) or default)
    except (ValueError, TypeError):
        return float(default)


_TIMEOUT = _f("AAE_STRIPE_TIMEOUT", 20.0)
_TOLERANCE_S = 300  # webhook timestamp tolerance (Stripe's default)

# Phase 4.3 — the deluxe personal-report product rides the same rail as a
# one-time purchase bound to ONE Oracle session. Matches entitlements._REPORT_PRODUCT.
_REPORT_PRODUCT = "personal_report"


def _secret_key() -> str:
    return os.environ.get("AAE_STRIPE_SECRET_KEY", "").strip()


def _webhook_secret() -> str:
    return os.environ.get("AAE_STRIPE_WEBHOOK_SECRET", "").strip()


def stripe_available() -> bool:
    return bool(_secret_key())


def webhook_configured() -> bool:
    return bool(_webhook_secret())


def _mode() -> str:
    m = os.environ.get("AAE_STRIPE_MODE", "payment").strip().lower()
    return m if m in ("payment", "subscription") else "payment"


def checkout_mode() -> str:
    """Public read of the tier rail's mode — the pricing surface words the offer
    differently for a recurring subscription than for a one-time unlock."""
    return _mode()


def price_cents(tier: str) -> int:
    usd = {
        # Founding rates (operator decision, 2026-07-26): deliberately cheap
        # while the physical-media package is unfinished, to be raised after.
        # The DEFAULTS matter as much as the env: a deploy that forgets a var
        # must never charge MORE than was decided, so the fallback is the
        # intended price, not an old placeholder.
        "supporter": _f("AAE_STRIPE_SUPPORTER_USD", 3.25),
        "oracle": _f("AAE_STRIPE_ORACLE_USD", 9.99),
    }.get(tier)
    if usd is None:
        raise ValueError(f"no Stripe price for tier {tier!r}")
    return int(round(usd * 100))


def report_price_cents() -> int:
    """Price of the one-time deluxe personal-report purchase (Phase 4.3)."""
    return int(round(_f("AAE_STRIPE_REPORT_USD", 5.50) * 100))


def seed_hash(seed: str) -> str:
    """The Oracle-session seed's hash. The raw seed ENDS WITH THE USER'S
    QUESTION, so only this hash rides in Stripe metadata — the question text
    never leaves the observatory."""
    return hashlib.sha256(seed.encode()).hexdigest()


# ---- Checkout session -----------------------------------------------------
async def _post_session(form: dict) -> dict:
    if not stripe_available():
        raise RuntimeError("Stripe not configured")
    async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
        r = await c.post(f"{_API}/checkout/sessions", data=form,
                         auth=(_secret_key(), ""))
    r.raise_for_status()
    s = r.json()
    return {"id": s["id"], "url": s["url"]}


async def create_checkout_session(tier: str, success_url: str,
                                  cancel_url: str) -> dict:
    """Create a Checkout Session with an inline price (no pre-made products
    needed) and tier in metadata. Returns {id, url}."""
    mode = _mode()
    cents = price_cents(tier)
    form = {
        "mode": mode,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata[tier]": tier,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][product_data][name]": f"Astra {tier} access",
        "line_items[0][price_data][unit_amount]": str(cents),
    }
    if mode == "subscription":
        form["line_items[0][price_data][recurring][interval]"] = "month"
    return await _post_session(form)


async def create_report_checkout_session(seed: str, success_url: str,
                                         cancel_url: str) -> dict:
    """Phase 4.3 — a one-time Checkout Session for the deluxe personal-report
    edition, bound to ONE Oracle session by the seed's HASH. Always `payment`
    mode (a report is not a subscription). Returns {id, url}."""
    cents = report_price_cents()
    form = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata[product]": _REPORT_PRODUCT,
        "metadata[seed_hash]": seed_hash(seed),
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][product_data][name]": "Astra deluxe personal report",
        "line_items[0][price_data][unit_amount]": str(cents),
    }
    return await _post_session(form)


def _ship_countries() -> list:
    raw = os.environ.get("AAE_SHIP_COUNTRIES", "").strip() or "US,CA"
    return [c.strip().upper() for c in raw.split(",") if re.fullmatch(r"[A-Za-z]{2}", c.strip())]


async def create_order_checkout_session(*, order_id: str, sku: str, name: str,
                                        price_cents: int, ships: bool,
                                        success_url: str, cancel_url: str) -> dict:
    """Edition O — a one-time Checkout Session for one PDF product order.

    `client_reference_id` carries the order id; the webhook checks it, the
    amount and the payment status before marking anything paid. Nothing about
    the reading (birth data, question) rides to Stripe: it stays in orders.db.
    Stripe collects the buyer's email, and — for a product that ships — their
    postal address, on its own page. Returns {id, url}."""
    form = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": order_id,
        "metadata[kind]": "order",
        "metadata[sku]": sku,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][product_data][name]": f"Astra — {name}",
        "line_items[0][price_data][unit_amount]": str(int(price_cents)),
        "payment_intent_data[metadata][order_id]": order_id,
        "custom_text[submit][message]": (
            "Your reading is written for you and reviewed by hand before it is "
            "sent. It arrives at this email address as a download link."),
    }
    if ships:
        for i, c in enumerate(_ship_countries()):
            form[f"shipping_address_collection[allowed_countries][{i}]"] = c
        form["phone_number_collection[enabled]"] = "true"   # couriers ask
    return await _post_session(form)


# Stripe object ids are `<prefix>_<base62/underscore>`. Allowlisting the shape
# before an id reaches a request URL path guards py/partial-ssrf: the id cannot
# contain '/', '.', '#' or '?', so it cannot alter the path, host, or scheme.
_STRIPE_ID_RE = re.compile(r"^[a-z]{2,6}_[A-Za-z0-9_]{1,255}$")


def safe_object_id(value: str) -> str:
    """Return `value` iff it is a well-formed Stripe object id, else raise
    ValueError. Callers interpolating an id into a Stripe URL path MUST route it
    through here first."""
    v = (value or "").strip()
    if not _STRIPE_ID_RE.match(v):
        raise ValueError("malformed Stripe object id")
    return v


async def _retrieve(path: str, object_id: str) -> dict:
    """GET one Stripe object by id. `object_id` is allowlisted before it can
    reach the URL path (see `safe_object_id`)."""
    if not stripe_available():
        raise RuntimeError("Stripe not configured")
    oid = safe_object_id(object_id)
    async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
        r = await c.get(f"{_API}/{path}/{oid}", auth=(_secret_key(), ""))
    r.raise_for_status()
    return r.json()


async def retrieve_session(session_id: str) -> dict:
    return await _retrieve("checkout/sessions", session_id)


async def retrieve_payment_intent(pi_id: str) -> dict:
    """A one-time payment, by its `pi_…` id — the reference a customer can read
    off a Stripe receipt."""
    return await _retrieve("payment_intents", pi_id)


async def retrieve_subscription(sub_id: str) -> dict:
    """A subscription, by its `sub_…` id."""
    return await _retrieve("subscriptions", sub_id)


# What "still paid for" means for each kind of object, spelled out rather than
# inlined: these two tuples are the entire difference between restoring access
# to a live purchase and restoring it to an abandoned one.
_PAID_INTENT = ("succeeded",)
_LIVE_SUBSCRIPTION = ("active", "trialing", "past_due")


def intent_is_paid(intent: dict) -> bool:
    """True when a PaymentIntent actually collected money. `requires_payment_
    method`, `canceled` and the rest are attempts, not purchases."""
    return str(intent.get("status", "")) in _PAID_INTENT


def subscription_is_live(sub: dict) -> bool:
    """True when a subscription still entitles its holder. `past_due` counts:
    the period paid for has not ended, and Stripe's own dunning — not a lost
    browser — decides when it does. `canceled` and `unpaid` do not."""
    return str(sub.get("status", "")) in _LIVE_SUBSCRIPTION


def is_not_found(exc: Exception) -> bool:
    """True when a Stripe lookup failed because the object does not exist — a
    mistyped reference, or one belonging to a different Stripe account. Duck-
    typed on the response so callers need no httpx import, and so a "we have
    never seen that" can be answered as 404 instead of a blanket upstream 502.
    """
    return getattr(getattr(exc, "response", None), "status_code", None) == 404


def customer_of(obj: dict) -> str:
    """The Stripe customer id on any retrieved object (session, intent,
    subscription), or "" — so a restore can re-record the billing-portal link
    that a lost ledger row would otherwise have taken with it."""
    cust = obj.get("customer")
    if isinstance(cust, dict):          # expanded object rather than an id
        cust = cust.get("id")
    return str(cust or "")


def customer_id(session: dict) -> str:
    """The Stripe customer id on a Checkout Session (present for subscriptions;
    recorded so the customer can later self-manage via the billing portal)."""
    return str(session.get("customer") or "")


async def create_billing_portal_session(customer: str, return_url: str) -> dict:
    """Create a Stripe Customer Portal session — the hosted page where a
    customer CANCELS a subscription, stops auto-renew, updates the card, or
    downloads invoices. Cancellation flows back as `customer.subscription.
    deleted`, which the webhook revokes. Requires the portal to be enabled once
    in the Stripe dashboard (Billing → Customer portal), with 'cancel
    subscriptions' on. Returns {url}."""
    if not stripe_available():
        raise RuntimeError("Stripe not configured")
    async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
        r = await c.post(f"{_API}/billing_portal/sessions",
                         data={"customer": customer, "return_url": return_url},
                         auth=(_secret_key(), ""))
    r.raise_for_status()
    return {"url": r.json()["url"]}


# ---- Webhook signature (Stripe scheme, hand-rolled + testable) ------------
def verify_webhook(payload: bytes, sig_header: str,
                   secret: Optional[str] = None, now: Optional[int] = None) -> dict:
    """Verify a Stripe webhook per its documented scheme and return the parsed
    event. Raises ValueError on a malformed header, timestamp outside
    tolerance, or signature mismatch.

    Stripe-Signature: 't=<unix>,v1=<hexsig>[,v1=<hexsig>...]'
    signed_payload  = f'{t}.{raw_body}'
    expected        = HMAC_SHA256(secret, signed_payload)
    """
    secret = secret if secret is not None else _webhook_secret()
    if not secret:
        raise ValueError("webhook secret not configured")
    ts: Optional[str] = None
    sigs: list[str] = []
    for part in sig_header.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k == "t":
            ts = v.strip()
        elif k == "v1":
            sigs.append(v.strip())
    if ts is None or not sigs:
        raise ValueError("malformed Stripe-Signature header")
    try:
        ts_int = int(ts)
    except ValueError as e:
        raise ValueError("bad timestamp in signature") from e
    current = int(time.time()) if now is None else now
    if abs(current - ts_int) > _TOLERANCE_S:
        raise ValueError("webhook timestamp outside tolerance (possible replay)")
    signed = f"{ts}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise ValueError("signature mismatch")
    try:
        return json.loads(payload.decode())
    except Exception as e:
        raise ValueError("event body is not JSON") from e


# ---- Event -> lifecycle mapping (pure, so it is unit-testable) ------------
def ref_for_session(session: dict) -> str:
    """Stable payment reference for a completed session — the payment_intent
    (one-time) or subscription id, falling back to the session id. Refund and
    subscription-cancel events carry the same value, so the entitlement can be
    found and revoked."""
    return str(session.get("payment_intent")
               or session.get("subscription")
               or session.get("id"))


def is_report_session(session: dict) -> bool:
    """True when a Checkout Session is a Phase 4.3 deluxe-report purchase."""
    return (session.get("metadata") or {}).get("product") == _REPORT_PRODUCT


def session_seed_hash(session: dict) -> str:
    return str((session.get("metadata") or {}).get("seed_hash", ""))


def seed_hash_matches(session: dict, seed: str) -> bool:
    """Constant-time check that a report session was paid for THIS seed — so a
    session bought for one Oracle sitting cannot unlock another."""
    return hmac.compare_digest(session_seed_hash(session), seed_hash(seed))


def plan_from_event(event: dict) -> Optional[dict]:
    """Translate a Stripe event into a lifecycle action, or None to ignore.
    Returns {'action': 'mint'|'revoke', 'tier': str|None, 'ref': str}.

    Deluxe-report (Phase 4.3) `checkout.session.completed` events return None:
    a report claim is minted synchronously on the browser's return
    (/api/personal-report/checkout/claim), because the claim token is bound to
    the RAW seed, which by design never reached Stripe (only its hash did)."""
    etype = event.get("type", "")
    obj = event.get("data", {}).get("object", {})
    if etype == "checkout.session.completed":
        if obj.get("payment_status") not in ("paid", "no_payment_required"):
            return None
        tier = (obj.get("metadata") or {}).get("tier")
        if tier not in ("supporter", "oracle"):
            return None
        plan = {"action": "mint", "tier": tier, "ref": ref_for_session(obj)}
        cust = customer_id(obj)
        if cust:                              # subscriptions carry a customer id
            plan["customer"] = cust
        return plan
    if etype in ("charge.refunded", "customer.subscription.deleted"):
        ref = str(obj.get("payment_intent") or obj.get("id"))
        return {"action": "revoke", "tier": None, "ref": ref}
    return None
