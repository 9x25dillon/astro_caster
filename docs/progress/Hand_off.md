# Hand-off — Astra (astro_caster)

## Resume here
**Newest close:** 29 November 2026, 15:30 PST · Claude Code / Opus 5.5 · session `019f434a`
**Where things stand:** Edition O is built and tested but **not merged**: everything in the
observatory is free, and the only thing sold is three one-time PDF readings ($50 / $88 / $300). Code
is on `edition-o-products` (PR #292, head `a6826ac`). The move off Hetzner is **half done**. This
machine has the Ollama bridge and a connected Cloudflare tunnel (`astra`, `7e7fd375…`). There is no
backup, no production `.env` and no local stack, and DNS still points at Hetzner. **The live site is
still the old Hetzner build with a paid OpenRouter key.** Correction to the previous hand-off (Sep 16,
archived): the crypto rail was removed in #271. Prod predates #275, so its health check still shows
the key fingerprint.
**Decision needed:** merge both PRs (the agent can't): `! gh pr merge 293 --rebase` then
`! gh pr merge 292 --rebase`
**Start with:**
1. `curl -s https://app.astra-arcana.com/api/health | grep -o '"open_access":true'`: empty means the
   site is still on Hetzner.
2. `ls ~/astra-hetzner-backup`: missing means `backup` never ran. Everything after it depends on it.
3. Run the remaining `ops/home_host.sh` steps **one at a time**: backup → env → restore → up →
   cutover → verify → decommission. Skip `bridge` and `tunnel`, which are done. Stop at the first ✗.

## Progress track (newest first)
| Date | Session | Shipped (hash / PR) | State after |
|---|---|---|---|
| 2026-11-29 | Opus 5.5 `019f434a` | #292 Edition O (7 commits, `41af3ca..a6826ac`); #293 minimatch/glob advisories | Both open and mergeable. Migration: bridge ✓, tunnel ✓, the other 7 steps not run |
| 2026-09-17 → 11-28 | various | #261 webhook race + report 524s · #270 birth details out of docs · #271 crypto rail removed · #272/#284 dep batches · #275 health check hides key/models | On main (19 commits). Prod not redeployed since before #275 |
| 2026-09-16 | Opus `s42` | APK v1.0.10, pay page = `#support`, security pass F1–F5 | Archived: `Hand_off-2026-09-16-claude-opus.md` (4 367 lines, sessions 1–42) |

## In flight
- **Edition O** on `edition-o-products` (pushed, PR #292). Done: open access (`AAE_OPEN_ACCESS=1`,
  oracle for all, nobody becomes the operator), boot refusal if any paid key is present, three
  products (`backend/product_catalog.py`), orders state machine (`backend/orders.py`: pending → paid →
  drafted → delivered | refunded), Stripe one-time checkout + webhook, shop UI (`ProductsPanel.tsx`,
  `OrderOverlay.tsx`), landing copy, the PDF press `ops/fulfil.py`, the move script
  `ops/home_host.sh`, the runbook `docs/EDITION_O.md`. Left: merge, migrate, fill
  `ops/fulfil.env`, one real end-to-end order. Verify: `cd backend && .venv/bin/python -m pytest -q`
  (767 pass).
- **Home-host migration** (see Resume here). Script guards added today (`a6826ac`): `up` refuses
  without `WEB_PORT=127.0.0.1:8480` in `.env`. `cutover` finds the tunnel id itself and refuses unless
  the local site answers with `open_access`.
- **Fulfilment** (`ops/fulfil.py`, host-only, `backend/.venv/bin/python`): draft → email the operator →
  approve → the customer gets a download link. Needs `ops/fulfil.env` (copy
  `ops/fulfil.env.example`): Anthropic key, SMTP app password, operator email.

## Decisions (why things are the way they are)
- 2026-11-29 **No paid key on the public server, enforced three ways**: compose pins the keys to `""`,
  the backend refuses to boot under open access if one is set, and paid writing happens only on the
  host in `ops/fulfil.py` with a per-order cap. Rejected: trusting the `.env` alone, because one stray
  line would spend real money.
- 2026-11-29 **Writers**: in the app, local Ollama (`qwen2.5:7b`) or kgirl. For the PDFs, Opus 5.5
  writes the $50/$88 ($3/$4 cap) and Fable 5.2 the $300 Grimoire ($12 cap), then the Antigravity Neon
  model enhances. Neon's version is rejected if it drops any card or the Sun/Moon sign, or shrinks
  below 0.9× the draft.
- 2026-11-29 **The Grimoire deck is prompts + a print sheet**: 78 card prompts, no generated art.
- 2026-11-29 **Download tokens** are stored as SHA-256 hashes, sent in a URL **fragment**, and
  redeemed by POST. They expire after `AAE_DOWNLOAD_DAYS` (60). Unpaid orders are purged after 48 h.
- 2026-11-29 **Hosting**: a Cloudflare Tunnel to nginx on `127.0.0.1:8480`. No public port, and the
  home IP is never in DNS. A socat relay on `docker0` reaches Ollama, which stays on loopback.
- 2026-11-29 **Dependabot #51**: fixed by an `overrides` entry, `workbox-build → glob ^14.0.6`, plus
  rimraf 6.1.4. Rejected: overriding `minimatch` under glob@11 (see Dead ends).

## Dead ends (don't retry without new information)
- Overriding `minimatch@11` under `glob@11`: builds green, but `globSync` matches nothing, so the PWA
  precache drops from 35 entries (6.7 MB) to 2 (0 KB). Always read the precache count after a
  dependency change.
- Pasting the whole runbook as one block (2026-11-29): each line runs even when the one before failed,
  and the prose line errors in fish. That run left the stack on dev defaults, published on
  `0.0.0.0:5173` for about 5 h.

## Open questions (settle these first)
- **CI backend parity drift** (`gen_parity_vectors.py --check`, red on main since Nov 27). It passes
  locally and in a `python:3.12` container. Settle: a PR that makes `--check` print its diff.
- Anthropic workspace spend limit: set? Check the Console.
- Is any Stripe subscription still active from the old tiers? Check the Dashboard, then cancel it.
- Is `qwen2.5:7b` good and fast enough for Ask Astra on this GPU? Settle: ask 5 questions after
  `up`. About 14 s was measured on 3b.
- Print vendor for the Grimoire deck: not chosen.

## State (verified 15:04–15:25 PST)
- **astro_caster** (PUBLIC) `main` @ `653512b`. `edition-o-products` @ `a6826ac`, pushed, 0 behind.
  PR #292 and #293 MERGEABLE/UNSTABLE: every check is green except `Backend — pytest + boot smoke`
  (the parity drift above). Repo merges are rebase-only.
- **This machine**: `cloudflared` and `ollama-docker-bridge` are active, and `qwen2.5:7b` is pulled.
  The `astra_backend-data` volume exists and is empty. No stack is running, and there is no `.env` at
  the repo root.
- **Live site**: Hetzner, `provider: openai` (OpenRouter `sk-or-…`), Swiss ephemeris, webhook
  verifying.
- **Untracked file in the repo root**: a reading export (`astra-*.txt`) that holds a person's name.
  Never commit it; the repo is public.

## Project health
- Checks: PASS 4 (backend pytest, frontend unit, astra-core typecheck + test) · SKIP 1 (ruff not
  installed) from `checks.sh --run` at 15:10 PST. CI on #292/#293: 11/12 green.
- Open PRs: #292, #293 (here); neurotronic_phase_caster#23 (another repo).

## Next steps, in order
1. Merge: `! gh pr merge 293 --rebase`, then `! gh pr merge 292 --rebase`. Then `git switch main &&
   git pull` and keep running from main.
2. `ops/home_host.sh backup`. If SSH times out, run `ops/ssh_allow_my_ip.sh` first.
3. `ops/home_host.sh env`, then `restore`, then `up`. `up` must print ✓ open access, ✓ Swiss, ✓ no
   paid key.
4. `ops/home_host.sh cutover`, then `verify`. Health must show `"open_access":true`.
5. `ops/home_host.sh decommission`. It asks you to type the server's name. Stripe retries webhooks
   for 3 days if the PC is off.
6. Fill `ops/fulfil.env`; set the Anthropic spend limit; place one real $50 order, then `ops/fulfil.py
   draft <id>` → approve → refund it.
7. The parity-diff diagnostic PR.

## One-shot check
    bash ~/.claude/skills/hanoffed/scripts/scan.sh --root ~/astro-aae --fetch
    bash ~/.claude/skills/hanoffed/scripts/checks.sh ~/astro-aae --run

## Rules that still apply
- Findings table **before** any PR that touches keys, checkout or credentials in URLs. Bearer
  credentials go in a fragment, never a query string.
- The agent can't merge, force-push or SSH to prod; the operator runs those. Rebase merges only.
  Never force-push a pushed branch.
- `agy`/Antigravity read-only only. Never send it `.env` files or keys. kgirl first for edits.
- A var missing from `docker-compose.yml` `environment:` never reaches the container. `${VAR:-}`
  sets it EMPTY, so read it with `.strip() or default`.
- A stored seed is identity: orders draw with `order:{id}:{spread}`. Never re-derive it.
- After a frontend deploy, the service worker serves the old bundle for about 2 loads.
- Never commit birth data or a person's name; the repo is public.

## Vocabulary so far
floor effect, vacuous truth (Nov 29 kgirl) · mutation test, word splitting (Nov 24) · holdout
validation, debounce, fixed timestep (Nov 23) · fail-open, fail-closed, quorum · idempotent ·
**precondition, cascading failure** (today). Full ledger: `~/.claude/skills/hanoffed/vocabulary.md`.

## Opening prompt for next session (edit the brackets)
> Read `docs/progress/Hand_off.md` and run its one-shot check. Then [check whether #292/#293 merged
> and whether the site serves open_access]. I ran [these home_host steps: …] and the last output
> was [paste]. Stipulate: live work. When we wrap up: /hanoffed.
