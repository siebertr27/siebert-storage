#!/usr/bin/env bash
# Siebert Storage webhook receiver: one-line installer for a fresh Debian/Ubuntu LXC.
#
#   bash -c "$(wget -qLO - https://raw.githubusercontent.com/siebertr27/siebert-storage/main/receiver/setup.sh)"
#
# Optional, to also hook up the Cloudflare tunnel in the same go:
#   TUNNEL_TOKEN=eyJ... bash -c "$(wget -qLO - https://raw.githubusercontent.com/siebertr27/siebert-storage/main/receiver/setup.sh)"
set -euo pipefail

BASE="https://raw.githubusercontent.com/siebertr27/siebert-storage/main/receiver"
DIR=/opt/siebert-storage
if [ "$(id -u)" -ne 0 ]; then echo "Run as root (the LXC console default)."; exit 1; fi

echo "== Installing system packages"
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip wget curl ca-certificates >/dev/null

echo "== Fetching receiver files -> $DIR"
mkdir -p "$DIR"
wget -qO "$DIR/provision.py" "$BASE/provision.py"
wget -qO "$DIR/requirements.txt" "$BASE/requirements.txt"
if [ ! -f "$DIR/.env" ]; then
  wget -qO "$DIR/.env" "$BASE/.env.example"
  echo "   (created a fresh .env; it needs filling in, see the end)"
else
  echo "   (kept your existing $DIR/.env)"
fi
chmod 600 "$DIR/.env"

echo "== Python environment"
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"

echo "== systemd service (listens on 127.0.0.1:8080, starts on boot)"
cat >/etc/systemd/system/siebert-storage.service <<'UNIT'
[Unit]
Description=Siebert Storage webhook receiver (Stripe -> TrueNAS)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/siebert-storage
EnvironmentFile=/opt/siebert-storage/.env
ExecStart=/opt/siebert-storage/venv/bin/gunicorn -w 2 -b 127.0.0.1:8080 provision:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable siebert-storage >/dev/null

echo "== cloudflared (the tunnel; no open ports, no TUN device needed)"
if ! command -v cloudflared >/dev/null; then
  wget -qO /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
  apt-get install -y -qq /tmp/cloudflared.deb >/dev/null
  rm -f /tmp/cloudflared.deb
fi
if [ -n "${TUNNEL_TOKEN:-}" ]; then
  cloudflared service install "$TUNNEL_TOKEN" >/dev/null
  echo "   tunnel installed and running"
else
  echo "   no tunnel token passed. When your tunnel is ready, run:"
  echo "     cloudflared service install <TUNNEL_TOKEN>"
fi

echo
echo "Almost done. Remaining steps:"
echo "  1. nano $DIR/.env   (TRUENAS_HOST, TRUENAS_API_KEY, STRIPE_SECRET_KEY,"
echo "     STRIPE_WEBHOOK_SECRET, SMTP_* ; the price ids are already filled in)"
echo "  2. systemctl start siebert-storage"
echo "  3. In the Cloudflare tunnel, point its public hostname at http://localhost:8080"
echo "  4. Add that hostname/stripe/webhook as a webhook endpoint in Stripe and"
echo "     paste the whsec_ signing secret into $DIR/.env"
