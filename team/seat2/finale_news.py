"""
team/seat2/finale_news.py — score a NEWS headline: score(text) -> float in [-1, +1].

    from team.seat2.finale_news import NewsModel
    m = NewsModel.load()               # team/seat2/models/news_model.json, or the lexicon if missing
    m.score("AMD wins patent dispute")  # ≈ +0.9 ; a neutral headline ≈ 0
    m.direction(text)                   # "buy" / "sell" / None (no trade)

The model is a TF-IDF (word 1–3-grams) + multinomial logistic regression trained on
finale_headlines_practice.csv by research/seat2/news_model.py, exported to JSON so the bot
needs neither sklearn nor pickle: scoring is a dict lookup per n-gram (~20 µs).
score = P(positive) − P(negative); direction() trades only when the winning class is
not neutral AND its probability clears the threshold tuned in training.

Pre-processing (shared with the trainer — keep them identical):
    company names / tickers → "_co_", numbers ($36.1B, 8.6%, 2026) → "_num_", lowercase.
The lexicon (from week8_demos/d8_news_sentiment.py) is the fast fallback.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

MODEL_PATH = Path(__file__).resolve().parent / "models" / "news_model.json"

_COMPANIES = ("AAPL|MSFT|NVDA|TSLA|AMZN|GOOGL|GOOG|META|NFLX|AMD|INTC|ARENA10|ARENA-10|LUNA|ORCA|VLTA|"
              "Apple|Microsoft|NVIDIA|Nvidia|Tesla|Amazon|Alphabet|Google|Meta|Netflix|Intel")
_CO_RE = re.compile(rf"\b(?:{_COMPANIES})(?:'s|’s)?\b")
_NUM_RE = re.compile(r"[$€£]?\d[\d,]*(?:\.\d+)?\s*(?:%|bn|billion|million|[BMK]\b)?", re.I)
_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")          # sklearn's default token_pattern


def preprocess(text: str) -> str:
    text = _CO_RE.sub(" _co_ ", text)
    text = _NUM_RE.sub(" _num_ ", text)
    return text.lower()


def ngrams(text: str, n_max: int = 3) -> list[str]:
    """The same n-grams sklearn's word analyzer builds from preprocess(text)."""
    toks = _TOKEN_RE.findall(preprocess(text))
    out = list(toks)
    for n in range(2, n_max + 1):
        out += [" ".join(toks[i:i + n]) for i in range(len(toks) - n + 1)]
    return out


# ── fallback: the week-8 demo lexicon (Loughran-McDonald style) ──────────────
POSITIVE = set("""beat beats raise raises raised lifts lift boost boosts boosted gain gains
jump jumps surge surges rally rallies climb climbs record strong stronger robust solid
upgrade upgraded upgrades improve improves improving improved expansion expands growth
accelerates approval approves approved wins win won profit profitability doubles tops
exceeds exceed above higher favourable favorable upbeat rise rises rising recovers restores
buyback special dividend outperform confirmed secures""".split())
NEGATIVE = set("""miss misses missed cut cuts cutting warn warns warning fall falls fell drop
drops slide slides plunge plunges tumble tumbles sink sinks lower lowers weak weaker weakens
decline declines loss losses wider downgrade downgraded downgrades investigation lawsuit
recall recalls fined abuse breach impairment junk delay delays halted disruption shortfall
short shrink shrinks slows slowing slashes suspend suspends withdraws block blocks collapse
collapses cancelled resigns doubts concerns cautious uncertainty burn defaults below layoffs
contracts lows low""".split())
NEGATORS = {"not", "no", "never", "without", "fewer", "despite"}


def lexicon_score(text: str) -> float:
    """(pos − neg) / (pos + neg + 1); a negator flips the next sentiment word."""
    pos = neg = 0
    flip = False
    for w in re.sub(r"[^a-z0-9% ]", " ", text.lower()).split():
        if w in NEGATORS:
            flip = True
            continue
        s = 1 if w in POSITIVE else (-1 if w in NEGATIVE else 0)
        if s:
            s = -s if flip else s
            pos, neg = pos + (s > 0), neg + (s < 0)
            flip = False
    return (pos - neg) / (pos + neg + 1)


class NewsModel:
    """TF-IDF + logistic regression from JSON; the lexicon when no model file exists."""

    def __init__(self, spec: dict | None = None) -> None:
        self.spec = spec
        if spec:
            self.classes: list[str] = spec["classes"]
            self.vocab: dict[str, int] = spec["vocab"]
            self.idf: list[float] = spec["idf"]
            self.coef: list[list[float]] = spec["coef"]          # [class][feature]
            self.intercept: list[float] = spec["intercept"]
            self.n_max: int = spec.get("ngram_max", 3)
            self.threshold: float = spec.get("threshold", 0.5)
        else:
            self.threshold = 0.3                                   # |lexicon score|

    @classmethod
    def load(cls, path: Path | str = MODEL_PATH) -> "NewsModel":
        try:
            return cls(json.loads(Path(path).read_text()))
        except (OSError, ValueError, KeyError):
            return cls(None)

    @property
    def kind(self) -> str:
        return "tfidf-logreg" if self.spec else "lexicon"

    def proba(self, text: str) -> dict[str, float]:
        """Class probabilities (the model only)."""
        counts: dict[int, int] = {}
        for g in ngrams(text, self.n_max):
            j = self.vocab.get(g)
            if j is not None:
                counts[j] = counts.get(j, 0) + 1
        x = {j: (1.0 + math.log(c)) * self.idf[j] for j, c in counts.items()}   # sublinear tf × idf
        norm = math.sqrt(sum(v * v for v in x.values())) or 1.0
        z = [b + sum(w[j] * v for j, v in x.items()) / norm for w, b in zip(self.coef, self.intercept)]
        m = max(z)
        e = [math.exp(v - m) for v in z]
        s = sum(e)
        return {c: v / s for c, v in zip(self.classes, e)}

    def score(self, text: str) -> float:
        """P(positive) − P(negative) in [−1, +1] (the lexicon score without a model)."""
        if not self.spec:
            return lexicon_score(text)
        p = self.proba(text)
        return p.get("positive", 0.0) - p.get("negative", 0.0)

    def direction(self, text: str) -> str | None:
        """'buy' / 'sell' for a headline that carries a direction; None = do not trade."""
        if not self.spec:
            s = lexicon_score(text)
            return None if abs(s) < self.threshold else ("buy" if s > 0 else "sell")
        p = self.proba(text)
        best = max(p, key=p.get)
        if best == "neutral" or p[best] < self.threshold:
            return None
        return "buy" if best == "positive" else "sell"
