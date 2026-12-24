# TLS gateway that lets Modal render containers reach this host's Redis and
# PostgreSQL (docs/modal-render.md). stunnel with a pre-shared key: a client
# without MODAL_GATEWAY_PSK cannot complete the handshake, and nothing travels
# in the clear. Without the key the gateway stays closed.
FROM alpine:3.21
RUN apk add --no-cache stunnel
COPY entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh
EXPOSE 16379 15432
ENTRYPOINT ["/entrypoint.sh"]
