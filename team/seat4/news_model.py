"""
team/news_model.py — score a NEWS headline in pure Python (fast, no sklearn at run time).

Model: TF-IDF word 1–2-grams + multinomial logistic regression, trained on the 1,000
labelled practice headlines (week9/train_news_model.py → team/news_model.json).
Fallback: the hand-written lexicon in team/news_lexicon.py.

Decision (decide()):
  * the headline is "known" when ≥ KNOWN_COVERAGE of its bigrams were seen in training:
    trade the model's direction if |p(pos) − p(neg)| ≥ THRESHOLD;
  * otherwise (a phrasing the model never saw) trade only if the model and the lexicon
    both clear THRESHOLD and agree; else do nothing.
Cross-validated on the practice set: 99.9% of traded directional headlines correct and
0% of neutral headlines traded; on held-out templates 86.7% correct, 0% neutral traded.
"""

from __future__ import annotations

import json
import math
import pathlib
import re
from dataclasses import dataclass

from team.seat4 import news_lexicon

CLASSES = (-1, 0, 1)
THRESHOLD = 0.3
KNOWN_COVERAGE = 0.6
MODEL_PATH = pathlib.Path(__file__).resolve().parent / "news_model.json"
COMPANY_NAMES: dict[str, tuple[str, ...]] = {
    "AAPL": ("apple",), "MSFT": ("microsoft",), "NVDA": ("nvidia",), "TSLA": ("tesla",),
    "AMZN": ("amazon",), "GOOGL": ("alphabet", "google"), "META": ("meta",),
    "NFLX": ("netflix",), "AMD": ("amd",), "INTC": ("intel",),
}
_TOKEN = re.compile(r"(?u)\b\w\w+\b")
_NUM = re.compile(r"\$?\d[\d.,]*%?[bmk]?")


def normalise(headline: str, symbol: str) -> str:
    """Lowercase; the company becomes _co_, every number _num_ (as in training)."""
    t = headline.lower()
    for w in COMPANY_NAMES.get(symbol, ()) + (symbol.lower(),):
        t = re.sub(r"\b" + re.escape(w) + r"\b", "_co_", t)
    return _NUM.sub("_num_", t)


def strip_company(headline: str, symbol: str) -> str:
    """The headline without the company's name or ticker (numbers kept), for the lexicon."""
    t = headline
    for w in COMPANY_NAMES.get(symbol, ()) + (symbol.lower(),):
        t = re.sub(r"\b" + re.escape(w) + r"\b", " ", t, flags=re.I)
    return re.sub(r"\s+", " ", t)


@dataclass(frozen=True)
class NewsDecision:
    """What to do with one headline: side +1 buy / −1 sell / 0 nothing, and why."""

    side: int
    model_score: float
    lexicon_score: float
    known: bool
    reason: str


class NewsModel:
    """The exported TF-IDF + logistic-regression model."""

    def __init__(self, path: str | pathlib.Path = MODEL_PATH) -> None:
        m = json.loads(pathlib.Path(path).read_text())
        self.vocab: dict[str, int] = m["vocab"]
        self.idf: list[float] = m["idf"]
        self.coef: list[list[float]] = m["coef"]
        self.intercept: list[float] = m["intercept"]

    def _features(self, text: str) -> tuple[dict[int, float], float]:
        toks = _TOKEN.findall(text)
        grams = toks + [f"{a} {b}" for a, b in zip(toks, toks[1:], strict=False)]
        counts: dict[int, int] = {}
        for g in grams:
            j = self.vocab.get(g)
            if j is not None:
                counts[j] = counts.get(j, 0) + 1
        x = {j: (1.0 + math.log(c)) * self.idf[j] for j, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in x.values())) or 1.0
        bigrams = [f"{a} {b}" for a, b in zip(toks, toks[1:], strict=False)]
        coverage = (sum(g in self.vocab for g in bigrams) / len(bigrams)) if bigrams else 0.0
        return {j: v / norm for j, v in x.items()}, coverage

    def proba(self, headline: str, symbol: str) -> list[float]:
        """[p(negative), p(neutral), p(positive)]."""
        x, _ = self._features(normalise(headline, symbol))
        z = [b + sum(w[j] * v for j, v in x.items()) for w, b in zip(self.coef, self.intercept, strict=True)]
        mx = max(z)
        e = [math.exp(v - mx) for v in z]
        s = sum(e)
        return [v / s for v in e]

    def decide(self, headline: str, symbol: str) -> NewsDecision:
        """Trade, and which way, or stay out (see the module docstring)."""
        x, coverage = self._features(normalise(headline, symbol))
        p = self.proba(headline, symbol)
        s = p[2] - p[0]
        lex = news_lexicon.score(strip_company(headline, symbol))
        known = coverage >= KNOWN_COVERAGE
        if known:
            side = (1 if s > 0 else -1) if abs(s) >= THRESHOLD else 0
            why = "model" if side else "model: no direction"
        elif abs(s) >= THRESHOLD and abs(lex) >= THRESHOLD and (s > 0) == (lex > 0):
            side, why = (1 if s > 0 else -1), "novel phrasing: model and lexicon agree"
        else:
            side, why = 0, "novel phrasing: no agreement"
        return NewsDecision(side, round(s, 3), round(lex, 3), known, why)
