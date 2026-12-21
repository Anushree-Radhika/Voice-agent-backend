#!/usr/bin/env bash
# Starts the FastAPI backend, loading the project's Neon credentials when present.
set -euo pipefail
cd "$(dirname "$0")"
if [ -f ../.env.development.local ]; then
  set -a
  . ../.env.development.local
  set +a
fi
if [ ! -x .venv/bin/python ]; then
  uv venv .venv -q
  uv pip install -q --python .venv/bin/python -r requirements.txt
fi
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${BACKEND_PORT:-8000}" --reload
