#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# File:     scripts/iff_daily_2026-12-01_0615.sh
# Created:  2026-12-01 06:15 UTC
# Updated:  2026-12-01 06:15 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Daily automation: auto-update all portfolios, produce today's
#           episode from the pick queue, weekly review on Fridays, backup.
#
# Cron example (weekdays 22:30 UTC = after the US close, final prices):
#   30 22 * * 1-5  /path/to/Youtube/scripts/iff_daily_2026-12-01_0615.sh >> /path/to/iff.log 2>&1
# Daily, incl. weekends (weekend picks book at Friday's close):
#   30 22 * * *    /path/to/Youtube/scripts/iff_daily_2026-12-01_0615.sh >> /path/to/iff.log 2>&1
#
# Env: IFF_PUBLISH=1 to upload, IFF_PRIVACY=private|unlisted|public,
#      ANTHROPIC_API_KEY for Claude scripts, IFF_DB_PATH for the ledger location.
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
PUB=()
[ "${IFF_PUBLISH:-0}" = "1" ] && PUB=(--publish --privacy "${IFF_PRIVACY:-private}")

echo "=== $(date -u '+%Y-%m-%d %H:%M UTC') Investing For Your Future daily run ==="
"$PY" -m iff queue run "${PUB[@]}"       # includes the auto-update (mark)
"$PY" -m iff mark                        # re-mark so the new pick is priced in the NAV row
if [ "$(date -u +%u)" = "5" ]; then
  "$PY" -m iff weekly "${PUB[@]}"
fi
"$PY" -m iff export
echo "=== done ==="
