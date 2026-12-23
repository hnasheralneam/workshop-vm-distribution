#!/usr/bin/env bash

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GUNICORN="$APP_ROOT/venv/bin/gunicorn"

if [[ ! -x "$GUNICORN" ]]; then
    echo "error: $GUNICORN not found." >&2
    echo "set up the venv first:  cd '$APP_ROOT' && python3 -m venv venv && venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi


threads="${GUNICORN_THREADS:-32}"

cd "$APP_ROOT"
# Longer than a proxy or tunnel keeps idle connections (cloudflared: 90s), so it
# never reuses one that gunicorn is just closing.
exec "$GUNICORN" -w 1 --threads "$threads" --keep-alive 120 -b "0.0.0.0:${PORT:-5000}" server:app
