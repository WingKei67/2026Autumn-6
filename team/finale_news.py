"""Finale NEWS model: headline -> score in [-1, +1] for the headline's own symbol.

The tape is template-generated. Strip the parts a template fills in (the
company, a second company, product, region, city, broker, weekday, numbers)
and a headline reduces to a *skeleton*:

    "Tesla cuts capex plan; Meta seen losing orders"  (symbol META)
    -> "OTHER cuts capex plan SELF seen losing orders"

The 1,000 labelled practice headlines (finale_headlines_practice.csv) reduce
to 195 skeletons, none with two tones, and a Chao1 estimate puts the whole
generator near 205: a live headline uses a skeleton we have seen ~99 % of the
time. So the model is

  1. the skeleton table (team/finale_headlines.json, built from the CSV by
     scripts/finale_build_news.py): its tone, exactly;
  2. for an unseen skeleton, a hand lexicon with the template's traps written
     in (contrast "X but Y", "fears prove unfounded", "keeps neutral",
     "no longer expects delays" vs "no longer expects to hit"), and a neutral
     filter: a routine headline (meeting, appointment, coverage at neutral)
     scores 0 unless the cue words are strong.

Both are dictionary lookups and regexes: microseconds, no network, safe to
call inside on_event. A learned n-gram model was measured too and dropped:
on skeletons held out of training it got the direction right < 50 %.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

TABLE_PATH = Path(os.environ.get("FINALE_NEWS_TABLE",
                                 Path(__file__).with_name("finale_headlines.json")))

COMPANIES = {
    "AAPL": ("apple", "aapl"), "MSFT": ("microsoft", "msft"),
    "GOOGL": ("alphabet", "google", "googl"), "AMZN": ("amazon", "amzn"),
    "NVDA": ("nvidia", "nvda"), "TSLA": ("tesla", "tsla"), "META": ("meta",),
    "NFLX": ("netflix", "nflx"), "AMD": ("amd",), "INTC": ("intel", "intc"),
}
PRODUCTS = ("ad platform", "ai accelerator", "autonomy software", "cloud platform", "consumer app",
            "data-center chip", "enterprise suite", "flagship device", "streaming tier",
            "subscription bundle")
REGIONS = ("southeast asia", "the us", "canada", "china", "india", "japan", "europe", "brazil")
CITIES = ("austin", "chicago", "dublin", "munich", "seattle", "singapore", "tel aviv", "toronto")
BROKERS = ("ashland equity research", "canal street advisors", "clybourn brothers",
           "halsted securities", "kinzie research", "lakeshore capital", "monroe & dearborn",
           "wabash partners")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")
ORDINALS = ("third", "fourth", "fifth", "sixth")


def _alt(words) -> re.Pattern:
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
                      + r")\b")


_CO_RX = _alt([n for names in COMPANIES.values() for n in names])
_SLOTS = [(_alt(BROKERS), " BROKER "), (_alt(PRODUCTS), " PRODUCT "), (_alt(REGIONS), " REGION "),
          (_alt(CITIES), " CITY "), (_alt(DAYS), " DAY "), (_alt(ORDINALS), " ORD ")]
_NUM_RX = re.compile(r"\$?\d[\d,]*(?:\.\d+)?\s?%?")


def skeleton(text: str, symbol: str | None = None) -> str:
    """The headline with every template slot replaced by its slot name.
    The headline's own company becomes SELF, any other company OTHER."""
    s = (text or "").lower()
    mine = set(COMPANIES.get((symbol or "").upper(), ()))
    s = _CO_RX.sub(lambda m: " SELF " if m.group(0) in mine else " OTHER ", s)
    for rx, tok in _SLOTS:
        s = rx.sub(tok, s)
    s = _NUM_RX.sub(" N ", s)
    s = re.sub(r"\bq N\b", "QN", s)
    s = re.sub(r"[^A-Za-z& ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# ── the fallback lexicon (unseen skeletons only) ────────────────────────────
_NEUTRAL = re.compile(
    r"\b(unchanged|in line|as scheduled|as planned|as previously|routine|no change|keeps neutral|"
    r"at neutral|reiterates hold|matching estimates|remains the same|neither higher nor lower|"
    r"no comment|no impact|to webcast|schedules|sets \w+ date|record date|names new|appoints|"
    r"opens new office|privacy policy|minor update|step down at year end|retires as planned|"
    r"annual meeting|investor day in|conference call|before the bell|to present at|to speak at|"
    r"trade show|benchmark index|ticker|careers site|sustainability report|support center|"
    r"office relocation|renews lease|founding|languages|proxy statement|debt refinancing|"
    r"no new debt|employee stock grants|a beat and a miss|options volume|trading volume|pre market|"
    r"hearing postponed)\b")
_POS = {"beat": 1, "beats": 1, "beating": 1, "tops": 1, "raises": 1, "lifts": 1, "upgraded": 1.5,
        "upgrades": 1.5, "surge": 1, "surges": 1, "jumps": 1, "jump": 1, "rallies": 1, "wins": 1,
        "secures": 1, "approval": 0.7, "doubles": 1, "gains": 1, "improves": 1, "improve": 1,
        "rebound": 1, "above": 1, "upbeat": 1, "strong": 1, "strongest": 1, "robust": 1,
        "accelerates": 1, "accelerate": 1, "buyback": 1, "boosts": 1, "boost": 1, "outperform": 1.5,
        "overweight": 1.5, "record": 0.75, "exceed": 1, "exceeds": 1, "rise": 0.75, "rises": 0.75,
        "grows": 0.75, "climbs": 1, "narrows": 1, "benefit": 1, "restores": 1, "upside": 1,
        "special": 1, "preorders": 1, "partnership": 0.75, "picks": 0.75, "ahead": 0.75}
_NEG = {"miss": 1, "misses": 1, "missing": 1, "cuts": 1, "cut": 1, "lowers": 1, "downgraded": 1.5,
        "downgrades": 1.5, "falls": 1, "fall": 1, "drops": 1, "drop": 1, "declines": 1,
        "decline": 1, "plunges": 1.5, "slides": 1, "slide": 1, "sinks": 1, "tumbles": 1.5,
        "loss": 1, "weak": 1, "weaker": 1, "weakest": 1, "weakens": 1, "warns": 1, "warning": 1,
        "probe": 1, "investigation": 1, "lawsuit": 1, "fined": 1.5, "ban": 1, "recalls": 1.5,
        "halted": 1.5, "breach": 1.5, "delays": 1, "impairment": 1.5, "layoffs": 1,
        "collapse": 1.5, "shrinks": 1, "shrink": 1, "below": 1, "junk": 1.5, "slump": 1,
        "disappoints": 1.5, "concerns": 0.75, "doubts": 1, "underweight": 1.5, "downside": 1,
        "burn": 1, "stalls": 1, "cautious": 1, "lowest": 1, "loses": 1, "losing": 1,
        "suspends": 1, "pulls": 1, "slashes": 1.5, "contracts": 0.75, "blocks": 1, "resigns": 1,
        "dragging": 1, "wider": 1}
_FLIP_POS = re.compile(r"prove unfounded|no action|clean audit|overturns|no longer expects delays|"
                       r"no material impact|fails to miss|smaller than feared|less than reserved|"
                       r"from negative to stable|avoids layoffs|short interest falls|loss sharply")
_FLIP_NEG = re.compile(r"not enough|overshadows|no longer expects to hit|longer than expected|"
                       r"misses on margin|short interest spikes|fails to win|"
                       r"raises prices again|sales slump")


def lexicon_score(skel: str) -> float:
    s = skel.lower()
    if _FLIP_NEG.search(s):
        return -1.0
    if _FLIP_POS.search(s):
        return 1.0
    words = re.findall(r"[a-z]+", s)
    sc = sum(_POS.get(w, 0.0) for w in words) - sum(_NEG.get(w, 0.0) for w in words)
    if _NEUTRAL.search(s) and abs(sc) < 1.5:
        return 0.0
    return max(-1.0, min(1.0, sc / 2.0))


# ── the model ───────────────────────────────────────────────────────────────
_TONE = {"positive": 1.0, "negative": -1.0, "neutral": 0.0}


class NewsModel:
    def __init__(self, table: dict[str, str] | None = None) -> None:
        if table is None:
            try:
                table = json.loads(TABLE_PATH.read_text())["skeletons"]
            except (OSError, ValueError, KeyError):
                table = {}
        self.table = {k: _TONE[v] for k, v in table.items() if v in _TONE}

    def score(self, headline: str, symbol: str | None) -> tuple[float, str, str]:
        """(score, source, skeleton). source is "table" or "lexicon"."""
        k = skeleton(headline, symbol)
        if k in self.table:
            return self.table[k], "table", k
        return lexicon_score(k), "lexicon", k
