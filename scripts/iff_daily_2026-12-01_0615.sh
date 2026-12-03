#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# File:     scripts/iff_daily_2026-12-01_0615.sh
# Created:  2026-12-01 06:15 UTC
# Updated:  2026-12-01 11:40 UTC
# Project:  Investing For Your Future — daily YouTube channel engine
# Purpose:  Daily automation for hosts WITHOUT the in-app scheduler. On Render
#           the web app runs this itself (IFF_SCHEDULER=1) — don't use both.
#
# Cron example (weekdays 22:30 UTC = after the US close, final prices):
#   30 22 * * 1-5  /path/to/Youtube/scripts/iff_daily_2026-12-01_0615.sh >> /path/to/iff.log 2>&1
# Daily, incl. weekends (weekend picks book at Friday's close):
#   30 22 * * *    /path/to/Youtube/scripts/iff_daily_2026-12-01_0615.sh >> /path/to/iff.log 2>&1
#
# Env: ANTHROPIC_API_KEY for Claude scripts, IFF_DATA_DIR for the ledger location.
#      Upload/visibility/times are set in Investment Hub → Publishing.
# ──────────────────────────────────────────────────────────────────────────────
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"

echo "=== $(date -u '+%Y-%m-%d %H:%M UTC') Investing For Your Future daily run ==="
# One run per day (safe to call repeatedly): update → pick → render → scheduled upload,
# weekly review on the configured day, backup. Settings: Investment Hub → Publishing.
"$PY" -m iff daily
echo "=== done ==="
