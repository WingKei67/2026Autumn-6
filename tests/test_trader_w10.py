"""Week 10: the faster decision path must decide exactly what week 9 decides,
the decision log must carry every decision, and the IPO bid follows the
ORCA / LUNA lesson.

Run:  PYTHONPATH=engine:. pytest tests/test_trader_w10.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from shared.messages import BookSnapshot, ErrorMsg, Signal, TradeExecution
from trader import config
from trader.trader import MarketData

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import profile_hot_path as ph

import team.trader_w10 as w10
from team.decision_log import DecisionLog, DecisionLogHandler
from team.risk import PRIMARY, RiskLimits


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


def run(module: str, frames) -> ph.Result:
    return asyncio.run(ph.replay(module, frames))


# ── equivalence: the optimisation changes the speed, not the decisions ──────
@pytest.mark.parametrize("taker", [0.0005, 0.04])
def test_decisions_identical_to_week9(taker):
    frames = [ph.fee_frame(0.0, taker)] + ph.synthetic_frames(600)
    frames[0].ts = frames[1].ts
    a, b = run("team.trader_w9", frames), run("team.trader_w10", frames)
    assert a.trail == b.trail
    assert len(a.decide_ns) == len(b.decide_ns)
    if taker < 0.01:
        assert a.signals >= 10                        # the synthetic day exercises flashes and plans


def _marks_after(module: str, frames):
    bot, owner, wire = ph.build(module)
    for fr in frames:
        if fr.kind == "book":
            bot.market.update_book(wire.validate_json(fr.raw))
            owner._refresh_marks(bot.market) if hasattr(owner, "_refresh_marks") else None
    return bot, owner


def test_ewma_bit_identical_to_scalar_update():
    """The numpy step equals week 7's `e + a * (mid - e)` exactly, one-sided
    books skipped, the first value the mid itself."""
    frames = [f for f in ph.synthetic_frames(120) if f.kind == "book"]
    w9 = ph.build("team.trader_w9")
    w10b = ph.build("team.trader_w10")
    for i in range(0, len(frames), 12):               # a tick after each second of books
        for fr in frames[i:i + 12]:
            w9[0].market.update_book(w9[2].validate_json(fr.raw))
            w10b[0].market.update_book(w10b[2].validate_json(fr.raw))
        w9[1].on_tick(w9[0].market, w9[0].portfolio)
        w10b[1].on_tick(w10b[0].market, w10b[0].portfolio)
        w9[1].on_tick(w9[0].market, w9[0].portfolio)  # and an idle tick: nothing changed
        w10b[1].on_tick(w10b[0].market, w10b[0].portfolio)
    e9, e10 = w9[1]._ewma, w10b[1]._ewma
    assert set(e9) == set(e10)
    assert all(e9[s] == e10[s] for s in e9)           # ==, not approx
    assert w9[1]._mids == w10b[1]._mids


def _book(sym, bid, ask):
    return BookSnapshot(symbol=sym, bids=[[bid, 10]] if bid else [], asks=[[ask, 10]],
                        mid_price=(bid + ask) / 2 if bid else ask, spread=(ask - bid) if bid else 0.0,
                        ref_price=(bid + ask) / 2 if bid else ask)


def test_only_changed_books_are_reread():
    t = w10.Week10Trader(RiskLimits())
    m = w10.FastMarket()
    for s in ("AAA", "BBB"):
        m.update_book(_book(s, 10.0, 10.02))
    t._refresh_marks(m)                               # first sight of this market: full rescan
    assert set(t._mids) == {"AAA", "BBB"} and not m.dirty
    calls = []
    orig = m.mid_price
    m.mid_price = lambda s: calls.append(s) or orig(s)
    t._refresh_marks(m)
    assert calls == []                                # nothing changed: no book is read
    m.update_book(_book("AAA", 10.1, 10.12))
    t._refresh_marks(m)
    assert calls == ["AAA"] and t._mids["AAA"] == pytest.approx(10.11)


def test_new_market_object_is_rescanned():
    """W7Bot rebuilds the market on reconnect: the first tick reads every book."""
    t = w10.Week10Trader(RiskLimits())
    m1 = w10.FastMarket()
    m1.update_book(_book("AAA", 10.0, 10.02))
    t._refresh_marks(m1)
    m2 = w10.FastMarket()
    m2._books["BBB"] = {"bids": [[5.0, 1]], "asks": [[5.02, 1]], "mid": 5.01, "spread": 0.02}
    t._refresh_marks(m2)                              # BBB never went through update_book
    assert t._mids["BBB"] == 5.01


def test_plain_marketdata_falls_back_to_a_full_scan():
    t = w10.Week10Trader(RiskLimits())
    m = MarketData()
    m._books["AAA"] = {"bids": [[10.0, 1]], "asks": [[10.02, 1]], "mid": 10.01, "spread": 0.02}
    t._refresh_marks(m)
    m._books["AAA"] = {"bids": [[11.0, 1]], "asks": [[11.02, 1]], "mid": 11.01, "spread": 0.02}
    t._refresh_marks(m)                               # no change set: still picks up the edit
    assert t._mids["AAA"] == 11.01


def test_one_sided_book_freezes_the_ewma():
    t = w10.Week10Trader(RiskLimits())
    m = w10.FastMarket()
    m.update_book(_book("AAA", 10.0, 10.02))
    t._refresh_marks(m)
    m.update_book(_book("AAA", 12.0, 12.02))
    t._refresh_marks(m)
    before = t._ewma["AAA"]
    m.update_book(_book("AAA", None, 13.0))           # bids gone
    for _ in range(5):
        t._refresh_marks(m)
    assert t._ewma["AAA"] == before


def test_symbol_slots_grow_past_capacity():
    t = w10.Week10Trader(RiskLimits())
    m = w10.FastMarket()
    for i in range(w10.SYM_CAPACITY + 9):
        m.update_book(_book(f"S{i}", 10.0 + i, 10.02 + i))
    t._refresh_marks(m)
    assert len(t._ewma) == w10.SYM_CAPACITY + 9
    assert t._ewma[f"S{w10.SYM_CAPACITY + 8}"] == pytest.approx(10.01 + w10.SYM_CAPACITY + 8)


def test_quiet_idle_only_when_quiet_has_nothing_to_do():
    t = w10.Week10Trader(RiskLimits())
    pf = SimpleNamespace(positions={"AAA": 20, "BBB": 20})
    t._heartbeat_sent = True
    assert t._quiet_idle(pf)
    t._entry["AAA"] = (10.0, 0)                       # a position we opened: an exit may be due
    assert not t._quiet_idle(pf)
    t._entry.clear()
    pf.positions["BBB"] = -3                          # an unplanned short: the cover loop runs
    assert not t._quiet_idle(pf)
    pf.positions["BBB"] = 20
    t._probe["AAA"] = 2
    assert not t._quiet_idle(pf)
    t._probe.clear()
    t._heartbeat_sent = False
    assert not t._quiet_idle(pf)


def test_unlisted_ipo_allocation_does_not_trip_the_kill_switch():
    """Local week-8 run, Dec 4: 200 LUNA allocated at $45 with no LUNA book yet.
    Week 7's P&L counted the $9,000 outlay and not the shares, and the
    strategy kill switch went ON. Marked at the offer, P&L stays flat."""
    t = w10.Week10Trader(RiskLimits())
    m = w10.FastMarket()
    m.update_book(_book("AAA", 10.0, 10.02))
    pf = SimpleNamespace(cash=100_000.0, positions={"AAA": 20},
                         net_worth=lambda *_: 100_200.0, can_buy=lambda *a: True,
                         can_sell=lambda *a: True)
    t.on_tick(m, pf)                                  # opening book: the baseline
    t._ipo_px["LUNA"] = 45.0
    pf.cash -= 200 * 45.0
    pf.positions["LUNA"] = 200
    t.on_tick(m, pf)
    assert t.strategy_pnl(pf) == pytest.approx(0.0)
    assert not t.halted


# ── IPO: the top of the range, sized for the pro-rata cut ───────────────────
def _ipo_trader(cash=300_000.0, nw=312_000.0):
    t = w10.Week10Trader(RiskLimits())
    t._last_cash, t._last_nw = cash, nw
    t.risk.set_start_nw(nw)
    return t


def test_ipo_bids_the_top_of_the_range():
    t = _ipo_trader()
    qty, px = t.on_ipo("LUNA", 45.0, 52.0, 3000, {})
    assert px == 52.0                                 # LUNA priced at 52.00: a 45.00 bid got nothing
    want = int(w10.IPO_RISK_FRACTION * 312_000.0 / 52.0)
    assert qty <= min(int(want / w10.IPO_EXPECTED_FILL) + 1, w10.IPO_MAX_REQUEST, t.position_cap())
    assert qty * 52.0 <= 300_000.0                     # the venue rejects an unbacked indication
    assert "LUNA" in t._ipo_symbols


def test_ipo_request_never_exceeds_cash_or_the_deal():
    t = _ipo_trader(cash=6_000.0)
    qty, px = t.on_ipo("LUNA", 45.0, 52.0, 3000, {})
    assert qty * px <= 6_000.0
    t = _ipo_trader()
    got = t.on_ipo("TINY", 10.0, 12.0, 40, {})
    assert got[0] <= 40


def test_ipo_policy_w8_restores_the_old_bid(monkeypatch):
    monkeypatch.setattr(w10, "IPO_POLICY", "w8")
    t = _ipo_trader()
    qty, px = t.on_ipo("LUNA", 45.0, 52.0, 3000, {})
    assert px == 45.0 and qty <= 10


# ── the decision log ────────────────────────────────────────────────────────
def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def test_log_envelope_and_flush(tmp_path):
    n = iter(range(100))
    log = DecisionLog(tmp_path / "d.jsonl", tick=lambda: next(n), clock=lambda: 1795211015.5)
    log.write("signal", symbol="AMD", side="buy", qty=5, price=134.2, why="flash fade")
    assert not (tmp_path / "d.jsonl").read_text()     # buffered: nothing written on the hot path
    log.flush()
    (rec,) = _lines(tmp_path / "d.jsonl")
    assert rec["kind"] == "signal" and rec["tick"] == 0 and rec["ts"] == 1795211015.5
    assert rec["t"].count(":") == 2 and rec["why"] == "flash fade"


def test_log_disabled_and_broken_paths(tmp_path, monkeypatch):
    off = DecisionLog(None)
    off.write("state", x=1)
    off.flush()
    assert not off.enabled
    monkeypatch.setenv("STRUCTLOG", "0")
    assert not DecisionLog.open_default("t3").enabled
    log = DecisionLog(tmp_path / "d.jsonl")
    log._fh.close()                                   # the disk goes away mid-session
    log.write("state", x=1)
    log.flush()                                       # must not raise
    assert not log.enabled


def test_handler_forwards_trader_log_lines(tmp_path):
    import logging
    log = DecisionLog(tmp_path / "d.jsonl")
    h = DecisionLogHandler(log)
    lg = logging.getLogger("team.trader_w7")
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        lg.info("FLASH FADE %s", "NFLX")
    finally:
        lg.removeHandler(h)
    log.flush()
    (rec,) = _lines(tmp_path / "d.jsonl")
    assert rec["kind"] == "log" and rec["msg"] == "FLASH FADE NFLX" and rec["level"] == "INFO"


class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _logged_bot(tmp_path):
    t = w10.Week10Trader(RiskLimits())
    t.dlog = DecisionLog(tmp_path / "d.jsonl", tick=lambda: t._n)
    bot = w10.W10Bot(t, [])
    bot._ws = _WS()
    bot._session_open, bot.auction = True, False
    bot.portfolio.cash = 100_000.0
    bot.portfolio.positions = {"AMD": 20}
    t.books_ready = True
    bot.risk.on_connect(PRIMARY)
    bot.risk.set_start_nw(100_000.0)
    return bot, t


def test_order_fill_reject_and_state_lines(tmp_path):
    bot, t = _logged_bot(tmp_path)
    asyncio.run(bot.handle_frame(_book("AMD", 134.0, 134.2).model_dump_json()))
    t.why = "flash fade"
    asyncio.run(bot._place_order(Signal(symbol="AMD", side="buy", quantity=5, price=134.2)))
    bot._on_trade(TradeExecution(trade_id="x", symbol="AMD", price=134.2, quantity=5,
                                 buyer_id="t3", seller_id="mm", taker_id="t3", maker_id="mm",
                                 fee=0.5, maker_rebate=0.0, aggressor="buy"))
    bot._on_reject(ErrorMsg(code="QUOTA_EXCEEDED", message="quota"))
    t.dlog.write("state", **bot.state())
    t.dlog.flush()
    recs = _lines(tmp_path / "d.jsonl")
    kinds = [r["kind"] for r in recs]
    assert "order" in kinds and "fill" in kinds and "reject" in kinds and "state" in kinds
    order = next(r for r in recs if r["kind"] == "order")
    assert (order["venue"], order["symbol"], order["side"], order["qty"], order["why"]) == \
        (PRIMARY, "AMD", "buy", 5, "flash fade")
    fill = next(r for r in recs if r["kind"] == "fill")
    assert fill["pos"] == 25 and fill["fee"] == 0.5
    assert "strategy_pnl" in fill and isinstance(fill["session_pnl"], float)
    st = next(r for r in recs if r["kind"] == "state")
    for key in ("cash", "positions", "quota", "conn", "risk", "lat_us", "mids", "plans", "flashes"):
        assert key in st
    assert st["quota"]["quota_rejects"] == 1
    assert st["lat_us"]["ingest_p50"] is not None



def test_venue_fill_line_carries_position_fee_and_pnl(tmp_path):
    bot, t = _logged_bot(tmp_path)
    v = w10.LoggedVenueClient("ws://localhost:8773", bot)
    bot.risk.on_connect(v.name)
    v._on_fill(TradeExecution(trade_id="v1", symbol="AMD", price=134.0, quantity=5,
                              buyer_id="t3", seller_id="mm", taker_id="t3", maker_id="mm",
                              fee=0.07, maker_rebate=0.0, aggressor="buy"))
    t.dlog.flush()
    fill = next(r for r in _lines(tmp_path / "d.jsonl") if r["kind"] == "fill")
    assert (fill["venue"], fill["side"], fill["qty"], fill["fee"]) == (v.name, "buy", 5, 0.07)
    assert fill["pos"] == 5 and isinstance(fill["session_pnl"], float)

def test_risk_block_is_logged(tmp_path):
    bot, t = _logged_bot(tmp_path)
    bot.risk.kill("test", source="human")
    asyncio.run(bot._place_order(Signal(symbol="AMD", side="buy", quantity=5, price=134.2)))
    t.dlog.flush()
    recs = _lines(tmp_path / "d.jsonl")
    assert any(r["kind"] == "block" and r["allowed"] == 0 for r in recs)
    assert not any(r["kind"] == "order" for r in recs)


def test_malformed_frame_is_dropped(tmp_path):
    bot, _ = _logged_bot(tmp_path)
    asyncio.run(bot.handle_frame('{"type": "book_snapshot", "symbol": 3}'))
    asyncio.run(bot.handle_frame('{"type": "who_knows"}'))
    assert not bot.market._books


@pytest.mark.parametrize("module", ["team.trader_w9", "team.trader_w10"])
def test_signals_survive_the_sdk_trading_loop(module):
    """The SDK loop gates every signal with bot.risk.check_order() before
    _place_order. W9Bot puts team/risk.py's RiskManager there; it had no
    check_order, so the first signal killed the loop (S7 replay, Dec 4)."""
    import importlib
    mod = importlib.import_module(module)
    trader_cls = getattr(mod, "Week10Trader", None) or mod.Week9Trader
    bot_cls = getattr(mod, "W10Bot", None) or mod.W9Bot
    t = trader_cls(RiskLimits())
    bot = bot_cls(t, [])
    bot._ws = _WS()
    bot._session_open, bot.auction = True, False
    bot.portfolio.cash = 100_000.0
    t.books_ready = True
    bot.risk.on_connect(PRIMARY)
    bot.risk.set_start_nw(100_000.0)
    bot.market.update_book(_book("AMD", 134.0, 134.2))
    bot.risk.on_quote(PRIMARY, "AMD", 134.0, 134.2)
    sigs = iter([Signal(symbol="AMD", side="buy", quantity=2, price=134.2)])
    t.on_tick = lambda market, portfolio: next(sigs, None)

    async def run_loop():
        task = asyncio.create_task(bot.trading_loop())
        await asyncio.sleep(3 * config.TICK_INTERVAL_SEC + 0.05)
        alive = not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return alive

    assert asyncio.run(run_loop())                    # the loop is still running
    assert [m["symbol"] for m in bot._ws.sent if m["type"] == "place_order"] == ["AMD"]


def test_imports_cleanly():
    import team.trader_w10  # noqa: F401
