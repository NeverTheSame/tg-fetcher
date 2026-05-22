#!/usr/bin/env bash
# Run the tg-fetcher UI locally. Reads DATABASE_URL from env (or ../.env).
set -euo pipefail
cd "$(dirname "$0")"
if [[ -f ../.env && -z "${DATABASE_URL:-}" ]]; then
  set -a; source ../.env; set +a
fi
exec python3 app.py "$@"
