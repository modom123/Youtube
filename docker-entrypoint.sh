#!/bin/sh
# ──────────────────────────────────────────────────────────────────────────────
# File:     docker-entrypoint.sh
# Created:  2026-12-01 22:15 UTC
# Updated:  2026-12-01 22:15 UTC
# Project:  Social Optimize / Investing For Your Future
# Purpose:  Make the persistent data volume writable, then run the app as the
#           unprivileged `appuser`.
#
# Railway (and some other hosts) mount volumes owned by root. The app runs as
# appuser (uid 1000), so without this step every write to /data fails. The
# container starts as root, fixes ownership of $DATA_DIR once, then drops to
# appuser with setpriv (part of util-linux, present in the Debian base image).
# If started as a non-root user already (e.g. a host that forces a uid), it
# just runs the command.
# ──────────────────────────────────────────────────────────────────────────────
set -e

DATA="${DATA_DIR:-/data}"
APP_USER="appuser"

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA"
    # Only walk the whole tree when ownership is actually wrong (large volumes).
    if [ "$(stat -c %u "$DATA")" != "$(id -u "$APP_USER")" ]; then
        echo "[entrypoint] fixing ownership of $DATA for $APP_USER"
        chown -R "$APP_USER:$APP_USER" "$DATA" || echo "[entrypoint] warning: chown $DATA failed"
    fi
    if command -v setpriv >/dev/null 2>&1; then
        exec env HOME="/home/$APP_USER" \
            setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups "$@"
    fi
    echo "[entrypoint] warning: setpriv not found — running as root"
fi

exec "$@"
