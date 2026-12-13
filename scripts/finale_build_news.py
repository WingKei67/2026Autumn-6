"""Build team/finale_headlines.json (skeleton -> tone) from the practice set,
and measure the NEWS model the way the finale grades it.

    PYTHONPATH=engine:. python scripts/finale_build_news.py ~/Desktop/"FINM 33500"/finale_headlines_practice.csv

Prints three measurements:
  * coverage: how many distinct skeletons, how often the next headline would
    use one never seen (Good-Turing) and a Chao1 estimate of the generator;
  * the full model (table + lexicon) with a time split: table from the first
    800 rows, scored on the last 200 (unseen skeletons fall to the lexicon);
  * the lexicon alone on every skeleton, as if none had been seen.
For each: share of directional headlines traded, share traded on the right
side (bar: >= 65 %), share of neutral headlines traded (bar: < 40 %).
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from team.finale_news import NewsModel, lexicon_score, skeleton

TONE = {"positive": 1, "negative": -1, "neutral": 0}
MIN_SCORE = 0.5          # team.trader_finale.NEWS_MIN_SCORE


def grade(rows, model: NewsModel, label: str) -> None:
    traded_dir = right = n_dir = traded_neu = n_neu = 0
    by_src = Counter()
    for r in rows:
        s, src, _ = model.score(r["headline"], r["symbol"])
        trade = abs(s) >= MIN_SCORE
        y = TONE[r["tone"]]
        if y:
            n_dir += 1
            if trade:
                traded_dir += 1
                right += (s > 0) == (y > 0)
                by_src[src] += 1
        else:
            n_neu += 1
            traded_neu += trade
    print(f"{label}: directional traded {traded_dir}/{n_dir}, right side "
          f"{right / max(traded_dir, 1):.1%} | neutral traded {traded_neu}/{n_neu} "
          f"({traded_neu / max(n_neu, 1):.1%}) | traded via {dict(by_src)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent
                                         / "team" / "finale_headlines.json"))
    a = ap.parse_args()
    rows = list(csv.DictReader(open(a.csv, newline="")))
    sk = [skeleton(r["headline"], r["symbol"]) for r in rows]

    table: dict[str, str] = {}
    clash = 0
    for k, r in zip(sk, rows):
        if table.setdefault(k, r["tone"]) != r["tone"]:
            clash += 1
    c = Counter(sk)
    f1, f2 = sum(v == 1 for v in c.values()), sum(v == 2 for v in c.values())
    print(f"{len(rows)} headlines -> {len(table)} skeletons ({clash} tone clashes); "
          f"P(next uses an unseen skeleton) ~ {f1 / len(rows):.1%}; "
          f"Chao1 ~ {len(c) + f1 * f1 / (2 * max(f2, 1)):.0f} skeletons in the generator")

    first = {}
    for k, r in zip(sk[:800], rows[:800]):
        first.setdefault(k, r["tone"])
    grade(rows[800:], NewsModel(first), "time split (table from rows 1-800, scored on 801-1000)")
    grade(rows, NewsModel({}), "lexicon alone, every headline")
    uniq = {}
    for k, r in zip(sk, rows):
        uniq.setdefault(k, r)
    print("lexicon alone, one row per skeleton: "
          f"{sum((lexicon_score(k) > 0) == (TONE[r['tone']] > 0) for k, r in uniq.items() if TONE[r['tone']] and abs(lexicon_score(k)) >= MIN_SCORE)}"
          f"/{sum(1 for k, r in uniq.items() if TONE[r['tone']] and abs(lexicon_score(k)) >= MIN_SCORE)} right, "
          f"{sum(1 for k, r in uniq.items() if not TONE[r['tone']] and abs(lexicon_score(k)) >= MIN_SCORE)}"
          f"/{sum(1 for r in uniq.values() if not TONE[r['tone']])} neutral traded")

    Path(a.out).write_text(json.dumps({"source": Path(a.csv).name, "rows": len(rows),
                                       "skeletons": dict(sorted(table.items()))}, indent=1))
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
