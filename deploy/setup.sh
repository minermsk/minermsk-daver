#!/usr/bin/env bash
# Установка на Ubuntu/Debian VPS. Запуск: sudo bash deploy/setup.sh daver.example.com
# Ставит отдельного пользователя, venv, два systemd-сервиса и vhost nginx.
# Порты 8000/8001 слушают только 127.0.0.1. Чужие конфиги nginx и VPN не трогает.
set -euo pipefail
DOMAIN="${1:?укажите домен: sudo bash deploy/setup.sh daver.example.com}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

if ! systemctl is-active --quiet daver-core; then      # при повторной установке порты заняты самим Давером
  for port in 8000 8001; do
    if ss -ltn "sport = :$port" | grep -q LISTEN; then
      echo "Порт $port уже занят другой программой — поменяйте порт в deploy/*.service и nginx-daver.conf"; exit 1
    fi
  done
fi

apt-get update -qq
apt-get install -y -qq python3-venv rsync nginx certbot python3-certbot-nginx
id daver >/dev/null 2>&1 || useradd --system --home /opt/daver --shell /usr/sbin/nologin daver
mkdir -p /opt/daver
rsync -a --delete --exclude ".venv" --exclude ".env" --exclude "data/*.db*" "$SRC/" /opt/daver/
if [ ! -f /opt/daver/.env ]; then
  cp /opt/daver/.env.example /opt/daver/.env
  sed -i "s/^DAVER_ADMIN_TOKEN=.*/DAVER_ADMIN_TOKEN=$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')/" /opt/daver/.env
fi
python3 -m venv /opt/daver/.venv
/opt/daver/.venv/bin/pip install -q -r /opt/daver/requirements.txt
mkdir -p /opt/daver/data && rm -f /opt/daver/data/daver.db /opt/daver/data/audit.jsonl /opt/daver/data/clock_epoch
chown -R daver:daver /opt/daver

cp deploy/daver-bank.service deploy/daver-core.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable daver-bank daver-core
systemctl restart daver-bank daver-core

sed "s/daver.example.com/$DOMAIN/" deploy/nginx-daver.conf > /etc/nginx/sites-available/daver
ln -sf /etc/nginx/sites-available/daver /etc/nginx/sites-enabled/daver
nginx -t && systemctl reload nginx
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect || \
  echo "certbot не прошёл: проверьте, что A-запись $DOMAIN указывает на этот сервер, и повторите certbot --nginx -d $DOMAIN"

echo "Готово: https://$DOMAIN   (банк: https://$DOMAIN/bank/docs)"
echo "Ключ модели и токен сброса — в /opt/daver/.env. После правки: systemctl restart daver-core"
