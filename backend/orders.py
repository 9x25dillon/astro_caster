"""
orders.py — Edition O's order book: one row per PDF product bought.

Lifecycle (one direction only; every transition is a guarded UPDATE):

    pending ──(Stripe paid)──▶ paid ──(operator attaches PDF)──▶ drafted
                                                                    │
                       refunded ◀──(charge.refunded, any state)     ▼
                                                   (operator approves) delivered

  pending    the buyer filled the order form and was sent to Stripe Checkout.
             Holds their birth data, so it is PURGED if never paid.
  paid       Stripe confirmed (webhook, signature-verified). Email and, for a
             product that ships, the postal address come from Stripe — the
             buyer typed them into Stripe's page, never ours.
  drafted    the operator's fulfil run stored a PDF for review.
  delivered  the operator approved it; a download token exists and the buyer
             was emailed the link.
  refunded   terminal. Downloads stop working.

Nothing here talks to a model or to Stripe. The public server only CREATES
pending rows and MARKS them paid/refunded; everything after that is done by
the operator through `python -m orders …` inside the container (see `_cli`),
which is reachable only by someone with docker access to the host.

Download tokens: 32 random bytes, urlsafe. Only the SHA-256 is stored, so a
copy of the database does not hand out anyone's PDF. The token travels in a
URL FRAGMENT and is POSTed by the page (payment-security F2: a bearer never
goes in a query string or path, where proxies and logs keep it).

Env:
    AAE_ORDERS_DB            sqlite path (default data/orders.db)
    AAE_ORDERS_DIR           where PDFs live (default data/orders)
    AAE_DOWNLOAD_DAYS        link lifetime in days (default 60)
    AAE_PENDING_PURGE_HOURS  unpaid orders (and their birth data) are deleted
                             after this long (default 48)
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional


def _db_path() -> Path:
    return Path(os.environ.get("AAE_ORDERS_DB", "data/orders.db"))


def _pdf_dir() -> Path:
    return Path(os.environ.get("AAE_ORDERS_DIR", "data/orders"))


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


STATUSES = ("pending", "paid", "drafted", "delivered", "refunded")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id              TEXT PRIMARY KEY,
    sku             TEXT NOT NULL,
    spread          TEXT NOT NULL,
    price_cents     INTEGER NOT NULL,
    name            TEXT NOT NULL DEFAULT '',
    question        TEXT NOT NULL DEFAULT '',
    birth_json      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    created         INTEGER NOT NULL,
    paid_at         INTEGER,
    stripe_session  TEXT,
    payment_intent  TEXT,
    amount_paid     INTEGER,
    email           TEXT,
    shipping_json   TEXT,
    pdf_file        TEXT,
    token_hash      TEXT,
    token_exp       INTEGER,
    spend_usd       REAL NOT NULL DEFAULT 0,
    notes           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS orders_pi ON orders(payment_intent);
CREATE UNIQUE INDEX IF NOT EXISTS orders_token ON orders(token_hash);
"""


def _connect() -> sqlite3.Connection:
    p = _db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _row(r: Optional[sqlite3.Row]) -> Optional[dict]:
    if r is None:
        return None
    d = dict(r)
    d["birth"] = json.loads(d.pop("birth_json") or "{}")
    d["shipping"] = json.loads(d.pop("shipping_json") or "null")
    d.pop("token_hash", None)          # never leaves this module
    return d


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- public side
def create_pending(*, sku: str, spread: str, price_cents: int, name: str,
                   question: str, birth: dict) -> str:
    """A new unpaid order. Returns its id (also Stripe's client_reference_id)."""
    oid = "ord_" + secrets.token_hex(10)
    with _connect() as c:
        c.execute(
            "INSERT INTO orders (id, sku, spread, price_cents, name, question,"
            " birth_json, created) VALUES (?,?,?,?,?,?,?,?)",
            (oid, sku, spread, int(price_cents), name[:120], question[:600],
             json.dumps(birth, sort_keys=True), int(time.time())),
        )
    return oid


def set_session(order_id: str, session_id: str) -> None:
    with _connect() as c:
        c.execute("UPDATE orders SET stripe_session=? WHERE id=? AND status='pending'",
                  (session_id, order_id))


def _shipping_from_session(session: dict) -> Optional[dict]:
    """Stripe moved the address between API versions; read both shapes."""
    ship = ((session.get("collected_information") or {}).get("shipping_details")
            or session.get("shipping_details"))
    return ship or None


def mark_paid(order_id: str, session: dict) -> bool:
    """pending → paid from a verified checkout.session.completed. Idempotent:
    a replay or the second of two deliveries changes nothing and returns False.

    The session must name THIS order and have collected at least the order's
    price; a session that does not is ignored rather than trusted."""
    if (session.get("client_reference_id") or "") != order_id:
        return False
    if session.get("payment_status") != "paid":
        return False
    amount = int(session.get("amount_total") or 0)
    details = session.get("customer_details") or {}
    with _connect() as c:
        row = c.execute("SELECT price_cents FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None or amount < int(row["price_cents"]):
            return False
        cur = c.execute(
            "UPDATE orders SET status='paid', paid_at=?, payment_intent=?,"
            " amount_paid=?, email=?, shipping_json=?, stripe_session=?"
            " WHERE id=? AND status='pending'",
            (int(time.time()), str(session.get("payment_intent") or ""),
             amount, str(details.get("email") or ""),
             json.dumps(_shipping_from_session(session)),
             str(session.get("id") or ""), order_id),
        )
        return cur.rowcount == 1


def mark_refunded(payment_intent: str) -> bool:
    if not payment_intent:
        return False
    with _connect() as c:
        cur = c.execute(
            "UPDATE orders SET status='refunded', token_hash=NULL, token_exp=NULL"
            " WHERE payment_intent=? AND status!='refunded'", (payment_intent,))
        return cur.rowcount > 0


def public_status(order_id: str) -> Optional[dict]:
    """What the buyer's return page may see: status and product, nothing else.
    The order id is unguessable (80 random bits), but it still reveals no
    birth data, email or address to whoever holds it."""
    with _connect() as c:
        r = c.execute("SELECT sku, status FROM orders WHERE id=?", (order_id,)).fetchone()
    return dict(r) if r else None


def pdf_for_token(token: str) -> Optional[Path]:
    """The PDF a download token unlocks, or None (unknown, expired, refunded,
    not yet delivered, or the file is missing)."""
    if not token or len(token) > 200:
        return None
    with _connect() as c:
        r = c.execute(
            "SELECT pdf_file, token_exp, status FROM orders WHERE token_hash=?",
            (_hash(token),)).fetchone()
    if r is None or r["status"] != "delivered" or not r["pdf_file"]:
        return None
    if int(r["token_exp"] or 0) < int(time.time()):
        return None
    p = _pdf_dir() / r["pdf_file"]
    return p if p.is_file() else None


def purge_abandoned() -> int:
    """Delete unpaid orders older than AAE_PENDING_PURGE_HOURS — they hold a
    stranger's birth data and nothing else we need."""
    cutoff = int(time.time()) - _int_env("AAE_PENDING_PURGE_HOURS", 48) * 3600
    with _connect() as c:
        return c.execute("DELETE FROM orders WHERE status='pending' AND created<?",
                         (cutoff,)).rowcount


# -------------------------------------------------------------- operator side
def get(order_id: str) -> Optional[dict]:
    with _connect() as c:
        return _row(c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone())


def list_orders(status: Optional[str] = None) -> list:
    with _connect() as c:
        if status:
            rows = c.execute("SELECT * FROM orders WHERE status=? ORDER BY created",
                             (status,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM orders WHERE status!='pending'"
                             " ORDER BY created").fetchall()
    return [_row(r) for r in rows]


def attach_pdf(order_id: str, data: bytes) -> bool:
    """Store a reviewed-to-be PDF. paid/drafted → drafted (re-drafting is fine)."""
    if not data.startswith(b"%PDF"):
        raise ValueError("not a PDF")
    with _connect() as c:
        r = c.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
        if r is None or r["status"] not in ("paid", "drafted"):
            return False
        d = _pdf_dir()
        d.mkdir(parents=True, exist_ok=True)
        name = f"{order_id}.pdf"
        tmp = d / (name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(d / name)
        c.execute("UPDATE orders SET status='drafted', pdf_file=? WHERE id=?",
                  (name, order_id))
        return True


def deliver(order_id: str) -> Optional[str]:
    """drafted → delivered. Returns the RAW download token (shown once; only
    its hash is kept). Re-delivering a delivered order rotates the token, which
    is how a lost or leaked link is replaced."""
    token = secrets.token_urlsafe(32)
    exp = int(time.time()) + _int_env("AAE_DOWNLOAD_DAYS", 60) * 86400
    with _connect() as c:
        cur = c.execute(
            "UPDATE orders SET status='delivered', token_hash=?, token_exp=?"
            " WHERE id=? AND status IN ('drafted','delivered') AND pdf_file IS NOT NULL",
            (_hash(token), exp, order_id))
        return token if cur.rowcount == 1 else None


def add_spend(order_id: str, usd: float, note: str = "") -> float:
    """Record model spend against an order; returns the order's running total."""
    with _connect() as c:
        c.execute("UPDATE orders SET spend_usd=spend_usd+?,"
                  " notes=notes||? WHERE id=?",
                  (float(usd), (note + "\n") if note else "", order_id))
        r = c.execute("SELECT spend_usd FROM orders WHERE id=?", (order_id,)).fetchone()
    return float(r["spend_usd"]) if r else 0.0


# ------------------------------------------------------------------------ CLI
def _cli(argv: list) -> int:
    """Operator commands, run INSIDE the backend container by ops/fulfil.py:

        python -m orders list [status]
        python -m orders show <id>
        python -m orders attach <id>      (PDF bytes on stdin)
        python -m orders deliver <id>     (prints {"token": …})
        python -m orders spend <id> <usd> [note]
        python -m orders pdf <id>         (PDF bytes on stdout)
        python -m orders purge

    Output is JSON on stdout; exit 1 on a refused transition."""
    if not argv:
        print(_cli.__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    out: object
    if cmd == "list":
        out = list_orders(args[0] if args else None)
    elif cmd == "show":
        out = get(args[0])
    elif cmd == "attach":
        out = {"ok": attach_pdf(args[0], sys.stdin.buffer.read())}
    elif cmd == "deliver":
        out = {"token": deliver(args[0])}
    elif cmd == "spend":
        out = {"spend_usd": add_spend(args[0], float(args[1]), " ".join(args[2:]))}
    elif cmd == "pdf":
        o = get(args[0])
        if not o or not o.get("pdf_file"):
            return 1
        sys.stdout.buffer.write((_pdf_dir() / o["pdf_file"]).read_bytes())
        return 0
    elif cmd == "purge":
        out = {"purged": purge_abandoned()}
    else:
        print(f"unknown command {cmd!r}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, default=str))
    if isinstance(out, dict) and (out.get("ok") is False or out.get("token", "") is None):
        return 1
    return 0 if out is not None else 1


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
