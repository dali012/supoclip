#!/bin/sh
# Starts the Modal database gateway (docs/modal-render.md).
set -eu

if [ -z "${MODAL_GATEWAY_PSK:-}" ]; then
  echo "modal-gateway: MODAL_GATEWAY_PSK is not set; the gateway stays closed."
  exec tail -f /dev/null
fi
if [ "${#MODAL_GATEWAY_PSK}" -lt 32 ]; then
  echo "modal-gateway: MODAL_GATEWAY_PSK must be at least 32 characters (openssl rand -hex 32)." >&2
  exit 1
fi

umask 077
mkdir -p /run/stunnel
printf 'supoclip:%s\n' "$MODAL_GATEWAY_PSK" > /run/stunnel/psk.txt

cat > /run/stunnel/stunnel.conf <<EOF
foreground = yes
pid =
debug = ${MODAL_GATEWAY_LOG_LEVEL:-notice}
sslVersion = TLSv1.2
ciphers = PSK
PSKsecrets = /run/stunnel/psk.txt
socket = l:TCP_NODELAY=1
socket = r:TCP_NODELAY=1

[redis]
accept = 0.0.0.0:16379
connect = ${MODAL_GATEWAY_REDIS_TARGET:-redis:6379}

[postgres]
accept = 0.0.0.0:15432
connect = ${MODAL_GATEWAY_POSTGRES_TARGET:-postgres:5432}
EOF

echo "modal-gateway: open on 16379 (Redis) and 15432 (PostgreSQL)."
exec stunnel /run/stunnel/stunnel.conf
