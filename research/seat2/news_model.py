"""Train and evaluate the NEWS headline model (Phase 5 Part A, the news bar).

    .venv/bin/python -m research.seat2.news_model            # CV report + writes team/seat2/models/news_model.json

Data: finale_headlines_practice.csv (1,000 labelled headlines: positive / negative / neutral).

The grader's bar, restated as the two numbers we optimise:
    hit rate      on headlines WITH a direction: share where we traded the right way
                  (a skipped directional headline counts as a miss here — conservative)
    neutral rate  on headlines WITHOUT a direction: share we traded at all (must be < 40 %)

Two cross-validations, because the finale's headlines are new:
    random   StratifiedKFold — new headlines from the same templates
    template GroupKFold on the headline's template (names and numbers masked) — every test
             template unseen in training: the pessimistic case of a new sentence pattern
Models: the week-8 demo lexicon, and TF-IDF (word 1–3-grams, company names and numbers
masked) + multinomial logistic regression. The threshold on the winning class's
probability is chosen on the template CV.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold, StratifiedKFold
from sklearn.pipeline import make_pipeline

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from team.seat2.finale_news import NewsModel, lexicon_score, preprocess  # noqa: E402

CSV = Path(__file__).resolve().parent / "finale_headlines_practice.csv"
OUT = ROOT / "team" / "seat2" / "models" / "news_model.json"
C = 10.0
THRESHOLDS = [0.4, 0.5, 0.6, 0.7, 0.8]


def template(h: str) -> str:
    """The sentence pattern: names, firms, places and numbers masked."""
    t = re.sub(r"(?<!^)\b[A-Z][a-zA-Z&.]+", "X", h)          # capitalised words after the first
    t = re.sub(r"[$€£]?\d[\d,.]*\s*%?[BMK]?", "N", t)
    return re.sub(r"(X\s*)+", "X ", t).strip().lower()


def make_model() -> object:
    return make_pipeline(
        TfidfVectorizer(preprocessor=preprocess, ngram_range=(1, 3), sublinear_tf=True, min_df=1),
        LogisticRegression(C=C, max_iter=5000))


def metrics(y: np.ndarray, pred: np.ndarray) -> dict:
    """pred in {"buy","sell",None}; y in {"positive","negative","neutral"}."""
    d = y != "neutral"
    want = np.where(y == "positive", "buy", "sell")
    traded = pred != None  # noqa: E711
    return {
        "hit": float(np.mean((pred == want)[d])),                       # right side / all directional
        "acc_traded": float(np.mean((pred == want)[d & traded])) if (d & traded).any() else float("nan"),
        "coverage": float(np.mean(traded[d])),
        "neutral_rate": float(np.mean(traded[~d])),
    }


def decide(p: np.ndarray, classes: list[str], thr: float) -> np.ndarray:
    best = p.argmax(1)
    out = np.array([None] * len(p), dtype=object)
    for i, (b, pb) in enumerate(zip(best, p.max(1))):
        c = classes[b]
        if c != "neutral" and pb >= thr:
            out[i] = "buy" if c == "positive" else "sell"
    return out


def cv_proba(df: pd.DataFrame, splitter, groups=None) -> tuple[np.ndarray, list[str]]:
    p = np.zeros((len(df), 3))
    classes = None
    for tr, te in splitter.split(df.headline, df.tone, groups):
        m = make_model().fit(df.headline.iloc[tr], df.tone.iloc[tr])
        classes = list(m.classes_)
        p[te] = m.predict_proba(df.headline.iloc[te])
    return p, classes


def export(m, thr: float) -> dict:
    vec, lr = m.steps[0][1], m.steps[1][1]
    vocab = {k: int(v) for k, v in vec.vocabulary_.items()}
    return {"classes": list(lr.classes_), "vocab": vocab, "idf": [round(float(x), 6) for x in vec.idf_],
            "coef": [[round(float(x), 6) for x in row] for row in lr.coef_],
            "intercept": [round(float(x), 6) for x in lr.intercept_], "ngram_max": 3,
            "threshold": thr, "trained_on": CSV.name, "n": int(len(m.classes_))}


def main() -> None:
    df = pd.read_csv(CSV)
    df["tpl"] = df.headline.map(template)
    y = df.tone.to_numpy()
    print(f"{len(df)} headlines · {df.tone.value_counts().to_dict()} · {df.tpl.nunique()} templates")

    lex = np.array([None if abs(s) < 0.3 else ("buy" if s > 0 else "sell")
                    for s in df.headline.map(lexicon_score)], dtype=object)
    print("\nlexicon (|score| ≥ 0.3)      ", {k: round(v, 3) for k, v in metrics(y, lex).items()})

    res = {}
    for name, split, groups in [("random", StratifiedKFold(5, shuffle=True, random_state=0), None),
                                ("template", GroupKFold(5), df.tpl)]:
        p, classes = cv_proba(df, split, groups)
        res[name] = (p, classes)
        for thr in THRESHOLDS:
            print(f"tfidf-LR  {name:8s} thr {thr:.1f} ",
                  {k: round(v, 3) for k, v in metrics(y, decide(p, classes, thr)).items()})

    # threshold: the highest hit rate on the TEMPLATE CV with neutral rate ≤ 15 %
    p, classes = res["template"]
    ok = [(metrics(y, decide(p, classes, t))["hit"], t) for t in THRESHOLDS
          if metrics(y, decide(p, classes, t))["neutral_rate"] <= 0.15]
    thr = max(ok)[1] if ok else 0.7
    print(f"\nchosen threshold {thr}")

    # errors on the template CV, for a look
    pred = decide(p, classes, thr)
    want = np.where(y == "positive", "buy", np.where(y == "negative", "sell", None))
    wrong = df[pred != want].assign(pred=pred[pred != want])
    print(f"{len(wrong)} template-CV disagreements, e.g.:")
    print(wrong[["tone", "pred", "headline"]].head(12).to_string(index=False))

    m = make_model().fit(df.headline, df.tone)
    spec = export(m, thr)
    OUT.write_text(json.dumps(spec))
    print(f"\nwrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1e3:.0f} kB, {len(spec['vocab'])} n-grams)")

    # parity + speed: the bot's pure-Python scorer vs sklearn
    nm = NewsModel.load(OUT)
    sk = m.predict_proba(df.headline)
    py = np.array([[nm.proba(h)[c] for c in m.classes_] for h in df.headline])
    print(f"pure-Python vs sklearn: max |Δp| = {np.abs(sk - py).max():.2e}")
    t0 = time.perf_counter()
    for h in df.headline:
        nm.direction(h)
    print(f"latency: {(time.perf_counter() - t0) / len(df) * 1e6:.0f} µs per headline (pure Python)")


if __name__ == "__main__":
    main()
