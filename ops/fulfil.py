#!/usr/bin/env python3
"""
ops/fulfil.py — the operator's PDF press for Edition O orders.

Runs on the operator's machine, NEVER in the public container: it is the only
place a paid model key exists. The public server only records orders; this
writes them, and nothing is sent to a buyer until the operator approves it.

    fulfil.py list [status]          orders (default: everything but pending)
    fulfil.py show <order>           one order, with the buyer's details
    fulfil.py draft <order>          write → enhance → PDF → attach → email YOU
              [--no-enhance]           skip the Neon pass
              [--no-email]             don't email the review copy
              [--rewrite]              ignore a cached draft and pay to rewrite
    fulfil.py approve <order>        mint the download link, email the BUYER
              [--attach]               also attach the PDF to that email
              [--no-email]             just print the link
    fulfil.py resend <order>         rotate the link and email it again

Who writes what:
    celtic_cross / natal_tarot   Claude Opus 5.5 drafts, Gemini 4 Neon (agy,
                                 read-only) enhances and expands
    grimoire                     Claude Fable 5.2 writes; Neon enhances too
                                 unless --no-enhance; plus 78 deck-art briefs
                                 and a print sheet for the physical deck

Spend lock: each product has a hard per-order ceiling (FULFIL_CAP_*_USD). The
worst case of every call — prompt estimate plus max_tokens at list price — is
checked against what the order has already spent BEFORE the call is made, and
the real usage is recorded against the order afterwards. A draft is cached, so
re-running `draft` re-renders for free unless you pass --rewrite.

Config: ops/fulfil.env (gitignored; copy ops/fulfil.env.example).
Python: the backend venv — `backend/.venv/bin/python ops/fulfil.py …`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BACKEND = REPO / "backend"
OUT_ROOT = Path(os.environ.get("FULFIL_OUT", str(Path.home() / "astra-orders")))

# --------------------------------------------------------------------- config
def _load_env() -> None:
    for p in (REPO / "ops" / "fulfil.env", Path.home() / ".config" / "astra" / "fulfil.env"):
        if p.is_file():
            for line in p.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

# The engine must compute exactly what production computes: same vendored
# ephemeris the container mounts and the parity vectors pin.
os.environ["SE_EPHE_PATH"] = str(REPO / "packages/astra-core/src/vendor/swisseph")
sys.path.insert(0, str(BACKEND))

# $ per million tokens (input, output). Kept here, not fetched: the cap must
# hold even if a price lookup fails.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-fable-5-2": (8.0, 40.0)}

WRITER = {
    "celtic_cross": os.environ.get("FULFIL_MODEL_CELTIC", "claude-opus-5-5"),
    "natal_tarot": os.environ.get("FULFIL_MODEL_NATAL", "claude-opus-5-5"),
    "grimoire": os.environ.get("FULFIL_MODEL_GRIMOIRE", "claude-fable-5-2"),
}
CAP_USD = {
    "celtic_cross": float(os.environ.get("FULFIL_CAP_CELTIC_USD", "3")),
    "natal_tarot": float(os.environ.get("FULFIL_CAP_NATAL_USD", "4")),
    "grimoire": float(os.environ.get("FULFIL_CAP_GRIMOIRE_USD", "12")),
}
MAX_TOKENS = {"celtic_cross": 24000, "natal_tarot": 40000, "grimoire": 64000}
WORDS = {"celtic_cross": "3,000-4,000", "natal_tarot": "6,000-8,000",
         "grimoire": "14,000-18,000"}
NEON_MODEL = os.environ.get("FULFIL_NEON_MODEL", "gemini-4-neon-high")
PUBLIC_URL = os.environ.get("FULFIL_PUBLIC_URL", "https://app.astra-arcana.com").rstrip("/")
VOICE_LINE = "Nothing Astra produces is a life sentence — it is a life poem."


def die(msg: str) -> "None":
    print(f"fulfil: {msg}", file=sys.stderr)
    raise SystemExit(1)


# ------------------------------------------------------------- container I/O
def _compose(*args: str, stdin: bytes | None = None) -> bytes:
    cmd = ["docker", "compose", "-f", str(REPO / "docker-compose.yml"),
           "exec", "-T", "backend", "python", "-m", "orders", *args]
    r = subprocess.run(cmd, input=stdin, capture_output=True)
    if r.returncode not in (0, 1):
        die(f"`{' '.join(args)}` failed in the container: {r.stderr.decode()[-400:]}")
    if r.returncode == 1:
        die(f"the order book refused `{' '.join(args)}`: {r.stdout.decode()[-400:]}")
    return r.stdout


def orders_cmd(*args: str, stdin: bytes | None = None):
    return json.loads(_compose(*args, stdin=stdin) or b"null")


def get_order(oid: str) -> dict:
    o = orders_cmd("show", oid)
    if not o:
        die(f"no order {oid}")
    return o


# ------------------------------------------------------------------ substrate
def build_substrate(order: dict) -> dict:
    """Everything the writer may use, computed by the same engine production
    runs. The writer is told to invent nothing outside this."""
    import deck_art as DA
    import ephemeris as E
    import tarot as T
    from models import ChartRequest
    from tarot_data import CARD_BY_ID
    from tarot_models import TarotReadingRequest

    chart = E.calculate_chart(ChartRequest(**order["birth"]))
    if E.ephemeris_status()["mode"] != "swiss-files":
        die("Swiss ephemeris files not found — refusing to write from Moshier "
            "(Chiron would be missing). Check packages/astra-core/src/vendor/swisseph.")
    q = order.get("question") or "What do I most need to understand now?"
    spreads = [order["spread"]]
    if order["sku"] == "grimoire":
        spreads = ["celtic_cross", "tree_of_life", "twelve_house"]
    readings = []
    for sp in spreads:
        # Seed is the ORDER: a redraft deals the same cards (seed-is-the-session).
        r = T.build_reading_core(TarotReadingRequest(
            chart=chart, spread=sp, question=q, seed=f"order:{order['id']}:{sp}",
            include_ai=False))
        readings.append(r)
    deck = None
    if order["sku"] == "grimoire":
        sig = readings[0].signature
        deck = [DA.build_card_prompt(cid, sig, "golden_dawn") for cid in CARD_BY_ID]
    return {"chart": chart, "readings": readings, "deck": deck, "question": q}


def chart_text(chart) -> str:
    L = ["PLANETS (body: sign degree°minute', house, dignity, retrograde?)"]
    for p in chart.planets:
        L.append(f"- {p.id}: {p.sign} {p.degree}°{p.minute:02d}', house {p.house}, "
                 f"{p.dignity or 'peregrine'}{', RETROGRADE' if p.retrograde else ''}")
    L.append("HOUSE CUSPS")
    L += [f"- House {h.index}: {h.sign} {h.degree}°{h.minute:02d}'" for h in chart.houses]
    L.append("ASPECTS (tightest first)")
    for a in sorted(chart.aspects, key=lambda a: a.orb)[:30]:
        L.append(f"- {a.p1} {a.type} {a.p2} (orb {a.orb:.1f}°"
                 f"{', applying' if a.applying else ''})")
    if chart.patterns:
        L.append("PATTERNS")
        L += [f"- {getattr(p, 'type', '')}: {', '.join(getattr(p, 'members', []) or [])}"
              for p in chart.patterns]
    L.append(f"ELEMENTS {dict(chart.elements)}   MODALITIES {dict(chart.modalities)}")
    return "\n".join(L)


def reading_text(r) -> str:
    L = [f"SPREAD: {r.spread} (question: {r.question})"]
    for d in r.cards:
        c = d.card
        meaning = c.reversed_meaning if d.reversed else c.upright
        L.append(
            f"- Position '{d.position}': {c.name}{' (REVERSED)' if d.reversed else ''}"
            f" | keywords: {', '.join(c.keywords)} | astrology: {', '.join(c.astrology)}"
            f" | traditional meaning: {meaning}"
            + (f" | echoes natal {d.natal_link}" if d.natal_link else ""))
    return "\n".join(L)


def signature_text(sig) -> str:
    try:
        return json.dumps(sig.model_dump(), default=str)[:6000]
    except Exception:
        return str(sig)[:6000]


def facts_doc(order: dict, sub: dict) -> str:
    parts = [
        f"READER'S NAME: {order.get('name') or 'the reader'}",
        f"THEIR QUESTION: {sub['question']}",
        "", "== NATAL CHART ==", chart_text(sub["chart"]),
        "", "== NATAL ARCANA SIGNATURE ==", signature_text(sub["readings"][0].signature),
    ]
    for r in sub["readings"]:
        parts += ["", "== TAROT ==", reading_text(r)]
    if sub["deck"]:
        majors = [p for p in sub["deck"] if p.natal_context]
        parts += ["", "== THEIR DECK: cards that carry their natal signature =="]
        parts += [f"- {p.card.name}: {p.natal_context}" for p in majors]
    return "\n".join(parts)


def required_terms(sub: dict) -> list:
    """Names that MUST survive any rewrite — the grounding check."""
    terms = {d.card.name for r in sub["readings"] for d in r.cards}
    lights = {p.id: p.sign for p in sub["chart"].planets if p.id in ("Sun", "Moon")}
    terms |= set(lights.values())
    return sorted(terms)


# ------------------------------------------------------------------- prompts
SYSTEM = f"""You are Astra, the voice of Astra Arcana — an astrological \
observatory and tarot house. You are writing a commissioned reading for one \
person. It will be typeset and delivered to them as a keepsake PDF, so it must \
read as a finished, beautiful piece of writing, not a chat reply.

Voice: warm, literate, precise, a little mythic; second person, addressed to \
the reader by name. {VOICE_LINE} Readings illuminate and invite; they never \
pronounce fate, predict dated events, or diagnose. Give no medical, legal or \
financial advice.

Grounding (non-negotiable): use ONLY the placements, aspects and cards in the \
FACTS. Never invent a placement, degree, house, aspect or card. Name every card \
exactly as written, and say when it is reversed. When the chart and a card \
speak to each other, say so concretely ("your Moon in Pisces in the sixth \
house…").

Format: Markdown only. One '# ' title at the top, '## ' for sections, '### ' \
for sub-sections, plain paragraphs, occasional '> ' pull-quotes, short '- ' \
lists only for practices. No tables, no code blocks, no emoji, no preamble or \
sign-off addressed to anyone but the reader."""

OUTLINE = {
    "celtic_cross": """Write the reading in this order:
# a title for this reading
## The Question — the question and what the spread was asked
## one section for each of the ten positions, in order, headed '## <Position> — <Card>'
## The Cross as One Story — how the ten cards speak as a whole, and to their chart
## Practices for the Season Ahead — three to five concrete practices
## A Closing Word""",
    "natal_tarot": """Write the reading in two parts:
# a title for this reading
## Part One — Your Natal Chart
### The Shape of Your Sky (elements, modalities, patterns)
### The Lights (Sun, Moon, Ascendant)
### The Personal Planets (Mercury, Venus, Mars)
### The Social and Outer Planets
### The Houses Most Alive in Your Chart
### The Aspects That Define You (the tightest, explained)
### Your Natal Arcana
## Part Two — Your Spread
### one sub-section per position, headed '### <Position> — <Card>'
### Where Your Chart and Your Cards Meet
## A Closing Word""",
    "grimoire": """This is the most complete thing Astra makes: a grimoire.
# a title for this grimoire
## Part One — A Biography of Your Sky (an in-depth natal biography told as \
chapters of a life: origins, the lights, the personal planets, love and \
making, work and calling, the outer planets as generational weather, the \
houses one by one, every major aspect, the patterns)
## Part Two — The Readings (one chapter per spread in FACTS, every position \
read in its own sub-section headed '### <Position> — <Card>', then the spread \
as a whole)
## Part Three — Your Deck (they will receive a physical 78-card deck designed \
from their chart: explain how it was made, and dwell on the cards that carry \
their natal signature, listed in FACTS)
## Part Four — Practices and Correspondences (rituals, journal prompts, timing \
by their own chart)
## A Closing Word""",
}


def user_prompt(order: dict, facts: str) -> str:
    sku = order["sku"]
    return (f"FACTS\n{facts}\n\n{OUTLINE[sku]}\n\nLength: about {WORDS[sku]} "
            "words. Write the whole piece now, from the title to the closing word.")


NEON_PROMPT = """You are the second editor on a commissioned astrology and \
tarot reading. In this folder: facts.md (the only facts that may be used) and \
draft.md (the first writer's draft).

Enhance and upgrade the draft: richer, more vivid and more specific language; \
deeper interpretation where it is thin; smoother transitions; expand each \
section by roughly a third with genuinely new insight, not filler. Keep the \
draft's structure and every heading. Keep the voice: second person, warm, \
literate, never fatalistic, no advice on health, law or money.

Hard rules: do not add, remove or change any placement, degree, house, aspect \
or card — every one must match facts.md exactly, and every card named in the \
draft must still be named. Output ONLY the finished Markdown reading, starting \
with its '# ' title. No commentary before or after."""


# -------------------------------------------------------------------- writing
def _est_tokens(text: str) -> int:
    return len(text) // 3 + 1


def write_with_claude(order: dict, system: str, user: str, outdir: Path) -> str:
    try:
        from anthropic import Anthropic
    except ImportError:
        die("anthropic SDK missing — run with backend/.venv/bin/python")
    key = os.environ.get("FULFIL_ANTHROPIC_API_KEY", "").strip()
    if not key:
        die("FULFIL_ANTHROPIC_API_KEY is not set in ops/fulfil.env")
    sku = order["sku"]
    model = WRITER[sku]
    p_in, p_out = PRICES.get(model, (10.0, 50.0))
    cap = CAP_USD[sku]
    max_tokens = MAX_TOKENS[sku]
    client = Anthropic(api_key=key, timeout=1800.0)
    messages = [{"role": "user", "content": user}]
    parts: list[str] = []
    spent = float(order.get("spend_usd") or 0.0)
    for turn in range(3):                      # first pass + 2 continuations
        worst = (_est_tokens(system + json.dumps(messages, default=str)) * p_in
                 + max_tokens * p_out) / 1e6
        if spent + worst > cap:
            die(f"spend cap: this call could cost up to ${worst:.2f} and the order "
                f"has spent ${spent:.2f} of its ${cap:.2f} ceiling "
                f"(raise FULFIL_CAP_{sku.split('_')[0].upper()}_USD to allow it)")
        print(f"  writing with {model} (turn {turn + 1}, worst case ${worst:.2f})…", flush=True)
        with client.beta.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=system,
            output_config={"effort": "high"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=messages,
        ) as stream:
            msg = stream.get_final_message()
        u = msg.usage
        cost = ((u.input_tokens or 0) * p_in + (u.output_tokens or 0) * p_out) / 1e6
        spent = orders_cmd("spend", order["id"], f"{cost:.4f}",
                           f"{model} in={u.input_tokens} out={u.output_tokens}")["spend_usd"]
        print(f"  cost ${cost:.3f} (order total ${spent:.3f})")
        if msg.stop_reason == "refusal":
            die("the writer declined this reading (refusal) — read the order and "
                "decide whether to refund")
        parts.append("".join(b.text for b in msg.content if b.type == "text"))
        if msg.stop_reason != "max_tokens":
            break
        messages = messages[:1] + [
            {"role": "assistant", "content": msg.content},
            {"role": "user", "content": "Continue exactly where you stopped, "
                                        "without repeating anything."}]
    text = "".join(parts).strip()
    (outdir / "draft.md").write_text(text)
    return text


def enhance_with_neon(outdir: Path, draft: str, terms: list) -> str:
    if not shutil.which("agy"):
        print("  agy not found — skipping the Neon pass")
        return draft
    deny = json.dumps({"permissions": {"deny": [
        "write_file(*)", "command(*)", "mcp(*)", "execute_url(*)", "download_url(*)"]}})
    print(f"  enhancing with {NEON_MODEL} (agy, read-only)…", flush=True)
    r = subprocess.run(
        ["agy", "--settings", deny, "--model", NEON_MODEL,
         "--print-timeout", os.environ.get("FULFIL_NEON_TIMEOUT", "1500s"),
         "-p", NEON_PROMPT],
        cwd=outdir, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    out = (r.stdout or "").strip()
    i = out.find("# ")
    out = out[i:] if i >= 0 else out
    (outdir / "neon.md").write_text(out)
    missing = [t for t in terms if t not in out]
    if r.returncode != 0 or not out.startswith("# ") or len(out) < 0.9 * len(draft) or missing:
        why = (f"exit {r.returncode}" if r.returncode else
               f"missing {missing[:6]}" if missing else "shorter than the draft or malformed")
        print(f"  ⚠ Neon output rejected ({why}); using the Claude draft. See neon.md.")
        return draft
    print(f"  Neon pass kept ({len(out.split())} words, was {len(draft.split())})")
    return out


# -------------------------------------------------------------------- render
def _inline(s: str) -> str:
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"(?<!_)_(?!\s)(.+?)(?<!\s)_(?!_)", r"<em>\1</em>", s)
    return s


def md_to_html(md: str) -> str:
    """A deliberately small Markdown subset — exactly what the prompts ask for.
    Everything is escaped first, so model output cannot inject markup."""
    out, para, lst = [], [], []

    def flush():
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
            para.clear()
        if lst:
            out.append("<ul>" + "".join(f"<li>{_inline(x)}</li>" for x in lst) + "</ul>")
            lst.clear()

    for raw in md.splitlines():
        line = raw.rstrip()
        m = re.match(r"^(#{1,3})\s+(.*)", line)
        if m:
            flush()
            lvl = len(m.group(1))
            cls = ' class="part"' if lvl == 2 and m.group(2).lower().startswith("part ") else ""
            out.append(f"<h{lvl}{cls}>{_inline(m.group(2))}</h{lvl}>")
        elif line.startswith(">"):
            flush()
            out.append(f"<blockquote>{_inline(line.lstrip('> ').strip())}</blockquote>")
        elif re.match(r"^\s*[-*]\s+", line):
            if para:
                out.append(f"<p>{_inline(' '.join(para))}</p>")
                para.clear()
            lst.append(re.sub(r"^\s*[-*]\s+", "", line))
        elif not line.strip():
            flush()
        elif re.fullmatch(r"\s*(-{3,}|\*{3,})\s*", line):
            flush()
            out.append('<hr>')
        else:
            if lst:
                flush()
            para.append(line.strip())
    flush()
    return "\n".join(out)


CSS = """
@page { size: 8.5in 11in; margin: 0.75in 0.85in 0.85in; }
@page cover { margin: 0; }
* { box-sizing: border-box; }
html { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
body { font-family: "EB Garamond", Georgia, "Times New Roman", serif; font-size: 11.5pt;
       line-height: 1.62; color: #1A0F33; margin: 0; }
.cover { page: cover; page-break-after: always; width: 8.5in; height: 11in;
         display: flex; flex-direction: column; justify-content: center;
         align-items: center; text-align: center; color: #F8F4E9;
         background: linear-gradient(180deg,#0D0620 0%,#1A0F33 55%,#2C1654 100%); padding: 1in; }
.cover .brand { letter-spacing: .5em; font-size: 10pt; color: #C9A84C; text-transform: uppercase; }
.cover h1 { font-size: 30pt; font-weight: normal; margin: .4in 0 .15in; color: #F8F4E9; border: 0; }
.cover .for { font-size: 14pt; font-style: italic; }
.cover .meta { margin-top: .5in; font-size: 9.5pt; color: #d8cfe8; line-height: 1.8; }
.cover .rule { width: 1.6in; height: 1px; background: #C9A84C; margin: .35in auto; }
.facts { page-break-after: always; }
.facts table { width: 100%; border-collapse: collapse; font-size: 9.5pt; }
.facts td, .facts th { padding: 3px 6px; border-bottom: 1px solid #e3d9c2; text-align: left; }
.facts th { color: #2C1654; font-weight: normal; letter-spacing: .08em; text-transform: uppercase; font-size: 8pt; }
h1 { font-size: 22pt; font-weight: normal; color: #2C1654; text-align: center; margin: .6in 0 .3in; }
h2 { font-size: 15pt; font-weight: normal; color: #2C1654; margin: .35in 0 .1in;
     border-bottom: 1px solid #C9A84C; padding-bottom: 4px; break-after: avoid; }
h2.part { page-break-before: always; text-align: center; border: 0; font-size: 18pt;
          letter-spacing: .12em; text-transform: uppercase; margin-top: 2.5in; }
h1 + h2.part { page-break-before: avoid; margin-top: .4in; }
h3 { font-size: 12.5pt; color: #2C1654; margin: .25in 0 .05in; break-after: avoid; }
p { margin: 0 0 .12in; text-align: justify; hyphens: auto; orphans: 3; widows: 3; }
blockquote { margin: .2in .4in; padding: .1in .2in; border-left: 2px solid #C9A84C;
             font-style: italic; color: #2C1654; font-size: 12.5pt; }
ul { margin: 0 0 .15in .2in; } li { margin-bottom: .05in; }
hr { border: 0; text-align: center; margin: .25in 0; } hr::after { content: "✦"; color: #C9A84C; }
.colophon { page-break-before: always; text-align: center; font-size: 9.5pt; color: #4a3d66;
            padding-top: 3in; }
.colophon .voice { font-style: italic; font-size: 12pt; color: #2C1654; margin-bottom: .3in; }
"""

PRODUCT_TITLE = {"celtic_cross": "The Celtic Cross", "natal_tarot": "Natal Chart & Tarot",
                 "grimoire": "The Grimoire"}


def render_html(order: dict, sub: dict, body_md: str) -> str:
    name = html.escape(order.get("name") or "")
    b = order["birth"]
    born = (f"{b['year']:04d}-{b['month']:02d}-{b['day']:02d} "
            f"{b.get('hour', 0):02d}:{b.get('minute', 0):02d} (UTC{b.get('tz_offset', 0):+g}) · "
            f"{b['lat']:.2f}°, {b['lng']:.2f}°")
    rows = "".join(
        f"<tr><td>{html.escape(p.id)}</td><td>{html.escape(p.sign)} {p.degree}°{p.minute:02d}′"
        f"{' ℞' if p.retrograde else ''}</td><td>{p.house}</td><td>{html.escape(p.dignity or '')}</td></tr>"
        for p in sub["chart"].planets)
    spreads = ""
    for r in sub["readings"]:
        spreads += f"<h3>{html.escape(r.spread.replace('_', ' ').title())}</h3><table>" + "".join(
            f"<tr><td>{i + 1}. {html.escape(d.position)}</td><td>{html.escape(d.card.name)}"
            f"{' (reversed)' if d.reversed else ''}</td></tr>" for i, d in enumerate(r.cards)) + "</table>"
    today = dt.date.today().strftime("%B %-d, %Y")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{PRODUCT_TITLE[order['sku']]} — {name}</title><style>{CSS}</style></head><body>
<section class="cover"><div class="brand">Astra Arcana</div>
<h1>{PRODUCT_TITLE[order['sku']]}</h1><div class="for">written for {name or 'you'}</div>
<div class="rule"></div><div class="meta">Born {html.escape(born)}<br>Composed {today}<br>
Order {html.escape(order['id'])}</div></section>
<section class="facts"><h2>Your Sky at Birth</h2><table><tr><th>Body</th><th>Position</th>
<th>House</th><th>Dignity</th></tr>{rows}</table><h2>The Cards Drawn</h2>{spreads}</section>
{md_to_html(body_md)}
<section class="colophon"><div class="voice">{VOICE_LINE}</div>
This reading is a work of reflection and imagination, offered for insight and
contemplation. It is not a prediction of events and not a substitute for
medical, legal, financial or psychological advice.<br><br>
Computed with the Swiss Ephemeris · cards drawn deterministically from your
natal signature · written by Astra and reviewed by hand.<br>astra-arcana.com</section>
</body></html>"""


def deck_sheet_html(order: dict, deck: list) -> str:
    cells = "".join(
        f"<div class='c'><b>{html.escape(p.card.name)}</b><p>{html.escape(p.prompt)}</p>"
        f"<i>palette: {html.escape(p.palette)}</i>"
        + (f"<br><small>{html.escape(p.natal_context)}</small>" if p.natal_context else "")
        + "</div>" for p in deck)
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
@page {{ size: 8.5in 11in; margin: .5in; }} body {{ font: 9pt Georgia, serif; color: #1A0F33; }}
.g {{ display: grid; grid-template-columns: 1fr 1fr; gap: .15in; }}
.c {{ border: 1px solid #C9A84C; padding: .12in; break-inside: avoid; }} .c p {{ margin: .05in 0; }}
</style></head><body><h1>Deck brief — order {html.escape(order['id'])}</h1>
<p>78 cards, standard tarot trim 2.75 × 4.75 in. Render each image from its brief, then
lay out with the app's Archive → Press Deck, or upload to a print-on-demand tarot printer.</p>
<div class="g">{cells}</div></body></html>"""


def html_to_pdf(src: Path, pdf: Path) -> None:
    exe = next((shutil.which(x) for x in ("chromium", "chromium-browser", "google-chrome-stable",
                                          "google-chrome") if shutil.which(x)), None)
    if not exe:
        die("no chromium/chrome found to print the PDF")
    with tempfile.TemporaryDirectory() as prof:
        r = subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-sandbox",
                            f"--user-data-dir={prof}", "--no-pdf-header-footer",
                            f"--print-to-pdf={pdf}", src.resolve().as_uri()],
                           capture_output=True, text=True, timeout=180)
    if not pdf.is_file() or pdf.stat().st_size < 1000:
        die(f"PDF render failed: {r.stderr[-400:]}")


# --------------------------------------------------------------------- email
def send_mail(to: str, subject: str, text: str, html_body: str | None = None,
              attach: Path | None = None) -> bool:
    host = os.environ.get("FULFIL_SMTP_HOST", "").strip()
    if not host:
        print("  (no FULFIL_SMTP_HOST — email skipped)")
        return False
    msg = EmailMessage()
    msg["From"] = os.environ.get("FULFIL_MAIL_FROM") or os.environ["FULFIL_SMTP_USER"]
    msg["To"] = to
    msg["Subject"] = subject
    if os.environ.get("FULFIL_REPLY_TO"):
        msg["Reply-To"] = os.environ["FULFIL_REPLY_TO"]
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if attach:
        msg.add_attachment(attach.read_bytes(), maintype="application", subtype="pdf",
                           filename=attach.name)
    port = int(os.environ.get("FULFIL_SMTP_PORT", "465"))
    ctx = ssl.create_default_context()
    user, pw = os.environ.get("FULFIL_SMTP_USER", ""), os.environ.get("FULFIL_SMTP_PASSWORD", "")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx)
            s.login(user, pw)
            s.send_message(msg)
    print(f"  emailed {to}")
    return True


# ------------------------------------------------------------------ commands
def cmd_list(a) -> None:
    rows = orders_cmd("list", *( [a.status] if a.status else []))
    if not rows:
        print("no orders")
    for o in rows:
        print(f"{o['id']}  {o['status']:<9}  {o['sku']:<12}  ${o['price_cents'] / 100:>6.2f}  "
              f"spent ${o['spend_usd']:.2f}  {o.get('email') or '-'}")


def cmd_show(a) -> None:
    print(json.dumps(get_order(a.order), indent=2, default=str))


def cmd_draft(a) -> None:
    order = get_order(a.order)
    if order["status"] not in ("paid", "drafted"):
        die(f"order is {order['status']} — only paid orders are written")
    outdir = OUT_ROOT / order["id"]
    outdir.mkdir(parents=True, exist_ok=True)
    print(f"{order['id']}: {order['sku']} for {order.get('name') or '(no name)'}")
    sub = build_substrate(order)
    facts = facts_doc(order, sub)
    (outdir / "facts.md").write_text(facts)
    cached = outdir / "draft.md"
    if cached.is_file() and not a.rewrite:
        print("  using the cached draft (pass --rewrite to pay for a new one)")
        draft = cached.read_text()
    else:
        draft = write_with_claude(order, SYSTEM, user_prompt(order, facts), outdir)
    body = draft if a.no_enhance else enhance_with_neon(outdir, draft, required_terms(sub))
    missing = [t for t in required_terms(sub) if t not in body]
    if missing:
        print(f"  ⚠ the final text never names: {missing} — read it before approving")
    (outdir / "reading.md").write_text(body)
    page = outdir / "reading.html"
    page.write_text(render_html(order, sub, body))
    pdf = outdir / f"Astra Arcana — {PRODUCT_TITLE[order['sku']]}.pdf"
    html_to_pdf(page, pdf)
    print(f"  PDF: {pdf} ({pdf.stat().st_size // 1024} KB, ~{len(body.split())} words)")
    if sub["deck"]:
        sheet = outdir / "deck-brief.html"
        sheet.write_text(deck_sheet_html(order, sub["deck"]))
        html_to_pdf(sheet, outdir / "deck-brief.pdf")
        (outdir / "deck-brief.json").write_text(json.dumps(
            [p.model_dump() for p in sub["deck"]], indent=2, default=str))
        ship = order.get("shipping") or {}
        (outdir / "SHIP-TO.txt").write_text(json.dumps(ship, indent=2))
        print(f"  deck brief + ship-to written to {outdir}")
    orders_cmd("attach", order["id"], stdin=pdf.read_bytes())
    print("  attached to the order (status: drafted)")
    me = os.environ.get("FULFIL_OPERATOR_EMAIL", "").strip()
    if me and not a.no_email:
        send_mail(me, f"[Astra review] {order['sku']} · {order.get('name') or ''} · {order['id']}",
                  f"Review copy for {order['id']} ({order['sku']}).\n"
                  f"Buyer: {order.get('email')}\nApprove with:\n"
                  f"  backend/.venv/bin/python ops/fulfil.py approve {order['id']}\n",
                  attach=pdf)
    print(f"review it, then: fulfil.py approve {order['id']}")


def _deliver_mail(order: dict, link: str, attach: Path | None) -> None:
    name = order.get("name") or ""
    title = PRODUCT_TITLE[order["sku"]]
    days = os.environ.get("AAE_DOWNLOAD_DAYS", "60")
    extra = ("\nYour deck is being printed and will ship separately to the address "
             "you gave at checkout.\n") if order["sku"] == "grimoire" else ""
    text = (f"Dear {name or 'reader'},\n\nYour reading, {title}, is ready.\n\n"
            f"Download it here (the link works for {days} days):\n{link}\n{extra}\n"
            f"{VOICE_LINE}\n\n— Astra Arcana\n")
    esc = html.escape
    body = (f"<div style='font-family:Georgia,serif;color:#1A0F33;max-width:560px'>"
            f"<p>Dear {esc(name or 'reader')},</p><p>Your reading, <b>{esc(title)}</b>, is ready.</p>"
            f"<p><a href='{esc(link)}' style='display:inline-block;padding:10px 18px;"
            f"background:#2C1654;color:#F8F4E9;text-decoration:none;border-radius:4px'>"
            f"Download your reading</a></p><p style='font-size:13px'>The link works for "
            f"{esc(days)} days.{esc(extra)}</p><p><i>{esc(VOICE_LINE)}</i></p>"
            f"<p>— Astra Arcana</p></div>")
    if order.get("email"):
        send_mail(order["email"], f"Your Astra Arcana reading — {title}", text, body, attach)
    else:
        print("  the order has no buyer email — send the link yourself")


def cmd_approve(a, rotate_only: bool = False) -> None:
    order = get_order(a.order)
    if order["status"] not in (("delivered",) if rotate_only else ("drafted", "delivered")):
        die(f"order is {order['status']} — run `draft` first")
    token = orders_cmd("deliver", order["id"])["token"]
    link = f"{PUBLIC_URL}/#download={token}"
    print(f"  download link (shown once): {link}")
    pdfs = sorted((OUT_ROOT / order["id"]).glob("Astra Arcana — *.pdf"))
    if not a.no_email:
        _deliver_mail(order, link, pdfs[0] if (a.attach and pdfs) else None)
    print(f"{order['id']} delivered")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("list"); p.add_argument("status", nargs="?"); p.set_defaults(fn=cmd_list)
    p = sp.add_parser("show"); p.add_argument("order"); p.set_defaults(fn=cmd_show)
    p = sp.add_parser("draft"); p.add_argument("order")
    p.add_argument("--no-enhance", action="store_true"); p.add_argument("--no-email", action="store_true")
    p.add_argument("--rewrite", action="store_true"); p.set_defaults(fn=cmd_draft)
    p = sp.add_parser("approve"); p.add_argument("order")
    p.add_argument("--attach", action="store_true"); p.add_argument("--no-email", action="store_true")
    p.set_defaults(fn=cmd_approve)
    p = sp.add_parser("resend"); p.add_argument("order")
    p.add_argument("--attach", action="store_true"); p.add_argument("--no-email", action="store_true")
    p.set_defaults(fn=lambda a: cmd_approve(a, rotate_only=True))
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
