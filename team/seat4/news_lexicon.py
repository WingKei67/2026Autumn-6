"""
team/news_lexicon.py — a hand-written financial headline lexicon (the fast fallback).

score(text) -> float in [-1, +1]. Phrases are matched before single words so that
"close probe with no action" is not read as "probe", "fails to miss" not as "miss",
and "beats on revenue, misses on margin" nets out. Numbers of the form
"<actual> vs <expected>" count as a beat or a miss.
"""

from __future__ import annotations

import re

# phrase → weight (matched first, then removed from the text)
PHRASES: dict[str, float] = {
    "no material impact": +1, "close probe with no action": +1, "closes probe with no action": +1,
    "ends investigation overhang": +1, "clean audit": +1, "fails to miss": +1, "prove unfounded": +1,
    "loss smaller than feared": +1, "narrows loss": +1, "smaller than feared": +1,
    "wins appeal": +1, "overturns fine": +1, "settles litigation for less": +1, "avoids layoffs": +1,
    "from negative to stable": +1, "short interest falls": +1, "ahead of schedule": +1,
    "returns to growth": +1, "upgrades follow": +1, "insiders buy": +1, "boosts stake": +1,
    "well above consensus": +1, "above estimates": +1, "above expectations": +1, "ahead of forecasts": +1,
    "tops consensus": +1, "tops street view": +1, "beating every estimate": +1, "beating estimates": +1,
    "record preorders": +1, "ships early": +1, "special dividend": +1, "raises payout": +1,
    "well below consensus": -1, "below estimates": -1, "below forecasts": -1, "falls short": -1,
    "missing every estimate": -1, "misses consensus": -1, "misses on margin": -1, "cuts guidance": -1,
    "not enough as guidance disappoints": -1, "guidance disappoints": -1, "profit warning": -1,
    "pulls guidance": -1, "takes longer than expected": -1, "take longer than expected": -1,
    "insiders sell": -1, "cuts stake": -1, "short interest spikes": -1, "open investigation": -1,
    "opens investigation": -1, "auditor flags": -1, "accounting review": -1, "data breach": -1,
    "impairment charge": -1, "export ban": -1, "rating cut": -1, "removed from": -1,
    "resigns abruptly": -1, "surprise loss": -1, "wider loss": -1, "cash burn widens": -1,
    "lowest level": -1, "weakest": -1, "court blocks": -1, "production halted": -1, "unit sales slump": -1,
    "weak channel checks": -1, "growth stalls": -1, "no improvement": -1, "dragging": -1,
    "a beat and a miss": 0, "in line with": 0, "matching estimates": 0, "no change": 0, "unchanged": 0,
    "keeps neutral": 0, "reiterates hold": 0, "as scheduled": 0, "as previously stated": 0,
    "previously announced": 0, "no comment": 0, "no impact on results": 0, "totals unchanged": 0,
    "remains the same": 0, "no new debt": 0,
}
WORDS: dict[str, float] = {
    "beat": +1, "beats": +1, "beating": +1, "tops": +1, "exceed": +1, "exceeds": +1, "record": +0.5,
    "raises": +1, "lifts": +1, "boosts": +1, "climbs": +1, "rises": +1, "jumps": +1, "rallies": +1,
    "surges": +1, "soars": +1, "gains": +0.5, "wins": +1, "upgrade": +1, "upgrades": +1, "strong": +0.5,
    "robust": +0.5, "upbeat": +1, "accelerates": +1, "doubles": +1, "buyback": +0.5, "restores": +1,
    "miss": -1, "misses": -1, "missing": -1, "cuts": -1, "slashes": -1, "lowers": -1, "warns": -1,
    "falls": -1, "drops": -1, "declines": -1, "decline": -1, "sinks": -1, "plunges": -1, "slump": -1,
    "collapse": -1, "weak": -1, "weaker": -1, "slowing": -1, "fined": -1, "layoffs": -1, "delays": -1,
    "suspends": -1, "loses": -1, "shrinks": -1, "contracts": -1, "disappoints": -1, "probe": -1,
    "investigation": -1, "lawsuit": -0.5, "fire": -1, "tariffs": -1, "downgrade": -1, "loss": -0.5,
}
_NUM = r"\$?(\d+(?:\.\d+)?)\s*([bmk%])?"
_VS = re.compile(_NUM + r"\s*vs\.?\s*" + _NUM + r"\s*(expected|estimate|consensus)?", re.I)


def score(text: str) -> float:
    """Signed tone of a headline in [-1, +1] (0 = no direction)."""
    t = " " + text.lower().replace("’", "'") + " "
    total = 0.0
    for m in _VS.finditer(t):                      # "revenue $48.6B vs $45.1B expected"
        a, b = float(m.group(1)), float(m.group(3))
        if m.group(5) and a != b:
            total += 1.0 if a > b else -1.0
    t = _VS.sub(" ", t)
    for p in sorted(PHRASES, key=len, reverse=True):
        if p in t:
            total += PHRASES[p] * 1.5
            t = t.replace(p, " ")
    for w in re.findall(r"[a-z']+", t):
        total += WORDS.get(w, 0.0)
    return max(-1.0, min(1.0, total / 2.0))
