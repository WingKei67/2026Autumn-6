#!/usr/bin/env bash
# Operator control for the finale bot (team/trader_finale_wk.py). Run from anywhere; it works in the repo root.
#
#   SEAT=<seat id> scripts/finale_ctl.sh start     # refuses if this seat (or any other trader bot) already runs
#   SEAT=<seat id> scripts/finale_ctl.sh status    # pid, kill state, risk state, venues, last log lines
#   SEAT=<seat id> scripts/finale_ctl.sh stop      # SIGINT (graceful: logs and tapes flushed), then TERM, then KILL
#   SEAT=<seat id> scripts/finale_ctl.sh kill      # stop new orders (latched)
#   SEAT=<seat id> scripts/finale_ctl.sh flatten   # stop new orders AND close what our fills opened (also upgrades a kill)
#   SEAT=<seat id> scripts/finale_ctl.sh rearm     # end a KILL-FILE kill (removes the file); trading resumes
#   SEAT=<seat id> scripts/finale_ctl.sh reset     # end ANY kill (also automatic ones: hard stop, reject rate)
#   scripts/finale_ctl.sh bots                     # every trader-bot process on this machine, with its seat
#
# Kill-switch semantics (team/risk.py, read every ~1 s and before every order):
#   sessions/KILL_<seat> appears        -> kill; "flatten" in the file at that moment -> also flatten.
#   KILL file rewritten while killed    -> NO effect (the bot does not re-read it): use `flatten` below, which
#                                          writes "flatten" and then touches RESET: reset + re-kill with flatten in
#                                          one pass of the risk loop (no trading window).
#   KILL file removed                   -> re-arms ONLY a kill that came from the KILL file.
#   sessions/RESET_<seat> appears       -> re-arms any kill (the bot deletes the RESET file); if the KILL file still
#                                          exists the bot kills again on the same pass.
#   automatic kills: session hard stop (-2 %), reject rate -> latched until RESET; primary disconnected 30 s ->
#                                          clears itself after 30 s stable.
# Offline test mode: FINALE_OFFLINE_URL=ws://127.0.0.1:<port> (no .env read, no token, localhost only).
set -euo pipefail
cd "$(dirname "$0")/.."
RUN=sessions
mkdir -p "$RUN"
PY=.venv/bin/python
PAT='-m (team\.trader_finale(_wk)?|team\.trader_w[0-9]+|team\.trader_[0-9]+|team\.trader_(wk|shipped)|team\.trader|team\.week[0-9]+_main|trader\.trader)( |$)'

seat_of() { ps -Eww -o command= -p "$1" 2>/dev/null | tr ' ' '\n' | sed -n 's/^TEAM_ID=//p' | head -1; }
bots() {
  for p in $(pgrep -f -- "$PAT" 2>/dev/null || true); do
    printf '%s\t%s\t%s\n' "$p" "$(seat_of "$p")" "$(ps -o command= -p "$p" | cut -c1-90)"
  done
}
need_seat() { : "${SEAT:?set SEAT=<seat id>}"; PIDF="$RUN/finale_${SEAT}.pid"; KILLF="$RUN/KILL_${SEAT}"; RESETF="$RUN/RESET_${SEAT}"; }
alive() { [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; }

cmd="${1:-status}"
case "$cmd" in
  bots)
    bots ;;
  start)
    need_seat
    if alive; then echo "REFUSED: seat $SEAT already runs as pid $(cat "$PIDF")"; exit 1; fi
    running="$(bots)"
    if [ -n "$running" ]; then
      echo "trader-bot processes on this machine:"; echo "$running"
      if echo "$running" | awk -F'\t' -v s="$SEAT" '$2 == s {f=1} END {exit !f}'; then
        echo "REFUSED: a process already trades seat $SEAT"; exit 1
      fi
      if [ "${ALLOW_OTHER_BOTS:-0}" != "1" ]; then
        echo "REFUSED: another trader bot is running (one bot per team in the finale). ALLOW_OTHER_BOTS=1 to override."
        exit 1
      fi
    fi
    [ -f "$KILLF" ] && echo "WARNING: $KILLF exists - the bot will start KILLED (no orders). '$0 rearm' to allow trading."
    set -a
    if [ -n "${FINALE_OFFLINE_URL:-}" ]; then
      case "$FINALE_OFFLINE_URL" in ws://127.0.0.1:*|ws://localhost:*) ;; *) echo "offline URL must be localhost"; exit 1;; esac
      EXCHANGE_URL="$FINALE_OFFLINE_URL"; ARENA_TOKEN=""; W8_VENUES="${W8_VENUES:-}"
    else
      [ -f .env ] || { echo "REFUSED: no .env (team token) in $(pwd)"; exit 1; }
      . ./.env
    fi
    PYTHONPATH=engine:.; TEAM_ID="$SEAT"
    set +a
    stamp=$(date +%Y%m%d_%H%M%S)
    LOG="$RUN/finale_console_${SEAT}_${stamp}.log"
    set -m                                     # job control: the background bot keeps a default SIGINT (graceful stop)
    nohup "$PY" -m team.trader_finale_wk >> "$LOG" 2>&1 &
    pid=$!
    set +m
    echo "$pid" > "$PIDF"
    nohup caffeinate -dimsu -w "$pid" >/dev/null 2>&1 &      # the Mac stays awake exactly as long as the bot lives
    sleep 4
    if kill -0 "$pid" 2>/dev/null; then
      echo "STARTED seat=$SEAT pid=$pid commit=$(git rev-parse --short HEAD) log=$LOG"
      grep -m1 "FINALE BOT" "$LOG" || true
    else
      echo "FAILED to start; last log lines:"; tail -20 "$LOG"; exit 1
    fi ;;
  stop)
    need_seat
    if ! alive; then echo "not running (no live pid for $SEAT)"; else
      pid=$(cat "$PIDF"); kill -INT "$pid"
      for _ in $(seq 1 30); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then echo "no exit after SIGINT; SIGTERM"; kill -TERM "$pid"; sleep 5; fi
      if kill -0 "$pid" 2>/dev/null; then echo "no exit after SIGTERM; SIGKILL"; kill -KILL "$pid"; sleep 1; fi
      echo "STOPPED pid=$pid (positions stay in the account)"
    fi
    left="$(bots | awk -F'\t' -v s="$SEAT" '$2 == s')"
    [ -z "$left" ] && echo "verified: no process trades seat $SEAT" || { echo "STILL RUNNING for $SEAT:"; echo "$left"; exit 1; } ;;
  status)
    need_seat
    if alive; then echo "RUNNING seat=$SEAT pid=$(cat "$PIDF")"; else echo "NOT RUNNING seat=$SEAT"; fi
    [ -f "$KILLF" ] && echo "KILL file present: $(head -c 80 "$KILLF")" || echo "KILL file: none"
    [ -f "$RESETF" ] && echo "RESET file pending" || true
    dec=$(ls -t "$RUN"/decisions_"${SEAT}"_*.jsonl 2>/dev/null | head -1 || true)
    if [ -n "$dec" ]; then
      grep '"kind": "state"' "$dec" | tail -1 | "$PY" -c 'import json,sys
l=sys.stdin.read().strip()
if l:
    s=json.loads(l); r=s.get("risk",{}); f=s.get("finale",{})
    print("state", s.get("t"), "| killed", r.get("killed"), r.get("reason") or "", "| reduce_only", r.get("reduce_only"),
          "| session_pnl", r.get("session_pnl"), "| venues up", {k: v.get("up") for k, v in (s.get("conn") or {}).items()},
          "| loop_alive", f.get("loop_alive"), "| sent desk/news", f.get("sent_desk"), f.get("sent_news"))'
    fi
    log=$(ls -t "$RUN"/finale_console_"${SEAT}"_*.log 2>/dev/null | head -1 || true)
    [ -n "$log" ] && grep -E "KILL SWITCH|CRITICAL|Traceback|VENUE .*(CONNECT|DISCONNECT)|FINALE BOT" "$log" | tail -6 || true
    echo "trader bots on this machine:"; bots ;;
  kill)
    need_seat
    if [ -f "$KILLF" ]; then echo "already killed (file present): $(cat "$KILLF")"; else echo "kill $(date +%T)" > "$KILLF"; echo "KILL written: $KILLF"; fi ;;
  flatten)
    need_seat
    echo "flatten $(date +%T)" > "$KILLF"
    touch "$RESETF"                            # reset + re-kill with flatten in one pass (no trading window)
    echo "FLATTEN written: $KILLF (+ RESET to apply it to a running kill)" ;;
  rearm)
    need_seat
    if [ -f "$KILLF" ]; then rm -f "$KILLF"; echo "KILL file removed: a kill-file kill re-arms within ~1 s"; else echo "no KILL file"; fi
    echo "(an automatic kill - hard stop, reject rate - stays latched: use 'reset' after you have checked why)" ;;
  reset)
    need_seat
    [ -f "$KILLF" ] && echo "note: KILL file still present - the bot will kill again; 'rearm' first if you want trading"
    touch "$RESETF"; echo "RESET written: $RESETF" ;;
  *)
    echo "usage: SEAT=<seat id> $0 start|stop|status|kill|flatten|rearm|reset   |   $0 bots"; exit 2 ;;
esac
