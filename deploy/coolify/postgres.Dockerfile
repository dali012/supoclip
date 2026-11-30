FROM postgres:15-alpine

# Remove the affected Go binary entirely; no compatibility symlink is needed.
# Fail if upstream changes the privilege-drop command we expect to patch.
RUN set -eux; \
    apk add --no-cache 'su-exec=0.3-r0'; \
    grep -F 'exec gosu postgres' /usr/local/bin/docker-entrypoint.sh; \
    sed -i 's/exec gosu postgres/exec su-exec postgres/g' /usr/local/bin/docker-entrypoint.sh; \
    ! grep -w gosu /usr/local/bin/docker-entrypoint.sh; \
    rm -f /usr/local/bin/gosu /usr/local/bin/su-exec; \
    test ! -e /usr/local/bin/gosu; \
    test ! -L /usr/local/bin/gosu; \
    test "$(su-exec postgres id -u)" = "$(id -u postgres)"
COPY init.sql /docker-entrypoint-initdb.d/10-supoclip.sql
