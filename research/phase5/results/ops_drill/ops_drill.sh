#!/usr/bin/env bash
set -u
C=/private/tmp/claude-501/s/636795749690/scratchpad/clean_clone
T=/private/tmp/claude-501/s/636795749690/scratchpad/ops
cd "$C" && source .venv/bin/activate
echo "release: $(git describe --tags) $(git rev-parse --short HEAD)"
export PYTHONPATH=engine:.
start_exchange() { EXCHANGE_PORT=8941 SESSION_AUTOOPEN=true GAME_WEEK=10 SEASON_DIR=season SEASON_PERSIST=false MARKOUT=false SESSIONS_DIR=$T/exch python -m exchange.server >> $T/exch.log 2>&1 & EX=$!; sleep 4; }
start_exchange
export FINALE_OFFLINE_URL=ws://127.0.0.1:8941 SEAT=ctl_test
LOGF() { ls -t sessions/finale_console_ctl_test_*.log | head -1; }
echo "== 1 start while another trader bot runs (expect REFUSED)"; scripts/finale_ctl.sh start; echo "exit $?"
echo "== 2 start with ALLOW_OTHER_BOTS=1"; ALLOW_OTHER_BOTS=1 scripts/finale_ctl.sh start; echo "exit $?"
echo "== 3 duplicate start (expect REFUSED)"; ALLOW_OTHER_BOTS=1 scripts/finale_ctl.sh start; echo "exit $?"
sleep 8; echo "== 4 status"; scripts/finale_ctl.sh status
echo "== 5 kill"; scripts/finale_ctl.sh kill; sleep 3; grep "KILL SWITCH" "$(LOGF)" | tail -2
echo "== 6 rewrite the KILL file with 'flatten' (expect NO new kill line)"; echo flatten > sessions/KILL_ctl_test; sleep 3; echo "KILL SWITCH ON lines: $(grep -c 'KILL SWITCH ON' "$(LOGF)")"
echo "== 7 ctl flatten (expect OFF via reset file, then ON with flatten)"; scripts/finale_ctl.sh flatten; sleep 3; grep "KILL SWITCH" "$(LOGF)" | tail -3; ls sessions/RESET_ctl_test 2>/dev/null || echo "RESET file consumed by the bot"
echo "== 8 rearm (expect OFF: kill file removed)"; scripts/finale_ctl.sh rearm; sleep 3; grep "KILL SWITCH" "$(LOGF)" | tail -1
echo "== 9 exchange outage 40 s (expect automatic kill, clears when stable)"; kill $EX; sleep 40
grep "KILL SWITCH ON" "$(LOGF)" | tail -1
echo "-- rearm during an automatic kill (no KILL file: expect nothing to change)"; scripts/finale_ctl.sh rearm
start_exchange; sleep 40; grep "KILL SWITCH" "$(LOGF)" | tail -2
echo "== 10 stop (graceful)"; PID=$(cat sessions/finale_ctl_test.pid); scripts/finale_ctl.sh stop; echo "exit $?"
grep -E "Trader stopped|Traceback" "$(LOGF)" | tail -2; tail -c 300 "$(ls -t sessions/decisions_ctl_test_*.jsonl | head -1)" | tail -1 | cut -c1-120
echo "caffeinate for pid $PID still running: $(pgrep -f "caffeinate -dimsu -w $PID" || echo none)"
echo "== 11 restart, then stop"; ALLOW_OTHER_BOTS=1 scripts/finale_ctl.sh start; sleep 6; scripts/finale_ctl.sh stop; echo "exit $?"
echo "== 12 leftovers"; scripts/finale_ctl.sh bots | grep ctl_test || echo "no ctl_test process"; pgrep -fl "caffeinate -dimsu -w" || echo "no caffeinate left"
kill $EX; echo done
