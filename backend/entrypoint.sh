#!/bin/sh
set -eu

CERT=/certs/cert.pem
KEY=/certs/key.pem
PUBLIC_HOST="${PUBLIC_HOST:-127.0.0.1}"

mkdir -p /certs /data/oss

if [ ! -f "$CERT" ] || [ ! -f "$KEY" ]; then
    echo "[entrypoint] generating self-signed TLS certificate for $PUBLIC_HOST"
    SAN="DNS:api.v2.gdxp.com,DNS:push.gdxp.com,DNS:*.gdxp.com,DNS:*.oss-eu-central-1.aliyuncs.com,DNS:*.oss-eu-west-1.aliyuncs.com,DNS:*.oss-cn-shenzhen.aliyuncs.com,DNS:aiwit.local,DNS:*.aiwit.local,DNS:oss.local,DNS:*.oss.local,IP:127.0.0.1"
    case "$PUBLIC_HOST" in
        *[!0-9.]*) SAN="$SAN,DNS:$PUBLIC_HOST" ;;
        *)         SAN="$SAN,IP:$PUBLIC_HOST" ;;
    esac
    openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 3650 \
        -subj "/CN=api.v2.gdxp.com" \
        -addext "subjectAltName=$SAN" \
        -keyout "$KEY" -out "$CERT" >/dev/null 2>&1
    chmod 600 "$KEY"
fi

exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers
