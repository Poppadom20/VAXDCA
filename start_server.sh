#!/bin/bash
# Auto-restarting wrapper for the VAX screener server.
# Uvicorn is restarted automatically whenever it exits for any reason.
DIR="$(cd "$(dirname "$0")" && pwd)"
UVICORN="$DIR/.venv/bin/uvicorn"

while true; do
    "$UVICORN" main:app \
        --host 0.0.0.0 \
        --port 8001 \
        --reload \
        --app-dir "$DIR" \
        --log-level info
    echo "[vax] server exited — restarting in 3 s…" >&2
    sleep 3
done
