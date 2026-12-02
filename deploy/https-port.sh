#!/usr/bin/env bash
# Давер по HTTPS на отдельном порту, когда 443 занят чем-то другим (например, VPN).
# Запуск: sudo bash deploy/https-port.sh daver.1-2-3-4.sslip.io 8443
# Порт 443 и чужие конфиги не трогает. Порт 80 нужен только для получения сертификата.
set -euo pipefail
DOMAIN="${1:?укажите домен: sudo bash deploy/https-port.sh daver.1-2-3-4.sslip.io 8443}"
PORT="${2:-8443}"
CONF=/etc/nginx/sites-available/daver
ACME=/var/www/daver-acme

owner() { { ss -ltnp "sport = :$1" 2>/dev/null | grep -o 'users:(("[^"]*' | head -1 | cut -d'"' -f2; } || true; }
for p in 80 "$PORT"; do
  who="$(owner "$p")"
  if [ -n "$who" ] && [ "$who" != "nginx" ]; then
    echo "Порт $p занят программой «$who». Выберите другой порт: sudo bash $0 $DOMAIN 9443"; exit 1
  fi
done
echo "Порт 443 сейчас у: $(owner 443 || true) — его не трогаем."

mkdir -p "$ACME"
proxy='
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;'
bank='
    location = /bank/docs         { proxy_pass http://127.0.0.1:8001/docs; }
    location = /bank/openapi.json { proxy_pass http://127.0.0.1:8001/openapi.json; }
    location /bank/               { return 404; }'

# 1. Временно: порт 80 отдаёт проверку Let's Encrypt и сам сайт
cat > "$CONF" <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    location /.well-known/acme-challenge/ { root $ACME; }
    location / {$proxy
    }$bank
}
EOF
ln -sf "$CONF" /etc/nginx/sites-enabled/daver
nginx -t && systemctl reload nginx

# 2. Сертификат без правки конфигов nginx
certbot certonly --webroot -w "$ACME" -d "$DOMAIN" --non-interactive --agree-tos \
  --register-unsafely-without-email --keep-until-expiring

# 3. Сайт по HTTPS на $PORT, с 80 — перенаправление туда
LIVE="/etc/letsencrypt/live/$DOMAIN"
cat > "$CONF" <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    location /.well-known/acme-challenge/ { root $ACME; }
    location / { return 301 https://\$host:$PORT\$request_uri; }
}
server {
    listen $PORT ssl;
    http2 on;
    server_name $DOMAIN;
    ssl_certificate     $LIVE/fullchain.pem;
    ssl_certificate_key $LIVE/privkey.pem;
    location / {$proxy
    }$bank
}
EOF
if ! nginx -t 2>/dev/null; then
  sed -i '/http2 on;/d' "$CONF"     # старый nginx без директивы http2
fi
nginx -t && systemctl reload nginx

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp >/dev/null
  ufw allow "$PORT"/tcp >/dev/null
fi

echo
echo "Готово: https://$DOMAIN:$PORT"
echo "Если с телефона не открывается — откройте входящий TCP $PORT в панели хостинга."
