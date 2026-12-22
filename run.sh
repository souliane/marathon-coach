#!/usr/bin/env bash
# Usage: COACH_PASSWORD=<your own passphrase, 16 characters or more> ANTHROPIC_API_KEY=... ./run.sh
cd "$(dirname "$0")"
[ -d .venv ] || python3.15 -m venv .venv
. .venv/bin/activate && pip install -q -r requirements.txt
exec uvicorn app.main:app --host "${HOST:-127.0.0.1}" --port "${PORT:-8000}" --timeout-graceful-shutdown 8
