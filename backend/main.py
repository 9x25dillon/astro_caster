"""
main.py
=======
FastAPI surface for the Astrological Analysis Environment.

Endpoints:
  GET  /api/health              – liveness + ephemeris + coarse AI + TTS status
  POST /api/generate-chart      – full natal chart (planets, houses, aspects, patterns)
  POST /api/transits            – transiting positions + aspects to a natal chart
  POST /api/ai-ask              – reflective interpretation (non-streaming)
  POST /api/ai-ask-stream       – same, streamed as SSE
  POST /api/suggestions         – navigational questions for the most-tenanted house
  POST /api/forecast            – upcoming stations, sky aspects, personal transits
  POST /api/natal-arcana        – deterministic natal tarot signature (no AI)
  POST /api/tarot-reading       – chart-weighted spread + optional AI enrichment
  POST /api/arcana-forecast     – daily transit card overlay (Phase 7)
  POST /api/learning-path       – deterministic archetypal learning path (Classroom)
  POST /api/arcana-calendar     – export forecast as an .ics calendar (ritual/journal)
  POST /api/oracle-report       – Fable 5 long-form report (oracle tier; offline fallback)
  POST /api/oracle-report-stream – the same report as SSE (beats CF's 100s cap)
  POST /api/course              – Fable-designed personal curriculum (oracle tier)
  POST /api/course-stream       – the same curriculum as SSE (beats CF's 100s cap)
  POST /api/personal-report     – deluxe compiled edition (optional post-Oracle product)
  POST /api/personal-report-stream – the same edition as SSE (beats CF's 100s cap)
  POST /api/personal-report/claim/restore – re-mint a PAID claim whose browser copy is gone
  POST /api/deck-art            – deterministic deck-art prompts (Studio)
  POST /api/deck-art-image      – render one plate via OpenAI images (oracle tier)
  POST /api/synastry            – two-chart inter-aspects + house grid
  POST /api/composite           – midpoint composite chart
  POST /api/davison             – Davison time/space midpoint chart
  POST /api/synastry-tarot      – relationship tarot bond
  POST /api/progressed-chart    – secondary progressions (day for a year)
  POST /api/solar-return        – solar return chart for a given year
  POST /api/eclipse-timeline    – upcoming eclipses + natal activations
  POST /api/harmonic-chart      – Nth-harmonic chart
  POST /api/midpoint-tree       – Ebertin midpoint tree (90° dial)
  POST /api/fixed-stars         – natal conjunctions to fixed stars
  GET  /api/tts/voices          – available ElevenLabs voices
  POST /api/tts                 – synthesize speech (MP3); supporter feature
  GET  /api/pricing             – live prices + which payment rails are open
  POST /api/checkout            – Stripe Checkout session for a tier
  GET  /api/checkout/{id}       – mint on redirect-return (webhook-lag proof)
  POST /api/stripe/webhook      – Stripe lifecycle: completed→mint, refund→revoke
  POST /api/billing/portal      – Stripe Customer Portal (cancel / update card)
  GET  /api/entitlement         – validate an entitlement token (?token=...)
  POST /api/entitlement/restore – re-issue a paid tier from its Stripe reference
  POST /api/telemetry/event     – ingest a UI feature event (fire-and-forget)
  GET  /api/admin/stats         – admin summary (dev token required)
  GET  /api/admin/ai-status     – full AI provider config (dev token required)

Run:  uvicorn main:app --reload --port 8787
"""

from __future__ import annotations

import os
from typing import Optional

# Load .env BEFORE importing modules that read configuration at import time
# (ai.py / ephemeris.py capture env vars when first imported).
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is optional
    pass

import json as _json
from collections import deque

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import asyncio
import datetime as dt
import logging
import re
import time
import uuid

import cache as CACHE
import ephemeris as E
import budget as BUDGET
import clientip as CLIENTIP
import entitlements as ENT
import stripe_rail as STRIPE
import logsetup as LOG
import metrics as MET
import ratelimit as RL
import receipts as RCPT
import orders as ORD
import product_catalog as CATALOG
import telemetry as TEL
import tts as T
from ai import ai_public_status, ai_status, interpret, interpret_arcana, interpret_stream
from ai import model_for_tier as AI_MODEL_FOR_TIER
from forecast import generate_forecast
from models import (
    AIRequest,
    ChartRequest,
    ChartResponse,
    ReplayStoreRequest,
    TransitRequest,
    TransitResponse,
)
import tarot as TAROT
import arcana_calendar as CAL
import course as COURSE
import deck_art as DA
import plate_art as PLATE
import oracle_report as ORACLE
import replay as REPLAY
import personal_report as PERSONAL
from tarot_models import (
    ArcanaCalendarRequest,
    ArcanaForecastRequest,
    ArcanaForecastResponse,
    CourseRequest,
    CourseResponse,
    DeckArtRequest,
    DeckArtResponse,
    LearningPathRequest,
    LearningPathResponse,
    NatalArcanaSignature,
    OracleReportRequest,
    OracleReportResponse,
    PersonalReportRequest,
    PersonalReportResponse,
    TarotReadingRequest,
    TarotReadingResponse,
)
from tarot_prompts import ARCANA_READING_STRUCTURE, ARCANA_SYSTEM, build_arcana_user_prompt
import synastry as SYN
from synastry import (
    CompositeChart,
    DavisonChart,
    SynastryRequest,
    SynastryResponse,
    SynastryTarotResponse,
)
import predictive as PRED
from predictive import (
    EclipseRequest,
    EclipseTimelineResponse,
    ProgressedChart,
    ProgressedRequest,
    SolarReturnChart,
    SolarReturnRequest,
)
import advanced as ADV
from advanced import (
    FixedStarRequest,
    FixedStarResponse,
    HarmonicChart,
    HarmonicRequest,
    MidpointRequest,
    MidpointTreeResponse,
)

# Refuse to boot on an insecure production configuration (fail closed):
# production + trust mode enabled, or production + default HMAC secret.
ENT.assert_safe_boot()

# Structured logging (Phase 3.2): JSON lines in production, human in dev;
# every record carries the request id. Import time is deliberate — uvicorn
# configures its logging BEFORE importing the app, so this wins.
LOG.configure()

app = FastAPI(title="Astrological Analysis Environment", version="1.0.0")

# The current API contract version. Clients should call /api/v1/*; bare
# /api/* stays served for skew tolerance (an installed PWA may run a shell
# cached long before the backend was upgraded). Bump ONLY on a breaking
# contract change — additive changes never need a new version.
API_VERSION = "v1"


class _VersionPrefixRewrite:
    """Serve every /api/* route under /api/v1/* too (pure ASGI — no
    BaseHTTPMiddleware, which would buffer the SSE stream)."""

    _PREFIX = f"/api/{API_VERSION}"

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == self._PREFIX or path.startswith(self._PREFIX + "/"):
                scope = dict(scope)
                scope["path"] = "/api" + path[len(self._PREFIX):]
                scope["raw_path"] = scope["path"].encode()
        await self.app(scope, receive, send)


class _RequestContext:
    """Bind a request id, echo it as X-Request-ID, emit the access line.

    Pure ASGI. Honors a well-formed inbound X-Request-ID (a fronting proxy
    like Cloudflare may already have one); anything else gets a fresh id.
    This middleware emits the access line itself (logger aae.access) —
    uvicorn's own is silenced in logsetup because it logs from outside the
    request's async context and can't carry the id. Ours also adds a
    duration and strips the query string (a query may carry ?entitlement=;
    tokens must never reach logs).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        inbound = ""
        for k, v in scope.get("headers", []):
            if k == b"x-request-id":
                inbound = v.decode("latin-1")
                break
        rid = inbound if _RID_RE.fullmatch(inbound or "") else uuid.uuid4().hex[:16]
        LOG.request_id_var.set(rid)
        method = scope.get("method", "?")
        path = scope.get("path", "?")  # path only — query never logged
        t0 = time.perf_counter()
        status = {"code": 0}

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                status["code"] = message.get("status", 0)
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"]) + [
                    (b"x-request-id", rid.encode("latin-1"))
                ]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            elapsed = time.perf_counter() - t0
            code = status["code"]
            _access_log.info(
                "%s %s %s %dms", method, path, code or "-", elapsed * 1000,
                extra={"method": method, "path": path,
                       "status": code, "dur_ms": round(elapsed * 1000, 1)},
            )
            MET.observe_request(method, path, code, elapsed)


_access_log = logging.getLogger("aae.access")


_RID_RE = re.compile(r"^[A-Za-z0-9._-]{4,64}$")

# Outermost (added last, below) so the id is bound before anything logs.
app.add_middleware(_VersionPrefixRewrite)

# Vite dev server + any local origin during development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.environ.get("AAE_CORS", "*").split(",") if o.strip()],
    # Token auth uses localStorage (not cookies), so credentialed CORS is
    # unnecessary — and the wildcard origin above is invalid when paired with it.
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Added last = outermost: the request id must exist before anything logs.
app.add_middleware(_RequestContext)

_log = logging.getLogger("aae")


def _client_error(label: str, exc: Exception, status: int = 400) -> HTTPException:
    """Log the full exception server-side; hand the client only a generic label
    (raw exception text can leak paths/config/internals — issue #54 §3.4)."""
    _log.exception("%s: %s", label, exc)
    return HTTPException(status_code=status, detail=label)



@app.middleware("http")
async def _security_headers(request, call_next):
    """Set defensive response headers on every response. The API serves JSON/audio
    (never HTML), so a locked-down CSP is safe; HSTS is a no-op over plain HTTP."""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Content-Security-Policy",
                            "default-src 'none'; frame-ancestors 'none'")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Strict-Transport-Security",
                            "max-age=63072000; includeSubDomains")
    return resp


def _spawn(coro) -> None:
    """Fire-and-forget a background coroutine (telemetry) WITHOUT silently
    swallowing its exception — an unretrieved task exception is logged, not lost."""
    task = asyncio.create_task(coro)

    def _done(t: "asyncio.Task") -> None:
        if not t.cancelled() and t.exception() is not None:
            _log.warning("background task failed: %r", t.exception())

    task.add_done_callback(_done)


@app.get("/")
async def root():
    """Friendly pointer for anyone who opens the API port in a browser."""
    return {
        "service": "Astra — Celestial Observatory API",
        "api_version": API_VERSION,
        "app": "http://127.0.0.1:5173",
        "docs": "/docs",
        "health": f"/api/{API_VERSION}/health",
    }


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "api_version": API_VERSION,
        "personal_mode": ENT.personal_mode(),
        "open_access": ENT.open_access(),
        # Reports which Swiss data files are actually READABLE, not merely that
        # a directory exists — the old check called a folder containing only
        # asteroids "swiss-files" while every planet came from Moshier. Still a
        # string in the same key, so existing probes keep working; `mode` is now
        # capable of saying "swiss-partial", which is what this deployment is.
        "ephemeris": E.ephemeris_status()["mode"],
        "ephemeris_detail": E.ephemeris_status(),
        # Public, unauthenticated: coarse AI availability only. The key
        # fingerprint, model names and provider URLs are operator-only, at
        # /api/admin/ai-status. ai_status probes local providers (up to ~1.5s
        # each on a cache miss) — keep it off the event loop.
        "ai": await asyncio.to_thread(ai_public_status),
        "tts": T.tts_status(),
    }


@app.post("/api/generate-chart", response_model=ChartResponse)
async def generate_chart(req: ChartRequest, entitlement: Optional[str] = None):
    try:
        # Swiss computation off the event loop — a synchronous calculate_chart
        # here serializes every concurrent request (issue #54 §3.2).
        result = await asyncio.to_thread(E.calculate_chart, req)
        tier = ENT.entitlement_status(entitlement).get("tier", "free")
        _spawn(TEL.log_chart(req.model_dump(), tier=tier))
        return result
    except Exception as exc:  # surface a clean error to the client
        raise _client_error("chart calculation failed", exc)


def _compute_transits(req: TransitRequest) -> TransitResponse:
    jd = E.julian_day_from_iso(req.transit_iso)
    natal = E.calculate_chart(req.natal)
    transiting = E.calculate_transiting_planets(jd, req.natal)
    cross = E.aspects_between(natal.planets, transiting)
    return TransitResponse(
        transiting=transiting, aspects_to_natal=cross, transit_iso=req.transit_iso
    )


@app.post("/api/transits", response_model=TransitResponse)
async def transits(req: TransitRequest):
    try:
        return await asyncio.to_thread(_compute_transits, req)
    except Exception as exc:
        raise _client_error("transit calculation failed", exc)


def _offline_reason(chose_offline: bool, within_budget: bool, note: object) -> str:
    """Why this reading came from the deterministic engine rather than a model.

    Shared by the streamed and non-streamed ask paths so the two can never drift
    into telling a reader different stories about the same event.

    `note` is set only by ai.py's exception path, which is what separates a
    provider that broke from one that was never configured.
    """
    if chose_offline:
        return "chosen"
    if not within_budget:
        return "capped"
    return "degraded" if note else "unconfigured"


@app.post("/api/ai-ask")
async def ai_ask(req: AIRequest, request: Request):
    RL.check(request, "ai", req.entitlement)
    if req.depth == "deep":
        _require_supporter(req.entitlement)
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    # 4.4 cost control. This path was NOT gated until now, so the global cap did
    # not actually cap the cheapest and highest-volume caller — which is the one
    # PRICING_MODEL §6 calls the only real leak, since a free reading earns
    # nothing against it. `budget.py` already knew the "ask" kind; nothing here
    # ever asked it.
    ip = CLIENTIP.client_ip(request)
    within_budget, _cap = BUDGET.allow_call(
        req.entitlement, "ask", ip, model=AI_MODEL_FOR_TIER(tier))
    # Two very different roads to the same engine, kept apart end to end so the
    # reader can be told which one they are on.
    chose_offline = bool(req.prefer_offline)
    allow_ai = within_budget and not chose_offline
    result = await interpret(
        query=req.query,
        chart=req.chart.model_dump(),
        lens=req.lens,
        selected_type=req.selected_type,
        selected_id=req.selected_id,
        depth=req.depth,
        tier=tier,
        allow_ai=allow_ai,
        # FREE-1: the allowance only ever applies to the free tier. Anding it
        # here rather than trusting the flag means a paid tier can never be
        # talked into a different model by a crafted request body.
        free_premium=bool(req.free_premium) and tier == "free",
    )
    _spawn(TEL.log_ai(
        tier=tier, lens=req.lens, depth=req.depth, query=req.query,
        provider=result.get("provider", ""), model=result.get("model", ""),
        response_len=len(result.get("interpretation", "")),
        source=result.get("source", "llm"),
        sel_type=req.selected_type, sel_id=req.selected_id,
    ))
    if result.get("source") == "llm":
        MET.observe_ai_call("ask", len(result.get("interpretation", "")))
        BUDGET.record(req.entitlement, "ask", len(result.get("interpretation", "")), ip,
                      model=result.get("model"))
    else:
        # WHY this reaches the client. An offline reading is a good product when
        # it was asked for and a broken promise when it was not, and the two were
        # indistinguishable on the wire: a subscriber past the daily cap simply
        # started receiving a different engine, silently, with nothing in the
        # response saying so. `note` alone could not carry it — it is set only by
        # ai.py's exception path, so it separates "the provider broke" from
        # "there is no provider" and says nothing about the other two cases.
        reason = _offline_reason(chose_offline, within_budget, result.get("note"))
        result["offline_reason"] = reason
        MET.observe_ai_fallback("ask", reason)
    return result


# --------------------------------------------------------------------------- #
# Treasury + open-paywall entitlements
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Replay — the opt-in, cross-device half. See replay.py for why it is opt-in.
# --------------------------------------------------------------------------- #


def _replay_owner(token: Optional[str]) -> str:
    """The owner for this caller, or 401.

    Anonymous callers cannot use replay sync at all: without an entitlement
    there is no owner, and an unowned row is one anybody holding the key could
    read. The client-side store needs none of this and is the default path.

    The token arrives in X-AAE-Token, never a query string: issue #54 §3.4
    established that a ?token= lands in access logs and proxy caches, and these
    endpoints are the last place to leak a credential — they guard a reader's
    stored questions.
    """
    owner = REPLAY.owner_for(token)
    if not owner:
        raise HTTPException(
            status_code=401,
            detail="Replay sync needs a key. Readings are remembered on this "
                   "device either way.",
        )
    return owner


@app.get("/api/replay/{key}")
def replay_fetch(key: str, x_aae_token: Optional[str] = Header(None)):
    """A reading this reader stored for these inputs, or 404.

    Scoped to the owner, so possession of a key is not possession of the
    reading — two readers who happen to ask the same question of the same chart
    at the same tier produce the same key and still cannot see each other's.
    """
    owner = _replay_owner(x_aae_token)
    hit = REPLAY.get(key, owner)
    if not hit:
        raise HTTPException(status_code=404, detail="No stored reading.")
    return {"text": hit["text"], "model": hit["model"], "created": hit["created"]}


@app.post("/api/replay", status_code=204)
def replay_store(req: ReplayStoreRequest,
                 x_aae_token: Optional[str] = Header(None)):
    """Hold a reading for this reader across devices. `consent` must be True."""
    owner = _replay_owner(x_aae_token)
    if not REPLAY.put(req.key, owner, req.text, req.model):
        raise HTTPException(status_code=413, detail="Reading too large to sync.")
    return Response(status_code=204)


@app.delete("/api/replay", status_code=200)
def replay_forget(x_aae_token: Optional[str] = Header(None)):
    """Delete every reading held for this reader.

    Consent that cannot be withdrawn is not consent, so this is part of the
    feature rather than an admin chore.
    """
    owner = _replay_owner(x_aae_token)
    return {"forgotten": REPLAY.forget(owner)}


class RenewRequest(BaseModel):
    entitlement: str


@app.post("/api/entitlement/renew")
async def entitlement_renew(req: RenewRequest, request: Request):
    RL.check(request, "free", req.entitlement)
    """Phase 4.1: renew a still-valid token — issue a fresh one (new expiry,
    same tier), supersede the old. The client stores the returned token."""
    # Session 42: the client now renews QUIETLY on launch whenever a key is
    # inside its last 45 days (useStore.validateEntitlement), so this is no
    # longer a button a customer presses — it is the thing that keeps a paid
    # subscription unlocked past the key's first year. That makes the check
    # below load-bearing: `renew_entitlement` re-mints from the OLD token's
    # own claims and never looks at Stripe. A subscription cancelled at Stripe
    # is normally revoked here by the webhook, but a missed or late event would
    # otherwise let a lapsed plan renew itself for another year on the strength
    # of a token that was honest when minted. So a `sub_…` key is renewed only
    # after Stripe says the subscription is still live; Stripe unreachable is
    # 503 (the old key still verifies — nothing is lost by waiting), and a plan
    # that is not live is 402 with the reference named, so the answer is
    # actionable rather than a silent fall to free.
    current = ENT.verify_token(req.entitlement)
    if current is None:
        raise HTTPException(
            status_code=401,
            detail="token invalid, expired, or revoked — re-link with your "
                   "payment to recover an entitlement",
        )
    ref = str(current.get("ref") or "")
    if ref.startswith("sub_") and STRIPE.stripe_available():
        try:
            sub = await STRIPE.retrieve_subscription(ref)
        except Exception as exc:
            if STRIPE.is_not_found(exc):
                raise HTTPException(
                    status_code=402,
                    detail=f"subscription {ref} no longer exists at Stripe — "
                           "the key was not renewed",
                )
            raise HTTPException(
                status_code=503,
                detail="could not reach Stripe to confirm the subscription — "
                       "your current key is unchanged; try again later",
            )
        if not STRIPE.subscription_is_live(sub):
            raise HTTPException(
                status_code=402,
                detail=f"subscription {ref} is {sub.get('status', 'not active')} "
                       "at Stripe — the key was not renewed. Retry the payment "
                       "from the billing portal, or subscribe again",
            )
    fresh = ENT.renew_entitlement(req.entitlement)
    if fresh is None:
        raise HTTPException(
            status_code=401,
            detail="token invalid, expired, or revoked — re-link with your "
                   "payment to recover an entitlement",
        )
    _spawn(TEL.log_tier(action="renew", tier=fresh["tier"],
                        verified=bool(fresh["verified"]), ref=fresh.get("ref", "")))
    return {"granted": True, "tier": fresh["tier"], "entitlement": fresh}


class EntitlementRestoreRequest(BaseModel):
    reference: str                       # cs_… | pi_… | sub_… from the purchase


# Which Stripe reference a customer can plausibly still hold after their
# browser forgot everything, and where each one is found:
#
#   cs_…   the checkout session — the URL Stripe returned them to, so it is in
#          browser history even when site data is gone. Carries its own tier.
#   pi_…   the payment intent — printed on the Stripe receipt for a one-time
#          unlock, and readable in the dashboard.
#   sub_…  the subscription — on the invoice, and what the ledger stores as the
#          `ref` for a recurring plan.
#
# These are exactly the ids `ref_for_session` produces, which is why they are
# the ones the ledger indexes and the ones a restore can resolve.
_RESTORABLE_PREFIXES = ("cs_", "pi_", "sub_")


@app.post("/api/entitlement/restore")
async def entitlement_restore(req: EntitlementRestoreRequest, request: Request):
    """Re-issue a card entitlement that was already PAID FOR, from its Stripe
    reference. The tier equivalent of /api/personal-report/claim/restore.

    Why this exists. An entitlement token is stateless and lives in the
    browser's localStorage; the subscription lives at Stripe and on our
    entitlement ledger. Clear site data, switch browsers, or buy on a phone and
    read on a laptop, and the money is intact while every trace the app can see
    is gone. There was no door back — the only field that took a payment
    reference was the CRYPTO one, which answers a Stripe id with "on-chain
    verification unavailable and trust mode is disabled". That reads like a
    failed purchase and is the wrong door; a customer met it on 2026-08-28.

    This is not a purchase and mints no new access. It re-proves a payment we
    already took and hands back proof of what it already bought.

    The proof is Stripe, not the ledger. `relink_ref` has said since Phase 4.1
    that "the ledger lookup alone is not proof" — written about public tx
    hashes, and the caution survives the change of rail: this endpoint retrieves
    the object from Stripe and requires it to be genuinely paid and live before
    anything is minted. The ledger is consulted for a different question.

    What the ledger is asked. Not "does this exist" but "was it taken back".
    A ref with no live entitlement is ambiguous — refunded, cancelled, or
    simply never recorded — and restoring both alike would re-issue access to a
    refunded payment. `ent_ref_state` separates them, and a revoked ref is
    refused (409) even though Stripe would still describe the charge.

    Failure modes, each answered in words a customer can act on:
      400  not a Stripe reference at all (a crypto hash lands here)
      402  the payment exists but never completed / no longer live
      404  no entitlement on record for a real payment — nothing to restore
      409  refunded or cancelled; or a DELUXE report payment, which is not a
           tier and is restored from its Oracle session instead
      503  this observatory has no card rail, or the ledger is unreadable

    One property worth stating because it is a trade and not an oversight: a
    restore MOVES the entitlement, superseding the token on whatever device
    held it. A leaked reference is therefore a takeover rather than a silent
    copy — which is the louder of the two failures, and the one the rightful
    holder notices.
    """
    RL.check(request, "free", None)
    ref_in = req.reference.strip()
    if not STRIPE.stripe_available():
        raise HTTPException(
            status_code=503,
            detail="card payments are not configured on this observatory, so "
                   "there is no purchase to restore here",
        )
    if not ref_in.startswith(_RESTORABLE_PREFIXES):
        raise HTTPException(
            status_code=400,
            detail="that is not a Stripe purchase reference — paste the "
                   "cs_…, pi_… or sub_… id from your receipt or from the "
                   "address bar you were returned to after paying",
        )
    try:
        STRIPE.safe_object_id(ref_in)
    except ValueError:
        raise HTTPException(status_code=400, detail="malformed Stripe reference")

    # ---- 1. re-prove the payment at Stripe -------------------------------- #
    tier: Optional[str] = None
    customer = ""
    try:
        if ref_in.startswith("cs_"):
            session = await STRIPE.retrieve_session(ref_in)
            if session.get("payment_status") not in ("paid", "no_payment_required"):
                raise HTTPException(
                    status_code=402,
                    detail="that checkout was never completed — no payment was taken",
                )
            if STRIPE.is_report_session(session):
                raise HTTPException(
                    status_code=409,
                    detail="that is a deluxe Personal Report purchase, not a "
                           "tier — restore it from the Oracle session it was "
                           "bought for, in the deluxe section of a reading",
                )
            ref = STRIPE.ref_for_session(session)
            meta_tier = (session.get("metadata") or {}).get("tier")
            if meta_tier in ("supporter", "oracle"):
                tier = meta_tier          # a session carries its own tier
            customer = STRIPE.customer_of(session)
        elif ref_in.startswith("pi_"):
            intent = await STRIPE.retrieve_payment_intent(ref_in)
            if not STRIPE.intent_is_paid(intent):
                raise HTTPException(
                    status_code=402,
                    detail="that payment did not complete — nothing was charged",
                )
            ref = ref_in
            customer = STRIPE.customer_of(intent)
        else:                              # sub_…
            sub = await STRIPE.retrieve_subscription(ref_in)
            if not STRIPE.subscription_is_live(sub):
                raise HTTPException(
                    status_code=402,
                    detail="that subscription is no longer active — start a "
                           "new one and your access returns immediately",
                )
            ref = ref_in
            customer = STRIPE.customer_of(sub)
    except HTTPException:
        raise
    except Exception as exc:
        if STRIPE.is_not_found(exc):
            raise HTTPException(
                status_code=404,
                detail="this observatory has no record of that reference — "
                       "check it against the receipt, and note that a purchase "
                       "made elsewhere cannot be restored here",
            )
        raise _client_error("could not look up that purchase", exc, status=502)

    # ---- 2. ask the ledger whether it was taken back ---------------------- #
    state = RCPT.ent_ref_state(ref)
    if state == "unknown":
        # The ledger is the only thing that knows about a refund — Stripe goes
        # on describing a refunded charge as a succeeded payment. Unlike the
        # per-request revocation check (which fails OPEN by design), a restore
        # that cannot read the ledger must fail CLOSED: it runs once, and the
        # cost of waiting is a retry, while the cost of guessing is access
        # re-issued against money that was given back.
        raise HTTPException(
            status_code=503,
            detail="the purchase ledger is unreachable right now — nothing "
                   "was changed, and this will work when it returns",
        )
    if state == "revoked":
        raise HTTPException(
            status_code=409,
            detail="that purchase was refunded or cancelled, so there is no "
                   "access to restore",
        )
    if tier is None:
        active = RCPT.ent_find_active_ref(ref)
        if active is None:
            # A real payment with nothing on the ledger. The deluxe rail is the
            # likeliest reason — that is the exact reference a customer was
            # once told to paste into the crypto field.
            if RCPT.receipt_for_ref(ref) is not None:
                raise HTTPException(
                    status_code=409,
                    detail="that is a deluxe Personal Report payment, not a "
                           "tier — restore it from the Oracle session it was "
                           "bought for, in the deluxe section of a reading",
                )
            raise HTTPException(
                status_code=404,
                detail="that payment is real, but no tier is on record for "
                       "it — try the cs_… checkout reference from the address "
                       "bar you were returned to, which carries its own tier",
            )
        tier = str(active["tier"])

    # ---- 3. move the entitlement to this device --------------------------- #
    ent = ENT.relink_ref(ref, tier, verified=True)
    if customer:        # so the holder can still reach the billing portal
        RCPT.stripe_customer_set(ref, customer)
    _spawn(TEL.log_tier(action="entitlement_restored", tier=tier,
                        verified=True, ref=ref[:18]))
    return {"granted": True, "tier": tier,
            "note": "access restored from your purchase on record",
            "entitlement": ent}


# --------------------------------------------------------------------------- #
# Stripe rail (Phase 4.2) — cards and subscriptions, the only payment rail
# --------------------------------------------------------------------------- #

@app.get("/api/pricing")
async def get_pricing():
    """The pricing surface's source of truth. Prices live in env
    (AAE_STRIPE_*_USD) — the UI must never hardcode them or they drift the
    moment a price changes. Also reports which rails are actually open, so an
    instance with no Stripe key (Edition P, or an unconfigured deployment)
    degrades honestly to the free tier instead of showing a dead Buy button."""
    card = STRIPE.stripe_available()
    return {
        # Edition O: everything is unlocked; old bundles read this and stop
        # offering subscriptions (card_available is reported False with it).
        "open_access": ENT.open_access(),
        "card_available": card and not ENT.open_access(),
        # The crypto rail was removed (2026-11-05). The field stays, always
        # False, because a service worker can serve an older bundle for a
        # couple of loads after a deploy and that bundle still reads it.
        "crypto_available": False,
        # payment = one-time unlock, subscription = recurring; the copy differs.
        "mode": STRIPE.checkout_mode(),
        "currency": "usd",
        "tiers": [
            {"tier": t, "usd": round(STRIPE.price_cents(t) / 100, 2)}
            for t in ("supporter", "oracle")
        ],
        "report_usd": round(STRIPE.report_price_cents() / 100, 2),
    }


class CheckoutRequest(BaseModel):
    tier: str                            # supporter | oracle
    success_url: Optional[str] = None    # default: app root with the session id
    cancel_url: Optional[str] = None


def _public_base() -> str:
    return os.environ.get("AAE_PUBLIC_URL", "http://127.0.0.1:5173").rstrip("/")


def _return_url(candidate: Optional[str], default: str) -> str:
    """Session 42 security pass. Checkout's return URLs used to be taken from
    the request body verbatim. Stripe's hosted page carries OUR name, so an
    attacker could mint a session with success_url on a host they control,
    hand the Stripe link to a victim, and be returned the `cs_…` id the moment
    the victim paid — which /api/checkout/{id} then exchanges for the key
    (and relink MOVES it, so the victim's own return would be superseded).
    A return URL is honoured only if it is on AAE_PUBLIC_URL's origin; anything
    else is a 400, not a silent fallback, so a misconfigured client fails
    loudly in development rather than shipping a redirect it cannot see."""
    if not candidate:
        return default
    from urllib.parse import urlsplit
    want, got = urlsplit(_public_base()), urlsplit(candidate)
    same = (got.scheme, got.netloc) == (want.scheme, want.netloc) and got.netloc != ""
    if not same:
        raise HTTPException(
            status_code=400,
            detail="return URLs must be on this observatory's own origin",
        )
    return candidate


_EDITION_O_GONE = ("everything in the observatory is free now — the only things for "
                   "sale are the PDF readings at /api/products")


@app.post("/api/checkout")
async def create_checkout(req: CheckoutRequest, request: Request):
    """Create a Stripe Checkout Session and return its hosted URL. 503 when the
    rail is unconfigured (AAE_STRIPE_SECRET_KEY unset) — the free tier and
    the offline compilers remain available."""
    if ENT.open_access():
        raise HTTPException(status_code=410, detail=_EDITION_O_GONE)
    RL.check(request, "free", None)      # session spam costs Stripe calls
    if not STRIPE.stripe_available():
        raise HTTPException(status_code=503, detail="card payments not configured")
    if req.tier not in ("supporter", "oracle"):
        raise HTTPException(status_code=400, detail="tier must be supporter or oracle")
    base = _public_base()
    success = _return_url(req.success_url, f"{base}/?checkout={{CHECKOUT_SESSION_ID}}")
    cancel = _return_url(req.cancel_url, f"{base}/?checkout=cancel")
    try:
        s = await STRIPE.create_checkout_session(req.tier, success, cancel)
    except Exception as exc:
        raise _client_error("checkout session failed", exc, status=502)
    _spawn(TEL.log_tier(action="checkout_created", tier=req.tier,
                        verified=False, ref=s["id"][:18]))
    return {"url": s["url"], "session_id": s["id"]}


@app.get("/api/checkout/{session_id}")
async def retrieve_checkout(session_id: str, request: Request):
    """Browser retrieval after success_url. If the session is paid, mint (or
    re-issue) the entitlement and return it — resilient to webhook lag. If not
    yet paid, report status so the client can poll briefly."""
    RL.check(request, "free", None)      # a cs_ id is a bearer: no free guessing
    if not STRIPE.stripe_available():
        raise HTTPException(status_code=503, detail="card payments not configured")
    try:
        session = await STRIPE.retrieve_session(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="malformed checkout session id")
    except Exception as exc:
        raise _client_error("session lookup failed", exc, status=502)
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return {"granted": False, "status": session.get("payment_status", "pending")}
    if STRIPE.is_report_session(session):
        raise HTTPException(
            status_code=409,
            detail="deluxe-report purchase — claim it at "
                   "/api/personal-report/checkout/claim with the Oracle seed",
        )
    tier = (session.get("metadata") or {}).get("tier")
    if tier not in ("supporter", "oracle"):
        raise HTTPException(status_code=409, detail="session has no tier")
    ref = STRIPE.ref_for_session(session)
    ent = ENT.relink_ref(ref, tier, verified=True)
    if STRIPE.customer_id(session):     # so the holder can self-manage / cancel
        RCPT.stripe_customer_set(ref, STRIPE.customer_id(session))
    return {"granted": True, "tier": tier, "entitlement": ent}


# Stripe's signature scheme tolerates a 5-minute clock skew, which is also a
# 5-minute replay window for anyone who captured a signed body. Both actions
# are idempotent in effect (mint relinks the same ref; revoke revokes), so a
# replay cannot grant anything new — but it can churn a customer's key (a
# replayed mint supersedes the one they hold). Dedupe on the event id, bounded,
# in-process: the app runs one worker and the window is minutes, not days.
_SEEN_EVENTS: "deque[str]" = deque(maxlen=4096)
_SEEN_EVENT_SET: set = set()


def _event_seen(event_id: str) -> bool:
    if not event_id:
        return False
    if event_id in _SEEN_EVENT_SET:
        return True
    if len(_SEEN_EVENTS) == _SEEN_EVENTS.maxlen:
        _SEEN_EVENT_SET.discard(_SEEN_EVENTS[0])
    _SEEN_EVENTS.append(event_id)
    _SEEN_EVENT_SET.add(event_id)
    return False


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    """Stripe → server. Verify the signature over the RAW body, then apply the
    lifecycle action: completed → mint, refund/cancel → revoke. Returns 200 so
    Stripe stops retrying once we've accepted it; a bad signature is 400."""
    if not STRIPE.webhook_configured():
        raise HTTPException(status_code=503, detail="webhook not configured")
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    try:
        event = STRIPE.verify_webhook(payload, sig)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"webhook rejected: {exc}")
    if _event_seen(str(event.get("id") or "")):
        return {"received": True, "handled": False, "duplicate": True}
    # Edition O product orders ride the same endpoint and secret. They are
    # matched by metadata.kind and never reach the entitlement planner.
    etype = str(event.get("type") or "")
    obj = (event.get("data") or {}).get("object") or {}
    if etype == "checkout.session.completed" and \
            (obj.get("metadata") or {}).get("kind") == "order":
        paid = ORD.mark_paid(str(obj.get("client_reference_id") or ""), obj)
        if paid:
            _log.info("order paid: %s", str(obj.get("client_reference_id"))[:24])
        return {"received": True, "handled": paid, "action": "order_paid"}
    if etype == "charge.refunded":
        ORD.mark_refunded(str(obj.get("payment_intent") or ""))
    plan = STRIPE.plan_from_event(event)
    if plan is None:
        return {"received": True, "handled": False}     # event we don't act on
    if plan["action"] == "mint":
        # ensure, not relink: the browser's return usually lands first and has
        # already handed the customer their key — a relink here superseded it
        # (see ENT.ensure_ref and tests/test_checkout_handoff_race.py).
        minted = ENT.ensure_ref(plan["ref"], plan["tier"], verified=True)
        if plan.get("customer"):    # so the holder can self-manage / cancel
            RCPT.stripe_customer_set(plan["ref"], plan["customer"])
        if minted is not None:
            _spawn(TEL.log_tier(action="stripe_mint", tier=plan["tier"],
                                verified=True, ref=plan["ref"][:18]))
    else:  # revoke
        RCPT.ent_revoke_ref(plan["ref"], note="stripe refund/cancel")
        _spawn(TEL.log_tier(action="stripe_revoke", tier="", verified=True,
                            ref=plan["ref"][:18]))
    return {"received": True, "handled": True, "action": plan["action"]}


# --------------------------------------------------------------------------- #
# Edition O — one-time PDF products (product_catalog / orders)
# --------------------------------------------------------------------------- #
@app.get("/api/products")
async def list_products():
    """The offer surface: three PDF products, and whether the whole observatory
    is unlocked (the frontend drops every paywall when it is)."""
    return {
        "open_access": ENT.open_access(),
        "card_available": STRIPE.stripe_available() and STRIPE.webhook_configured(),
        "currency": "usd",
        "products": CATALOG.public_catalog(),
    }


class OrderRequest(BaseModel):
    sku: str
    spread: Optional[str] = None
    name: str = Field("", max_length=80)
    question: str = Field("", max_length=500)
    birth: ChartRequest
    # The buyer read that the reading is reflective, not advice, and that their
    # birth data is kept to write it. The form will not submit without it.
    consent: bool = False


@app.post("/api/orders")
async def create_order(req: OrderRequest, request: Request):
    """Record an unpaid order and send the buyer to Stripe Checkout. Nothing is
    written or charged here; the webhook marks it paid, and the operator's
    ops/fulfil.py writes it."""
    RL.check(request, "free", None)      # each call is a Stripe API call
    if not (STRIPE.stripe_available() and STRIPE.webhook_configured()):
        raise HTTPException(status_code=503, detail="card payments not configured")
    product = CATALOG.get(req.sku)
    if product is None:
        raise HTTPException(status_code=400, detail="unknown product")
    if not req.consent:
        raise HTTPException(status_code=400, detail="consent is required")
    try:
        spread = CATALOG.spread_for(req.sku, req.spread)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ORD.purge_abandoned()
    order_id = ORD.create_pending(
        sku=product.sku, spread=spread, price_cents=product.price_cents,
        name=req.name.strip(), question=req.question.strip(),
        birth=req.birth.model_dump())
    base = _public_base()
    try:
        s = await STRIPE.create_order_checkout_session(
            order_id=order_id, sku=product.sku, name=product.name,
            price_cents=product.price_cents, ships=product.ships,
            success_url=f"{base}/#order={order_id}",
            cancel_url=f"{base}/#products")
    except Exception as exc:
        raise _client_error("checkout session failed", exc, status=502)
    ORD.set_session(order_id, s["id"])
    return {"url": s["url"], "order_id": order_id}


class OrderStatusRequest(BaseModel):
    order_id: str = Field(..., max_length=64)


@app.post("/api/orders/status")
async def order_status(req: OrderStatusRequest, request: Request):
    """The return page's poll. Status and product only — see orders.public_status."""
    RL.check(request, "free", None)
    st = ORD.public_status(req.order_id)
    if st is None:
        raise HTTPException(status_code=404, detail="no such order")
    return st


class DownloadRequest(BaseModel):
    token: str = Field(..., max_length=200)


@app.post("/api/orders/download")
async def order_download(req: DownloadRequest, request: Request):
    """The buyer's PDF, for the token in their emailed link (sent as a URL
    fragment and POSTed here, so it never lands in a log)."""
    RL.check(request, "free", None)      # no free guessing
    path = ORD.pdf_for_token(req.token)
    if path is None:
        raise HTTPException(status_code=404, detail="this link has expired or is not valid")
    from fastapi.responses import FileResponse
    return FileResponse(path, media_type="application/pdf",
                        filename="Astra Arcana reading.pdf",
                        headers={"Cache-Control": "no-store"})


class BillingPortalRequest(BaseModel):
    entitlement: str
    return_url: Optional[str] = None


@app.post("/api/billing/portal")
async def billing_portal(req: BillingPortalRequest, request: Request):
    RL.check(request, "free", req.entitlement)
    """Customer self-service (Phase 4). Open the Stripe Customer Portal for the
    subscription behind this entitlement so the holder can CANCEL, stop
    auto-renew, update their card, or download invoices — no email to us
    required. The cancellation returns as a `customer.subscription.deleted`
    webhook, which revokes the entitlement at period end. 409 when no Stripe
    subscription is linked (crypto/one-time purchases have nothing to cancel)."""
    if not STRIPE.stripe_available():
        raise HTTPException(status_code=503, detail="card payments not configured")
    payload = ENT.verify_token(req.entitlement)
    if not payload:
        raise HTTPException(
            status_code=401,
            detail="a valid entitlement is required to manage billing",
        )
    customer = RCPT.stripe_customer_get(payload.get("ref", ""))
    if not customer:
        raise HTTPException(
            status_code=409,
            detail="no card subscription is linked to this entitlement — "
                   "self-service billing is for Stripe subscription purchases",
        )
    base = os.environ.get("AAE_PUBLIC_URL", "http://127.0.0.1:5173").rstrip("/")
    try:
        s = await STRIPE.create_billing_portal_session(customer, req.return_url or base)
    except Exception as exc:
        raise _client_error("billing portal unavailable", exc, status=502)
    _spawn(TEL.log_tier(action="billing_portal_opened", tier=payload.get("tier", ""),
                        verified=bool(payload.get("verified")),
                        ref=str(payload.get("ref", ""))[:18]))
    return {"url": s["url"]}


class ReportCheckoutRequest(BaseModel):
    seed: str                            # the Oracle session the claim will bind to
    entitlement: Optional[str] = None    # oracle tier required
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


@app.post("/api/personal-report/checkout")
async def personal_report_checkout(req: ReportCheckoutRequest, request: Request):
    """Phase 4.3 — the deluxe edition on the Stripe rail, its only purchase
    path. Oracle tier is required (the product only
    exists post-Oracle); returns a hosted Stripe URL. Only the seed's HASH rides
    in Stripe metadata — the raw seed (which ends with the question) does not."""
    if ENT.open_access():
        raise HTTPException(status_code=410, detail=_EDITION_O_GONE)
    if not STRIPE.stripe_available():
        raise HTTPException(status_code=503, detail="card payments not configured")
    RL.check(request, "oracle", req.entitlement)   # shares the paid-path budget
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the deluxe edition is an "
                   "optional post-Oracle product",
        )
    if not req.seed.strip():
        raise HTTPException(status_code=400, detail="missing oracle session seed")
    base = _public_base()
    success = _return_url(req.success_url, f"{base}/?report_checkout={{CHECKOUT_SESSION_ID}}")
    cancel = _return_url(req.cancel_url, f"{base}/?report_checkout=cancel")
    try:
        s = await STRIPE.create_report_checkout_session(req.seed, success, cancel)
    except Exception as exc:
        raise _client_error("checkout session failed", exc, status=502)
    _spawn(TEL.log_tier(action="report_checkout_created", tier=tier,
                        verified=False, ref=s["id"][:18]))
    return {"url": s["url"], "session_id": s["id"]}


class ReportClaimRequest(BaseModel):
    session_id: str
    seed: str                            # proves which Oracle session this unlocks
    entitlement: Optional[str] = None


@app.post("/api/personal-report/checkout/claim")
async def personal_report_checkout_claim(req: ReportClaimRequest, request: Request):
    """Phase 4.3 — after Stripe redirects back with the session id, mint the
    report claim for THIS session. The session must be paid AND its metadata
    seed-hash must match the presented seed, so a purchase for one Oracle sitting
    cannot unlock another. Idempotent via the receipt ledger (first redemption
    binds the payment to this seed; re-claims for the same seed re-mint)."""
    if not STRIPE.stripe_available():
        raise HTTPException(status_code=503, detail="card payments not configured")
    RL.check(request, "oracle", req.entitlement)
    if not req.seed.strip():
        raise HTTPException(status_code=400, detail="missing oracle session seed")
    try:
        session = await STRIPE.retrieve_session(req.session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="malformed checkout session id")
    except Exception as exc:
        raise _client_error("session lookup failed", exc, status=502)
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        raise HTTPException(status_code=402, detail="payment not completed for this session")
    if not STRIPE.is_report_session(session):
        raise HTTPException(status_code=409, detail="this session is not a deluxe-report purchase")
    if not STRIPE.seed_hash_matches(session, req.seed):
        raise HTTPException(
            status_code=409,
            detail="this purchase was for a different Oracle session",
        )
    ref = STRIPE.ref_for_session(session)
    # First redemption binds the payment to this seed; a different seed is
    # refused (the Stripe payment can't be reused across sessions). Fails closed.
    ok, note = RCPT.claim_tx(ref, req.seed, verified=True,
                             wei=STRIPE.report_price_cents())
    if not ok:
        raise HTTPException(status_code=402, detail=note)
    tok = ENT.mint_report_token(seed=req.seed, ref=ref[:18], verified=True)
    _spawn(TEL.log_tier(action="report_purchase", tier="oracle",
                        verified=True, ref=ref[:18]))
    return {"granted": True, "product": "personal_report", "note": note,
            "report_token": tok}


class ReportRestoreRequest(BaseModel):
    seed: str                            # the Oracle session whose claim to restore
    entitlement: Optional[str] = None


@app.post("/api/personal-report/claim/restore")
async def personal_report_claim_restore(req: ReportRestoreRequest, request: Request):
    """Re-mint a deluxe claim that was already PAID FOR, from the receipt ledger.

    Why this exists. A report token is stateless and lives in the browser's
    localStorage; the purchase itself lives in the ledger. Clear site data, use
    another browser, or buy on a phone and read on a laptop, and the payment is
    intact while every trace the app can see is gone. That is not hypothetical:
    a $5.50 edition was bought on 2026-08-28, its verified receipt sat on the
    ledger, and the customer had no route back to the product they owned.

    This mints NO new entitlement and creates NO payment. It re-issues proof of
    a payment the ledger already records against this exact seed — the case
    `claim_tx` has always documented as legitimate ("idempotent recompile /
    re-mint after a lost claim"); until now nothing could reach it.

    Gated the same way the original claim was, and no more weakly:
      · oracle tier (the deluxe edition is an oracle-tier product);
      · a receipt for THIS seed, marked verified — an unverified row is not
        proof of payment;
      · the re-mint carries the original payment's `ref`, so a restored token
        is traceable to the payment and not to the act of restoring it.

    The seed is the authorisation. It is not a secret the server hands out: it
    is derived from the caller's own chart to 0.01° plus their exact question
    text, it is never sent to Stripe (only its hash is), and a caller who can
    produce it has reproduced the Oracle session it names.
    """
    RL.check(request, "oracle", req.entitlement)
    seed = req.seed.strip()
    if not seed:
        raise HTTPException(status_code=400, detail="missing oracle session seed")
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the deluxe edition is an "
                   "oracle-tier product",
        )
    rcpt = RCPT.receipt_for_seed(seed)
    if rcpt is None:
        raise HTTPException(
            status_code=404,
            detail="no verified purchase on record for this Oracle session — "
                   "a deluxe edition is bought per session, and this one has "
                   "not been paid for on this observatory",
        )
    tok = ENT.mint_report_token(seed=seed, ref=str(rcpt["ref"])[:18], verified=True)
    _spawn(TEL.log_tier(action="report_claim_restored", tier="oracle",
                        verified=True, ref=str(rcpt["ref"])[:18]))
    return {"granted": True, "product": "personal_report",
            "note": "claim restored from your purchase on record",
            "purchased_at": rcpt["created"], "report_token": tok}


@app.get("/api/entitlement")
async def get_entitlement(x_aae_token: Optional[str] = Header(None)):
    """Validate an entitlement token.

    Header only. The `?token=` fallback (issue #54 §3.4 called it deprecated)
    is gone as of the session 42 security pass: a bearer in a query string
    lands in nginx and Cloudflare access logs, browser history and any proxy
    cache, and nothing in the shipped client has sent it that way since the
    header was introduced. A request that still does gets the free tier, which
    is the visible failure a stale integration should meet.
    """
    return ENT.entitlement_status(x_aae_token)


def _require_supporter(token: Optional[str]) -> None:
    if not ENT.entitlement_status(token)["supporter"]:
        raise HTTPException(status_code=402, detail="supporter entitlement required")


class TTSRequest(BaseModel):
    text: str
    voice_id: Optional[str] = None
    entitlement: Optional[str] = None  # supporter token (premium voice is gated)


@app.get("/api/tts/voices")
async def tts_voices():
    """Available ElevenLabs voices (empty list when TTS is not configured)."""
    try:
        return {"available": T.tts_status()["available"], "voices": await T.list_voices()}
    except Exception as exc:
        raise _client_error("voice list failed", exc, status=502)


@app.post("/api/tts")
async def tts(req: TTSRequest):
    """Synthesize speech; returns audio/mpeg. 503 if TTS is not configured.

    The MP3 is STREAMED, one ElevenLabs chunk at a time. A long reading is
    several sequential upstream calls, and buffering them all meant the origin
    was silent for their sum — observed live at 113s, past Cloudflare's 100s
    cap, so the reader paid for audio and received a 524. Bytes in flight reset
    that clock. The first chunk is awaited BEFORE the response begins so a bad
    voice id is still a 400 and an upstream failure is still a 502.
    """
    if not T.tts_status()["available"]:
        raise HTTPException(status_code=503, detail="ElevenLabs TTS not configured")
    _require_supporter(req.entitlement)  # premium neural voice is a supporter feature
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="empty text")
    stream = T.synthesize_stream(req.text, req.voice_id)
    try:
        first = await anext(stream)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid voice id")
    except Exception as exc:
        raise _client_error("tts failed", exc, status=502)

    async def gen():
        yield first
        try:
            async for part in stream:
                yield part
        except Exception:
            # Status and first bytes are already sent; nothing left to raise
            # to. The chunks are sentence-aligned, so the reader keeps a
            # playable prefix that ends on a finished sentence.
            _log.exception("tts failed mid-stream; reader keeps the prefix")
            return
        # Metering mirrors the buffered path's placement: only a fully
        # delivered synthesis counts as an AI call.
        MET.observe_ai_call("tts", len(req.text))

    return StreamingResponse(
        gen(), media_type="audio/mpeg",
        # X-Accel-Buffering: no — nginx must not hold segments back, or the
        # proxy reintroduces exactly the silence this stream exists to remove.
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/ai-ask-stream")
async def ai_ask_stream(req: AIRequest, request: Request):
    """Server-Sent Events stream of Astra's reflection as it is generated."""

    RL.check(request, "ai", req.entitlement)
    if req.depth == "deep":
        _require_supporter(req.entitlement)  # in-depth reading is a supporter feature

    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    # Same 4.4 gate as the non-streamed path — resolved out here because the
    # Request object must not be touched from inside the generator, which runs
    # after the handler has returned.
    ip = CLIENTIP.client_ip(request)
    within_budget, _cap = BUDGET.allow_call(
        req.entitlement, "ask", ip, model=AI_MODEL_FOR_TIER(tier))
    chose_offline = bool(req.prefer_offline)
    allow_ai = within_budget and not chose_offline

    async def gen():
        final: dict = {}
        char_count = 0
        try:
            async for event, payload in interpret_stream(
                query=req.query, chart=req.chart.model_dump(), lens=req.lens,
                selected_type=req.selected_type, selected_id=req.selected_id,
                depth=req.depth, tier=tier, allow_ai=allow_ai,
            ):
                if event == "chunk":
                    char_count += len(payload)
                elif event == "done":
                    if payload.get("source") != "llm":
                        # Attach BEFORE the yield — this is the only frame the
                        # client sees, so a reason added afterwards reaches nobody.
                        payload = {**payload, "offline_reason": _offline_reason(
                            chose_offline, within_budget, payload.get("note"))}
                    final = payload
                yield f"event: {event}\ndata: {_json.dumps(payload)}\n\n"
        except Exception:  # last-resort guard
            # Full detail stays server-side; clients get a generic line
            # (same posture as _client_error — no internals in responses).
            _log.exception("ai-ask-stream failed mid-stream")
            yield ("event: error\ndata: "
                   f"{_json.dumps('the reflection faltered — try again')}\n\n")
        _spawn(TEL.log_ai(
            tier=tier, lens=req.lens, depth=req.depth, query=req.query,
            provider=final.get("provider", ""), model=final.get("model", ""),
            response_len=char_count, source=final.get("source", "llm"),
            sel_type=req.selected_type, sel_id=req.selected_id,
        ))
        if final.get("source") == "llm":
            MET.observe_ai_call("ask", char_count)
            BUDGET.record(req.entitlement, "ask", char_count, ip,
                          model=final.get("model"))
        else:
            MET.observe_ai_fallback("ask", _offline_reason(
                chose_offline, within_budget, final.get("note")))

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------- #
# Telemetry — frontend events + admin dashboard
# --------------------------------------------------------------------------- #
# Operator surfaces are gated via ENT.is_operator: the dev token
# (constant-time compare) — or every request when the instance runs in
# personal mode (Edition P).


class FeatureEvent(BaseModel):
    name: str
    props: Optional[dict] = None
    session_id: Optional[str] = None


@app.post("/api/telemetry/event", status_code=204)
async def telemetry_event(ev: FeatureEvent):
    """Accept a UI event from the frontend — fire-and-forget, never blocks."""
    _spawn(TEL.log_feature(ev.name, ev.props, ev.session_id))


@app.get("/api/admin/stats")
async def admin_stats(x_aae_token: Optional[str] = Header(None)):
    """Admin summary. Token via X-AAE-Token header ONLY — the query-param form
    was removed in the session 42 security pass (it leaked into access logs)."""
    if not ENT.is_operator(x_aae_token):
        raise HTTPException(status_code=403, detail="forbidden")
    summary = await asyncio.to_thread(TEL.summary)
    summary["caches"] = CACHE.all_stats()  # Phase 3.4 hit-rate visibility
    summary["budget"] = BUDGET.snapshot()  # Phase 4.4 AI spend visibility
    # Degraded-service visibility. `budget` above answers "what did I spend";
    # this answers "how many people got the lesser product because I couldn't
    # spend it" — the question a flat spend figure cannot distinguish from
    # nobody having shown up.
    summary["ai_fallbacks"] = MET.ai_fallback_snapshot()
    return summary


@app.get("/api/admin/ai-status")
async def admin_ai_status(x_aae_token: Optional[str] = Header(None)):
    """Full AI provider report (key fingerprint, per-tier models, local
    provider URLs) — what /api/health used to expose publicly. Operator only."""
    if not ENT.is_operator(x_aae_token):
        raise HTTPException(status_code=403, detail="forbidden")
    return await asyncio.to_thread(ai_status)


@app.get("/api/admin/entitlements")
async def admin_entitlements(q: str = "", limit: int = 50,
                             x_aae_token: Optional[str] = Header(None)):
    """Phase 4.1 operator lookup over the entitlement ledger. `q` matches a
    token-id or payment-ref fragment; newest first."""
    if not ENT.is_operator(x_aae_token):
        raise HTTPException(status_code=403, detail="forbidden")
    return {"rows": await asyncio.to_thread(RCPT.ent_admin_list, q, limit)}


class RevokeRequest(BaseModel):
    jti: str
    note: str = ""


@app.post("/api/admin/entitlement/revoke")
async def admin_entitlement_revoke(req: RevokeRequest,
                                   x_aae_token: Optional[str] = Header(None)):
    """Phase 4.1 operator revocation (the refund→kill path). Fails CLOSED: an
    unknown id or an unreachable ledger returns an error so the operator knows
    the revoke did not take (pre-ledger tokens are killed by secret rotation)."""
    if not ENT.is_operator(x_aae_token):
        raise HTTPException(status_code=403, detail="forbidden")
    ok, note = await asyncio.to_thread(RCPT.ent_revoke, req.jti, req.note)
    if not ok:
        raise HTTPException(status_code=409, detail=note)
    return {"revoked": True, "jti": req.jti, "note": note}


@app.get("/metrics")
async def metrics(x_aae_token: Optional[str] = Header(None)):
    """Prometheus scrape (Phase 3.3). Operator-gated, and deliberately NOT
    under /api/* — nginx only proxies /api/*, so the public edge can never
    reach this. A scraper on the compose network hits backend:8787 directly
    with the token in X-AAE-Token."""
    if not ENT.is_operator(x_aae_token):
        raise HTTPException(status_code=403, detail="forbidden")
    return Response(content=MET.render(),
                    media_type="text/plain; version=0.0.4; charset=utf-8")


# --------------------------------------------------------------------------- #
# Forecast
# --------------------------------------------------------------------------- #

_NATAL_EXCLUDE = {"Descendant", "Imum Coeli", "South Node", "Part of Fortune",
                  "Vertex", "Lilith"}


def _tropical_natal_map(planets, meta) -> dict[str, float]:
    """
    Natal longitudes for the forecast scanner, in the TROPICAL frame — the
    scanner's transiting positions are tropical, so feeding it a sidereal
    chart's longitudes would sit every aspect an ayanamsha (~24°) off. The
    frame offset is recovered from the chart itself: tropical Sun at the
    chart's Julian Day minus the chart's Sun longitude (0 for tropical charts).
    """
    shift = 0.0
    if meta.get("zodiac") == "sidereal":
        sun = next((p for p in planets if p.id == "Sun"), None)
        jd_s = meta.get("julian_day")
        if sun is not None and jd_s:
            shift = (E.tropical_longitude(float(jd_s), "Sun") - sun.longitude) % 360.0
    return {p.id: (p.longitude + shift) % 360.0
            for p in planets if p.id not in _NATAL_EXCLUDE}


class ForecastRequest(BaseModel):
    natal: ChartRequest
    days: int = 90
    include_natal: bool = True
    include_transit_transit: bool = True
    min_sig: str = "medium"   # "high" | "medium" | "low"


@app.post("/api/forecast")
async def get_forecast(req: ForecastRequest):
    """
    Return upcoming astrological events (stations, sky aspects, transits to
    natal chart) over the next `days` days (max 180).
    """
    try:
        days = min(max(req.days, 7), 180)
        chart = E.calculate_chart(req.natal)

        natal_positions: dict[str, float] = {}
        if req.include_natal:
            natal_positions = _tropical_natal_map(chart.planets, chart.meta)

        start = dt.date.today()
        events = await asyncio.to_thread(
            generate_forecast,
            natal_positions if req.include_natal else {},
            start,
            days,
            req.min_sig,
        )
        return {
            "events": events,
            "start": start.isoformat(),
            "days": days,
            "natal_count": len(natal_positions),
        }
    except Exception as exc:
        raise _client_error("forecast failed", exc)


# --------------------------------------------------------------------------- #
# Astra Arcana — natal tarot (symbolic mirror, never deterministic prediction)
# --------------------------------------------------------------------------- #


@app.post("/api/natal-arcana", response_model=NatalArcanaSignature)
async def natal_arcana(req: ChartResponse):
    """Deterministic natal arcana signature. No AI, works fully offline."""
    try:
        return TAROT.build_natal_arcana_signature(req)
    except Exception as exc:
        raise _client_error("natal arcana failed", exc)


@app.post("/api/tarot-reading", response_model=TarotReadingResponse)
async def tarot_reading(req: TarotReadingRequest, request: Request):
    """
    Chart-weighted, deterministic tarot reading. The core (signature, draw,
    static meanings/lessons/activities) is AI-free and offline. When
    `include_ai` is set, an enriched interpretation is layered on for paid tiers,
    falling back silently to the deterministic prose on any failure.
    """
    if req.include_ai:
        # Only the AI-enriched path costs money — the deterministic draw stays
        # unthrottled (offline-first invariant: free reflection is never gated).
        RL.check(request, "ai", req.entitlement)
    try:
        reading = TAROT.build_reading_core(req)
    except Exception as exc:
        raise _client_error("tarot reading failed", exc)

    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if req.include_ai and tier in ("supporter", "oracle"):
        sig = reading.signature
        drawn = [{
            "position": c.position, "name": c.card.name,
            "orientation": "reversed" if c.reversed else "upright",
            "natal_link": c.natal_link or "",
        } for c in reading.cards]
        user = build_arcana_user_prompt(
            question=req.question, spread=req.spread,
            dominant_element=sig.dominant_element, dominant_modality=sig.dominant_modality,
            themes=sig.themes, shadows=sig.shadows,
            signature_lines=[l.note for l in sig.links], drawn=drawn,
            source_lens=TAROT.source_meta(req.source)["lens"],
            tier=tier,
            # Grounding material the natal signature does not carry. Prompt-only:
            # see the note above tarot.UNSIGNED_BODIES for why it must stay that way.
            aspect_lines=TAROT.aspect_prompt_lines(req.chart),
            further_points=TAROT.unsigned_body_lines(req.chart),
        )
        t_ip = CLIENTIP.client_ip(request)
        t_allow, _t_cap = BUDGET.allow_call(req.entitlement, "tarot", t_ip)
        ai = await interpret_arcana(
            ARCANA_SYSTEM + ARCANA_READING_STRUCTURE, user, tier=tier,
            allow_ai=t_allow, card_count=len(reading.cards),
        )
        if ai.get("source") == "llm" and ai.get("text"):
            reading.interpretation = ai["text"]
            reading.ai_source = "llm"
            MET.observe_ai_call("tarot", len(reading.interpretation))
            BUDGET.record(req.entitlement, "tarot", len(reading.interpretation), t_ip)
        else:
            reading.ai_source = "offline"
            if not t_allow:
                MET.observe_ai_fallback("tarot", "capped")
            else:
                MET.observe_ai_fallback(
                    "tarot", "degraded" if ai.get("note") else "unconfigured")
        _spawn(TEL.log_ai(
            tier=tier, lens="arcana", depth="deep", query=req.question,
            provider=str(ai.get("provider", "")), model=str(ai.get("model", "")),
            response_len=len(reading.interpretation), source=reading.ai_source or "offline",
            sel_type="spread", sel_id=req.spread,
        ))
    return reading


@app.post("/api/arcana-forecast", response_model=ArcanaForecastResponse)
async def arcana_forecast(req: ArcanaForecastRequest):
    """Daily transit card overlay — a thin tarot layer over the forecast engine."""
    try:
        days = min(max(req.days, 1), 30)
        natal_positions = _tropical_natal_map(req.chart.planets, req.chart.meta)
        # The querent's local day is the unit of meaning — resolve from an explicit
        # start_date or an IANA timezone, not the server clock.
        start = TAROT.resolve_local_date(req.start_date, req.timezone)
        events = await asyncio.to_thread(
            generate_forecast, natal_positions, start, days, req.min_sig
        )
        signature = TAROT.build_natal_arcana_signature(req.chart)
        cards = TAROT.daily_arcana_from_events(
            events, start.isoformat(), days, signature
        )
        return {"start": start.isoformat(), "days": days, "cards": cards}
    except Exception as exc:
        raise _client_error("arcana forecast failed", exc)


@app.post("/api/learning-path", response_model=LearningPathResponse)
async def learning_path(req: LearningPathRequest):
    """A deterministic archetypal learning path (Classroom) from chart + source."""
    try:
        return TAROT.build_learning_path(req)
    except Exception as exc:
        raise _client_error("learning path failed", exc)


@app.post("/api/oracle-report", response_model=OracleReportResponse)
async def oracle_report(req: OracleReportRequest, request: Request):
    """The paid Oracle Report — Fable 5 enriched synthesis over the deterministic
    substrate. ORACLE TIER ONLY (the reading fee): fails closed with 402 before
    any work — no substrate is built and the AI layer is never attempted for
    lower tiers. Falls back to a deterministic offline report (honest ai_source)
    if the AI layer is unavailable or the model chain refuses.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Oracle Report is a paid reading",
        )
    ip = CLIENTIP.client_ip(request)
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "oracle", ip)  # 4.4 cost control
    try:
        result = await ORACLE.generate_oracle_report(req, allow_ai=allow_ai)
    except Exception as exc:
        raise _client_error("oracle report failed", exc)
    _spawn(TEL.log_ai(
        tier=tier, lens="oracle_report", depth="report", query=req.question,
        provider="anthropic" if result.ai_source == "llm" else "offline",
        model=str(result.model or ""), response_len=len(result.report),
        source=result.ai_source, sel_type="spread", sel_id=req.spread,
    ))
    if result.ai_source == "llm":
        MET.observe_ai_call("oracle", len(result.report))
        BUDGET.record(req.entitlement, "oracle", len(result.report), ip)
    elif not allow_ai:
        # The spend guard did this on purpose. Separated from `degraded` so a
        # tight cap doing its job never reads as an outage.
        MET.observe_ai_fallback("oracle", "capped")
    else:
        MET.observe_ai_fallback(
            "oracle", "degraded" if ORACLE.ai_configured() else "unconfigured")
    return result


def _sse_report(events, label: str, on_done) -> StreamingResponse:
    """Frame a ("chunk", str) / ("done", model) generator as Server-Sent Events.

    `on_done(result)` runs the endpoint's accounting ONLY on a clean finish, so
    a severed stream is never billed as a delivered report — the contract
    /api/course-stream established. The headers are the ones that matter:
    X-Accel-Buffering: no stops nginx from holding the chunks back, which would
    reintroduce exactly the silence Cloudflare 524s on.
    """
    async def gen():
        result = None
        try:
            async for event, payload in events:
                if event == "done":
                    result = payload
                    yield (f"event: done\ndata: "
                           f"{_json.dumps(payload.model_dump())}\n\n")
                else:
                    yield f"event: chunk\ndata: {_json.dumps(payload)}\n\n"
        except Exception:
            _log.exception("%s stream failed mid-stream", label)
            yield ("event: error\ndata: "
                   f"{_json.dumps(f'the {label} faltered — try again')}\n\n")
            return
        if result is not None:
            on_done(result)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/oracle-report-stream")
async def oracle_report_stream(req: OracleReportRequest, request: Request):
    """The Oracle Report, streamed as Server-Sent Events.

    Same gating and accounting as /api/oracle-report. A 16k-token Fable report
    at high effort can outlast Cloudflare's 100-second origin limit, and a
    buffered response then reaches the reader as a 524 after the reading was
    generated and billed. The buffered route stays for API clients and as the
    frontend's fallback.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Oracle Report is a paid reading",
        )
    ip = CLIENTIP.client_ip(request)   # resolved here: never touch Request in the generator
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "oracle", ip)

    def _account(result) -> None:
        _spawn(TEL.log_ai(
            tier=tier, lens="oracle_report", depth="report", query=req.question,
            provider="anthropic" if result.ai_source == "llm" else "offline",
            model=str(result.model or ""), response_len=len(result.report),
            source=result.ai_source, sel_type="spread", sel_id=req.spread,
        ))
        if result.ai_source == "llm":
            MET.observe_ai_call("oracle", len(result.report))
            BUDGET.record(req.entitlement, "oracle", len(result.report), ip)
        elif not allow_ai:
            MET.observe_ai_fallback("oracle", "capped")
        else:
            MET.observe_ai_fallback(
                "oracle", "degraded" if ORACLE.ai_configured() else "unconfigured")

    return _sse_report(ORACLE.generate_oracle_report_stream(req, allow_ai=allow_ai),
                       "oracle report", _account)


@app.post("/api/course", response_model=CourseResponse)
async def course(req: CourseRequest, request: Request):
    """The Course — a Fable-designed personal curriculum over the chart's
    learning path (anchor → growth edge). ORACLE TIER ONLY, same posture as
    the Oracle Report: 402 before any work, deterministic offline curriculum
    with honest ai_source when the AI layer is unavailable or refuses.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Course is a premium "
                   "curriculum composed for your chart",
        )
    ip = CLIENTIP.client_ip(request)
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "course", ip)  # 4.4 cost control
    try:
        result = await COURSE.generate_course(req, allow_ai=allow_ai)
    except Exception as exc:
        raise _client_error("course failed", exc)
    _spawn(TEL.log_ai(
        tier=tier, lens="course", depth="report", query=req.focus,
        provider="anthropic" if result.ai_source == "llm" else "offline",
        model=str(result.model or ""), response_len=len(result.course),
        source=result.ai_source, sel_type="path", sel_id=result.anchor,
    ))
    if result.ai_source == "llm":
        MET.observe_ai_call("course", len(result.course))
        BUDGET.record(req.entitlement, "course", len(result.course), ip)
    elif not allow_ai:
        MET.observe_ai_fallback("course", "capped")
    else:
        MET.observe_ai_fallback(
            "course", "degraded" if ORACLE.ai_configured() else "unconfigured")
    return result


@app.post("/api/course-stream")
async def course_stream(req: CourseRequest, request: Request):
    """The Course, streamed as Server-Sent Events.

    Same gating and accounting as /api/course; the only difference is that the
    curriculum reaches the reader as it is written. That is not a nicety: a
    course takes ~125s to compose and Cloudflare returns 524 to the browser if
    an origin has not produced a complete response in 100. The non-streamed
    route stays for API clients and as the frontend's fallback.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Course is a premium "
                   "curriculum composed for your chart",
        )
    # Resolved out here: the Request must not be touched from inside the
    # generator, which runs after the handler has returned (see ai_ask_stream).
    ip = CLIENTIP.client_ip(request)
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "course", ip)

    async def gen():
        result = None
        try:
            async for event, payload in COURSE.generate_course_stream(
                req, allow_ai=allow_ai
            ):
                if event == "done":
                    result = payload
                    yield (f"event: done\ndata: "
                           f"{_json.dumps(payload.model_dump())}\n\n")
                else:
                    yield f"event: chunk\ndata: {_json.dumps(payload)}\n\n"
        except Exception:
            _log.exception("course-stream failed mid-stream")
            yield ("event: error\ndata: "
                   f"{_json.dumps('the course faltered — try again')}\n\n")
            return
        # Accounting mirrors /api/course exactly; it runs only on a clean finish
        # so a severed stream is not billed as a delivered course.
        if result is None:
            return
        _spawn(TEL.log_ai(
            tier=tier, lens="course", depth="report", query=req.focus,
            provider="anthropic" if result.ai_source == "llm" else "offline",
            model=str(result.model or ""), response_len=len(result.course),
            source=result.ai_source, sel_type="path", sel_id=result.anchor,
        ))
        if result.ai_source == "llm":
            MET.observe_ai_call("course", len(result.course))
            BUDGET.record(req.entitlement, "course", len(result.course), ip)
        elif not allow_ai:
            MET.observe_ai_fallback("course", "capped")
        else:
            MET.observe_ai_fallback(
                "course", "degraded" if ORACLE.ai_configured() else "unconfigured")

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        # X-Accel-Buffering: no keeps nginx from holding the chunks back — with
        # buffering on, the proxy would reintroduce exactly the silence this
        # endpoint exists to remove.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/personal-report", response_model=PersonalReportResponse)
async def personal_report(req: PersonalReportRequest, request: Request):
    """The Astra Arcana Personal Report — deluxe compiled edition, an OPTIONAL
    post-Oracle product. Gated three times, fail closed: (1) oracle tier only
    (402); (2) PDF-2 — the edition is a SEPARATE purchase, so a report token
    minted after a card purchase and bound to this exact session
    seed is required (402; dev/admin token exempt); (3) the referenced Oracle
    session must be genuine — its seed is re-derived from (chart, spread,
    question, date, source) and a mismatch is rejected (409). Falls back to a
    deterministic compiled edition with honest provenance when the AI layer is
    unavailable.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Personal Report is an "
                   "optional deluxe edition compiled from your Oracle session",
        )
    if not ENT.purchase_exempt(req.entitlement) and \
            ENT.verify_report_token(req.report_token, req.oracle.seed) is None:
        raise HTTPException(
            status_code=402,
            detail="deluxe purchase required — the Personal Report is a separate "
                   "one-time purchase per Oracle session; buy it with a card "
                   "(/api/personal-report/checkout) to unlock it",
        )
    ip = CLIENTIP.client_ip(request)
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "deluxe", ip)  # 4.4 cost control
    try:
        result = await PERSONAL.generate_personal_report(req, allow_ai=allow_ai)
    except ValueError as exc:
        # Post-Oracle gate: fabricated/foreign session reference.
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise _client_error("personal report failed", exc)
    _spawn(TEL.log_ai(
        tier=tier, lens="personal_report", depth="report", query=req.oracle.question,
        provider="anthropic" if result.ai_source == "llm" else "offline",
        model=str(result.model or ""), response_len=len(result.report_markdown),
        source=result.ai_source, sel_type="spread", sel_id=req.oracle.spread,
    ))
    if result.ai_source == "llm":
        MET.observe_ai_call("deluxe", len(result.report_markdown))
        BUDGET.record(req.entitlement, "deluxe", len(result.report_markdown), ip)
    elif not allow_ai:
        MET.observe_ai_fallback("deluxe", "capped")
    else:
        MET.observe_ai_fallback(
            "deluxe", "degraded" if ORACLE.ai_configured() else "unconfigured")
    return result


@app.post("/api/personal-report-stream")
async def personal_report_stream(req: PersonalReportRequest, request: Request):
    """The deluxe Personal Report, streamed as Server-Sent Events.

    Same three gates, same order, same status codes as /api/personal-report —
    oracle tier (402), a purchase claim bound to this seed (402), a genuine
    Oracle session (409) — all decided BEFORE the stream opens, so a refusal is
    an HTTP status the client can branch on rather than a mid-stream frame.

    Why it exists: this is the $5.50 product and the longest generation the
    observatory makes (32k tokens, high effort). Buffered, it outlasted
    Cloudflare's 100-second origin limit — the customer paid, pressed Compile,
    and got a 524 while the server finished and billed a report nobody saw.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — the Personal Report is an "
                   "optional deluxe edition compiled from your Oracle session",
        )
    if not ENT.purchase_exempt(req.entitlement) and \
            ENT.verify_report_token(req.report_token, req.oracle.seed) is None:
        raise HTTPException(
            status_code=402,
            detail="deluxe purchase required — the Personal Report is a separate "
                   "one-time purchase per Oracle session; buy it with a card "
                   "(/api/personal-report/checkout) to unlock it",
        )
    try:
        PERSONAL.verify_oracle_session(req)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    ip = CLIENTIP.client_ip(request)
    allow_ai, _cap = BUDGET.allow_call(req.entitlement, "deluxe", ip)

    def _account(result) -> None:
        _spawn(TEL.log_ai(
            tier=tier, lens="personal_report", depth="report", query=req.oracle.question,
            provider="anthropic" if result.ai_source == "llm" else "offline",
            model=str(result.model or ""), response_len=len(result.report_markdown),
            source=result.ai_source, sel_type="spread", sel_id=req.oracle.spread,
        ))
        if result.ai_source == "llm":
            MET.observe_ai_call("deluxe", len(result.report_markdown))
            BUDGET.record(req.entitlement, "deluxe", len(result.report_markdown), ip)
        elif not allow_ai:
            MET.observe_ai_fallback("deluxe", "capped")
        else:
            MET.observe_ai_fallback(
                "deluxe", "degraded" if ORACLE.ai_configured() else "unconfigured")

    return _sse_report(PERSONAL.generate_personal_report_stream(req, allow_ai=allow_ai),
                       "deluxe edition", _account)


@app.post("/api/deck-art", response_model=DeckArtResponse)
async def deck_art(req: DeckArtRequest):
    """Deck-Art Prompt Studio — deterministic image PROMPTS (no image generation).

    One card when `card_id` is set, else the soul deck (every natal-signature
    trump). Stable per (chart, card, source system); lineage shapes the imagery.
    """
    try:
        return DA.build_deck_art(req)
    except ValueError as exc:
        # Controlled validation message (e.g. unknown card id) — safe to show.
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise _client_error("deck art failed", exc)


@app.post("/api/deck-art-image", response_model=PLATE.PlateResponse)
async def deck_art_image(req: PLATE.PlateRequest, request: Request):
    """Render ONE deck-art plate (NEXT_ARC P3) — the Studio's deterministic
    brief painted through the OpenAI Images API. ORACLE TIER ONLY (each plate
    is real money); 503 when the image layer is unconfigured — the prompts
    themselves stay free and offline.
    """
    RL.check(request, "oracle", req.entitlement)   # cost cap before any work
    tier = ENT.entitlement_status(req.entitlement).get("tier", "free")
    if tier != "oracle":
        raise HTTPException(
            status_code=402,
            detail="oracle entitlement required — rendering a plate is a paid "
                   "image generation",
        )
    if not PLATE.plates_available():
        raise HTTPException(
            status_code=503,
            detail="image layer not configured — set AAE_OPENAI_API_KEY; the "
                   "deterministic prompts in the Studio work without it",
        )
    # 4.4 cost control: images have no offline compiler, so an over-budget
    # plate is refused (429) rather than degraded — the prompt stays free.
    ip = CLIENTIP.client_ip(request)
    allow_ai, why = BUDGET.allow_call(req.entitlement, "plate", ip)
    if not allow_ai:
        raise HTTPException(
            status_code=429,
            detail=("today's image budget is reached — the deterministic "
                    "prompt in the Studio still renders your brief for free"
                    if why == "user" else
                    "the observatory's daily image budget is reached; try "
                    "again tomorrow — the free prompt is available now"),
            headers={"Retry-After": "3600"},
        )
    try:
        result = await PLATE.render_plate(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise _client_error("plate render failed", exc)
    _spawn(TEL.log_ai(
        tier=tier, lens="deck_art_image", depth="image", query=req.card_id,
        provider="openai", model=result.model, response_len=len(result.image_b64),
        source="llm", sel_type="card", sel_id=req.card_id,
    ))
    # An image call is a flat cost — count the call, leave chars 0 (the
    # base64 payload isn't a text-spend proxy).
    MET.observe_ai_call("plate", 0)
    BUDGET.record(req.entitlement, "plate", 0, ip)
    return result


@app.post("/api/arcana-calendar")
async def arcana_calendar(req: ArcanaCalendarRequest):
    """Export the arcana forecast as an .ics calendar (one ritual/journal per day).

    Event dates are the querent's local dates (start_date / timezone, Phase 1.4).
    """
    try:
        days = min(max(req.days, 1), 30)
        natal_positions = _tropical_natal_map(req.chart.planets, req.chart.meta)
        start = TAROT.resolve_local_date(req.start_date, req.timezone)
        events = await asyncio.to_thread(
            generate_forecast, natal_positions, start, days, req.min_sig
        )
        signature = TAROT.build_natal_arcana_signature(req.chart)
        cards = TAROT.daily_arcana_from_events(events, start.isoformat(), days, signature)
        ics = CAL.build_ics(cards, kind=req.kind, calendar_name="Astra Arcana")
    except Exception as exc:
        raise _client_error("arcana calendar failed", exc)
    filename = f"astra-arcana-{start.isoformat()}.ics"
    return Response(
        content=ics,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------- #
# Relationship astrology — synastry / composite / Davison (symbolic, not fate)
# --------------------------------------------------------------------------- #


@app.post("/api/synastry", response_model=SynastryResponse)
async def synastry(req: SynastryRequest):
    """Two natal charts: inter-aspects + house-overlay grid."""
    try:
        return await asyncio.to_thread(SYN.compute_synastry, req)
    except Exception as exc:
        raise _client_error("synastry failed", exc)


@app.post("/api/composite", response_model=CompositeChart)
async def composite(req: SynastryRequest):
    """Midpoint composite chart (planets, houses, internal aspects, patterns).

    house_method="derived" uses the derived-MC method at the geographic-midpoint
    latitude instead of midpointing each cusp.
    """
    try:
        a = E.calculate_chart(req.person_a)
        b = E.calculate_chart(req.person_b)
        geo_lat, _lng = SYN._geographic_midpoint(
            req.person_a.lat, req.person_a.lng, req.person_b.lat, req.person_b.lng
        )
        return SYN.composite_midpoints(
            a, b, house_method=req.house_method, geo_lat=geo_lat
        )
    except Exception as exc:
        raise _client_error("composite failed", exc)


@app.post("/api/davison", response_model=DavisonChart)
async def davison(req: SynastryRequest):
    """Davison chart — great-circle geographic + temporal midpoint, real ephemeris."""
    try:
        return await asyncio.to_thread(SYN.davison_chart, req.person_a, req.person_b)
    except Exception as exc:
        raise _client_error("davison failed", exc)


@app.post("/api/synastry-tarot", response_model=SynastryTarotResponse)
async def synastry_tarot(req: SynastryRequest):
    """Relationship tarot: both natal arcana signatures + a weighted bond card."""
    try:
        a = E.calculate_chart(req.person_a)
        b = E.calculate_chart(req.person_b)
        return SYN.synastry_tarot(a, b)
    except Exception as exc:
        raise _client_error("synastry tarot failed", exc)


# --------------------------------------------------------------------------- #
# Predictive timing — progressions / solar returns / eclipses (symbolic)
# --------------------------------------------------------------------------- #


@app.post("/api/progressed-chart", response_model=ProgressedChart)
async def progressed_chart(req: ProgressedRequest):
    """Secondary ('day for a year') progressed chart + aspects to natal."""
    try:
        return await asyncio.to_thread(PRED.progressed_chart, req.natal, req.target_iso)
    except Exception as exc:
        raise _client_error("progression failed", exc)


@app.post("/api/solar-return", response_model=SolarReturnChart)
async def solar_return(req: SolarReturnRequest):
    """Solar return chart for the given year (optionally relocated)."""
    try:
        return await asyncio.to_thread(
            PRED.solar_return, req.natal, req.year, req.lat, req.lng
        )
    except Exception as exc:
        raise _client_error("solar return failed", exc)


@app.post("/api/eclipse-timeline", response_model=EclipseTimelineResponse)
async def eclipse_timeline(req: EclipseRequest):
    """Upcoming solar/lunar eclipses and the natal points they activate."""
    try:
        return await asyncio.to_thread(
            PRED.eclipse_timeline, req.natal, req.start_iso, req.count
        )
    except Exception as exc:
        raise _client_error("eclipse timeline failed", exc)


# --------------------------------------------------------------------------- #
# Advanced techniques — harmonics / midpoint trees / fixed stars (symbolic)
# --------------------------------------------------------------------------- #


@app.post("/api/harmonic-chart", response_model=HarmonicChart)
async def harmonic_chart(req: HarmonicRequest):
    """Nth-harmonic chart (positions × N mod 360) + harmonic conjunctions."""
    try:
        return await asyncio.to_thread(ADV.harmonic_chart, req.natal, req.harmonic)
    except Exception as exc:
        raise _client_error("harmonic chart failed", exc)


@app.post("/api/midpoint-tree", response_model=MidpointTreeResponse)
async def midpoint_tree(req: MidpointRequest):
    """Ebertin 90° dial midpoint tree: bodies sitting on planetary midpoints."""
    try:
        return await asyncio.to_thread(ADV.midpoint_tree, req.natal, req.orb)
    except Exception as exc:
        raise _client_error("midpoint tree failed", exc)


@app.post("/api/fixed-stars", response_model=FixedStarResponse)
async def fixed_stars(req: FixedStarRequest):
    """Conjunctions of natal bodies to major fixed stars (precession-adjusted)."""
    try:
        return await asyncio.to_thread(ADV.fixed_star_hits, req.natal, req.orb)
    except Exception as exc:
        raise _client_error("fixed stars failed", exc)


@app.post("/api/suggestions")
async def suggestions(req: AIRequest, request: Request):
    """
    Navigational suggestions: find the most-tenanted house, then ask Astra for
    introspective questions + one exercise grounded in that house's themes.
    """
    RL.check(request, "ai", req.entitlement)
    chart = req.chart
    counts: dict[int, int] = {}
    for p in chart.planets:
        if p.id in {"Ascendant", "Midheaven", "Descendant", "Imum Coeli"}:
            continue
        counts[p.house] = counts.get(p.house, 0) + 1
    focal = max(counts, key=counts.get) if counts else 1
    query = (
        f"My most tenanted house is the {focal}th. Offer 3 introspective questions "
        f"and 1 actionable growth exercise grounded in its themes."
    )
    result = await interpret(
        query=query, chart=chart.model_dump(), lens=req.lens,
        selected_type="house", selected_id=str(focal),
    )
    result["focal_house"] = focal
    return result


# Bound metrics label cardinality to the actual route table: any path not
# declared here (scanners, typos, /api/v2 probes) folds into one "(other)"
# series. Declared AFTER every route above so app.routes is complete; the
# /api/v1 alias normalizes to its bare form inside observe_request.
MET.known_paths = {
    getattr(r, "path", "") for r in app.routes if getattr(r, "path", "")
}
