# Week 2 — Async Pipeline & Design Note

## Pipeline: feed → queue → strategy → orders

Everything below runs on ONE asyncio event loop (engine/trader/trader.py).
The only extra thread is the short-lived worker thread behind
`asyncio.to_thread` that does our scoring maths.

```mermaid
flowchart LR
    EX[(Exchange<br/>WebSocket)] -- "book / trade / session msgs" --> L

    subgraph LOOP["ONE asyncio event loop"]
        L["listen() task<br/>decode pydantic msgs<br/>update MarketData / Portfolio"]
        T["trading_loop() task<br/>every TICK_INTERVAL_SEC"]
        S["MyTrader.on_tick()<br/>SYNC, returns fast<br/>reads self._scores"]
        W["MyTrader._compute() task<br/>every 1s"]
        R["RiskStack.check_order()"]
        P["_place_order()"]
        L -- "market state<br/>(tick source)" --> T
        T -- "generate_signal()" --> S
        S -- "Signal | None" --> T
        T --> R --> P
        S -- "self._snapshot<br/>(prices copy)" --> W
        W -- "self._scores<br/>(atomic replace)" --> S
    end

    W -. "await asyncio.to_thread(_score_all)" .-> TH["worker thread<br/>CPU maths"]
    TH -. "scores" .-> W
    P -- "PlaceOrder" --> EX
    EX -- "OrderAck / TradeExecution" --> L
    L -- "on_fill()" --> S
```

Note on the queue: the engine's hand-off between feed and strategy is the
shared `MarketData` object that `listen()` writes and `trading_loop()` reads
on a timer (each tick samples the latest state, so a slow strategy never
builds an unbounded backlog). Our own hand-off, `on_tick → _compute → on_tick`,
uses two attributes replaced whole (`_snapshot`, `_scores`). If we later need
ordered, lossless delivery, swap them for a bounded `asyncio.Queue(maxsize=N)`
so a full queue back-pressures the producer.

## Design note

| Rule | How `team/trader.py` follows it |
|---|---|
| `on_tick` must be sync and fast | Plain `def`; only copies prices, reads cached scores, returns a `Signal`/`None`. An `async def on_tick` would never be awaited — the bot would look connected but go silent. |
| Never block the loop | No `time.sleep`/`requests`. Scoring runs in `_compute()` via `asyncio.to_thread`. |
| State sharing | Single loop thread touches our state between awaits, so no locks. `_scores` is replaced whole, never mutated in place, so `on_tick` never sees a half-written dict. |
| Graceful `ConnectionClosed` | Handled by `TraderBot.run()` (catches `ConnectionClosed`/`OSError`, reconnects after 3 s; resets session gate and `MarketData`). Our worker is independent of the socket, survives reconnects, and `_ensure_worker()` restarts it if it ever dies. |
| Strategy exceptions | Engine catches them per tick; `_compute` also catches and keeps the previous scores. |
| Offline sim | With no running loop (`as_signal_fn`), `_ensure_worker` falls back to scoring inline. |

Strategy (W2, long-only, calm market): momentum = mean(last 5 mids) − mean(last 20 mids);
buy 1 share when positive, max 5 per symbol, 5-tick cooldown, affordable via `can_buy`.

## Phase-2 UML kickoff (classes added/changed this week)

```mermaid
classDiagram
    class Trader {
        <<abstract>>
        +on_tick(market, portfolio) Signal|None*
        +on_fill(side, symbol, qty, price)
        +run()
    }
    class MyTrader {
        -_snapshot: dict
        -_scores: dict
        -_worker: Task
        +on_tick(market, portfolio) Signal|None
        -_ensure_worker()
        -_compute() async
    }
    class TraderBot {
        +listen() async
        +trading_loop() async
        +run() async
    }
    class _AdaptedTraderBot
    Trader <|-- MyTrader
    TraderBot <|-- _AdaptedTraderBot
    _AdaptedTraderBot o-- Trader : owner
    MyTrader ..> Signal : emits
    MyTrader ..> MarketData : reads
    MyTrader ..> Portfolio : reads
```
