#!/bin/bash
# VAX DCA Screener — first-time setup
set -e

echo "=== VAX DCA Screener Setup ==="

# Check Python
if ! command -v python3 &>/dev/null; then
  echo "ERROR: python3 not found. Install Python 3.9+ first."
  exit 1
fi
echo "Python: $(python3 --version)"

# Create virtual environment
if [ ! -d ".venv" ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi

source .venv/bin/activate

echo "Installing dependencies..."
pip install -q --upgrade pip
pip install -q -r requirements.txt

# Copy .env if it doesn't exist
if [ ! -f ".env" ]; then
  cp .env.example .env
  echo ""
  echo "============================================"
  echo "  .env created from .env.example"
  echo "  Edit .env to add your email credentials."
  echo "  Then run:  ./run.sh"
  echo "============================================"
else
  echo ".env already exists — skipping."
fi

echo ""
echo "Setup complete! Run ./run.sh to start the app."
