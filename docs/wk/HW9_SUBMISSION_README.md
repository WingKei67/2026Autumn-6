# Six Rings · FINM 33500 · HW 9

**The required run uses Trader 1.** Its shipped finale strategy receives no desk prints or NEWS in the prescribed 2,000-tick simulator. It placed zero orders and scored −1.0000. The supplementary event exercise and Trader 3 comparison are independent runs.

| Start here | Contents |
|---|---|
| [Team report](HW9_WRITEUP.md) | Strategy, tests, loss latch, mandatory results, supplementary fills and live attribution |
| [Evidence matrix](TRACEABILITY_MATRIX.md) | Grading requirements mapped to implementation and tests |
| [One-page run-book](RUNBOOK.pdf) | Connection loss and missing or stale books |
| [Git-flow record](GIT_FLOW.md) | Actual approvals, CI, release and hotfix status at capture time |
| [Extract verification](VERIFICATION.txt) | Offline results for the packaged code, coverage and metric checks |
| [Source manifest](PACKAGE_INFO.txt) | Exact Git revision, exported paths and exclusions |

The [repository](https://github.com/WingKei67/2026Autumn-6) contains all four seats. The ZIP includes one team report and preserves the code and evidence needed to reproduce it. Yiran Shao's guard, fakes, spread-gate feature and Trader 3 tests complement Yao Zhao's Trader 1 integration. The team report links to the original Trader 3 write-up.

## Reproduce in a fresh directory

Check the file manifest from the extracted folder before running anything. Install Python 3.11 dependencies once. The actual runs work offline. Leave live configuration and exchange credentials unset.

```bash
shasum -a 256 -c SHA256SUMS.txt --quiet
cd code
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt pytest-cov
export PYTHONPATH=engine:.
python -m pytest tests/ -q --cov=team --cov-report=term --cov-fail-under=70
python -m sim.session
make test
make sim
python scripts/hw9_integrated_run_wk.py
python scripts/hw9_events_wk.py
python scripts/hw9_mutation_check_wk.py tests/wk/test_hw9_wk.py tests/wk/test_runbook_wk.py
```

The required command rewrites `artifacts/wk/finale_*`. An extracted copy has no Git metadata, so its commit label changes. The event command prints JSON. The coverage report and clean verification refer to the shipped subset. Earlier files in `artifacts/wk/` record the original feature checks. The template's optional market-data, live-connect and missing-course-data checks can skip offline.

## Evidence locations under code/

- **Required** · `artifacts/wk/finale_summary.txt` contains the summary and P&L plot. The trade CSV is header-only. The equity CSV holds 2,001 values, including the close. `finale_metrics.md` and `finale_run.json` give the definitions and full precision.
- **Supplementary** · `artifacts/wk/supplementary_events.json` records Trader 1's local exchange orders and fills. `artifacts/finale_*` belongs to Trader 3.
- **Historical** · `docs/wk/FINALE_LIVE_trader1_20261206.md` and `docs/wk/evidence/` distinguish fill P&L from seat net worth. The held-out research summary at the package root includes source hashes.
- **Tests** · Original Trader 1 cases and 14 mutation results are in `artifacts/wk/hw9_trader1_tests.txt` and `artifacts/wk/mutation_check.txt`. The event regression runs twice as part of the release suite.
