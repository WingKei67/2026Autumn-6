# AlgoArena — student team Makefile
# The arena address and your token live in .env (created by make register).

-include .env
export

ARENA_URL ?= https://arena.example.edu
# The engine lives under engine/ — every target needs it importable.
export PYTHONPATH := engine:.
# The season's week scenarios ship under season/ so the simulator runs offline.
export SEASON_DIR := season
export SEASON_PERSIST := false

install:
	pip install -r requirements.txt

register:
	python scripts/create_team.py --remote $(ARENA_URL)

# Prove your connection end-to-end (registration code needed: CODE=...)
test-remote:
	python scripts/test_remote.py --arena $(ARENA_URL) --code $(CODE)

# Run a bot seat: make trader BOT=<id>  — TEAM_ID=<id> works too.
TEAM_ID ?= $(BOT)

# The bot to run. One file per seat: TRADER_MODULE=team.trader_<N> (seat 3: team.trader_3 = the shipped finale bot; seat 4: team.trader_4 = team/seat4/).
# The default stays the finale bot as it ran. Older weeks: make trader TRADER_MODULE=team.trader_w10
TRADER_MODULE ?= team.trader_finale

trader:
	TEAM_ID=$(TEAM_ID) python -m $(TRADER_MODULE)

broker:
	TEAM_ID=$(TEAM_ID) python -m team.broker

exchange:
	python -m exchange.server

sim:
	python tests/sim_session.py

# Simulate a graded week offline against the house bots: make season WEEK=3
WEEK ?= 1
season:
	python scripts/season_sim.py --weeks $(WEEK)

# Replay a recorded block as a local exchange: make replay FILE=sessions/<file>
replay:
	python scripts/replay_session.py $(FILE) --speed 5

test:
	pytest tests/ -q

# ── Phase 5 finale ───────────────────────────────────────────────────────────
# The finale bot (desk tells, NEWS, ARENA-10 flat) on a seat:  make finale-wk BOT=<seat id>
finale-wk:
	TEAM_ID=$(TEAM_ID) python -m team.trader_finale_wk

# Course data for the finale research (not in git): WEEK9_HISTORY=<dir>/week09_history HEADLINES=<csv>
WEEK9_HISTORY ?= ../phase5_data/week09_history
HEADLINES ?= ../phase5_data/finale_headlines_practice.csv

# Re-fit the desk-tell rule and the news model from the course data (writes team/models/*.json)
finale-wk-research:
	python research/phase5/desk_tells.py $(WEEK9_HISTORY)
	python research/phase5/news_sentiment.py $(HEADLINES)

# The real bot on 60 held-out week-9 sessions + held-out headlines, no exchange
finale-wk-replay:
	python research/phase5/replay_finale.py $(WEEK9_HISTORY) $(HEADLINES) --sessions 140-199

# The finale bot as its own process on a LOCAL exchange (desk stand-in, NEWS, reconnect + kill drills)
finale-wk-rehearsal:
	python scripts/finale_rehearsal.py --history $(WEEK9_HISTORY) --headlines $(HEADLINES) --minutes 6

# ── Phase 5 recorded demo (strictly localhost; never the hosted arena) ───────────
# Terminal 1:  make demo-wk          (exchange x2, broker, desk stand-ins, NEWS, the real FinaleBot; ~9 min)
# Terminal 2:  make demo-wk-monitor  (the read-only dashboard on the demo's files)
DEMO_MINUTES ?= 8
DEMO_OUT ?= demo/out/latest
demo-wk:
	rm -rf $(DEMO_OUT) && mkdir -p $(DEMO_OUT)
	python scripts/finale_e2e.py --history $(WEEK9_HISTORY) --headlines $(HEADLINES) \
		--minutes $(DEMO_MINUTES) --news-every 15 --port 8931 --team demo_finale --seed 7 \
		--timeline --kill-flatten --out $(DEMO_OUT) 2>&1 | tee $(DEMO_OUT)/timeline.txt | \
		grep -E "^[0-9:]{8} (DRIVER|BOT START|EVENT|NEWS|DESK|EXIT|FILL|REJECT|RISK BLOCK|STATUS)|^[ {}\"]"

demo-wk-monitor:
	python scripts/finale_monitor.py --dir $(DEMO_OUT) --team demo_finale --every 2

# Seat 2 (trader_2) demo: the same local simulation, running team.trader_2 (no kill file: drill skipped)
# Terminal 1:  make demo-t2        (venues, broker, desk stand-ins, NEWS, flash crash; DEMO_MINUTES long)
# Terminal 2:  make demo-t2-log    (seat 2's own log: connect, tells, news, fills, halts, positions)
DEMO_T2_OUT ?= demo/out/t2
demo-t2:
	rm -rf $(DEMO_T2_OUT) && mkdir -p $(DEMO_T2_OUT)
	python scripts/finale_e2e.py --history $(WEEK9_HISTORY) --headlines $(HEADLINES) \
		--minutes $(DEMO_MINUTES) --news-every 15 --port 8941 --team demo_t2 --seed 7 \
		--bot team.trader_2 --bot-env TICK_INTERVAL=0.25 --no-kill-drill --out $(DEMO_T2_OUT) 2>&1 | \
		tee $(DEMO_T2_OUT)/timeline.txt | grep -E "^[0-9:]{8} DRIVER"

demo-t2-log:
	python scripts/seat2_demo_log.py $(DEMO_T2_OUT)/bot.log


# ── Offline install. Plain `make install` needs PyPI; offline it needs a PREBUILT, platform-compatible wheelhouse ──
# Once, on a machine with network and the SAME OS / CPU / Python version as the offline one:  make wheelhouse
# Then offline, from a clean clone:  make install-offline WHEELHOUSE=<that dir>  (pip never contacts an index)
# A machine with neither network nor such a wheelhouse cannot install the requirements; make test / make sim then fail.
WHEELHOUSE ?= wheelhouse
wheelhouse:
	pip wheel -r requirements.txt -w $(WHEELHOUSE)

install-offline:
	pip install --no-index --find-links $(WHEELHOUSE) -r requirements.txt

.PHONY: install install-offline wheelhouse register trader broker exchange sim season replay test finale-wk finale-wk-research finale-wk-replay finale-wk-rehearsal demo-wk demo-wk-monitor demo-t2 demo-t2-log
