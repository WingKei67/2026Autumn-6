"""Phase 3 guard 3 — kill switch: automatic triggers, the human switch, the latch.

Tripped, it blocks every order that adds risk; with flatten it also brings the
strategy book back to flat. It stays tripped (across restarts) until a human
writes `off`.
"""

from __future__ import annotations

import asyncio

from arena import Signal

import team.seat4.risk as risk_mod
from _seat4_fakes import Clock, FakeMarket, make_bot, make_risk, place


def test_manual_halt_from_the_control_file_then_reset(tmp_path):
    r = make_risk(tmp_path)
    r.control_path.write_text("halt\n")
    r.evaluate({})
    assert r.kill.tripped and not r.kill.flatten and "manual" in r.kill.reason
    assert r.check_order("AAPL", "buy", 10, 100.0, {}, {"AAPL": 100.0}, 2e5).reason == "KILL_SWITCH"
    assert r.check_order("AAPL", "sell", 10, 100.0, {"AAPL": 50}, {"AAPL": 100.0}, 2e5).qty == 10  # exits pass
    r.control_path.write_text("off\n")
    r.evaluate({})
    assert not r.kill.tripped
    assert r.check_order("AAPL", "buy", 10, 100.0, {}, {"AAPL": 100.0}, 2e5).qty == 10


def test_manual_flatten_brings_the_strategy_book_to_flat(tmp_path):
    r = make_risk(tmp_path)
    r.on_fill("buy", "AMD", 40, 150.0)
    r.on_fill("sell", "TSLA", 30, 200.0)
    r.control_path.write_text("flatten")
    r.evaluate({})
    assert r.kill.flatten and r.forced_exits() == {"AMD": -40, "TSLA": 30}


def test_cli_writes_the_control_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(risk_mod, "STATE_DIR", tmp_path)
    assert risk_mod.main(["6_rings_trader_4", "flatten"]) == 0
    assert (tmp_path / "6_rings_trader_4.kill").read_text().split()[0] == "flatten"


def test_reject_storm_trips(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, reject_storm=3, reject_window_s=30)
    r.on_reject("PRICE_BAND", "AAPL")
    clock.advance(40)                                             # the first one ages out
    r.on_reject("PRICE_BAND", "AAPL")
    r.on_reject("INSUFFICIENT_CASH", "MSFT")
    assert not r.kill.tripped
    r.on_reject("RATE_LIMITED", None)
    assert r.kill.tripped and "reject storm" in r.kill.reason


def test_error_storm_trips_through_the_bot(tmp_path):
    """A strategy that raises every pass: the bot logs and skips; the third trips the switch."""
    clock = Clock()
    m = FakeMarket({"AAPL": (99.95, 100.05)})
    bot, sent = make_bot(tmp_path, clock, m, {})

    def boom(market, portfolio):
        raise RuntimeError("bad strategy state")
    bot._owner.signals = boom
    for _ in range(3):
        asyncio.run(bot._flush_signals())
    assert bot._owner.risk.kill.tripped and "error storm" in bot._owner.risk.kill.reason
    assert sent.orders == []


def test_disconnect_outage_trips_but_a_quick_reconnect_does_not(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, max_outage_s=60)
    r.on_disconnect(); clock.advance(2); r.on_connect()           # a 2 s blip (seen live)
    assert not r.kill.tripped
    r.on_disconnect()
    for _ in range(5):                                            # retries while down do not count
        clock.advance(15); r.on_disconnect()
    r.on_connect()                                                # back after 75 s
    assert r.kill.tripped and "outage" in r.kill.reason


def test_disconnect_storm_trips(tmp_path):
    clock = Clock()
    r = make_risk(tmp_path, clock, disconnect_storm=3, disconnect_window_s=600)
    for _ in range(3):
        r.on_disconnect(); clock.advance(1); r.on_connect(); clock.advance(100)
    assert r.kill.tripped and "3 disconnects" in r.kill.reason


def test_the_latch_survives_a_restart(tmp_path):
    r = make_risk(tmp_path)
    r.kill.trip("session loss", r.now(), flatten=True)
    r.on_fill("buy", "AMD", 40, 150.0)
    r.save()
    r2 = make_risk(tmp_path)
    r2.load()
    assert r2.kill.tripped and r2.kill.flatten and r2.forced_exits() == {"AMD": -40}


def test_a_tripped_switch_sends_nothing_new_through_the_bot(tmp_path):
    clock = Clock()
    m = FakeMarket({"AAPL": (99.95, 100.05)})
    bot, sent = make_bot(tmp_path, clock, m, {"AAPL": 20})
    bot._owner.risk.kill.trip("test", clock())
    place(bot, Signal(symbol="AAPL", side="buy", quantity=10, price=100.10))
    assert sent.orders == []
    place(bot, Signal(symbol="AAPL", side="sell", quantity=10, price=99.90))   # reduces: allowed
    assert [(o.side, o.quantity) for o in sent.orders] == [("sell", 10)]
