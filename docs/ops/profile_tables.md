# Profiling output (scripts/profile_hot_path.py, --repeat 5, median run)

```
PYTHONPATH=engine:. python scripts/profile_hot_path.py <course>/session_week07_20261113_214028_market.jsonl.gz --taker 0.02 --bot team.trader_w9 --bot team.trader_w10 --repeat 5 --markdown
```
# session_week07_20261113_214028_market.jsonl.gz: 19,333 frames (17,310 book snapshots) over 50.0 min; tick 0.1s; primary taker 200 bp; python 3.11.17
| bot | path | n | mean µs | p50 µs | p95 µs | p99 µs | max µs |
|---|---|---:|---:|---:|---:|---:|---:|
| team.trader_w9 | ingest (per book frame) | 17,310 | 7.9 | 7.9 | 9.6 | 12.8 | 933 |
| team.trader_w9 | decide (per on_tick) | 29,961 | 19.2 | 18.1 | 20.0 | 26.8 | 563 |
| team.trader_w9 | **total on the path** | 10 signals | 714 ms | | | | |
| team.trader_w10 | ingest (per book frame) | 17,310 | 8.3 | 8.3 | 10.0 | 13.4 | 82 |
| team.trader_w10 | decide (per on_tick) | 29,961 | 6.5 | 4.9 | 9.7 | 14.6 | 569 |
| team.trader_w10 | **total on the path** | 10 signals | 338 ms | | | | |
decisions team.trader_w9 vs team.trader_w10: IDENTICAL (10 vs 10 signals)

```
PYTHONPATH=engine:. python scripts/profile_hot_path.py <course>/session_week08_20261120_214022_market.jsonl.gz --taker 0.04 --bot team.trader_w9 --bot team.trader_w10 --repeat 5 --markdown
```
# session_week08_20261120_214022_market.jsonl.gz: 30,133 frames (28,955 book snapshots) over 50.0 min; tick 0.1s; primary taker 400 bp; python 3.11.17
| bot | path | n | mean µs | p50 µs | p95 µs | p99 µs | max µs |
|---|---|---:|---:|---:|---:|---:|---:|
| team.trader_w9 | ingest (per book frame) | 28,955 | 5.4 | 5.2 | 7.2 | 9.0 | 61 |
| team.trader_w9 | decide (per on_tick) | 29,998 | 16.8 | 15.8 | 17.8 | 23.2 | 543 |
| team.trader_w9 | **total on the path** | 1 signals | 663 ms | | | | |
| team.trader_w10 | ingest (per book frame) | 28,955 | 5.8 | 5.6 | 7.5 | 8.7 | 60 |
| team.trader_w10 | decide (per on_tick) | 29,998 | 6.4 | 4.8 | 10.0 | 13.1 | 568 |
| team.trader_w10 | **total on the path** | 1 signals | 362 ms | | | | |
decisions team.trader_w9 vs team.trader_w10: IDENTICAL (1 vs 1 signals)

```
PYTHONPATH=engine:. python scripts/profile_hot_path.py --synthetic 600 --taker 0.0005 --bot team.trader_w9 --bot team.trader_w10 --repeat 5 --markdown
```
# synthetic_600s: 7,207 frames (7,200 book snapshots) over 10.0 min; tick 0.1s; primary taker 5 bp; python 3.11.17
| bot | path | n | mean µs | p50 µs | p95 µs | p99 µs | max µs |
|---|---|---:|---:|---:|---:|---:|---:|
| team.trader_w9 | ingest (per book frame) | 7,200 | 7.0 | 6.7 | 7.8 | 13.2 | 86 |
| team.trader_w9 | decide (per on_tick) | 5,992 | 19.3 | 18.4 | 20.1 | 38.2 | 555 |
| team.trader_w9 | **total on the path** | 33 signals | 166 ms | | | | |
| team.trader_w10 | ingest (per book frame) | 7,200 | 7.3 | 7.1 | 8.0 | 10.1 | 86 |
| team.trader_w10 | decide (per on_tick) | 5,992 | 8.0 | 6.3 | 12.7 | 17.8 | 547 |
| team.trader_w10 | **total on the path** | 33 signals | 100 ms | | | | |
decisions team.trader_w9 vs team.trader_w10: IDENTICAL (33 vs 33 signals)
