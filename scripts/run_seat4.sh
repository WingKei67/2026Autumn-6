#!/usr/bin/env bash
# Seat 4's finale bot with the settings it ran live (2026-12-06 make-up block).
# Starts before the window, survives the whole block: caffeinate keeps the Mac awake,
# automatic kill-switch trips clear after 120 s, 1-share signal orders pass the soft stop.
set -euo pipefail
cd "$(dirname "$0")/.."
export TEAM_ID="${TEAM_ID:-6_rings_trader_4}"
export TICK_INTERVAL="${TICK_INTERVAL:-0.1}" SEAT_POSITION_CAP="${SEAT_POSITION_CAP:-300}"
export RISK_AUTO_TRIP_COOLDOWN_S="${RISK_AUTO_TRIP_COOLDOWN_S:-120}" RISK_PROBE_NOTIONAL="${RISK_PROBE_NOTIONAL:-1500}"
export PYTHONPATH="engine:.${PYTHONPATH:+:$PYTHONPATH}"
PY="${PYTHON:-.venv/bin/python}"; [ -x "$PY" ] || PY=python
echo "seat 4 finale bot: $TEAM_ID · tick ${TICK_INTERVAL}s · log → logs/${TEAM_ID}_<time>.log"
if command -v caffeinate >/dev/null; then exec caffeinate -dis "$PY" -m team.trader_4; else exec "$PY" -m team.trader_4; fi
