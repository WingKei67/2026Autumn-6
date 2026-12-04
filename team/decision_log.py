"""Structured session log: one JSON object per line, one line per decision.

Every line carries the same envelope::

    {"ts": 1795211015.516, "t": "15:43:35.516", "kind": "order", "tick": 1874, ...}

``ts`` is wall-clock epoch seconds, ``t`` the local time of day (so "what was the
bot thinking at 14:32?" is a grep), ``tick`` the strategy's logical clock (on_tick
count), ``kind`` one of:

    start     configuration: code version, limits, links, venues
    state     once a second: cash, net worth, P&L, positions, plans, flashes,
              quota, connectivity, risk state, latency percentiles
    signal    on_tick returned an order (symbol, side, qty, price, reason)
    order     an order went on the wire (venue, side, qty, price, why)
    block     the risk layer refused or trimmed an order (reason)
    fill      one of our fills (venue, side, qty, price, fee, P&L after)
    reject    the venue rejected an order (code, message)
    link      a lead-lag trigger and what was done with it
    event     a session event (FLASH, CALENDAR_EVENT, halts, IPO_*)
    log       any other line the trader's own loggers wrote (level, logger, msg)

The hot path only appends a dict to a list (no formatting, no I/O); `flush()`
serialises and writes, from the bot's once-a-second state task. A write
failure disables the log rather than the bot.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("team.decision_log")

FLUSH_EVERY = 500          # lines: flush early if a burst fills the buffer


class DecisionLog:
    """Buffered JSONL writer. ``enabled=False`` (or path None) makes every call a no-op."""

    def __init__(self, path: Path | None, *, tick: Callable[[], int] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.enabled = path is not None
        self._tick = tick or (lambda: 0)
        self._clock = clock
        self._buf: list[dict[str, Any]] = []
        self.lines = 0
        self._fh = None
        if self.enabled:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = open(path, "a", encoding="utf-8")   # noqa: SIM115 — closed by close()
            except OSError as exc:
                logger.warning("decision log disabled: %s", exc)
                self.enabled = False

    @classmethod
    def open_default(cls, team_id: str, *, tick: Callable[[], int] | None = None) -> DecisionLog:
        """sessions/decisions_<team>_<stamp>.jsonl, unless STRUCTLOG=0."""
        if os.environ.get("STRUCTLOG", "1") == "0":
            return cls(None)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")  # noqa: DTZ005 — local time, as the tapes
        root = Path(os.environ.get("STRUCTLOG_DIR", "sessions"))
        return cls(root / f"decisions_{team_id or 'local'}_{stamp}.jsonl", tick=tick)

    def write(self, kind: str, **fields: Any) -> None:
        """Queue one line. O(1): the dict is serialised later, by flush()."""
        if not self.enabled:
            return
        ts = self._clock()
        fields["ts"] = round(ts, 3)
        fields["kind"] = kind
        fields["tick"] = self._tick()
        self._buf.append(fields)
        if len(self._buf) >= FLUSH_EVERY:
            self.flush()

    def flush(self) -> None:
        if not self._buf or self._fh is None:
            self._buf.clear()
            return
        lines = []
        for rec in self._buf:
            rec["t"] = datetime.fromtimestamp(rec["ts"]).strftime("%H:%M:%S.%f")[:-3]  # noqa: DTZ006 — local clock time
            lines.append(json.dumps(rec, default=_jsonable, separators=(",", ":")))
        self._buf.clear()
        try:
            self._fh.write("\n".join(lines) + "\n")
            self._fh.flush()
            self.lines += len(lines)
        except (OSError, ValueError) as exc:
            logger.warning("decision log write failed, disabled: %s", exc)
            self.enabled = False

    def close(self) -> None:
        self.flush()
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def _jsonable(x: Any) -> Any:
    if isinstance(x, (set, frozenset, tuple)):
        return list(x)
    if hasattr(x, "model_dump"):
        return x.model_dump()
    return str(x)


class DecisionLogHandler(logging.Handler):
    """Forwards the trader's own log lines (team.* loggers) into the decision
    log as kind="log", so the human-readable reasons ("FLASH FADE ...",
    "LINK MUTE ...") sit in the same timeline as the structured lines."""

    def __init__(self, dlog: DecisionLog, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.dlog = dlog

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == logger.name or not self.dlog.enabled:
            return
        try:
            self.dlog.write("log", level=record.levelname, logger=record.name,
                            msg=record.getMessage())
        except Exception:                                   # noqa: BLE001 — never break logging
            self.handleError(record)
