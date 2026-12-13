"""News sentiment research (Phase 5): a reproducible offline headline model, measured on the course's
practice set (finale_headlines_practice.csv: 1,000 labelled headlines; tone = positive / negative / neutral).

    python research/phase5/news_sentiment.py /path/to/finale_headlines_practice.csv

Model: multinomial logistic regression on word unigrams + bigrams of the headline with the company name masked
(so "Netflix raises guidance" and "Tesla raises guidance" are the same evidence). It is exported as plain
weights to team/models/news_v1.json; the bot scores headlines in pure Python (team/finale_wk.py), no sklearn at
run time. A word-list (lexicon) baseline and the course's 3-word example are reported next to it.

Leakage control: headlines are generated from templates, so identical or near-identical texts must not sit in
both train and test. Splits group by the masked text (GroupShuffleSplit 70/30, seed 0) and 5-fold GroupKFold.
Decision rule: trade the predicted direction only when P(direction) >= threshold, else abstain. The threshold is
chosen on the TRAIN split (cross-validated) to keep the neutral-trade rate low while keeping coverage.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import re

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import CountVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import GroupKFold, GroupShuffleSplit

COMPANY = {
    "AAPL": ["apple"], "AMD": ["amd", "advanced micro devices"], "AMZN": ["amazon", "amazon.com"],
    "GOOGL": ["alphabet", "google"], "META": ["meta", "meta platforms", "facebook"],
    "MSFT": ["microsoft"], "NFLX": ["netflix"], "NVDA": ["nvidia"], "TSLA": ["tesla"], "INTC": ["intel"],
}
LEXICON_POS = {"beats", "beat", "raises", "raise", "upgrade", "upgrades", "record", "surges", "jumps", "wins",
               "approval", "approved", "strong", "tops", "exceeds", "boosts", "expands", "clean", "ends", "settles",
               "buyback", "growth", "higher", "soars", "outperform", "lifts", "secures", "partnership"}
LEXICON_NEG = {"misses", "miss", "cuts", "cut", "downgrade", "downgrades", "probe", "investigation", "recall",
               "lawsuit", "sues", "falls", "plunges", "drops", "weak", "warns", "warning", "delays", "delay",
               "lower", "loses", "loss", "fine", "fined", "halts", "resigns", "fraud", "layoffs", "slumps"}
TONE = {"positive": 1, "negative": -1, "neutral": 0}


def normalize(text: str, symbol: str | None = None) -> str:
    t = text.lower()
    names = [n for names in COMPANY.values() for n in names] + [s.lower() for s in COMPANY]
    for n in sorted(set(names), key=len, reverse=True):
        t = re.sub(rf"\b{re.escape(n)}\b(?:'s)?", " <co> ", t)
    t = re.sub(r"\d+(\.\d+)?%?", " <num> ", t)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z<>' ]", " ", t)).strip()


def lexicon_score(text: str) -> float:
    w = re.findall(r"[a-z']+", text.lower())
    p, n = sum(x in LEXICON_POS for x in w), sum(x in LEXICON_NEG for x in w)
    return 0.0 if p == n else (p - n) / (p + n)


def course_example_score(text: str) -> float:
    pos, neg = {"beats", "raises", "upgrade"}, {"misses", "cuts", "probe"}
    w = text.lower().split()
    return (sum(x in pos for x in w) - sum(x in neg for x in w)) / 3


def evaluate(direction: np.ndarray, y: np.ndarray) -> dict:
    """direction in {-1, 0, +1} (0 = abstain); y in {-1, 0, +1} (0 = neutral headline)."""
    d_mask, n_mask = y != 0, y == 0
    traded_dir = (direction != 0) & d_mask
    k = int((direction[traded_dir] == y[traded_dir]).sum())
    n = int(traded_dir.sum())
    return {
        "directional_headlines": int(d_mask.sum()),
        "traded_directional": n,
        "coverage_directional": round(n / max(1, int(d_mask.sum())), 4),
        "correct": k, "accuracy_on_traded": round(k / n, 4) if n else None,
        "accuracy_all_directional_abstain_wrong": round(k / max(1, int(d_mask.sum())), 4),
        "neutral_headlines": int(n_mask.sum()),
        "neutral_traded_rate": round(float((direction[n_mask] != 0).mean()), 4) if n_mask.any() else None,
    }


def fit(texts, y, C=4.0):
    vec = CountVectorizer(ngram_range=(1, 2), min_df=1, token_pattern=r"[a-z<>']+", binary=True)
    X = vec.fit_transform(texts)
    clf = LogisticRegression(C=C, max_iter=5000)
    clf.fit(X, y)
    return vec, clf


def decide(proba: np.ndarray, classes: np.ndarray, thr: float) -> np.ndarray:
    best = proba.argmax(1)
    cls = classes[best]
    conf = proba.max(1)
    return np.where((cls != 0) & (conf >= thr), cls, 0)


def template_table(texts, y) -> dict:
    """Masked text -> tone, kept only when every practice row with that text agrees."""
    t = {}
    for x, lab in zip(texts, y):
        t.setdefault(x, set()).add(int(lab))
    return {x: next(iter(v)) for x, v in t.items() if len(v) == 1}


def ensemble(raw_texts, texts, vec, clf, table, p_dir=0.85, p_agree=0.40) -> np.ndarray:
    """Tier 1: a known template -> its tone (neutral -> abstain).
    Tier 2: lexicon and model agree (model P(direction) >= p_agree), or no lexicon hit and model P >= p_dir."""
    proba = clf.predict_proba(vec.transform(texts))
    cls = list(clf.classes_)
    out = []
    for raw, x, p in zip(raw_texts, texts, proba):
        if x in table:
            out.append(table[x]); continue
        lex = np.sign(lexicon_score(raw))
        if lex != 0:
            out.append(int(lex) if p[cls.index(int(lex))] >= p_agree else 0)
        else:
            j = int(p.argmax())
            out.append(int(cls[j]) if cls[j] != 0 and p[j] >= p_dir else 0)
    return np.array(out, dtype=int)


def pick_threshold(texts, y, groups) -> tuple[float, list]:
    """Cross-validated on the training split: the lowest threshold whose neutral-trade rate <= 0.15
    and directional accuracy >= 0.85 (both far inside the Part A bars of < 40 % and >= 65 %)."""
    grid = [round(x, 2) for x in np.arange(0.40, 0.96, 0.05)]
    rows = []
    for thr in grid:
        dirs, ys = [], []
        for tr, te in GroupKFold(5).split(texts, y, groups):
            vec, clf = fit(texts[tr], y[tr])
            p = clf.predict_proba(vec.transform(texts[te]))
            dirs.append(decide(p, clf.classes_, thr)); ys.append(y[te])
        ev = evaluate(np.concatenate(dirs), np.concatenate(ys))
        rows.append({"threshold": thr, **ev})
    ok = [r for r in rows if (r["neutral_traded_rate"] or 0) <= 0.15 and (r["accuracy_on_traded"] or 0) >= 0.85]
    best = ok[0]["threshold"] if ok else 0.8
    return best, rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("research/phase5/results"))
    ap.add_argument("--model-out", type=pathlib.Path, default=pathlib.Path("team/models/news_v1.json"))
    a = ap.parse_args()
    df = pd.read_csv(a.csv)
    df["y"] = df.tone.map(TONE)
    df["norm"] = [normalize(h, s) for h, s in zip(df.headline, df.symbol)]
    texts, y, groups = df.norm.values, df.y.values, df.norm.values
    tr, te = next(GroupShuffleSplit(n_splits=1, test_size=0.3, random_state=0).split(texts, y, groups))
    thr, grid = pick_threshold(texts[tr], y[tr], groups[tr])
    vec, clf = fit(texts[tr], y[tr])
    p_te = clf.predict_proba(vec.transform(texts[te]))
    res = {"data": {"rows": len(df), "unique_headlines": int(df.headline.nunique()),
                    "unique_masked_texts": int(df.norm.nunique()), "tones": df.tone.value_counts().to_dict(),
                    "train_rows": len(tr), "test_rows": len(te),
                    "sha256": hashlib.sha256(a.csv.read_bytes()).hexdigest()},
           "threshold_chosen_on_train_cv": thr, "threshold_grid_train_cv": grid,
           "test": {
               "model": evaluate(decide(p_te, clf.classes_, thr), y[te]),
               "model_three_class_accuracy": round(float((clf.classes_[p_te.argmax(1)] == y[te]).mean()), 4),
               "lexicon_baseline": evaluate(np.sign([lexicon_score(h) for h in df.headline.values[te]]).astype(int), y[te]),
               "course_example_baseline": evaluate(
                   np.array([np.sign(s) if abs(s) >= 0.3 else 0 for s in
                             (course_example_score(h) for h in df.headline.values[te])]).astype(int), y[te]),
           }}
    # The bot's decision function (ensemble): unseen templates (grouped split) and seen templates (random split)
    raw = df.headline.values
    table_tr = template_table(texts[tr], y[tr])
    res["test"]["ensemble_unseen_templates_grouped_split"] = evaluate(ensemble(raw[te], texts[te], vec, clf, table_tr), y[te])
    from sklearn.model_selection import KFold
    seen_cv, unseen_cv = [], []
    for trk, tek in KFold(5, shuffle=True, random_state=0).split(texts):
        v, c = fit(texts[trk], y[trk])
        d = ensemble(raw[tek], texts[tek], v, c, template_table(texts[trk], y[trk]))
        seen_cv.append(evaluate(d, y[tek]))
    for trk, tek in GroupKFold(5).split(texts, y, groups):
        v, c = fit(texts[trk], y[trk])
        unseen_cv.append(evaluate(ensemble(raw[tek], texts[tek], v, c, template_table(texts[trk], y[trk])), y[tek]))
    keys = ("accuracy_on_traded", "coverage_directional", "neutral_traded_rate")
    res["ensemble_cv5_random_split_mean"] = {k: round(float(np.mean([r[k] for r in seen_cv])), 4) for k in keys}
    res["ensemble_cv5_grouped_unseen_mean"] = {k: round(float(np.mean([r[k] for r in unseen_cv])), 4) for k in keys}
    res["ensemble_cv5_grouped_unseen_min"] = {k: round(float(np.min([r[k] for r in unseen_cv])), 4) for k in keys}
    res["ensemble_cv5_grouped_unseen_max_neutral"] = round(float(np.max([r["neutral_traded_rate"] for r in unseen_cv])), 4)
    # 5-fold grouped CV of the final recipe (threshold fixed) for the spread
    cv = []
    for trk, tek in GroupKFold(5).split(texts, y, groups):
        v, c = fit(texts[trk], y[trk])
        ev = evaluate(decide(c.predict_proba(v.transform(texts[tek])), c.classes_, thr), y[tek])
        cv.append({k: ev[k] for k in ("accuracy_on_traded", "coverage_directional", "neutral_traded_rate")})
    res["cv5_grouped"] = cv
    res["cv5_mean"] = {k: round(float(np.mean([r[k] for r in cv])), 4) for k in cv[0]}
    # final model on ALL practice rows for the bot (threshold from train CV)
    vec_all, clf_all = fit(texts, y)
    vocab = vec_all.vocabulary_
    coef = {str(int(c)): {t: round(float(clf_all.coef_[i, j]), 5) for t, j in vocab.items()
                          if abs(clf_all.coef_[i, j]) > 1e-6}
            for i, c in enumerate(clf_all.classes_)}
    model = {"name": "news_v1", "kind": "multinomial logistic regression, binary uni+bigrams, masked company",
             "classes": [int(c) for c in clf_all.classes_],
             "intercept": {str(int(c)): round(float(b), 5) for c, b in zip(clf_all.classes_, clf_all.intercept_)},
             "coef": coef, "threshold": thr, "company": COMPANY,
             "templates": template_table(texts, y), "p_dir": 0.85, "p_agree": 0.40,
             "lexicon_pos": sorted(LEXICON_POS), "lexicon_neg": sorted(LEXICON_NEG),
             "trained_on": "finale_headlines_practice.csv (all 1,000 rows; threshold chosen on the 70% train split CV)",
             "data_sha256": res["data"]["sha256"], "test_metrics": res["test"]["model"]}
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "news_sentiment.json").write_text(json.dumps(res, indent=2, default=float))
    a.model_out.parent.mkdir(parents=True, exist_ok=True)
    a.model_out.write_text(json.dumps(model))
    print(json.dumps({k: res[k] for k in ("threshold_chosen_on_train_cv", "test", "cv5_mean", "ensemble_cv5_random_split_mean",
                                          "ensemble_cv5_grouped_unseen_mean", "ensemble_cv5_grouped_unseen_min",
                                          "ensemble_cv5_grouped_unseen_max_neutral")}, indent=1))


if __name__ == "__main__":
    main()
