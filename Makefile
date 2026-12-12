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

.PHONY: install register trader broker exchange sim season replay test
