#!/bin/sh
# Instala o tap-alerts num Debian/Ubuntu (ex.: LXC no Proxmox). Correr como root.
set -e
REPO_URL="${REPO_URL:-https://github.com/CT2HUU/tap-alerts.git}"

apt-get update
apt-get install -y --no-install-recommends python3 ca-certificates git

if [ -d /opt/tap-alerts/.git ]; then
    git -C /opt/tap-alerts pull --ff-only
else
    git clone "$REPO_URL" /opt/tap-alerts
fi

id tapalerts >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin tapalerts

mkdir -p /etc/tap-alerts
if [ ! -f /etc/tap-alerts/config.env ]; then
    cp /opt/tap-alerts/config.env.example /etc/tap-alerts/config.env
    echo ">> Edite /etc/tap-alerts/config.env com o token e o chat id do Telegram."
fi
chown root:tapalerts /etc/tap-alerts/config.env
chmod 640 /etc/tap-alerts/config.env

cp /opt/tap-alerts/deploy/tap-alerts.service /etc/systemd/system/tap-alerts.service
systemctl daemon-reload
systemctl enable tap-alerts
echo ">> Instalado. Depois de editar a configuração:"
echo "   sudo -u tapalerts sh -c 'set -a; . /etc/tap-alerts/config.env; python3 /opt/tap-alerts/tap_alerts.py --test-telegram'"
echo "   systemctl start tap-alerts && journalctl -u tap-alerts -f"
