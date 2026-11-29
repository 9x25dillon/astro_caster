# Edition O — free observatory, three readings for sale, hosted at home

*2026-11-29. Replaces the subscription tiers and the Hetzner VPS.*

## What changed

- **Everything in the app is free.** `AAE_OPEN_ACCESS=1` (pinned in
  `docker-compose.yml`) serves every visitor at oracle tier. Rate limits, telemetry
  and production boot checks stay on. Nobody becomes the operator.
- **Nothing a visitor does can spend money.** Every paid model, voice and image key
  is pinned to `""` in compose. On top of that, the backend **refuses to boot** under
  open access if any paid key reaches its environment
  (`entitlements.assert_safe_boot`, tested for every key name). The ask path, Oracle
  report, personal report and course all run on this machine's Ollama.
- **What's for sale** is three one-time PDF products (`backend/product_catalog.py`):

  | sku | price | written by | delivered |
  |---|---|---|---|
  | `celtic_cross` | $50 | Opus 5.5 draft → Gemini 4 Neon enhance | PDF by email link |
  | `natal_tarot` | $88 | Opus 5.5 draft → Gemini 4 Neon enhance (buyer picks the spread) | PDF by email link |
  | `grimoire` | $300 | Fable 5.2 → Neon enhance; 78 deck-art briefs + print sheet | PDF + physical deck shipped |

  Prices can be overridden with `AAE_PRODUCT_{CELTIC,NATAL,GRIMOIRE}_USD`.
- The old `/api/checkout` (subscriptions) and the deluxe-report checkout return
  **410** under open access.

## How an order flows

1. The buyer casts their own chart. The shop refuses the current sky and the demo
   charts. They pick a product, give a name, an optional question, a spread (for
   $88) and consent, and pay on Stripe's page. Stripe collects the email, plus the
   postal address and phone for the grimoire.
2. The webhook marks the order **paid**, but only if the session names the order,
   is paid, and paid at least the price. Unpaid orders, and the birth data in them,
   are deleted after 48 hours.
3. **You** run, on this machine:
   ```
   backend/.venv/bin/python ops/fulfil.py list
   backend/.venv/bin/python ops/fulfil.py draft ord_…     # writes, renders, emails YOU the PDF
   backend/.venv/bin/python ops/fulfil.py approve ord_…   # emails the BUYER a download link
   ```
   Working files go to `~/astra-orders/<order>/`: `facts.md`, `draft.md`,
   `neon.md`, `reading.md`, the PDF, and for a grimoire also `deck-brief.pdf`,
   `deck-brief.json` and `SHIP-TO.txt`.
4. The link is `https://app.astra-arcana.com/#download=<token>`. The token stays
   in the URL fragment and is POSTed, so no server ever logs it. It lasts 60 days
   (`AAE_DOWNLOAD_DAYS`). `fulfil.py resend` rotates it. A refund kills it.

Re-running `draft` re-renders from the cached draft for free. `--rewrite` pays for
a new one. `--no-enhance` skips Neon.

## The money locks, in order

1. The public container can't hold a paid key: compose pins them empty, and the
   backend refuses to boot if one gets in anyway.
2. `ops/fulfil.py` only writes **paid** orders. Before every call it checks the
   worst-case cost (prompt estimate + `max_tokens` at list price) against a
   per-order ceiling: $3 / $4 / $12 by default, set in `ops/fulfil.env`. Real usage
   is recorded on the order.
3. **Set a monthly spend limit on the Anthropic workspace** that holds
   `FULFIL_ANTHROPIC_API_KEY` (Console → Limits). Nothing in the code can raise that
   one.
4. Neon runs through your Antigravity subscription via `agy`, read-only (no
   writes, no shell, no URLs), and costs nothing per call.

Expected cost per order is cents for $50/$88 and about $1–3 for a grimoire. The
physical deck (print-on-demand tarot, about $25–45 plus shipping) is the only real
cost of goods.

## One-time setup

```
cp ops/fulfil.env.example ops/fulfil.env   # add the Anthropic key, Gmail app password, your email
```

## Migration off Hetzner (`ops/home_host.sh`, run in order)

| step | what it does | needs |
|---|---|---|
| `backup` | tars the VPS's data volume, `.env`, certs, vibecoder-web into `~/astra-hetzner-backup` | SSH from an allowed IP (`ops/ssh_allow_my_ip.sh`) |
| `env` | writes this repo's `.env` from the VPS one, minus every paid key. Your old dev `.env` is kept as `.env.bak.*` | — |
| `bridge` | socat relay 172.17.0.1:11434 → Ollama, so containers reach it without opening it to the LAN; pulls `qwen2.5:7b` | sudo |
| `restore` | loads the VPS data into the `astra_backend-data` volume | docker |
| `up` | builds and starts. Checks open access, Swiss ephemeris, Ollama, **no paid key in the container**, card checkout | docker |
| `tunnel` | installs cloudflared, logs in (browser), creates tunnel `astra`, runs it as a service | sudo, browser |
| `cutover` | replaces the A records for apex/www/app/vibecoder with tunnel CNAMEs. **Traffic moves here** | `~/.cloudflare-token` |
| `verify` | every surface 200 from outside; the webhook answers a forged signature with 400 | — |
| `decommission` | deletes server 161559240 (its backups go with it) and the firewall; lists snapshots | `~/.hetzner-token`, typing `delete astra` |

The site only binds 127.0.0.1. The tunnel is outbound-only, so your home IP never
appears in DNS. With the PC off the site is down. Stripe retries webhooks for 3
days, so an order paid while it's off is recorded when it comes back.

**Before deleting the VPS, check the Stripe dashboard for any active
subscription** (Billing → Subscriptions) and cancel it. Nothing in Edition O
renews one, and a forgotten subscription keeps charging its card.
