#!/usr/bin/env bash
# Shopping Hub container entrypoint.
#
# Responsibilities, in order:
#   1. seed /config on first run so the YAML files are editable from the host
#   2. match the container user to Unraid's PUID/PGID so appdata stays writable
#   3. drop privileges and exec the requested mode
set -euo pipefail

# Settings were called SOURCEHUB_* before the app was renamed; those still work.
# Order: new name, old name, image default. See shoppinghub/envnames.py.
CONFIG_DIR="${SHOPPINGHUB_CONFIG_DIR:-${SOURCEHUB_CONFIG_DIR:-${SHOPPINGHUB_IMAGE_CONFIG_DIR:-/config}}}"
PUID="${PUID:-99}"
PGID="${PGID:-100}"

log() { printf '[shopping-hub] %s\n' "$*"; }

umask "${UMASK:-022}"

# --- 1. seed config ---------------------------------------------------------
mkdir -p "$CONFIG_DIR"/{db,media,browser_profile,fixtures}

for f in config.yaml providers.yaml duty.yaml freight.yaml; do
    if [ ! -f "$CONFIG_DIR/$f" ]; then
        cp "/defaults/$f" "$CONFIG_DIR/$f"
        log "seeded $f into $CONFIG_DIR (edit it there; the image copy is ignored)"
    fi
done

# An .env is optional -- every setting also works as a plain container variable,
# which is how Unraid prefers to pass them. It exists for people who would rather
# keep secrets in a file than in the container template.
if [ ! -f "$CONFIG_DIR/.env" ]; then
    cat > "$CONFIG_DIR/.env" <<'EOF'
# Optional. Anything set here is also settable as a container variable in Unraid,
# and the container variable wins. Useful for keeping API keys out of the template.
# TRANSLATE_PROVIDER=claude
# ANTHROPIC_API_KEY=
# EBAY_CLIENT_ID=
# EBAY_CLIENT_SECRET=
# AUTH_USERNAME=aon0829
# TRUSTED_PROXIES=
# SHOPPINGHUB_PROXY=
EOF
    log "created $CONFIG_DIR/.env (optional; container variables override it)"
fi

# --- 2. permissions ---------------------------------------------------------
# Unraid runs shares as nobody:users (99:100). Creating a matching user inside the
# container means files written to appdata stay editable from the host, which is
# the single most common cause of "permission denied" in a first-run Unraid app.
if [ "$(id -u)" = "0" ]; then
    if ! getent group "$PGID" >/dev/null 2>&1; then
        groupadd -g "$PGID" shopping-hub
    fi
    if ! getent passwd "$PUID" >/dev/null 2>&1; then
        useradd -u "$PUID" -g "$PGID" -d /app -s /bin/bash shopping-hub
    fi
    RUN_AS="$(getent passwd "$PUID" | cut -d: -f1)"

    # Only the app's own directories -- never a recursive chown of a user's whole
    # share, which on a large media library would take minutes and surprise them.
    chown -R "$PUID:$PGID" "$CONFIG_DIR" 2>/dev/null || \
        log "WARNING: could not chown $CONFIG_DIR; check the share's permissions"
    chown -R "$PUID:$PGID" /app 2>/dev/null || true

    log "running as ${RUN_AS} (${PUID}:${PGID}), TZ=${TZ:-Etc/UTC}"
    exec setpriv --reuid "$PUID" --regid "$PGID" --init-groups "$0" "$@"
fi

# --- 3. run -----------------------------------------------------------------
cd /app
# After seeding, so a setting in $CONFIG_DIR/.env counts too.
SETTINGS="$(python -m shoppinghub.envnames)"
eval "$SETTINGS"
MODE="${MODE:-serve}"
PORT="${PORT:-8000}"
python -m shoppinghub.cli init-db

case "$MODE" in
    serve)
        # Web UI plus the crawl scheduler in one process, which is what a single
        # container wants. Set SHOPPINGHUB_MODE=web to run the UI alone.
        log "mode=serve (web UI + scheduler) on port ${PORT}"
        exec python -m shoppinghub.cli serve --host 0.0.0.0 --port "$PORT" --with-scheduler
        ;;
    web)
        log "mode=web (UI only, no scheduled crawling) on port ${PORT}"
        exec python -m shoppinghub.cli serve --host 0.0.0.0 --port "$PORT"
        ;;
    schedule)
        log "mode=schedule (crawler only, no web UI)"
        exec python -m shoppinghub.cli schedule
        ;;
    crawl)
        log "mode=crawl (one sweep, then exit)"
        exec python -m shoppinghub.cli crawl ${CRAWL_ARGS:-}
        ;;
    shell)
        exec /bin/bash
        ;;
    *)
        # Anything else is treated as CLI arguments, so the same image can run
        # one-off commands: `docker run ... shopping-hub selftest --site dhgate`.
        log "running: shoppinghub.cli $MODE $*"
        exec python -m shoppinghub.cli $MODE "$@"
        ;;
esac
