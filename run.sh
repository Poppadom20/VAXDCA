#!/bin/bash
# Start the VAX DCA Screener
cd "$(dirname "$0")"
source .venv/bin/activate 2>/dev/null || true
echo "Starting VAX DCA Screener at http://localhost:8000"
open http://localhost:8000 2>/dev/null &
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
