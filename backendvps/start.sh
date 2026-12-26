#!/usr/bin/env sh
set -eu
mkdir -p backend/data
exec uvicorn backend.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1
