"""research/seat2/finale_log_evidence.py: the Part A numbers rebuilt from seat 2's run log."""
from __future__ import annotations

from research.seat2.finale_log_evidence import (
    connected_share,
    max_drawdown,
    news_check,
    parse,
    report,
)

LOG = """\
10:59:00 INFO    CONNECT #1 as 6_rings_trader_2 on primary
10:59:50 INFO    TICK primary 90 · rank 3/9 · net_worth 99,000.00 · realized +0.00 · unrealized +0.00
11:00:00 INFO    Session event: WEEK_CHANGED — Week 10: Finale
11:00:00 INFO    Session event: SESSION_OPEN — Trading session is now OPEN. Bots activate!
11:00:02 INFO    TICK primary 100 · rank 3/9 · net_worth 100,000.00 · realized +0.00 · unrealized +0.00
11:00:04 INFO    TICK primary 102 · rank 3/9 · net_worth 101,000.00 · realized +0.00 · unrealized +0.00
11:00:05 INFO    TELL AMD desk buy 6 → FOLLOW buy
11:00:05 INFO    TELL AMD buy 1 out 400 ms after the signal (desk buy 6)
11:00:06 INFO    TICK primary 104 · rank 2/9 · net_worth 99,990.00 · realized +0.00 · unrealized +0.00
11:00:07 INFO    NEWS N00001 TSLA score +0.95 → buy (500 µs) 'Tesla beats'
11:00:07 INFO    NEWS TSLA buy 1 out 150 ms after the signal (N00001)
11:00:08 INFO    NEWS N00002 AMD score +0.01 → no trade (500 µs) 'AMD sets record date'
11:00:20 INFO    TICK primary 106 · rank 2/9 · net_worth 100,500.00 · realized +0.00 · unrealized +0.00
11:00:20 INFO    Session event: SESSION_CLOSED — Trading session is now CLOSED. Flatten positions.
11:00:21 INFO    RECONCILE at close vs leaderboard — OK
11:00:30 INFO    TICK primary 110 · rank 2/9 · net_worth 1.00 · realized +0.00 · unrealized +0.00
"""


def _ev():
    return parse(LOG.splitlines())


def test_the_block_is_the_week_10_session_only():
    ev = _ev()
    assert (ev.open_t, ev.close_t) == (39600, 39620)
    assert [t[1] for t in ev.ticks] == [100_000, 101_000, 99_990, 100_500]   # none from before or after
    assert ev.reconciles == ["RECONCILE at close vs leaderboard — OK"]


def test_connected_share_counts_long_tick_gaps_as_down():
    ev = _ev()
    assert connected_share(ev) == 6 / 20                 # 0→2→4→6 up, 6→20 down, 20→20 up
    assert connected_share(ev, gap_s=15) == 1.0


def test_max_drawdown_is_peak_to_trough():
    assert max_drawdown([100.0, 110.0, 99.0, 120.0, 114.0]) == (11.0, 0.1)


def test_tells_and_news_are_counted():
    ev = _ev()
    assert sum(ev.tells_seen.values()) == 1 and ev.tells_sent == [400]
    assert [h.decision for h in ev.headlines] == ["buy", "no trade"]
    assert ev.headlines[0].sent_ms == 150


def test_the_news_check_counts_tell_orders_too():
    ev = _ev()
    assert news_check(ev) == (1, 1, 1, 0)
    ev.orders.append((39608 + 5, "AMD", -1))             # a tell order on AMD 5 s after its neutral headline
    assert news_check(ev) == (1, 1, 1, 1)


def test_report_prints_each_check():
    text = report(_ev(), "run.log")
    for part in ("connected", "futures: 0", "net worth 100,000 -> 100,500", "tells: 1 rule tells", "news: 2"):
        assert part in text


def test_report_without_a_week_10_block():
    assert "no complete Week 10 block" in report(parse(["11:00:00 INFO    TICK primary 1 · rank 1/1 · net_worth 1.00"]), "x")


def test_tell_scorer_puts_acks_on_the_server_clock():
    from research.seat2.finale_tells_hit import net_side, timed_orders

    acks = [(100.0, "AMD", 1, 150.0), (105.0, "MSFT", -1, 400.0)]       # log seconds
    log_fills = [(100.0, "AMD", 1, 150.0)]                              # only AMD filled
    server = [(100.42, "AMD", 1, 150.0)]                                # the fill on the server clock
    orders, lag, matched = timed_orders(acks, log_fills, server)
    assert matched == 1 and abs(lag - 0.42) < 1e-9
    assert orders == [(100.42, "AMD", 1), (105.42, "MSFT", -1)]         # unfilled: log second + lag
    assert net_side(orders, "AMD", 100.0, 104.0) == 1
    assert net_side(orders, "MSFT", 100.0, 104.0) == 0
