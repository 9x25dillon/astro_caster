#!/usr/bin/env bash
# ops/home_host.sh — move Astra off the Hetzner VPS onto this machine, behind a
# Cloudflare Tunnel. One subcommand per step; each one checks its own result
# and stops loudly. Run them in order:
#
#   ops/home_host.sh backup        pull data, .env, certs, vibecoder off the VPS
#   ops/home_host.sh env           write this repo's .env for production (paid keys stripped)
#   ops/home_host.sh bridge        let containers reach Ollama (socat on docker0; sudo)
#   ops/home_host.sh restore       load the VPS's order/receipt data into the local volume
#   ops/home_host.sh up            build + start the stack, check it from inside
#   ops/home_host.sh tunnel        cloudflared: login, create tunnel, service (sudo)
#   ops/home_host.sh cutover       point DNS at the tunnel (the moment traffic moves)
#   ops/home_host.sh verify        check every public surface from outside
#   ops/home_host.sh decommission  delete the VPS (asks you to type its name)
#
# Nothing here listens on a public port: nginx binds 127.0.0.1 only, and the
# tunnel is an OUTBOUND connection to Cloudflare. Your home IP never appears in
# DNS. If the PC is off, the site is down; Stripe retries webhooks for 3 days.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
BK="${BK:-$HOME/astra-hetzner-backup}"
HZ="astra@178.104.120.219"
HZ_KEY="$HOME/.ssh/astra_hetzner"
HZ_SERVER_ID=161559240
HZ_FIREWALL_ID=11451407
CF_ZONE=6d54546959730d88d2649b053ba6d7e6
CF_TOKEN_FILE="${CF_TOKEN_FILE:-$HOME/.cloudflare-token}"
HZ_TOKEN_FILE="${HZ_TOKEN_FILE:-$HOME/.hetzner-token}"
HOSTS=(astra-arcana.com www.astra-arcana.com app.astra-arcana.com vibecoder.astra-arcana.com)
HTTP_PORT=8480
TUNNEL=astra
VOLUME=astra_backend-data
OLLAMA_MODEL="${OLLAMA_MODEL:-qwen2.5:7b}"

say()  { printf '\n\033[1;35m== %s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
hz()   { ssh -i "$HZ_KEY" -o BatchMode=yes "$HZ" "$@"; }

# Every key that lets a process spend money. The container refuses to boot with
# any of them under open access; this list keeps them out of .env entirely.
PAID_RE='^(AAE_AI_API_KEY|AAE_ANTHROPIC_API_KEY|AAE_OPENAI_API_KEY|ELEVENLABS_API_KEY|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN|OPENAI_API_KEY|OPENROUTER_API_KEY|GEMINI_API_KEY|AAE_PERSONAL_MODE|AAE_TRUST_MODE|AAE_DEV_TOKEN|WEB_PORT|WEB_TLS_PORT|AAE_AI_PROVIDER|OLLAMA_HOST|AAE_OLLAMA_MODEL|AAE_OLLAMA_MODEL_DEEP|AAE_LOCAL_REPORT_MODEL|AAE_STRIPE_MODE|AAE_STRIPE_SUPPORTER_USD|AAE_STRIPE_ORACLE_USD|AAE_STRIPE_REPORT_USD)='

backup() {
  say "Backing up the VPS into $BK"
  [ -f "$HZ_KEY" ] || die "no SSH key at $HZ_KEY"
  hz true || die "can't SSH to $HZ (is your IP allowed? ops/ssh_allow_my_ip.sh)"
  mkdir -p "$BK" && chmod 700 "$BK"
  local vol
  vol="$(hz "docker volume ls -q | grep -E 'backend-data$' | head -1")"
  [ -n "$vol" ] || die "no backend-data volume on the VPS"
  hz "cd ~/astro-aae && docker run --rm -v $vol:/d:ro -v \$PWD:/o alpine tar czf /o/backend-data.tgz -C /d . && git rev-parse HEAD > deployed-rev.txt"
  scp -i "$HZ_KEY" -q "$HZ:astro-aae/backend-data.tgz" "$BK/backend-data.tgz"
  scp -i "$HZ_KEY" -q "$HZ:astro-aae/.env" "$BK/env.prod"
  scp -i "$HZ_KEY" -q "$HZ:astro-aae/deployed-rev.txt" "$BK/deployed-rev.txt"
  hz 'cd ~/astro-aae && tar czf - certs $(ls -d vibecoder-web 2>/dev/null)' > "$BK/certs-vibecoder.tgz"
  hz "rm -f ~/astro-aae/backend-data.tgz"
  chmod 600 "$BK"/*
  tar tzf "$BK/backend-data.tgz" | grep -qE 'receipts\.db' && ok "data volume (receipts.db present)" || ok "data volume (no receipts.db — fine if no one ever paid)"
  grep -q '^AAE_SECRET=.' "$BK/env.prod" && ok "production .env (AAE_SECRET present)" || die "env.prod has no AAE_SECRET"
  ok "certs + vibecoder-web; VPS was at $(cat "$BK/deployed-rev.txt")"
}

env_() {
  say "Writing $REPO/.env for production"
  [ -f "$BK/env.prod" ] || die "run backup first"
  if [ -f "$REPO/.env" ]; then
    cp -p "$REPO/.env" "$REPO/.env.bak.$(date +%Y%m%d-%H%M%S)"
    ok "your previous .env is saved as .env.bak.* (dev compose used it)"
  fi
  local stripped
  stripped="$(grep -cE "$PAID_RE" "$BK/env.prod" || true)"
  {
    grep -vE "$PAID_RE" "$BK/env.prod"
    cat <<EOF

# --- home host (ops/home_host.sh, $(date +%F)) ---------------------------------
# Bound to loopback: only cloudflared on this machine can reach the site.
WEB_PORT=127.0.0.1:$HTTP_PORT
WEB_TLS_PORT=127.0.0.1:8443
# Edition O: AI runs on this machine's Ollama only. No paid key belongs in
# this file — the paid PDF writers live in ops/fulfil.env.
AAE_AI_PROVIDER=ollama
OLLAMA_HOST=http://host.docker.internal:11434
AAE_OLLAMA_MODEL=$OLLAMA_MODEL
AAE_OLLAMA_MODEL_DEEP=$OLLAMA_MODEL
AAE_LOCAL_REPORT_MODEL=$OLLAMA_MODEL
EOF
  } > "$REPO/.env.new"
  chmod 600 "$REPO/.env.new" && mv "$REPO/.env.new" "$REPO/.env"
  grep -qE '^AAE_ENV=production' "$REPO/.env" || die ".env is not AAE_ENV=production"
  grep -qE '^AAE_STRIPE_WEBHOOK_SECRET=.' "$REPO/.env" || die "no AAE_STRIPE_WEBHOOK_SECRET — orders would never be marked paid"
  ok "wrote .env ($stripped paid-key / stale lines removed)"
}

bridge() {
  say "Ollama bridge: 172.17.0.1:11434 → 127.0.0.1:11434"
  # Ollama listens on loopback only, which containers cannot reach. Rather than
  # open it to the whole LAN (it has no auth), relay just the docker bridge.
  sudo tee /etc/systemd/system/ollama-docker-bridge.service >/dev/null <<'EOF'
[Unit]
Description=Relay docker0 -> local Ollama (for the Astra container)
After=docker.service ollama.service
Requires=docker.service

[Service]
ExecStart=/usr/bin/socat TCP-LISTEN:11434,bind=172.17.0.1,reuseaddr,fork TCP:127.0.0.1:11434
Restart=always

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now docker ollama-docker-bridge
  sleep 1
  curl -fsS http://172.17.0.1:11434/api/tags >/dev/null && ok "Ollama reachable on the docker bridge" || die "bridge not answering"
  if ! ollama list | awk '{print $1}' | grep -qx "$OLLAMA_MODEL"; then
    echo "  pulling $OLLAMA_MODEL (one time, a few GB)…"
    ollama pull "$OLLAMA_MODEL"
  fi
  ok "model $OLLAMA_MODEL present"
}

restore() {
  say "Restoring the VPS data into docker volume $VOLUME"
  [ -f "$BK/backend-data.tgz" ] || die "run backup first"
  docker volume inspect "$VOLUME" >/dev/null 2>&1 || docker volume create "$VOLUME" >/dev/null
  local n
  n="$(docker run --rm -v "$VOLUME":/d alpine sh -c 'ls -A /d | wc -l')"
  if [ "$n" != "0" ] && [ "${FORCE:-}" != "1" ]; then
    die "$VOLUME already has data (dev runs?). FORCE=1 to overwrite it with the VPS copy."
  fi
  docker run --rm -v "$VOLUME":/d -v "$BK":/b:ro alpine sh -c 'rm -rf /d/* /d/.[!.]* 2>/dev/null; tar xzf /b/backend-data.tgz -C /d'
  ok "data restored"
  tar xzf "$BK/certs-vibecoder.tgz" -C "$REPO"
  ok "certs/ and vibecoder-web/ restored"
}

up() {
  say "Building and starting the stack"
  cd "$REPO"
  # Without the production .env, compose falls back to dev defaults: the site
  # publishes on 0.0.0.0:5173 (your whole LAN), Moshier instead of Swiss, no
  # Stripe. Refuse rather than start that.
  grep -qE "^WEB_PORT=127\.0\.0\.1:$HTTP_PORT$" "$REPO/.env" 2>/dev/null \
    || die "no production .env — run: ops/home_host.sh backup && ops/home_host.sh env"
  docker compose up -d --build
  local h
  for _ in $(seq 1 40); do
    h="$(curl -fsS -H 'Host: app.astra-arcana.com' "http://127.0.0.1:$HTTP_PORT/api/health" 2>/dev/null || true)"
    [ -n "$h" ] && break
    sleep 3
  done
  [ -n "$h" ] || die "backend never answered — docker compose logs backend"
  echo "$h" | grep -q '"open_access":true'      && ok "open access on"           || die "open_access is not on"
  echo "$h" | grep -q '"ephemeris":"swiss-files"' && ok "Swiss ephemeris (Chiron present)" || die "ephemeris is not swiss-files"
  echo "$h" | grep -q '"configured":true'       && ok "AI configured (Ollama)"   || echo "  ! AI not configured — check the bridge"
  local leaked
  leaked="$(docker compose exec -T backend env | grep -E "$PAID_RE" | grep -vE '=$' | grep -E 'KEY|TOKEN' || true)"
  [ -z "$leaked" ] && ok "no paid key inside the container" || die "paid key inside the container: ${leaked%%=*}"
  curl -fsS -H 'Host: app.astra-arcana.com' "http://127.0.0.1:$HTTP_PORT/api/products" | grep -q '"card_available":true' \
    && ok "card checkout available" || echo "  ! card_available=false — Stripe keys missing from .env?"
}

tunnel() {
  say "Cloudflare Tunnel"
  command -v cloudflared >/dev/null || sudo pacman -S --needed --noconfirm cloudflared
  [ -f "$HOME/.cloudflared/cert.pem" ] || { echo "  a browser will open: pick the astra-arcana.com zone"; cloudflared tunnel login; }
  cloudflared tunnel info "$TUNNEL" >/dev/null 2>&1 || cloudflared tunnel create "$TUNNEL"
  local id
  id="$(cloudflared tunnel list -o json | python3 -c "import json,sys;print(next(t['id'] for t in json.load(sys.stdin) if t['name']=='$TUNNEL'))")"
  sudo mkdir -p /etc/cloudflared
  sudo cp "$HOME/.cloudflared/$id.json" "/etc/cloudflared/$id.json"
  {
    echo "tunnel: $id"
    echo "credentials-file: /etc/cloudflared/$id.json"
    echo "ingress:"
    for h in "${HOSTS[@]}"; do
      echo "  - hostname: $h"
      echo "    service: http://127.0.0.1:$HTTP_PORT"
      echo "    originRequest: { httpHostHeader: $h }"
    done
    echo "  - service: http_status:404"
  } | sudo tee /etc/cloudflared/config.yml >/dev/null
  sudo cloudflared --config /etc/cloudflared/config.yml tunnel ingress validate
  [ -f /etc/systemd/system/cloudflared.service ] || sudo cloudflared --config /etc/cloudflared/config.yml service install
  sudo systemctl enable --now cloudflared
  sudo systemctl restart cloudflared
  sleep 4
  cloudflared tunnel info "$TUNNEL" | grep -qiE 'CONNECTOR|connections' && ok "tunnel $id connected" || die "tunnel not connected — journalctl -u cloudflared"
  mkdir -p "$BK" && chmod 700 "$BK"
  echo "$id" > "$BK/tunnel-id"
}

cutover() {
  say "DNS cutover: ${HOSTS[*]} → tunnel"
  [ -f "$CF_TOKEN_FILE" ] || die "no Cloudflare API token at $CF_TOKEN_FILE"
  local id cf target
  # The tunnel itself is the source of truth; the file is only a cache of it.
  id="$(cat "$BK/tunnel-id" 2>/dev/null || cloudflared tunnel list -o json 2>/dev/null \
    | python3 -c "import json,sys;print(next((t['id'] for t in json.load(sys.stdin) if t['name']=='$TUNNEL'),''))")"
  [ -n "$id" ] || die "run tunnel first"
  target="$id.cfargotunnel.com"
  # Moving DNS at a site that isn't answering takes every hostname down.
  curl -fsS -H 'Host: app.astra-arcana.com' "http://127.0.0.1:$HTTP_PORT/api/health" 2>/dev/null \
    | grep -q '"open_access":true' || die "the local site isn't answering on 127.0.0.1:$HTTP_PORT — run up first"
  cf="$(tr -d ' \t\n\r' < "$CF_TOKEN_FILE")"
  for h in "${HOSTS[@]}"; do
    CF="$cf" H="$h" T="$target" Z="$CF_ZONE" python3 - <<'PY'
import json, os, urllib.request
cf, h, t, z = os.environ["CF"], os.environ["H"], os.environ["T"], os.environ["Z"]
api = f"https://api.cloudflare.com/client/v4/zones/{z}/dns_records"
def call(method, url, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {cf}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.load(r)
recs = call("GET", f"{api}?name={h}")["result"]
for r in recs:
    if r["type"] in ("A", "AAAA", "CNAME"):
        if r["type"] == "CNAME" and r["content"] == t:
            print(f"  ✓ {h} already → tunnel"); raise SystemExit(0)
        call("DELETE", f"{api}/{r['id']}")
        print(f"  - removed {r['type']} {h} → {r['content']}")
call("POST", api, {"type": "CNAME", "name": h, "content": t, "proxied": True, "ttl": 1})
print(f"  ✓ {h} → tunnel")
PY
  done
  ok "DNS moved. MX/TXT records were left alone."
}

verify() {
  say "Checking from outside"
  for h in "${HOSTS[@]}"; do
    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' "https://$h/")"
    [ "$code" = "200" ] && ok "https://$h/ 200" || echo "  ✗ https://$h/ $code"
  done
  local health
  health="$(curl -fsS https://app.astra-arcana.com/api/health)"
  echo "$health" | grep -q '"open_access":true' && ok "live: open access" || echo "  ✗ live health: $health"
  local wh
  wh="$(curl -s -o /dev/null -w '%{http_code}' -X POST https://app.astra-arcana.com/api/stripe/webhook -H 'stripe-signature: t=1,v1=bad' -d '{}')"
  [ "$wh" = "400" ] && ok "Stripe webhook reachable and verifying signatures (400 on a forged one)" \
    || echo "  ✗ webhook probe returned $wh (503 = webhook secret missing)"
}

decommission() {
  say "Delete the Hetzner VPS"
  [ -f "$BK/backend-data.tgz" ] || die "no backup in $BK — refusing"
  [ -f "$HZ_TOKEN_FILE" ] || die "no Hetzner API token at $HZ_TOKEN_FILE"
  local tok; tok="$(tr -d ' \t\n\r' < "$HZ_TOKEN_FILE")"
  curl -fsS https://app.astra-arcana.com/api/health | grep -q '"open_access":true' \
    || die "the live site is not answering from this machine yet — verify first"
  echo "  Deleting server $HZ_SERVER_ID (and its automatic backups) and firewall $HZ_FIREWALL_ID."
  echo "  Snapshots, if any, are listed below and must be deleted separately."
  curl -fsS -H "Authorization: Bearer $tok" "https://api.hetzner.cloud/v1/images?type=snapshot" \
    | python3 -c "import json,sys;[print('   snapshot',i['id'],i['description']) for i in json.load(sys.stdin)['images']]"
  read -r -p "  Type 'delete astra' to continue: " ans
  [ "$ans" = "delete astra" ] || die "not confirmed"
  curl -fsS -X DELETE -H "Authorization: Bearer $tok" "https://api.hetzner.cloud/v1/servers/$HZ_SERVER_ID" >/dev/null
  ok "server deletion requested (billing stops when it's gone)"
  sleep 20
  curl -fsS -X DELETE -H "Authorization: Bearer $tok" "https://api.hetzner.cloud/v1/firewalls/$HZ_FIREWALL_ID" >/dev/null \
    && ok "firewall deleted" || echo "  ! firewall not deleted yet — retry in a minute, or delete it in the console"
}

case "${1:-}" in
  backup) backup ;; env) env_ ;; bridge) bridge ;; restore) restore ;; up) up ;;
  tunnel) tunnel ;; cutover) cutover ;; verify) verify ;; decommission) decommission ;;
  *) sed -n '2,20p' "$0"; exit 2 ;;
esac
