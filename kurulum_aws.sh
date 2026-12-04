#!/usr/bin/env bash
set -e

echo "================================================================"
echo "   SU HATIRLATICISI & SPOR - AWS HTTPS + PWA KURULUMU"
echo "================================================================"

if [ "$EUID" -ne 0 ]; then
  echo "[HATA] sudo ile calistirin: sudo bash kurulum_aws.sh"
  exit 1
fi

APP_DIR="/opt/suhatirlatici"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "[1/6] Paketler yukleniyor (python3, venv, caddy)..."
apt-get update -y
apt-get install -y python3 python3-pip python3-venv curl ufw caddy

echo "[2/6] Dosyalar $APP_DIR dizinine kopyalaniyor..."
mkdir -p "$APP_DIR/data" "$APP_DIR/static/icons" "$APP_DIR/templates"
cp -f "$SCRIPT_DIR/app.py" "$APP_DIR/app.py"
cp -f "$SCRIPT_DIR/requirements.txt" "$APP_DIR/requirements.txt"
cp -rf "$SCRIPT_DIR/static/"* "$APP_DIR/static/"
cp -rf "$SCRIPT_DIR/templates/"* "$APP_DIR/templates/"

echo "[3/6] Python ortami ve Web Push kutuphaneleri kuruluyor..."
cd "$APP_DIR"
if [ ! -d "venv" ]; then
  python3 -m venv venv
fi
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "[4/6] Su Hatirlatici servisi (127.0.0.1:5001) kuruluyor..."
cat <<EOF > /etc/systemd/system/suhatirlatici.service
[Unit]
Description=Su Hatirlatici ve Spor Takip Web App (PWA + Web Push)
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5001 app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable suhatirlatici.service
systemctl restart suhatirlatici.service

echo "[5/6] Mevcut Linka Home servisi ic porta (5000) tasinip Caddy HTTPS aciliyor..."
if [ -f "/etc/systemd/system/linkahome.service" ]; then
  sed -i 's/0\.0\.0\.0:80/127.0.0.1:5000/g' /etc/systemd/system/linkahome.service
  sed -i 's/0\.0\.0\.0:5000/127.0.0.1:5000/g' /etc/systemd/system/linkahome.service
  systemctl daemon-reload
  systemctl restart linkahome.service || true
fi

cat <<EOF > /etc/caddy/Caddyfile
:80 {
    reverse_proxy 127.0.0.1:5000
}

su.100-54-213-157.sslip.io {
    reverse_proxy 127.0.0.1:5001
}

linka.100-54-213-157.sslip.io {
    reverse_proxy 127.0.0.1:5000
}
EOF

ufw allow 80/tcp || true
ufw allow 443/tcp || true

systemctl enable caddy
systemctl restart caddy

echo "[6/6] Kurulum tamamlandi!"
echo ""
echo "================================================================"
echo "  SU HATIRLATICISI (HTTPS + iPhone PWA + Bildirim):"
echo "  -> https://su.100-54-213-157.sslip.io"
echo ""
echo "  LINKA HOME:"
echo "  -> http://100.54.213.157"
echo "  -> https://linka.100-54-213-157.sslip.io"
echo "================================================================"
