#!/usr/bin/env bash
# Run ON the server, inside the checkout. Needs Docker (compose plugin), Tailscale (logged in, Funnel allowed), python3 and sudo.
# Never prints the password: create .env (chmod 600) from .env.example first.
set -euo pipefail
cd "$(dirname "$0")/.."

# The Funnel takes over this node's HTTPS port 443, so stop if that port already proxies to another app.
serve_json=$(sudo tailscale serve status --json)
python3 - "$serve_json" <<'EOF'
import json, sys
web = json.loads(sys.argv[1] or "{}").get("Web") or {}
others = [f"{host}{path} -> {h['Proxy']}" for host, site in web.items() if host.endswith(":443")
          for path, h in (site.get("Handlers") or {}).items() if h.get("Proxy") and h["Proxy"] != "http://127.0.0.1:8000"]
if others:
    sys.exit("Port 443 of this node already serves another app, and the Funnel would replace it:\n  " + "\n  ".join(others)
             + "\nMove that app (e.g. to another port or a Tailscale service) and run this script again.")
EOF

[ -f .env ] || { echo "Create .env from .env.example first (chmod 600)."; exit 1; }
grep -q "change-me" .env && { echo "Edit .env: set COACH_PASSWORD."; exit 1; }

sudo install -d -o 10001 -g 10001 -m 700 data   # the container runs as uid 10001
docker compose up -d --build

for _ in $(seq 30); do
  code=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8000/api/settings || true)
  [ "$code" = 401 ] && break
  sleep 2
done
[ "$code" = 401 ] || { echo "App did not come up (HTTP $code): $(curl -s http://127.0.0.1:8000/api/settings || true)"; docker compose logs --tail 40; exit 1; }

sudo tailscale funnel --bg 8000
sudo tailscale funnel status
