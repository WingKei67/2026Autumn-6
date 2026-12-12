# HW 9: CI/CD, testing and the season-finale integration (Six Rings, seat 6_rings_trader_1)

This package is trader_1's finale bot shipped as HW 9 asks: tests, a guard at the top of `on_tick`, CI, one integrated offline run measured risk-adjusted, a run-book, and the team's Git-flow evidence. Repository: https://github.com/WingKei67/2026Autumn-6. The code is branch `feature/wk-hw9`; `PACKAGE_INFO.txt` gives the exact commit.

| Read first | What it is |
|---|---|
| `HW9_WRITEUP.md` | The short write-up, by grading part (tests 3, kill switch 2, CI and Git flow 2, integrated run 2, run-book 1) |
| `TRACEABILITY_MATRIX.md` | Each requirement → code `file:line` → test or evidence → result |
| `RUNBOOK.md` / `RUNBOOK.pdf` | One page: "disconnected" and "book gone / stale price" |
| `HELDOUT_SUMMARY.json` | The held-out research numbers the write-up cites, with each source file's SHA-256 |
| `code/` | The committed tree (`git archive`), minus files HW 9 does not need (listed in `PACKAGE_INFO.txt`) |

| Evidence, in `code/` | File |
|---|---|
| Bot, guard, risk layer | `team/trader_shipped_wk.py`; `team/trader_finale_wk.py`, `team/finale_wk.py`, `team/models/*.json` (unchanged); `team/kill_switch.py`, `team/risk.py` |
| Tests | `tests/wk/test_hw9_wk.py`, `tests/wk/test_runbook_wk.py`, `tests/wk/test_hw9_metrics_wk.py`, `tests/test_finale_wk.py`, `tests/fakes.py` |
| CI config, requirements | `.github/workflows/checks.yml`, `requirements.txt`, `Makefile` |
| CI on GitHub, coverage | `artifacts/wk/gitflow/ci_runs.txt` (develop run 48946441321: green, 76.82 %); `docs/hw9_ci_green.png` |
| Local runs of every CI step on this commit | `artifacts/wk/ci_local_pytest_cov.txt` (coverage report), `ci_local_smoke.txt`, `make_test.txt`, `make_sim.txt`, `ci_local_ruff.txt` |
| Do the tests constrain behaviour? | `artifacts/wk/mutation_check.txt` (14 of 14 deliberate breaks caught) |
| Integrated run | `artifacts/wk/finale_summary.txt` (summary, P&L plot, configuration, commit), `finale_session.csv`, `finale_equity.csv`, `finale_metrics.md`, `finale_run.json` |
| Git flow | `artifacts/wk/gitflow/`: `branch_protection.txt`, `pr2.txt`, `pr5.txt`, `ci_runs.txt`, `git_tag_n1.txt`, `git_log_graph_all.txt`; `CHANGELOG.md` |
| Live record (Dec 6) | `docs/wk/FINALE_LIVE_trader1_20261206.md`, `docs/wk/evidence/` |

## Reproduce (offline after the install; Python 3.11)

```bash
cd code
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt pytest-cov
PYTHONPATH=engine:. python -m pytest tests/ -q --cov=team --cov-report=term --cov-fail-under=70   # CI step 2
PYTHONPATH=engine:. python -m sim.session                                                          # CI step 3: smoke
make test && make sim                                                                              # CI step 4
PYTHONPATH=engine:. python -m pytest tests/wk/test_hw9_wk.py tests/wk/test_runbook_wk.py tests/wk/test_hw9_metrics_wk.py tests/test_finale_wk.py -v
PYTHONPATH=engine:. python scripts/hw9_integrated_run_wk.py          # rewrites artifacts/wk/finale_* (only the CSV timestamps change)
PYTHONPATH=engine:. python scripts/hw9_mutation_check_wk.py tests/wk/test_hw9_wk.py tests/wk/test_runbook_wk.py
```

The bot, live: `make trader TRADER_MODULE=team.trader_shipped_wk BOT=6_rings_trader_1`.

## Results (verified from a clean extract of this ZIP, external network blocked)

| Check | Result |
|---|---|
| `pytest tests/ --cov=team --cov-fail-under=70` | 1,167 passed, 3 skipped, 0 failed; coverage 76.93 % |
| trader_1's HW 9 + finale tests | 141 passed |
| `python -m sim.session`, `make test`, `make sim`, `ruff`, bot imports | all pass |
| `scripts/hw9_integrated_run_wk.py` | Same table as committed: score −1.0000, 0 fills, fees reconcile; `finale_equity.csv` is byte-identical |
| `scripts/hw9_mutation_check_wk.py` | 14 of 14 breaks caught |

`VERIFICATION.txt` has the commands and their output.

## Status and what is still open

* Every item in the matrix is PASS except two Git-flow items, which are **not done**: the `v1.1.0` release tag with its CHANGELOG line, and a hotfix branched from `main`, tagged as a PATCH and merged back into `develop`.
* They need pushes, two approvals per PR (rules on `main` and `develop`) and tag pushes by the repository owner. The steps below were dry-run in a scratch clone: the release merges into `main` without conflicts. Nothing in them changes the bot.

```bash
# 0. (optional, recommended) trader_1's HW 9 into develop
git push -u origin feature/wk-hw9 && gh pr create --base develop --head feature/wk-hw9 --fill   # 2 approvals, green CI, merge
# 1. release 1.1.0
git fetch origin && git switch -c release/1.1.0 origin/develop
#    CHANGELOG.md: "## [Unreleased]" -> "## [1.1.0] - 2026-12-12", and a new empty "## [Unreleased]" above it
git commit -am "release: 1.1.0"
git merge -s ours origin/main -m "Merge main into release/1.1.0 (main's Oct 24 template commit fc80668 is superseded by develop)"
git push -u origin release/1.1.0 && gh pr create --base main --head release/1.1.0 --title "Release 1.1.0" --fill
#    2 approvals, green CI, merge on GitHub (merge commit), then:
git fetch origin && git tag -a v1.1.0 origin/main -m "v1.1.0: finale bots shipped behind kill switches (HW 9)" && git push origin v1.1.0
# 2. hotfix 1.1.1 from main (proposed fix: .gitignore covers a .venv/venv SYMLINK, not only a directory)
git switch -c hotfix/1.1.1 origin/main
printf '.venv\nvenv\n' >> .gitignore      # + CHANGELOG "## [1.1.1] - 2026-12-12 / ### Fixed"
git commit -am "fix: ignore .venv / venv symlinks, not only directories"
git push -u origin hotfix/1.1.1 && gh pr create --base main --head hotfix/1.1.1 --fill   # 2 approvals, merge
git fetch origin && git tag -a v1.1.1 origin/main -m "v1.1.1: hotfix" && git push origin v1.1.1
gh pr create --base develop --head hotfix/1.1.1 --title "Merge hotfix 1.1.1 back into develop" --fill   # 2 approvals, merge
# 3. re-capture the evidence and rebuild this package
git tag -n1 ; git log --graph --oneline --decorate --all
```

* **HW 9 is one submission per team.** Canvas shows a provisional 10 / 10 with nothing submitted, due Sat Dec 12, 11:59 pm CT. Agree with the team on which package goes in: a later group submission replaces an earlier one.
